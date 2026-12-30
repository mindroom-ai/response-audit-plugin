"""An in-turn judgment sees canonical text, not the model's replay."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import hooks
from mindroom.config.plugin import PluginEntryConfig
from mindroom.constants import AGENT_AUTHORED_KEY, ORIGINAL_SENDER_KEY, SOURCE_KIND_KEY
from mindroom.event_journal.models import (
    ConversationCursor,
    ConversationPage,
    EventClass,
    EventKind,
    InboundEvent,
    RefreshRequest,
    VisibleMessage,
)
from mindroom.event_journal.projection import ProjectedEvent
from mindroom.event_journal.store import EventJournalStore
from mindroom.hooks.execution import emit_after_answer, emit_collect
from mindroom.hooks.registry import HookRegistry
from mindroom.matrix.conversation_reads import ConversationReader
from mindroom.matrix_content_keys import (
    INLINE_MEDIA_CONTENT_KEY,
    STREAM_STATUS_COMPLETED,
    STREAM_STATUS_KEY,
    STREAM_VISIBLE_BODY_KEY,
    UNREADABLE_SIDECAR_NOTICE,
)
from mindroom.plugin_api import AfterAnswerContext, RequestMessage, ToolRuntimeContext
from mindroom.prompt_message_tags import render_msg_tag
from mindroom.run_metadata_keys import AI_RUN_METADATA_KEY
from mindroom.tool_system.context_scope import tool_runtime_context
from mindroom.turn_restrictions import TurnRestrictions

HUMAN = "@human:example.org"
BOT = "@research:example.org"
OTHER = "@other:example.org"
ROOM = "!room:example.org"
THREAD = "$thread"
TASK = "Check the example ledger and fix the incorrect total."
STATUS = "Is it ready…"
ANSWER = "I found the incorrect total but have not fixed it yet."


def row(event_id, ts, text, *, sender=HUMAN, thread=THREAD, msgtype="m.text", **metadata):
    return VisibleMessage(
        event_id, ROOM, thread, sender, ts, event_id, ts, {"msgtype": msgtype, "body": text, **metadata}
    )


def page(*rows, **kwargs):
    return ConversationPage(**({"messages": rows, "refresh_pending": (), "next_cursor": None} | kwargs))


def reply(event_id, ts, text, target):
    return row(
        event_id,
        ts,
        text,
        sender=BOT,
        **{
            STREAM_STATUS_KEY: STREAM_STATUS_COMPLETED,
            "m.relates_to": {"m.in_reply_to": {"event_id": target}},
        },
    )


@pytest.fixture
def flow(turn):
    start, end, calls, factory = turn
    start.settings.clear()
    start.settings.update(premature_stop_agents=["research"])
    start.turn_id = end.turn_id = "test-turn"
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


async def judge(start, answer, *, witness=True):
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
    return await emit_after_answer(registry, answer)


def dialogue(calls):
    [call] = calls
    assert call["question"]["id"] == "premature_stop"
    return [(msg["role"], msg["text"]) for msg in call["state"]["conversation"]]


async def test_older_assignment_uses_local_thread_not_tool_heavy_replay(flow):
    start, answer, read, calls, _, _ = flow
    answer.messages = answer.messages[:1] + answer.messages[1:2] * 180 + answer.messages[-1:]
    read.return_value = page(
        row(THREAD, 1, TASK, thread=None),
        row(
            "$scheduled",
            2,
            "bare new-thread schedule",
            sender=BOT,
            **{ORIGINAL_SENDER_KEY: HUMAN, SOURCE_KIND_KEY: "scheduled"},
        ),
        reply("$automated-reply", 3, "automation output", "$scheduled"),
        row("$other-user", 4, "other person's instruction", sender=OTHER),
        reply("$other-reply", 5, "other person's data", "$other-user"),
        row(
            "$progress",
            6,
            "Checking the total.\n\n🔧 `read` [1]",
            sender=BOT,
            **{
                AI_RUN_METADATA_KEY: {"status": "completed"},
                "m.relates_to": {"m.in_reply_to": {"event_id": THREAD}},
            },
        ),
        row(
            "$unreadable-reply",
            7,
            "Partial reply\n\n" + UNREADABLE_SIDECAR_NOTICE,
            sender=BOT,
            **{
                STREAM_STATUS_KEY: STREAM_STATUS_COMPLETED,
                STREAM_VISIBLE_BODY_KEY: "Unresolved preview",
                "m.relates_to": {"m.in_reply_to": {"event_id": THREAD}},
            },
        ),
        row(
            "$request",
            10,
            "> <@other:example.org> quote from another conversation\n\n" + STATUS,
            **{"m.relates_to": {"m.in_reply_to": {"event_id": "$quoted"}}},
        ),
        reply("$future", 11, "a response after the anchor", "$request"),
    )
    assert await judge(start, answer) == hooks.GUIDANCE
    assert dialogue(calls) == [
        ("user", TASK),
        ("assistant", "Checking the total."),
        ("user", STATUS),
        ("assistant", ANSWER),
    ]
    for call in read.await_args_list:
        assert call.kwargs["room_id"] == ROOM and call.kwargs["thread_id"] == THREAD
        assert 7 <= call.kwargs["limit"] <= 50


async def test_direct_assignment_at_new_thread_root_needs_no_earlier_history(flow):
    start, answer, read, calls, _, runtime = flow
    target = replace(start.envelope.target, resolved_thread_id="$request", source_thread_id=None)
    start.envelope = replace(start.envelope, target=target, body=TASK + "…")
    answer.thread_id = "$request"
    read.return_value = page(row("$request", 10, TASK + "…", thread=None))
    with tool_runtime_context(replace(runtime, target=target)):
        assert await judge(start, answer) == hooks.GUIDANCE
    assert dialogue(calls) == [("user", TASK + "…"), ("assistant", ANSWER)]


@pytest.mark.parametrize(
    "constraint",
    [
        row("$constraint", 8, "Pause, do not proceed."),
        row("$constraint", 8, "Pause, do not proceed." + UNREADABLE_SIDECAR_NOTICE),
        row("$constraint", 8, "filename could be a task", msgtype="m.image"),
        row("$constraint", 8, "caption", **{INLINE_MEDIA_CONTENT_KEY: {}}),
        row("$constraint", 8, "agent impersonated requester", **{AGENT_AUTHORED_KEY: BOT}),
    ],
)
async def test_intervening_requester_constraint_is_preserved_or_bounds_history(flow, constraint):
    start, answer, read, calls, factory, _ = flow
    read.return_value = page(row(THREAD, 1, TASK, thread=None), constraint, row("$request", 10, STATUS))
    evaluate = factory.return_value

    async def negative(request):
        return replace(await evaluate(request), decision=False)

    factory.return_value = negative
    assert await judge(start, answer) is None
    expected = (
        [("user", TASK), ("user", "Pause, do not proceed.")]
        if constraint.content["body"] == "Pause, do not proceed."
        else []
    )
    assert dialogue(calls) == [*expected, ("user", STATUS), ("assistant", ANSWER)]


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


async def test_judgment_window_counts_only_relevant_entries(flow):
    start, answer, read, calls, _, _ = flow
    prior = tuple(row(f"$input{i}", i, f"Requester note {i}") for i in range(1, 9))
    read.return_value = page(*prior, row("$request", 10, STATUS))
    await judge(start, answer)
    assert dialogue(calls) == [
        *(("user", r.content["body"]) for r in prior[-6:]),
        ("user", STATUS),
        ("assistant", ANSWER),
    ]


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


async def test_native_reader_includes_root_and_latest_edit_without_hydration(tmp_path, flow):
    start, answer, _, calls, _, runtime = flow
    journal = EventJournalStore.open_sqlite(tmp_path / "synthetic.sqlite3")
    principal = journal.principal("research-synthetic")
    reader = ConversationReader(principal, None)

    async def admit(event_id, thread, ts, text, **content):
        body = {"msgtype": "m.text", "body": text, **content}
        await principal.admit(
            InboundEvent(
                event_id=event_id,
                room_id=ROOM,
                sender=HUMAN,
                origin_server_ts=ts,
                thread_id=thread,
                kind=EventKind.MESSAGE,
                event_class=EventClass.ACTIONABLE,
                source={"content": body},
            ),
            ProjectedEvent(
                event_id=event_id,
                room_id=ROOM,
                sender=HUMAN,
                origin_server_ts=ts,
                thread_id=thread,
                content=body,
                redacts_event_id=None,
            ),
        )

    try:
        await admit("$elsewhere", None, 1, "Room-wide assignment outside this thread.")
        await admit(THREAD, None, 2, "Stale assignment")
        await admit(
            "$edit-root",
            None,
            3,
            "* " + TASK,
            **{
                "m.relates_to": {"rel_type": "m.replace", "event_id": THREAD},
                "m.new_content": {"msgtype": "m.text", "body": TASK},
            },
        )
        await admit("$request", THREAD, 10, STATUS)
        with tool_runtime_context(replace(runtime, conversation_reader=reader)):
            assert await judge(start, answer) == hooks.GUIDANCE
        assert dialogue(calls) == [("user", TASK), ("user", STATUS), ("assistant", ANSWER)]
    finally:
        await journal.close()
