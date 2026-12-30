"""An in-turn judgment sees canonical text, not the model's replay."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import nio
import pytest
from conftest import hooks
from mindroom import reply_lifecycle as rl
from mindroom import reply_scope
from mindroom.config.auth import AuthorizationConfig
from mindroom.config.plugin import PluginEntryConfig
from mindroom.constants import ACTING_REQUESTER_KEY, AGENT_AUTHORED_KEY, SOURCE_KIND_KEY
from mindroom.dispatch_source import SILENT_SCHEDULE_SOURCE_KIND
from mindroom.event_journal.identity import journal_principal_id
from mindroom.event_journal.models import (
    ConversationCursor,
    ConversationPage,
    RefreshRequest,
    VisibleMessage,
)
from mindroom.event_journal.replies import PreparedReplyRow, ReplyRowRequest
from mindroom.event_journal.store import EventJournalStore
from mindroom.hooks.execution import emit_after_answer, emit_collect
from mindroom.hooks.registry import HookRegistry
from mindroom.matrix.conversation_reads import ConversationReader
from mindroom.matrix.journal_ingress import ingestion_timeline_views
from mindroom.matrix.message_builder import build_matrix_edit_content, build_message_content, silent_wake_extra_content
from mindroom.matrix.provenance import TurnOutput, stamped
from mindroom.matrix_content_keys import (
    INLINE_MEDIA_CONTENT_KEY,
    SILENT_SCHEDULE_EVENT_TYPE,
    SILENT_SCHEDULE_RUN_CONTENT_KEY,
    STREAM_STATUS_CANCELLED,
    STREAM_STATUS_COMPLETED,
    STREAM_STATUS_KEY,
    STREAM_STATUS_PENDING,
    SUPPRESS_PUSH_KEY,
    THREAD_SUMMARY_CONTENT_KEY,
    UNREADABLE_SIDECAR_NOTICE,
)
from mindroom.plugin_api import AfterAnswerContext, RequestMessage, ToolRuntimeContext
from mindroom.prompt_message_tags import render_msg_tag
from mindroom.reply_scope import Presentation, encode_presentation
from mindroom.response_sources import ResponseSources
from mindroom.tool_system.context_scope import tool_runtime_context
from mindroom.turn_restrictions import TurnRestrictions

HUMAN = "@human:example.org"
ALIAS = "@bridge_user:example.org"
RELAY = "@bridge_bot:example.org"
BOT = "@research:example.org"
OTHER = "@other:example.org"
ROOM = "!room:example.org"
THREAD = "$thread"
TASK = "Check the example ledger and fix the incorrect total."
STATUS = "Is it ready…"
ANSWER = "I found the incorrect total but have not fixed it yet."
QUOTED_BLOCKER = "> Write permission is denied.\n\nI identified the incorrect total."
CURRENT_SOURCES = ResponseSources(("$request",), ("$request",))


def row(event_id, ts, text, *, sender=HUMAN, thread=THREAD, msgtype="m.text", **metadata):
    return VisibleMessage(
        event_id, ROOM, thread, sender, ts, event_id, ts, {"msgtype": msgtype, "body": text, **metadata}
    )


def page(*rows, **kwargs):
    return ConversationPage(**({"messages": rows, "refresh_pending": (), "next_cursor": None} | kwargs))


@pytest.fixture
def flow(turn):
    start, _, calls, factory = turn
    start.settings.clear()
    start.settings.update(premature_stop_agents=["research"])
    start.turn_id = "test-turn"
    start.envelope = replace(start.envelope, body=STATUS, origin=replace(start.envelope.origin, _human_authored=True))
    read = AsyncMock(return_value=page(row("$request", 10, STATUS)))
    runtime = ToolRuntimeContext(
        agent_name="research",
        target=start.envelope.target,
        requester_id=HUMAN,
        config=start.config,
        runtime_paths=start.runtime_paths,
        turn_id=start.turn_id,
        _matrix_reply_available=True,
        client=SimpleNamespace(user_id=BOT),
        plugins=None,
        conversation_reader=SimpleNamespace(read=read),
        relations=None,
    )
    answer = AfterAnswerContext(
        config=start.config,
        runtime_paths=start.runtime_paths,
        correlation_id=start.correlation_id,
        turn_id=start.turn_id,
        agent_name="research",
        room_id=ROOM,
        thread_id=THREAD,
        requester_id=HUMAN,
        session_id=start.envelope.target.session_id,
        answer=ANSWER,
        continuations=0,
        messages=(
            RequestMessage(role="user", text=render_msg_tag(sender=HUMAN, body="private replay", event_id="$request")),
            RequestMessage(role="tool", text="private tool payload"),
            RequestMessage(role="assistant", text=ANSWER),
        ),
        _hook_registry_state=start._hook_registry_state,
    )
    with tool_runtime_context(runtime):
        yield start, answer, read, calls, factory, runtime


@pytest.fixture
def alias_config(flow):
    config = flow[0].config
    config.authorization = AuthorizationConfig(aliases={HUMAN: [ALIAS, RELAY]})
    config.bot_accounts = [RELAY]


async def judge(start, answer, *, witness=True, sources=CURRENT_SOURCES, reply_event_id=None):
    registry = HookRegistry.from_plugins(
        [
            SimpleNamespace(
                name=start.plugin_name,
                entry_config=PluginEntryConfig(path="response-audit", settings=start.settings),
                plugin_order=0,
                discovered_hooks=(hooks.begin_audit, hooks.catch_premature_stop),
                discovered_automations=(),
            )
        ]
    )
    start._hook_registry_state.registry = registry
    if witness:
        await emit_collect(registry, start.event_name, start)
    # Bind the host's task-local slot with the declared sources and current reply identity.
    handle = (
        None
        if sources is None
        else SimpleNamespace(
            span=SimpleNamespace(sources=sources),
            reply=SimpleNamespace(event_id=reply_event_id, entity_name=start.target_entity_name),
        )
    )
    token = reply_scope._current_slot.set(reply_scope.SpanSlot(handle))
    try:
        return await emit_after_answer(registry, answer)
    finally:
        reply_scope._current_slot.reset(token)


def dialogue(calls):
    [call] = calls
    assert call["question"]["id"] == "premature_stop"
    return [(msg["role"], msg["text"]) for msg in call["state"]["conversation"]]


async def test_direct_assignment_at_new_thread_root_needs_no_earlier_history(flow):
    start, answer, read, calls, _, runtime = flow
    target = replace(start.envelope.target, resolved_thread_id="$request", source_thread_id=None)
    start.envelope = replace(start.envelope, target=target, body=TASK + "…")
    answer.thread_id = "$request"
    read.return_value = page(row("$request", 10, TASK + "…", thread=None))
    with tool_runtime_context(replace(runtime, target=target)):
        assert await judge(start, answer) == hooks.GUIDANCE
    assert dialogue(calls) == [("user", TASK + "…"), ("assistant", ANSWER)]


@pytest.mark.parametrize("fallback", [False, True])
async def test_requester_reply_excludes_only_a_recognized_fallback(flow, fallback):
    start, answer, read, calls, _, _ = flow
    body = f"> <{OTHER}> Quoted third-party text.\n> Another quoted line.\n\n{TASK}" if fallback else QUOTED_BLOCKER
    relation = {"m.in_reply_to": {"event_id": "$earlier"}}
    read.return_value = page(row("$request", 10, body, **{"m.relates_to": relation}))
    result = await judge(start, answer)
    if fallback:
        assert result == hooks.GUIDANCE
        assert dialogue(calls) == [("user", TASK), ("assistant", ANSWER)]
    else:
        assert result is None
        assert not calls


@pytest.mark.usefixtures("alias_config")
@pytest.mark.parametrize("sender", [ALIAS, RELAY])
async def test_direct_assignment_matches_only_a_permitted_human_alias(flow, sender):
    start, answer, read, calls, _, _ = flow
    start.envelope = replace(
        start.envelope, body=TASK, origin=replace(start.envelope.origin, transport_sender_id=sender)
    )
    read.return_value = page(row("$request", 10, TASK, sender=sender))
    if sender == ALIAS:
        assert await judge(start, answer) == hooks.GUIDANCE
        assert dialogue(calls) == [("user", TASK), ("assistant", ANSWER)]
    else:
        assert await judge(start, answer) is None
        assert not calls


@pytest.mark.usefixtures("alias_config")
async def test_newer_hold_from_alias_invalidates_canonical_request(flow):
    start, answer, read, calls, _, _ = flow
    read.return_value = page(row("$request", 10, TASK), row("$alias-hold", 11, "Pause.", sender=ALIAS))
    assert await judge(start, answer) is None
    assert not calls


@pytest.mark.parametrize(
    "constraint",
    [
        row("$constraint", 8, "Pause, do not proceed."),
        row("$constraint", 8, "Pause, do not proceed." + UNREADABLE_SIDECAR_NOTICE),
        row("$constraint", 8, "filename could be a task", msgtype="m.image", url="mxc://example.org/synthetic"),
        row("$constraint", 8, "caption", **{INLINE_MEDIA_CONTENT_KEY: {}}),
        row("$constraint", 8, "agent impersonated requester", **{AGENT_AUTHORED_KEY: BOT}),
    ],
)
async def test_unpaired_or_opaque_requester_cuts_older_paired_assignment(native, constraint):
    await native.admit(THREAD, 1, TASK, thread=None)
    await native.stream(THREAD, "$old-reply", 2, "I started checking.")
    await native.admit("$constraint", 8, "", extra_content=dict(constraint.content))
    assert await native.evidence() == [("user", STATUS), ("assistant", ANSWER)]


@pytest.mark.parametrize(
    "invalid", ["absent", "wrong_thread", "wrong_sender", "edit", "media", "newer_hold", "late_edit", "pending"]
)
async def test_unverifiable_current_turn_is_not_judged(flow, invalid):
    start, answer, read, calls, _, _ = flow
    current = row("$request", 10, STATUS)
    read.return_value = {
        "absent": page(),
        "wrong_thread": page(replace(current, thread_id="$another")),
        "wrong_sender": page(replace(current, sender=OTHER)),
        "edit": page(replace(current, revision_event_id="$edit", revision_ts=11)),
        "media": page(row("$request", 10, STATUS, msgtype="m.file")),
        "newer_hold": page(current, row("$newer", 11, "Wait.")),
        "late_edit": page(
            replace(row(THREAD, 1, "Wait.", thread=None), revision_ts=11, revision_event_id="$revision"), current
        ),
        "pending": page(current, refresh_pending=(RefreshRequest(ROOM, THREAD, "$hold", "$edit", 1, 1),)),
    }[invalid]
    assert await judge(start, answer) is None
    assert not calls


@pytest.mark.parametrize(
    "sources",
    [
        None,
        ResponseSources(("$request", "$hold"), ("$hold", "$request")),
        ResponseSources(("$request", "$hold"), ("$request",)),
        ResponseSources(("$request",), ("$hold", "$request")),
        ResponseSources(("$unrelated",), ("$unrelated",)),
    ],
)
async def test_current_turn_needs_exact_single_source_in_the_live_span(flow, sources):
    start, answer, read, calls, _, _ = flow
    read.return_value = page(row("$hold", 8, "Pause; do not change the total."), row("$request", 10, STATUS))
    assert await judge(start, answer, sources=sources) is None
    read.assert_not_awaited()
    assert not calls


async def test_gapped_page_and_window_do_not_reach_older_assignment(flow):
    start, answer, read, calls, _, _ = flow
    read.return_value = page(
        row(THREAD, 1, TASK, thread=None),
        row("$request", 10, STATUS),
        next_cursor=ConversationCursor(1, THREAD),
        hydration_truncated=True,
    )
    await judge(start, answer)
    assert dialogue(calls) == [("user", STATUS), ("assistant", ANSWER)]


@pytest.mark.parametrize("reason", ["disabled", "unwitnessed", "child", "restricted", "unrelated_runtime", "capped"])
async def test_ineligible_turn_does_not_read_or_judge(flow, reason):
    start, answer, read, calls, _, runtime = flow
    if reason == "disabled":
        start.settings.clear()
    elif reason == "child":
        answer.parent_turn_id = "parent"
    elif reason == "restricted":
        runtime = replace(runtime, turn_restrictions=TurnRestrictions(no_tools=True))
    elif reason == "unrelated_runtime":
        runtime = replace(runtime, turn_id="other-turn")
    elif reason == "capped":
        answer.continuations = 2
    with tool_runtime_context(runtime):
        assert await judge(start, answer, witness=reason != "unwitnessed") is None
    read.assert_not_awaited()
    assert not calls


async def test_nudge_cap_survives_model_switch_in_same_turn(flow):
    start, answer, read, calls, _, _ = flow
    assert await judge(start, answer) == hooks.GUIDANCE
    assert await judge(start, replace(answer, continuations=1), witness=False) == hooks.GUIDANCE
    # A new RunRecord starts its own counter, but this is still the same Matrix turn.
    read.reset_mock()
    assert await judge(start, replace(answer, continuations=0), witness=False) is None
    assert len(calls) == 2
    read.assert_not_awaited()


async def test_four_prior_pairs_cannot_drop_a_thread_wide_hold(native):
    await native.admit(
        THREAD, 1, "Do not change anything in this thread until I explicitly lift this hold.", thread=None
    )
    await native.stream(THREAD, "$held", 2, "I will wait for you to lift the hold.")
    for i, request in enumerate((TASK, "Which value is wrong?", "What have you checked?")):
        await native.admit(f"$request{i}", 4 + 2 * i, request)
        await native.stream(f"$request{i}", f"$reply{i}", 4 + 2 * i, "I checked the total.")
    assert await native.evidence() == [("user", STATUS), ("assistant", ANSWER)]


@pytest.mark.parametrize("ending", ["newer_hold", "reload", "abstain", "error"])
async def test_stale_or_unsuccessful_judgment_does_not_continue(flow, ending):
    start, answer, read, calls, factory, _ = flow
    original = read.return_value
    evaluate = factory.return_value

    async def conclude(request):
        result = await evaluate(request)
        if ending == "newer_hold":
            read.return_value = page(*original.messages, row("$hold", 11, "Hold."))
        elif ending == "reload":
            start._hook_registry_state.registry = HookRegistry.empty()
        elif ending == "abstain":
            return replace(result, decision=None)
        else:
            raise RuntimeError("provider failure")
        return result

    factory.return_value = conclude
    assert await judge(start, answer) is None
    assert len(calls) == 1


@pytest.fixture
async def native(tmp_path, flow):
    start, answer, _, calls, _, runtime = flow
    journal = EventJournalStore.open_sqlite(tmp_path / "synthetic.sqlite3")
    principal = journal.principal(journal_principal_id("research", BOT))
    reader = ConversationReader(principal, None)
    generation = "test-generation"
    await principal.replies.write_generation(generation)

    def ingress(event_id, ts, content, sender, event_type="m.room.message"):
        views = ingestion_timeline_views(
            room_id=ROOM,
            source={
                "type": event_type,
                "event_id": event_id,
                "sender": sender,
                "origin_server_ts": ts,
                "content": content,
            },
            provenance=nio.TimelineEventProvenance.LIVE,
            sender_is_managed=lambda user_id: user_id == BOT,
        )
        assert views is not None
        return views

    async def admit(
        event_id, ts, text, *, sender=HUMAN, thread=THREAD, wire=None, event_type="m.room.message", **kwargs
    ):
        content = (
            wire
            if wire is not None
            else build_message_content(text, thread_event_id=thread, latest_thread_event_id=THREAD, **kwargs)
        )
        await principal.admit(*ingress(event_id, ts, content, sender, event_type))

    async def stream(
        source, event_id, ts, text, *, requester=HUMAN, stop=False, edit_source=None, final_ts=None, pending=False
    ):
        revision = edit_source or source
        sources = ResponseSources((revision,), (source,))
        claimed = await principal.replies.claim(
            rl.ClaimRequest(
                span_id=f"span-{revision}",
                delivery_id=sources.delivery_id,
                sources=sources,
                bot_generation=generation,
                now_ns=ts,
                membership_epoch=await principal.membership_epoch(ROOM),
                new_reply_id=f"reply-{revision}",
                entity_name="research",
                room_id=ROOM,
                thread_id=THREAD,
                empty_presentation=encode_presentation(Presentation()),
                driving_edit_id=edit_source,
            ),
            existing_event_id=event_id if edit_source else None,
        )
        span = claimed.transition.claimed
        assert span is not None

        def wire(body, status):
            return stamped(
                build_message_content(
                    body, thread_event_id=THREAD, reply_to_event_id=source, extra_content={STREAM_STATUS_KEY: status}
                ),
                TurnOutput(TurnRestrictions(), acting_requester=requester),
            )

        async def write(stage, matrix_id, time, content, decide):
            enqueued = await principal.enqueue_reply_row(
                ReplyRowRequest(
                    span.reply_id, span.span_id, decide, placeholder_only=stage is rl.WriteStage.INITIAL, stage=stage
                ),
                PreparedReplyRow(payload=content),
            )
            assert enqueued is not None
            assert await principal.claim_matrix_delivery(delivery_id=span.delivery_id, stage=stage)
            _, projection = ingress(matrix_id, time, content, BOT)
            assert projection is not None
            await principal.acknowledge_matrix_delivery(
                delivery_id=span.delivery_id,
                stage=stage,
                event_id=matrix_id,
                delivered_projections=(projection,),
            )

        if edit_source is None:
            await write(
                rl.WriteStage.INITIAL,
                event_id,
                ts,
                wire("Still streaming…", STREAM_STATUS_PENDING),
                lambda reply, span: rl.enqueue_initial(
                    reply,
                    span,
                    shown=reply.presentation,
                    placeholder_only=True,
                    prepared_revision=reply.revision,
                    now_ns=ts,
                ),
            )
        if pending:
            return
        if stop:
            assert await principal.replies.record_stop(
                event_id, room_id=ROOM, receipt_order=100, may_wait=False, now_ns=ts + 1
            )
        state = rl.ReplyState.CANCELLED if stop else rl.ReplyState.COMPLETED
        await write(
            rl.WriteStage.FINAL,
            f"$final-{revision[1:]}",
            final_ts if final_ts is not None else ts + 1,
            build_matrix_edit_content(event_id, wire(text, state.value)),
            lambda reply, span: rl.finish(
                reply, span, rl.TerminalWrite(reply.presentation, reply.revision, state), now_ns=ts + 1
            ),
        )
        reply = await principal.replies.for_event(event_id)
        assert reply is not None and reply.state is state and reply.confirmed

    async def evidence(*, pending=False):
        await admit("$request", 10, STATUS)
        reply_event_id = "$current-reply" if pending else None
        if reply_event_id:
            await stream("$request", reply_event_id, 11, ANSWER, pending=True)
        with tool_runtime_context(replace(runtime, conversation_reader=reader, membership=principal)):
            await judge(start, answer, reply_event_id=reply_event_id)
        return dialogue(calls)

    try:
        yield SimpleNamespace(admit=admit, stream=stream, evidence=evidence, read=reader.read, answer=answer)
    finally:
        await journal.close()


async def test_stamped_stream_retains_assignment_across_automation_and_tool_heavy_replay(native):
    await native.admit("$elsewhere", 1, "Out-of-thread task.", thread=None)
    await native.admit(THREAD, 2, TASK, thread=None)
    await native.admit(
        "$schedule",
        3,
        "Unrelated schedule.",
        sender=BOT,
        event_type=SILENT_SCHEDULE_EVENT_TYPE,
        extra_content={
            SOURCE_KIND_KEY: SILENT_SCHEDULE_SOURCE_KIND,
            **silent_wake_extra_content("test", "Test", THREAD),
        },
    )
    await native.stream(THREAD, "$bot", 4, "Checking the total.\n\n🔧 `read` [1]")
    await native.admit("$other-person", 6, "Another person's request.", sender=OTHER)
    [visible] = [
        row
        for row in (await native.read(room_id=ROOM, thread_id=THREAD, limit=50)).messages
        if row.logical_event_id == "$bot"
    ]
    assert visible.content[ACTING_REQUESTER_KEY] == HUMAN and "m.relates_to" not in visible.content
    messages = native.answer.messages
    native.answer.messages = messages[:1] + messages[1:2] * 180 + messages[-1:]
    assert await native.evidence(pending=True) == [
        ("user", TASK),
        ("assistant", "Checking the total."),
        ("user", STATUS),
        ("assistant", ANSWER),
    ]


@pytest.mark.parametrize("fallback", [False, True])
async def test_completed_agent_reply_excludes_only_a_recognized_emote_fallback(native, fallback):
    await native.admit(THREAD, 1, TASK, thread=None)
    body = f"> * <{OTHER}> reacts to the report.\n\nI started checking." if fallback else QUOTED_BLOCKER
    await native.stream(THREAD, "$bot", 2, body)
    history = [("user", TASK), ("assistant", "I started checking.")] if fallback else []
    assert await native.evidence() == [*history, ("user", STATUS), ("assistant", ANSWER)]


@pytest.mark.usefixtures("alias_config")
@pytest.mark.parametrize("stamp", [HUMAN, ALIAS])
async def test_historical_alias_assignment_requires_canonical_reply_stamp(native, stamp):
    await native.admit(THREAD, 1, TASK, thread=None, sender=ALIAS)
    await native.stream(THREAD, "$bot", 2, "I started checking.", requester=stamp)
    history = [("user", TASK), ("assistant", "I started checking.")] if stamp == HUMAN else []
    assert await native.evidence() == [*history, ("user", STATUS), ("assistant", ANSWER)]


@pytest.mark.parametrize("metadata", [{}, {SILENT_SCHEDULE_RUN_CONTENT_KEY: {"version": 1}}, {"msgtype": "m.notice"}])
async def test_background_completion_disables_historical_authority(native, metadata):
    await native.admit(THREAD, 1, TASK, thread=None)
    await native.stream(THREAD, "$bot", 2, "I started checking.")
    await native.admit(
        "$job-result", 6, "The background job fixed the incorrect total.", sender=BOT, extra_content=metadata
    )
    assert await native.evidence() == [("user", STATUS), ("assistant", ANSWER)]


async def test_native_page_cursor_blocks_history_with_a_hidden_hold(native):
    await native.admit(THREAD, 1, "Hold all changes in this thread.", thread=None)
    await native.admit("$task", 3, TASK)
    await native.stream("$task", "$bot", 4, "I started checking.")
    for i in range(47):
        await native.admit(f"$unrelated{i}", 6, "Unrelated observation.", sender=OTHER)
    assert await native.evidence() == [("user", STATUS), ("assistant", ANSWER)]
    visible = await native.read(room_id=ROOM, thread_id=THREAD, limit=50)
    assert visible.next_cursor == ConversationCursor(3, "$task")


@pytest.mark.parametrize("relationless", [True, False])
async def test_thread_summary_does_not_clear_verified_assignment(native, relationless):
    await native.admit(THREAD, 1, TASK, thread=None)
    await native.stream(THREAD, "$bot", 2, "I started checking.")
    summary = "Sample ledger discussion"
    wire = build_message_content(
        summary,
        thread_event_id=THREAD,
        latest_thread_event_id="$bot",
        extra_content={
            "msgtype": "m.notice",
            THREAD_SUMMARY_CONTENT_KEY: {
                "version": 1,
                "summary": summary,
                "message_count": 2,
                "generated_at": "2026-01-01T00:00:00+00:00",
                "model": "synthetic",
            },
            SUPPRESS_PUSH_KEY: True,
        },
    )
    await native.admit("$summary", 4, summary, sender=BOT, wire=wire)
    if relationless:
        await native.admit("$summary-edit", 5, "", sender=BOT, wire=build_matrix_edit_content("$summary", wire))
    [notice] = [
        row
        for row in (await native.read(room_id=ROOM, thread_id=THREAD, limit=50)).messages
        if row.logical_event_id == "$summary"
    ]
    assert (notice.sender, notice.thread_id, notice.content["msgtype"]) == (BOT, THREAD, "m.notice")
    assert ("m.relates_to" not in notice.content) == relationless
    assert await native.evidence() == [
        ("user", TASK),
        ("assistant", "I started checking."),
        ("user", STATUS),
        ("assistant", ANSWER),
    ]


async def test_regenerated_reply_does_not_inherit_unproven_edited_source(native):
    await native.admit(THREAD, 1, "Old assignment", thread=None)
    await native.stream(THREAD, "$bot", 2, "Old answer")
    await native.admit("$edit-root", 4, "", wire=build_matrix_edit_content(THREAD, build_message_content(TASK)))
    await native.stream(THREAD, "$bot", 5, "Please wait for approval.", edit_source="$edit-root")
    assert await native.evidence() == [("user", STATUS), ("assistant", ANSWER)]


async def test_paired_hold_stays_in_evidence_with_earlier_assignment(native):
    await native.admit(THREAD, 1, TASK, thread=None)
    await native.stream(THREAD, "$old", 2, "I started checking.")
    await native.admit("$hold", 4, "Pause; do not change the total.")
    await native.stream("$hold", "$paused", 5, "I'll wait.")
    await native.admit("$status", 7, "Is the report available?")
    await native.stream("$status", "$not-yet", 8, "Not yet.")
    assert await native.evidence() == [
        ("user", TASK),
        ("assistant", "I started checking."),
        ("user", "Pause; do not change the total."),
        ("assistant", "I'll wait."),
        ("user", "Is the report available?"),
        ("assistant", "Not yet."),
        ("user", STATUS),
        ("assistant", ANSWER),
    ]


async def test_unpaired_hold_disables_history_even_with_later_complete_pairs(native):
    await native.admit(THREAD, 1, TASK, thread=None)
    await native.stream(THREAD, "$old", 2, "I started checking.")
    await native.admit("$hold", 4, "Pause; do not change the total.")
    await native.admit("$status", 6, "Is the report available?")
    await native.stream("$status", "$not-yet", 7, "Not yet.")
    assert await native.evidence() == [("user", STATUS), ("assistant", ANSWER)]


async def test_follow_up_does_not_reorder_a_later_blocker_to_before_an_earlier_go_ahead(native):
    await native.admit(THREAD, 1, TASK, thread=None)
    await native.admit("$go", 4, "Go ahead with the change.")
    await native.stream(THREAD, "$old", 2, "I need separate approval before making that change.", final_ts=5)
    await native.stream("$go", "$next", 6, "I have not applied it yet.")
    assert await native.evidence() == [("user", STATUS), ("assistant", ANSWER)]


async def test_assignment_addressed_to_another_agent_is_not_inherited(native):
    await native.admit(THREAD, 1, TASK, thread=None, mentioned_user_ids=[OTHER])
    await native.admit("$other-reply", 2, "I'm looking into it.", sender=OTHER, reply_to_event_id=THREAD)
    assert await native.evidence() == [("user", STATUS), ("assistant", ANSWER)]


@pytest.mark.parametrize("barrier", ["stop", "oversized", "opaque", "wrong-requester", "unowned", "unanswered-edit"])
async def test_incomplete_relevant_pair_cuts_older_authority(native, barrier):
    await native.admit(THREAD, 1, TASK, thread=None)
    await native.stream(THREAD, "$old", 2, "I started checking.")
    await native.admit("$follow-up", 4, "What did you find?")
    if barrier == "unowned":
        await native.admit(
            "$bot",
            5,
            "Unowned text.",
            sender=BOT,
            reply_to_event_id="$follow-up",
            extra_content={STREAM_STATUS_KEY: STREAM_STATUS_COMPLETED},
        )
    else:
        text = {"oversized": "é" * 8500, "opaque": "Preview" + UNREADABLE_SIDECAR_NOTICE}.get(
            barrier, "More work is needed."
        )
        await native.stream(
            "$follow-up",
            "$bot",
            5,
            text,
            requester=OTHER if barrier == "wrong-requester" else HUMAN,
            stop=barrier == "stop",
        )
        if barrier == "unanswered-edit":
            await native.admit(
                "$edit",
                7,
                "",
                wire=build_matrix_edit_content("$follow-up", build_message_content("Wait for my approval.")),
            )
    if barrier == "stop":
        [cancelled] = [
            row
            for row in (await native.read(room_id=ROOM, thread_id=THREAD, limit=50)).messages
            if row.logical_event_id == "$bot"
        ]
        assert cancelled.content[STREAM_STATUS_KEY] == STREAM_STATUS_CANCELLED
    assert await native.evidence() == [("user", STATUS), ("assistant", ANSWER)]
