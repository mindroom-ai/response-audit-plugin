"""Audit MindRoom replies before completion or after delivery, independently."""

from __future__ import annotations

import asyncio
from pathlib import Path

from mindroom.attachments.storage import mentions_attachments, resolve_attachments
from mindroom.config.judgment import JudgmentConfig
from mindroom.config.judgment_resolution import resolve_judgment
from mindroom.dispatch_source import MESSAGE_SOURCE_KIND
from mindroom.judgment.evaluator import create_judgment_evaluator
from mindroom.plugin_api import (
    AfterAnswerContext,
    AfterResponseContext,
    CancelledResponseContext,
    HookContext,
    MessageEnrichContext,
    MessageEnvelope,
    ToolAfterCallContext,
    get_tool_runtime_context,
    hook,
)
from mindroom.reply_scope import current_span
from mindroom.requester_identity import equivalent_requester_ids
from mindroom.tool_system.events import is_visible_tool_marker_line, strip_visible_tool_markers

from .audit import AuditSettings, evidence_text, request_for
from .continuation import GUIDANCE, MAX_NUDGES, PAGE_LIMIT, QUESTION, continuation_request
from .state import Capture, CaptureKey, captures, claim_attempt, prune


def _capture_key(ctx: HookContext, agent: str, room: str) -> CaptureKey:
    # Child replies may share the parent's correlation ID and agent name, but not its turn ID.
    root = str(ctx.runtime_paths.storage_root)
    return root, ctx.plugin_name, agent, room, ctx.turn_id, ctx.correlation_id if ctx.turn_id is None else None


def _bind_evaluator(ctx: HookContext, settings: AuditSettings, backend: JudgmentConfig, agent: str, question_id: str):
    return create_judgment_evaluator(
        backend,
        ctx.config,
        ctx.runtime_paths,
        owner=f"{ctx.runtime_paths.storage_root}:{agent}",
        question_id=question_id,
        threshold=settings.threshold,
    )


# Enough of the audited reply to name it when newer replies follow it in the thread.
_OPENING_CHARS = 80


def _eligible(envelope: MessageEnvelope, settings: AuditSettings) -> bool:
    # A person's own request only: never correction turns, other agents, automations, or schedules and webhooks
    # that mention the agent; MindRoom treats a schedule the router hands to an agent as the creator's request.
    return (
        envelope.agent_name in settings.agents
        and envelope.origin.may_answer_interactive_prompt
        and bool(envelope.body.strip())
    )


def _shared_file_names(storage_root: Path, room_id: str, attachment_ids: tuple[str, ...]) -> list[str]:
    # The model reads shared files without tool calls; voice audio is already transcribed into the request.
    # Envelope IDs can fall back to unscoped ones, so another room's file names never reach the judge.
    records = resolve_attachments(storage_root, list(attachment_ids))
    return [
        record.filename or record.kind for record in records if record.kind != "audio" and record.room_id == room_id
    ]


def _reply_opening(response: str) -> str:
    # Without "@", a mention in the quote cannot tag another agent or person in the follow-up.
    text = " ".join(line for line in response.splitlines() if not is_visible_tool_marker_line(line))
    text = " ".join(text.replace("@", "").split())
    return text if len(text) <= _OPENING_CHARS else f"{text[:_OPENING_CHARS]}…"


@hook("message:enrich", name="begin-response-audit", timeout_ms=1000)
async def begin_audit(ctx: MessageEnrichContext) -> None:
    """Observe turn admission without adding anything to the agent's prompt."""
    settings = AuditSettings.model_validate(ctx.settings)
    envelope = ctx.envelope
    agent = envelope.agent_name
    if ctx.target_member_names is not None or agent not in ctx.config.agents:
        return
    audit_tools = _eligible(envelope, settings)
    origin = envelope.origin
    source = envelope.source_event_id
    continuation_source = None
    if (
        agent in settings.premature_stop_agents
        and ctx.turn_id
        and ctx.parent_turn_id is None
        and source == envelope.target.reply_to_event_id
        and origin._human_authored
        and origin.source_kind == MESSAGE_SOURCE_KIND
        and origin.effective_automation_origin is None
        and not (origin.silent or origin.restrictions.is_restricted or envelope.hook_source)
        and envelope.body.strip()
    ):
        continuation_source = (envelope.requester_id, envelope.target)
    if not audit_tools and continuation_source is None:
        return
    prune()
    key = _capture_key(ctx, agent, envelope.room_id)
    captures.setdefault(key, Capture(audit_tools, continuation_source))
    prune()


@hook("turn:after_answer", name="catch-premature-stop", timeout_ms=6000)
async def catch_premature_stop(ctx: AfterAnswerContext) -> None:
    """Suggest another step in this reply only when a complete judgment supports it."""
    runtime = get_tool_runtime_context()
    if (
        runtime is None
        or not ctx.turn_id
        or not ctx.room_id
        or ctx.parent_turn_id is not None
        or ctx.continuations >= MAX_NUDGES
        or not ctx.is_active()
        or not runtime.matrix_reply_available
        or runtime.silent
        or runtime.turn_restrictions.is_restricted
        or (runtime.turn_id, runtime.agent_name, runtime.room_id, runtime.resolved_thread_id, runtime.requester_id)
        != (ctx.turn_id, ctx.agent_name, ctx.room_id, ctx.thread_id, ctx.requester_id)
    ):
        return
    prune()
    key = _capture_key(ctx, ctx.agent_name, ctx.room_id)
    capture = captures.get(key)
    if capture is None or capture.continuation_source is None or capture.nudges >= MAX_NUDGES:
        return
    requester, target = capture.continuation_source
    settings = AuditSettings.model_validate(ctx.settings)
    agent = runtime.client.user_id if runtime.client else None
    if (
        requester != ctx.requester_id
        or runtime.target != target
        or not agent
        or agent == requester
        or ctx.agent_name not in settings.premature_stop_agents
        or not ctx.messages
        or ctx.messages[-1].has_media
        or not (answer := strip_visible_tool_markers(ctx.answer).strip())
    ):
        return
    # The envelope carries only the anchor; a coalesced turn can own other requester instructions.
    handle = current_span()
    if handle is None:
        return
    sources = handle.span.sources
    if not sources.pending_event_ids == sources.logical_source_event_ids == (target.reply_to_event_id,):
        return
    backend = resolve_judgment(ctx.config, settings.judgment)
    if backend is None or mentions_attachments(answer):
        return

    def active() -> bool:
        return ctx.is_active() and capture.nudges < MAX_NUDGES and captures.get(key) is capture

    async def read_evidence():
        page = await runtime.conversation_reader.read(
            room_id=ctx.room_id, thread_id=runtime.resolved_thread_id, limit=PAGE_LIMIT
        )
        senders = equivalent_requester_ids(requester, ctx.config, ctx.runtime_paths)
        return await continuation_request(
            page, target, requester, senders, agent, answer, runtime.membership, handle.reply
        )

    try:
        async with asyncio.timeout(5) as deadline:
            request = await read_evidence()
            if not active() or request is None or not request.complete:
                return
            evaluate = _bind_evaluator(ctx, settings, backend, ctx.agent_name, QUESTION.id)
            if evaluate is None:
                return
            result = await evaluate(request)
            if result.failure is not None or result.decision is not True or not active():
                return
            # The projection may have changed during inference; only act on still-current evidence.
            if await read_evidence() != request:
                return
        if not deadline.expired() and active():
            ctx.continue_with(GUIDANCE)
            capture.nudges += 1
    except Exception:
        return  # Provider or projection errors may contain private evidence; don't swallow cancellation.


@hook("tool:after_call", name="record-audit-tool", timeout_ms=300)
async def record_tool(ctx: ToolAfterCallContext) -> None:
    """Capture actual completed calls; model prose is never proof a tool ran."""
    if ctx.runtime_paths is None or ctx.room_id is None:
        return
    prune()
    key = _capture_key(ctx, ctx.agent_name, ctx.room_id)
    capture = captures.get(key)
    if capture is not None and capture.audit_tools:
        capture.record(ctx.tool_name, ctx.arguments, ctx.result, failed=ctx.error is not None, blocked=ctx.blocked)


@hook("message:cancelled", name="discard-response-audit", timeout_ms=1000)
async def cancel_audit(ctx: CancelledResponseContext) -> None:
    """Incomplete or cancelled replies never trigger a corrective message."""
    envelope = ctx.info.envelope
    captures.pop(_capture_key(ctx, envelope.agent_name, envelope.room_id), None)


@hook("message:after_response", name="audit-response", timeout_ms=30000)
async def audit_response(ctx: AfterResponseContext) -> None:
    """Judge delivered text and post one combined, agent-addressed follow-up."""
    prune()
    envelope = ctx.result.envelope
    capture = captures.pop(_capture_key(ctx, envelope.agent_name, envelope.room_id), None)
    settings = AuditSettings.model_validate(ctx.settings)
    if (
        capture is None
        or not capture.audit_tools
        or not capture.complete
        or not _eligible(envelope, settings)
        or ctx.result.response_kind != "ai"
        or not ctx.result.response_text.strip()
        or not ctx.result.response_event_id
        or not ctx.is_active()
    ):
        return
    shared_files = (
        await asyncio.to_thread(
            _shared_file_names, ctx.runtime_paths.storage_root, envelope.room_id, envelope.attachment_ids
        )
        if envelope.attachment_ids
        else []
    )
    evidence = evidence_text(envelope.body, ctx.result.response_text, capture.tools, shared_files)
    requests = [(check, request_for(check, evidence)) for check in settings.checks]
    if any(not request.complete for _, request in requests):
        ctx.logger.info("response_audit_skipped", reason="incomplete_evidence")
        return
    backend = resolve_judgment(ctx.config, settings.judgment)
    if backend is None:
        ctx.logger.warning(
            "response_audit_skipped",
            reason="unknown_judgment" if settings.judgment is not None else "missing_default_judgment",
            judgment=settings.judgment,
        )
        return
    if not await asyncio.to_thread(
        claim_attempt, ctx.state_root, envelope.agent_name, envelope.room_id, ctx.result.response_event_id
    ):
        return
    findings = []
    for check, request in requests:
        evaluate = _bind_evaluator(ctx, settings, backend, envelope.agent_name, check.id)
        if evaluate is None:
            return
        try:
            result = await evaluate(request)
        except Exception as error:
            # Provider exception text can contain private request data or credentials.
            ctx.logger.warning("response_audit_check_failed", check=check.id, error_type=type(error).__name__)
            continue
        if result.failure is None and result.decision is True:
            findings.append(check)
    if not findings or not ctx.is_active():
        return
    # Naming the audited reply in the closing request keeps agents from correcting a newer reply instead.
    opening = _reply_opening(ctx.result.response_text)
    text = (
        f"@{envelope.agent_name} — response audit flagged the following for review:\n"
        + "\n".join(f"- {check.id}: {check.feedback}" for check in findings)
        + f'\nPlease verify these findings in your reply that starts "{opening}" and correct that reply where needed; '
        "later replies are not part of this audit."
    )
    await ctx.send_message(
        envelope.room_id,
        text,
        thread_id=envelope.target.resolved_thread_id,
        extra_content={
            "com.mindroom.response_audit": {
                "response_event_id": ctx.result.response_event_id,
                "checks": [check.id for check in findings],
            }
        },
        trigger_dispatch=True,
    )
