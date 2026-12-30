"""Behavioral contracts for response audits through MindRoom hooks."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from mindroom.config.judgment import TypeSafeJudgmentConfig
from mindroom.config.main import Config
from mindroom.config.plugin import PluginEntryConfig
from mindroom.constants import resolve_runtime_paths
from mindroom.execution_preparation import _context_messages_from_visible_messages, render_current_prompt
from mindroom.history.interrupted_replay import render_stopped_attempt
from mindroom.hooks import (
    AfterResponseContext,
    CancelledResponseContext,
    CancelledResponseInfo,
    HookRegistry,
    HookRegistryState,
    MessageEnrichContext,
    MessageEnvelope,
    ResponseResult,
    SenderKind,
    ToolAfterCallContext,
    TurnIntent,
    TurnOrigin,
    TurnTrust,
)
from mindroom.hooks.execution import emit, emit_after_answer, emit_collect
from mindroom.judgment.answers import JudgmentResult
from mindroom.llm.events import ReportedCall
from mindroom.matrix.client_visible_messages import ResolvedVisibleMessage
from mindroom.message_target import MessageTarget
from mindroom.plugin_api import AfterAnswerContext, RequestMessage, RequestToolCall
from mindroom.plugin_loop_hooks import _request_view
from mindroom.prompt_message_tags import render_msg_tag
from mindroom.response_payload_preparation import _steered_follow_up_prompt
from mindroom.scheduling.executor import _prepare_scheduled_trigger
from mindroom.scheduling.tasks import ScheduledWorkflow
from mindroom.tool_system.context_scope import get_tool_runtime_context, tool_runtime_context
from mindroom.tool_system.events import format_tool_completed_event
from mindroom.tool_system.runtime_context import ToolRuntimeContext
from mindroom.turn_restrictions import TurnRestrictions
from mindroom.user_turn_time import prefix_user_turn_time
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("audit_plugin", ROOT / "hooks.py", submodule_search_locations=[str(ROOT)])
assert spec and spec.loader
hooks = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = hooks
spec.loader.exec_module(hooks)


@pytest.fixture
def turn(tmp_path, monkeypatch):
    registry = HookRegistry.empty()
    settings = {"agents": ["research"]}
    origin = TurnOrigin(
        transport_sender_id="@human:example.org",
        requester_id="@human:example.org",
        sender_entity_name=None,
        requester_entity_name=None,
        sender_kind=SenderKind.USER,
        requester_kind=SenderKind.USER,
        intent=TurnIntent.USER_MESSAGE,
        source_kind="message",
        trust=TurnTrust.EXTERNAL,
    )
    envelope = MessageEnvelope(
        source_event_id="$request",
        target=MessageTarget.resolve("!room:example.org", "$thread", "$request"),
        body="Look up the current figure and cite the source.",
        attachment_ids=(),
        mentioned_agents=("research",),
        agent_name="research",
        origin=origin,
    )
    common = dict(
        plugin_name="response-audit",
        settings=settings,
        config=Config.model_validate(
            {
                "agents": {"research": {"display_name": "Research"}, "other": {"display_name": "Other"}},
                "judgments": {"default": {"provider": "openai_decisions", "timeout_seconds": 5.0}},
            }
        ),
        runtime_paths=resolve_runtime_paths(
            config_path=tmp_path / "config.yaml", storage_path=tmp_path / "data", process_env={}
        ),
        logger=MagicMock(),
        correlation_id="turn-one",
        message_sender=AsyncMock(return_value="$feedback"),
        _hook_registry_state=HookRegistryState(registry),
        _hook_registry_snapshot=registry,
    )
    start = MessageEnrichContext(
        **common,
        event_name="message:enrich",
        envelope=envelope,
        target_entity_name="research",
        target_member_names=None,
    )
    end = AfterResponseContext(
        **common,
        event_name="message:after_response",
        result=ResponseResult("The value is 42.", "$answer", "send", "ai", envelope),
    )
    calls = []

    async def evaluate(request):
        calls.append(json.loads(request.body))
        return JudgmentResult(True, 0.99, None, "test", 1, 10, 1, request.state_bytes)

    factory = MagicMock(return_value=evaluate)
    monkeypatch.setattr(hooks, "create_judgment_evaluator", factory)
    return start, end, calls, factory


def tool(start, **kwargs):
    fields = dict(
        tool_name="search_data",
        arguments={"query": "current figure"},
        result="Official report: value 42 (https://data.example.org/report)",
        error=None,
        blocked=False,
        duration_ms=20,
        agent_name="research",
        room_id=start.envelope.room_id,
        thread_id="$thread",
        requester_id=start.envelope.requester_id,
        session_id="session",
        settings=start.settings,
        config=start.config,
        runtime_paths=start.runtime_paths,
        correlation_id=start.correlation_id,
        turn_id=start.turn_id,
        plugin_name=start.plugin_name,
    )
    return ToolAfterCallContext(**(fields | kwargs))


@pytest.mark.asyncio
async def test_records_evidence_and_posts_one_combined_same_thread_followup(turn):
    start, end, calls, factory = turn
    await hooks.begin_audit(start)
    await hooks.record_tool(tool(start))
    await hooks.audit_response(end)
    assert len(calls) == 1
    assert calls[0]["question"]["id"] == "research"
    assert calls[0]["question"]["criteria"]["true"].startswith("The response states checkable facts")
    assert calls[0]["question"]["criteria"]["false"].startswith("The response makes no such factual claims")
    evidence = json.loads(calls[0]["state"]["conversation"][0]["text"])
    assert evidence["request"] == start.envelope.body
    assert evidence["response"] == end.result.response_text
    assert evidence["tools"][0]["name"] == "search_data"
    assert evidence["tools"][0]["status"] == "succeeded"
    assert "Official report" in evidence["tools"][0]["result"]
    assert "shared_files" not in evidence
    end.message_sender.assert_awaited_once()
    sent = end.message_sender.call_args
    assert sent.args[0] == start.envelope.room_id
    assert sent.args[1].startswith("@research — response audit flagged the following for review:\n- research: ")
    assert sent.args[1].endswith(
        'Please verify these findings in your reply that starts "The value is 42." '
        "and correct that reply where needed; later replies are not part of this audit."
    )
    assert sent.args[2] == "$thread"
    assert sent.kwargs["trigger_dispatch"] is True
    assert factory.call_args.args[0].provider == "openai_decisions"
    assert factory.call_args.args[0].timeout_seconds == 5.0
    assert factory.call_args.kwargs["threshold"] == 0.8


@pytest.mark.asyncio
async def test_named_judgment_takes_precedence_over_default(turn):
    start, end, _, factory = turn
    start.config.judgments["audit"] = start.config.judgments["default"].model_copy(update={"timeout_seconds": 7.0})
    start.settings["judgment"] = " audit "
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    assert factory.call_args.args[0].timeout_seconds == 7.0


@pytest.mark.asyncio
@pytest.mark.parametrize(("alias", "reason"), [("missing", "unknown_judgment"), (None, "missing_default_judgment")])
async def test_unresolved_judgment_skips_without_claiming_response(turn, alias, reason):
    start, end, _, factory = turn
    judgments = start.config.judgments
    judgments["audit"] = judgments["default"]
    if alias is None:
        del judgments["default"]
    else:
        start.settings["judgment"] = alias
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    factory.assert_not_called()
    end.message_sender.assert_not_awaited()
    end.logger.warning.assert_called_once_with("response_audit_skipped", reason=reason, judgment=alias)

    # A replay of the same response can be audited after its backend is configured.
    start.settings["judgment"] = "audit"
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    end.message_sender.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    ["disabled", "other", "team", "hook", "scheduled", "external_trigger", "non_ai", "empty", "missing_capture"],
)
async def test_ineligible_responses_do_not_judge_or_send(turn, reason):
    start, end, calls, _ = turn
    if reason == "disabled":
        start.settings["agents"] = []
    if reason == "other":
        start.envelope = replace(start.envelope, agent_name="other")
    if reason == "team":
        start.target_member_names = ("research",)
    if reason in {"hook", "scheduled", "external_trigger"}:
        intent = {"hook": TurnIntent.HOOK_DISPATCH, "scheduled": TurnIntent.SCHEDULED_FIRE}.get(
            reason, TurnIntent.EXTERNAL_TRIGGER
        )
        origin = replace(start.envelope.origin, intent=intent, source_kind=reason)
        start.envelope = replace(start.envelope, origin=origin)
    end.result = replace(end.result, envelope=start.envelope)
    if reason == "non_ai":
        end.result = replace(end.result, response_kind="command")
    if reason == "empty":
        end.result = replace(end.result, response_text="")
    if reason != "missing_capture":
        await hooks.begin_audit(start)
    await hooks.audit_response(end)
    assert calls == []
    end.message_sender.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision,failure", [(False, None), (None, None), (None, "timeout"), (True, "http_error")])
async def test_only_successful_positive_issue_judgments_post(turn, decision, failure):
    start, end, _, factory = turn

    async def evaluate(request):
        return JudgmentResult(decision, None, failure, "test", 0, None, None, request.state_bytes)

    factory.return_value = evaluate
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    end.message_sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_shared_files_are_named_for_the_judge(turn):
    """The judge sees names of files shared in this room; voice audio and other rooms' files are not listed."""
    from mindroom.attachments.storage import register_bytes_attachment

    start, end, calls, _ = turn
    for attachment_id, kind, filename, mime, room_id in (
        ("att_q3", "file", "Q3-results.pdf", "application/pdf", start.envelope.room_id),
        ("att_voice", "audio", "voice-note.ogg", "audio/ogg", start.envelope.room_id),
        ("att_elsewhere", "file", "other-room.pdf", "application/pdf", "!elsewhere:example.org"),
    ):
        register_bytes_attachment(
            start.runtime_paths.storage_root,
            b"payload",
            kind=kind,
            mime_type=mime,
            attachment_id=attachment_id,
            filename=filename,
            room_id=room_id,
            thread_id="$thread",
            sender="@human:example.org",
        )
    start.envelope = replace(start.envelope, attachment_ids=("att_q3", "att_voice", "att_elsewhere", "att_missing"))
    end.result = replace(end.result, envelope=start.envelope)
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    assert json.loads(calls[0]["state"]["conversation"][0]["text"])["shared_files"] == ["Q3-results.pdf"]


@pytest.mark.asyncio
async def test_transcribed_voice_turn_is_audited_without_listing_its_audio(turn):
    """Voice messages, which arrive as trusted relays carrying their audio attachment, are audited."""
    from mindroom.attachments.storage import register_bytes_attachment

    start, end, calls, _ = turn
    register_bytes_attachment(
        start.runtime_paths.storage_root,
        b"payload",
        kind="audio",
        mime_type="audio/ogg",
        attachment_id="att_voice",
        filename="voice-note.ogg",
        room_id=start.envelope.room_id,
        thread_id="$thread",
        sender="@human:example.org",
    )
    origin = replace(start.envelope.origin, intent=TurnIntent.TRUSTED_INTERNAL_RELAY, source_kind="voice")
    start.envelope = replace(start.envelope, origin=origin, attachment_ids=("att_voice",))
    end.result = replace(end.result, envelope=start.envelope)
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    assert len(calls) == 1
    assert "shared_files" not in json.loads(calls[0]["state"]["conversation"][0]["text"])
    end.message_sender.assert_awaited_once()


@pytest.mark.asyncio
async def test_followup_quote_skips_tool_markers_and_mentions(turn):
    """The quote names the audited reply even after newer replies, without tagging anyone it mentions."""
    from mindroom.tool_system.events import format_tool_combined

    start, end, _, _ = turn
    marker, _entry = format_tool_combined("web_search", {"query": "x"}, "no results", tool_index=1)
    end.result = replace(end.result, response_text=f"{marker}\n\nAsk @other about Café Noir on Oudegracht 12.")
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    sent = end.message_sender.call_args.args[1]
    assert 'starts "Ask other about Café Noir on Oudegracht 12."' in sent
    assert "web_search" not in sent
    assert sent.count("@") == 1


@pytest.mark.asyncio
async def test_findings_from_several_checks_share_one_followup(turn):
    """Positive checks are combined into one message, and a failing check does not drop the others."""
    start, end, _, factory = turn
    start.settings["checks"] = [
        {"id": id_, "instructions": f"Is {id_} wrong?", "feedback": f"Fix {id_}."}
        for id_ in ("units", "dates", "names")
    ]

    async def evaluate(request):
        check_id = json.loads(request.body)["question"]["id"]
        if check_id == "dates":
            raise RuntimeError("provider failure")
        return JudgmentResult(True, 0.99, None, "test", 1, 10, 1, request.state_bytes)

    factory.return_value = evaluate
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    end.message_sender.assert_awaited_once()
    sent = end.message_sender.call_args.args[1]
    assert "- units: Fix units." in sent and "- names: Fix names." in sent
    assert "dates" not in sent


@pytest.mark.asyncio
async def test_custom_check_and_llm_backend(turn):
    start, end, calls, factory = turn
    start.settings.update(
        judgment="audit",
        threshold=0.9,
        checks=[
            {
                "id": "units",
                "instructions": "Are required measurement units missing?",
                "feedback": "Add the measurement units.",
            }
        ],
    )
    start.config = end.config = Config.model_validate(
        {
            "agents": {"research": {"display_name": "Research"}},
            "models": {"cheap": {"provider": "synthetic", "id": "test"}},
            "judgments": {"audit": {"provider": "llm", "model": "cheap"}},
        }
    )
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    assert len(calls) == 1 and calls[0]["question"]["id"] == "units"
    generic = "A clear, actionable violation is supported by the provided evidence."
    assert calls[0]["question"]["criteria"]["true"] == generic
    assert calls[0]["question"]["criteria"]["false"] == "No clear violation, not applicable, or insufficient evidence."
    assert factory.call_args.args[0].provider == "llm"
    assert factory.call_args.kwargs["threshold"] == 0.9
    assert "Add the measurement units." in end.message_sender.call_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["oversized", "sensitive", "unsupported", "too_many"])
async def test_incomplete_evidence_is_not_sent_to_judge(turn, change):
    start, end, calls, _ = turn
    await hooks.begin_audit(start)
    if change == "oversized":
        end.result = replace(end.result, response_text="a" * 17000)
    if change == "sensitive":
        await hooks.record_tool(tool(start, result="Authorization: Bearer sk-" + "a" * 48))
    if change == "unsupported":
        await hooks.record_tool(tool(start, result=object()))
    if change == "too_many":
        for _ in range(33):
            await hooks.record_tool(tool(start))
    await hooks.audit_response(end)
    assert calls == []
    end.message_sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_agent_and_turn_tools_do_not_leak(turn):
    start, end, calls, _ = turn
    await hooks.begin_audit(start)
    await hooks.record_tool(tool(start, agent_name="other", result="OTHER AGENT"))
    await hooks.record_tool(tool(start, correlation_id="another", result="OTHER TURN"))
    await hooks.audit_response(end)
    assert json.loads(calls[0]["state"]["conversation"][0]["text"])["tools"] == []


@pytest.mark.asyncio
async def test_failed_and_blocked_tools_are_not_recorded_as_success(turn):
    start, end, calls, _ = turn
    await hooks.begin_audit(start)
    await hooks.record_tool(tool(start, error=ValueError("private error"), result=None))
    await hooks.record_tool(tool(start, blocked=True, result="declined"))
    await hooks.audit_response(end)
    tools = json.loads(calls[0]["state"]["conversation"][0]["text"])["tools"]
    assert [t["status"] for t in tools] == ["failed", "blocked"]
    assert "private error" not in json.dumps(calls)


@pytest.mark.asyncio
async def test_durable_claim_blocks_replayed_response_even_with_new_capture(turn):
    start, end, calls, _ = turn
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    assert len(calls) == 1
    end.message_sender.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_response_discards_capture(turn):
    start, end, calls, _ = turn
    await hooks.begin_audit(start)
    cancelled = CancelledResponseContext(
        event_name="message:cancelled",
        plugin_name=start.plugin_name,
        settings=start.settings,
        config=start.config,
        runtime_paths=start.runtime_paths,
        logger=start.logger,
        correlation_id=start.correlation_id,
        info=CancelledResponseInfo(start.envelope),
    )
    await hooks.cancel_audit(cancelled)
    await hooks.audit_response(end)
    assert calls == []


@pytest.mark.asyncio
async def test_inactive_hook_does_not_post_after_judgment(turn):
    start, end, _, factory = turn

    async def evaluate(request):
        end._hook_registry_state.registry = HookRegistry.empty()
        return JudgmentResult(True, 0.99, None, "test", 0, None, None, request.state_bytes)

    factory.return_value = evaluate
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    end.message_sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_backend_exception_and_cancellation_never_post(turn):
    start, end, _, factory = turn
    factory.return_value = AsyncMock(side_effect=RuntimeError("private provider error"))
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    end.message_sender.assert_not_awaited()
    assert all(call.kwargs["error_type"] == "RuntimeError" for call in end.logger.warning.call_args_list)
    assert "private provider error" not in str(end.logger.warning.call_args_list)
    end.result = replace(end.result, response_event_id="$answer2")
    factory.return_value = AsyncMock(side_effect=asyncio.CancelledError)
    await hooks.begin_audit(start)
    with pytest.raises(asyncio.CancelledError):
        await hooks.audit_response(end)
    end.message_sender.assert_not_awaited()


@pytest.mark.parametrize(
    "settings",
    [
        {"unknown": True},
        {"checks": []},
        {"agents": [""]},
        {"checks": [{"id": "x", "instructions": "Check", "feedback": "Fix"}] * 2},
        {"source_tools": ["search_data"]},
        {"judgment": {"provider": "openai_decisions"}},
        {"threshold": -0.01},
        {"threshold": 1.01},
        {"threshold": float("nan")},
    ],
)
def test_settings_reject_ambiguous_values(settings):
    with pytest.raises(ValidationError):
        hooks.AuditSettings.model_validate(settings)


@pytest.mark.parametrize("alias", ["disabled", " disabled "])
def test_judgment_cannot_be_disabled(alias):
    with pytest.raises(ValidationError, match="Disable the plugin or hook instead of setting judgment to 'disabled'"):
        hooks.AuditSettings.model_validate({"judgment": alias})


@pytest.mark.asyncio
@pytest.mark.parametrize(("probability", "posts"), [(0.89, False), (0.9, True)])
async def test_real_typesafe_adapter_uses_audit_questions_and_probability(turn, monkeypatch, probability, posts):
    """Exercise the shared backend contract without a real network request."""
    import httpx
    from mindroom.judgment import evaluator

    start, end, _, _ = turn
    wire_requests = []

    def respond(request):
        payload = json.loads(request.content)
        wire_requests.append(payload)
        check_id = next(iter(payload["questions"]))
        assert request.headers["Authorization"] == "Bearer synthetic-key"
        return httpx.Response(
            200,
            json={
                "model": payload["model"],
                "answers": {check_id: {"type": "noul", "noul": probability}},
                "usage": {"input_tokens": 100, "output_tokens": 10},
            },
        )

    transport = httpx.MockTransport(respond)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(**{**kwargs, "transport": transport}))
    monkeypatch.setattr(hooks, "create_judgment_evaluator", evaluator.create_judgment_evaluator)
    start.config.judgments["audit"] = TypeSafeJudgmentConfig(provider="typesafe")
    start.settings.update(judgment="audit", threshold=0.9)
    paths = replace(start.runtime_paths, process_env={"TYPESAFE_API_KEY": "synthetic-key"})
    start.runtime_paths = end.runtime_paths = paths
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    assert len(wire_requests) == 1
    assert wire_requests[0]["questions"].keys() == {"research"}
    if posts:
        assert "- research: " in end.message_sender.call_args.args[1]
    else:
        end.message_sender.assert_not_awaited()


def test_plugin_loads_through_mindroom_contract():
    """Manifest and relative modules load through the actual runtime checker."""
    from mindroom.plugin_check import check_plugin

    result = check_plugin(ROOT)
    assert result.name == "response-audit"
    assert json.loads((ROOT / "mindroom.plugin.json").read_text())["mindroom_plugin_api"] == "1.73"
    assert result.hook_names == (
        "audit-response",
        "begin-response-audit",
        "catch-premature-stop",
        "discard-response-audit",
        "record-audit-tool",
    )


@pytest.mark.asyncio
async def test_tool_evidence_is_snapshotted_before_caller_mutation(turn):
    start, end, calls, _ = turn
    result = {"value": 42}
    await hooks.begin_audit(start)
    await hooks.record_tool(tool(start, result=result))
    result["value"] = 99
    await hooks.audit_response(end)
    assert json.loads(calls[0]["state"]["conversation"][0]["text"])["tools"][0]["result"] == {"value": 42}


@pytest.mark.asyncio
async def test_missing_credentials_stays_quiet(turn):
    start, end, _, factory = turn
    factory.return_value = None
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    end.message_sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_delivery_failure_is_not_retried(turn):
    start, end, calls, _ = turn
    end.message_sender.return_value = None
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    await hooks.begin_audit(start)
    await hooks.audit_response(end)
    end.message_sender.assert_awaited_once()
    assert len(calls) == 1


_TASK = "Check the example ledger and fix the incorrect total."
_STATUS = "Is it ready?"
_ANSWER = "I found the incorrect total but have not fixed it yet."


def tagged(body, event_id, sender="@human:example.org", **attrs):
    return RequestMessage(role="user", text=render_msg_tag(sender=sender, body=body, event_id=event_id, **attrs))


@pytest.fixture
def continuation(turn):
    start, end, calls, factory = turn
    start.settings.clear()
    start.settings.update(premature_stop_agents=["research"])
    start.turn_id = end.turn_id = "reply-turn"
    start.envelope = replace(start.envelope, body=_STATUS, origin=replace(start.envelope.origin, _human_authored=True))
    end.result = replace(end.result, envelope=start.envelope)
    answer = AfterAnswerContext(
        config=start.config,
        runtime_paths=start.runtime_paths,
        correlation_id=start.correlation_id,
        turn_id=start.turn_id,
        agent_name=start.envelope.agent_name,
        room_id=start.envelope.room_id,
        thread_id=start.envelope.target.resolved_thread_id,
        requester_id=start.envelope.requester_id,
        session_id=start.envelope.target.session_id,
        messages=(
            tagged(_TASK, "$assignment"),
            tagged(_STATUS, "$request"),
            RequestMessage(role="assistant", text=_ANSWER),
        ),
        answer=_ANSWER,
        continuations=0,
        message_sender=start.message_sender,
        _hook_registry_state=start._hook_registry_state,
    )
    runtime = ToolRuntimeContext(
        agent_name=answer.agent_name,
        target=start.envelope.target,
        requester_id=answer.requester_id,
        config=start.config,
        runtime_paths=start.runtime_paths,
        turn_id=start.turn_id,
        _matrix_reply_available=True,
        client=None,
        plugins=None,
        conversation_reader=None,
        relations=None,
    )
    with tool_runtime_context(runtime):
        yield start, answer, end, calls, factory


def plugin_registry(start):
    registry = HookRegistry.from_plugins(
        [
            SimpleNamespace(
                name=start.plugin_name,
                entry_config=PluginEntryConfig(path="response-audit", settings=start.settings),
                plugin_order=0,
                discovered_hooks=tuple(cb for cb in vars(hooks).values() if callable(cb)),
                discovered_automations=(),
            ),
        ]
    )
    start._hook_registry_state.registry = registry
    return registry


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_steer_wording", [False, True])
async def test_continuation_judges_minimized_dialogue_without_posting_or_retaining_tools(
    continuation, monkeypatch, changed_steer_wording
):
    if changed_steer_wording:
        monkeypatch.setattr(
            "mindroom.response_payload_preparation._STEER_CONTINUATION_LINE",
            "The previous reply was interrupted; consider the new message before continuing.",
        )
    start, answer, end, calls, factory = continuation
    marker = "<mindroom_message_context>persisted private detail</mindroom_message_context>"
    _, status, proposed = answer.messages
    task = tagged(prefix_user_turn_time(_TASK, timezone="UTC", timestamp_ms=1735732800000), "$assignment")
    current = render_current_prompt(
        _steered_follow_up_prompt(f"{_STATUS}\n\n{marker}"),
        config=start.config,
        timezone="UTC",
        sender_id=answer.requester_id,
        timestamp_ms=None,
        event_id="$request",
        structured=False,
        member_display_names={answer.requester_id: "Example Name"},
    )
    answer.messages = (
        RequestMessage(role="system", text="private system"),
        replace(task, text=f"{task.text}\n{marker}"),
        tagged("I found a discrepancy.", "$progress", sender="@research:example.org", sent_by_you=True),
        RequestMessage(role="assistant", text="I'm checking the entries.\n\n🔧 `fetch` [1]"),
        tagged("Another person's request", "$other", sender="@other:example.org"),
        tagged("A private filename [attachments: private.pdf]", "$attachment", sender="@other:example.org"),
        RequestMessage(
            role="assistant",
            text="private tool preamble",
            tool_calls=(RequestToolCall(id="1", name="read", arguments='{"file":"private.txt"}'),),
        ),
        RequestMessage(role="tool", text="private tool output"),
        replace(tagged("private compacted history", "$summary"), is_context=True),
        replace(tagged("private image caption", "$image", sent_by_you=True), has_media=True),
        replace(status, text=current),
        proposed,
    )
    registry = plugin_registry(start)
    await emit_collect(registry, start.event_name, start)
    await emit(registry, "tool:after_call", tool(start, result="private tool result"))
    assert not any(capture.tools for capture in hooks.captures.values())
    guidance = await emit_after_answer(registry, answer)
    assert isinstance(guidance, str) and "next safe step" in guidance
    [call] = calls
    assert call["question"]["id"] == "premature_stop"
    assert [(msg["role"], msg["text"]) for msg in call["state"]["conversation"]] == [
        ("user", _TASK),
        ("assistant", "I found a discrepancy."),
        ("assistant", "I'm checking the entries."),
        ("user", _STATUS),
        ("assistant", _ANSWER),
    ]
    assert factory.call_args.kwargs["owner"] == f"{start.runtime_paths.storage_root}:research"
    assert factory.call_args.kwargs["threshold"] == 0.8
    await emit(registry, end.event_name, end)
    assert await emit_after_answer(registry, answer) is None
    assert len(calls) == 1
    end.message_sender.assert_not_awaited()
    assert not list(start.runtime_paths.storage_root.rglob("*.sqlite3"))


@pytest.mark.asyncio
@pytest.mark.parametrize("attachment_ids", [(), ("att_earlier_upload",)])
async def test_continuation_judges_first_direct_assignment(continuation, attachment_ids):
    start, answer, _, calls, _ = continuation
    start.envelope = replace(start.envelope, body=_TASK, attachment_ids=attachment_ids)
    answer.messages = (tagged(_TASK, "$request"), answer.messages[-1])
    registry = plugin_registry(start)
    await emit_collect(registry, start.event_name, start)
    assert await emit_after_answer(registry, answer) == hooks.GUIDANCE
    [call] = calls
    assert call["state"]["conversation"] == [
        {"role": "user", "text": _TASK},
        {"role": "assistant", "text": _ANSWER},
    ]


@pytest.mark.asyncio
async def test_continuation_excludes_retained_tool_payloads_from_interrupted_replay(continuation):
    start, answer, _, calls, _ = continuation
    call = ReportedCall("call-1", "read", {"item": "example replay argument"}, "example replay result")
    replay = render_stopped_attempt(
        partial_text="I started checking the totals.",
        completed_tools=[format_tool_completed_event(call)],
        interrupted_tools=(),
    )
    assert "example replay argument" in replay and "example replay result" in replay
    task, status, proposed = answer.messages
    answer.messages = (task, RequestMessage(role="assistant", text=replay), status, proposed)
    registry = plugin_registry(start)
    await emit_collect(registry, start.event_name, start)
    assert await emit_after_answer(registry, answer) == hooks.GUIDANCE
    [judgment] = calls
    assert judgment["state"]["conversation"] == [
        {"role": "user", "text": _TASK},
        {"role": "user", "text": _STATUS},
        {"role": "assistant", "text": _ANSWER},
    ]


@pytest.mark.asyncio
async def test_continuation_excludes_persisted_audit_follow_up_attributed_to_requester(continuation):
    start, answer, end, calls, _ = continuation
    start.settings["agents"] = ["research"]
    registry = plugin_registry(start)
    await emit_collect(registry, start.event_name, replace(start, turn_id="earlier-reply"))
    await emit(registry, end.event_name, replace(end, turn_id="earlier-reply"))
    end.message_sender.assert_awaited_once()
    correction = end.message_sender.await_args.args[1]
    # A dispatched hook message may be stored as the original requester's tagged prompt, without the hook label.
    task, status, proposed = answer.messages
    answer.messages = (task, tagged(correction, "$feedback"), status, proposed)
    await emit_collect(registry, start.event_name, start)
    assert await emit_after_answer(registry, answer) == hooks.GUIDANCE
    assert [call["question"]["id"] for call in calls] == ["research", "premature_stop"]
    assert calls[-1]["state"]["conversation"] == [
        {"role": "user", "text": _TASK},
        {"role": "user", "text": _STATUS},
        {"role": "assistant", "text": _ANSWER},
    ]
    end.message_sender.assert_awaited_once()


@pytest.mark.asyncio
async def test_continuation_excludes_visible_in_thread_schedule_attributed_to_requester(continuation):
    start, answer, _, calls, _ = continuation
    target = start.envelope.target
    workflow = ScheduledWorkflow(
        schedule_type="once",
        message="Review the example register and update the totals.",
        description="Review example register",
        created_by=answer.requester_id,
    )
    content = await _prepare_scheduled_trigger(
        None,
        workflow,
        start.config,
        start.runtime_paths,
        SimpleNamespace(latest_thread_event_id=AsyncMock(return_value=target.resolved_thread_id)),
        HookRegistryState(HookRegistry.empty()),
        "example-task",
        None,
        target,
        "example-schedule",
    )
    timestamp = 1735732800000
    scheduled = ResolvedVisibleMessage(
        sender="@research:example.org",
        body=prefix_user_turn_time(content["body"], timezone="UTC", timestamp_ms=timestamp),
        timestamp=timestamp,
        event_id="$scheduled",
        content=content,
        thread_id=target.resolved_thread_id,
        latest_event_id="$scheduled",
    )
    [rendered] = _context_messages_from_visible_messages([scheduled], response_sender_id=scheduled.sender)
    task, status, proposed = answer.messages
    answer.messages = (task, _request_view(rendered), status, proposed)
    registry = plugin_registry(start)
    await emit_collect(registry, start.event_name, start)
    assert await emit_after_answer(registry, answer) == hooks.GUIDANCE
    [judgment] = calls
    assert judgment["state"]["conversation"] == [
        {"role": "user", "text": _TASK},
        {"role": "user", "text": _STATUS},
        {"role": "assistant", "text": _ANSWER},
    ]


@pytest.mark.asyncio
async def test_continuation_ignores_oversized_text_by_another_participant(continuation):
    start, answer, _, calls, _ = continuation
    task, status, proposed = answer.messages
    other = tagged("log entry\n" * 1800, "$long-log", sender="@other:example.org")
    answer.messages = (task, other, status, proposed)
    registry = plugin_registry(start)
    await emit_collect(registry, start.event_name, start)
    assert await emit_after_answer(registry, answer) == hooks.GUIDANCE
    [judgment] = calls
    assert judgment["state"]["conversation"] == [
        {"role": "user", "text": _TASK},
        {"role": "user", "text": _STATUS},
        {"role": "assistant", "text": _ANSWER},
    ]


@pytest.mark.asyncio
async def test_continuation_finds_assignment_beyond_hundreds_of_non_dialogue_entries(continuation):
    start, answer, _, calls, _ = continuation
    task, status, proposed = answer.messages
    skipped = (
        RequestMessage(
            role="assistant", text="Tool call", tool_calls=(RequestToolCall(id="1", name="read", arguments="{}"),)
        ),
        RequestMessage(role="tool", text="Tool result"),
        replace(tagged("Runtime context", "$context"), is_context=True),
        RequestMessage(role="system", text="System context"),
    ) * 100
    progress = tuple(RequestMessage(role="assistant", text=f"Progress {i}") for i in range(5))
    answer.messages = (task, *skipped, *progress, status, proposed)
    registry = plugin_registry(start)
    await emit_collect(registry, start.event_name, start)
    assert await emit_after_answer(registry, answer) == hooks.GUIDANCE
    [call] = calls
    assert [(msg["role"], msg["text"]) for msg in call["state"]["conversation"]] == [
        ("user", _TASK),
        *(("assistant", msg.text) for msg in progress),
        ("user", _STATUS),
        ("assistant", _ANSWER),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "audit_only",
        "unwitnessed",
        "no_turn_id",
        "child",
        "other_turn",
        "other_agent",
        "other_requester",
        "team",
        "hook",
        "routed_schedule",
        "silent",
        "restricted",
        "not_human",
        "no_reply",
        "detached",
        "late_restriction",
    ],
)
async def test_continuation_only_applies_to_witnessed_standalone_human_turns(continuation, reason):
    start, answer, _, calls, _ = continuation
    if reason == "audit_only":
        start.settings.update(agents=["research"], premature_stop_agents=[])
    if reason == "no_turn_id":
        start.turn_id = answer.turn_id = None
    if reason == "child":
        answer.parent_turn_id = start.turn_id
    if reason == "other_turn":
        answer.turn_id = "self-copy"
    if reason == "other_agent":
        answer.agent_name = "other"
    if reason == "other_requester":
        answer.requester_id = "@other:example.org"
    if reason == "team":
        start.target_member_names = ("research",)
    overrides = {
        "hook": {"intent": TurnIntent.HOOK_DISPATCH, "source_kind": "hook_dispatch"},
        "routed_schedule": {
            "intent": TurnIntent.ROUTER_HANDOFF,
            "source_kind": "scheduled",
            "automation_origin": "scheduled",
        },
        "silent": {"silent": True},
        "restricted": {"restrictions": TurnRestrictions(no_tools=True)},
        "not_human": {"_human_authored": False},
    }
    if reason in overrides:
        start.envelope = replace(start.envelope, origin=replace(start.envelope.origin, **overrides[reason]))
    registry = plugin_registry(start)
    if reason != "unwitnessed":
        await emit_collect(registry, start.event_name, start)
    runtime = get_tool_runtime_context()
    if reason == "no_reply":
        runtime = replace(runtime, _matrix_reply_available=False)
    elif reason == "detached":
        runtime = None
    elif reason == "late_restriction":
        runtime = replace(runtime, turn_restrictions=TurnRestrictions(no_tools=True))
    with tool_runtime_context(runtime):
        assert await emit_after_answer(registry, answer) is None
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prior",
    [
        "absent",
        "untagged",
        "other_sender",
        "self",
        "same_event",
        "oversized",
        "outside_window",
        "clipped",
        "deleted_between",
        "media_between",
    ],
)
async def test_continuation_omits_unavailable_or_unattributed_prior_requester_text(continuation, prior):
    start, answer, _, calls, factory = continuation
    task, status, proposed = answer.messages
    earlier = {
        "absent": (),
        "untagged": (RequestMessage(role="user", text=_TASK),),
        "other_sender": (tagged(_TASK, "$assignment", sender="@other:example.org"),),
        "self": (tagged(_TASK, "$assignment", sent_by_you=True),),
        "same_event": (status,),
        "oversized": (tagged(_TASK + "x" * 17000, "$assignment"),),
        "outside_window": (task, *(RequestMessage(role="assistant", text="Progress") for _ in range(6))),
        "clipped": (tagged(_TASK + " But before you write anything…", "$assignment"),),
        "deleted_between": (task, tagged("[message deleted]", "$deleted")),
        "media_between": (task, replace(tagged("[attachments: example.pdf]", "$figure"), has_media=True)),
    }[prior]
    answer.messages = (*earlier, status, proposed)
    evaluate = factory.return_value

    async def negative(request):
        return replace(await evaluate(request), decision=False)

    factory.return_value = negative
    registry = plugin_registry(start)
    await emit_collect(registry, start.event_name, start)
    assert await emit_after_answer(registry, answer) is None
    [call] = calls
    assert [msg["text"] for msg in call["state"]["conversation"] if msg["role"] == "user"] == [_STATUS]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "missing",
        "self",
        "redacted_current",
        "redacted_prior",
        "clipped",
        "media",
        "attachment_annotation",
        "omitted_file",
    ],
)
async def test_continuation_needs_safe_evidence_with_the_current_requester_event(continuation, reason):
    start, answer, _, calls, _ = continuation
    task, status, proposed = answer.messages
    redacted = " Authorization: Bearer sk-" + "x" * 48
    if reason == "redacted_prior":
        task = tagged(_TASK + redacted, "$assignment")
    current = {
        "missing": tagged(_STATUS, "$another-event"),
        "self": tagged(_STATUS, "$request", sent_by_you=True),
        "redacted_current": tagged(_STATUS + redacted, "$request"),
        "redacted_prior": status,
        "clipped": tagged(_STATUS + " But wait…", "$request"),
        "media": replace(status, has_media=True),
        "attachment_annotation": tagged(f'{_STATUS}\n[attachments: att_example (file, "example.pdf")]', "$request"),
        "omitted_file": replace(status, text=f"{status.text}\n\n[Inline file attachment omitted]"),
    }[reason]
    answer.messages = (task, current, proposed)
    registry = plugin_registry(start)
    await emit_collect(registry, start.event_name, start)
    assert await emit_after_answer(registry, answer) is None
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ending", ["status_only", "abstain", "failed", "timeout", "exception", "reload", "cancelled", "task_cancelled"]
)
async def test_passes_without_a_successful_active_judgment(continuation, ending):
    start, answer, end, _, factory = continuation
    registry = plugin_registry(start)
    if ending == "status_only":
        task, _, proposed = answer.messages
        answer.messages = (task, tagged("Is it ready? Just report the status.", "$request"), proposed)

    async def evaluate(request):
        if ending == "task_cancelled":
            raise asyncio.CancelledError
        if ending == "timeout":
            raise TimeoutError
        if ending == "exception":
            raise RuntimeError("private provider details")
        if ending == "reload":
            start._hook_registry_state.registry = HookRegistry.empty()
        if ending == "cancelled":
            await emit(
                registry,
                "message:cancelled",
                CancelledResponseContext(
                    event_name="message:cancelled",
                    config=start.config,
                    runtime_paths=start.runtime_paths,
                    correlation_id=start.correlation_id,
                    turn_id=start.turn_id,
                    info=CancelledResponseInfo(start.envelope),
                ),
            )
        decision, failure = {"status_only": (False, None), "abstain": (None, None), "failed": (True, "timeout")}.get(
            ending, (True, None)
        )
        return JudgmentResult(decision, None, failure, "test", 0, None, None, request.state_bytes)

    factory.return_value = evaluate
    await emit_collect(registry, start.event_name, start)
    if ending == "task_cancelled":
        with pytest.raises(asyncio.CancelledError):
            await emit_after_answer(registry, answer)
    else:
        assert await emit_after_answer(registry, answer) is None
    assert factory.called
    end.message_sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_two_nudges_max_and_one_final_research_audit(continuation):
    start, answer, end, calls, factory = continuation
    start.settings["agents"] = ["research"]
    registry = plugin_registry(start)
    await emit_collect(registry, start.event_name, start)
    assert await emit_after_answer(registry, replace(answer, continuations=2)) is None
    factory.assert_not_called()
    # Even if the host's count resets, the capture still observes both nudges.
    assert await emit_after_answer(registry, answer)
    assert await emit_after_answer(registry, answer)
    assert await emit_after_answer(registry, answer) is None
    await emit(
        registry,
        "tool:after_call",
        tool(start, parent_turn_id=start.turn_id, turn_id="self-copy", result="child detail"),
    )
    await emit(registry, "tool:after_call", tool(start))
    await emit(registry, end.event_name, end)
    await emit(registry, end.event_name, end)
    assert [call["question"]["id"] for call in calls] == ["premature_stop", "premature_stop", "research"]
    evidence = json.loads(calls[-1]["state"]["conversation"][0]["text"])
    assert [call["result"] for call in evidence["tools"]] == [
        "Official report: value 42 (https://data.example.org/report)"
    ]
    end.message_sender.assert_awaited_once()
