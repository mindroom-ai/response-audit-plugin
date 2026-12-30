"""Shared synthetic hook fixtures."""

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from mindroom.config.main import Config
from mindroom.constants import resolve_runtime_paths
from mindroom.hooks import (
    AfterResponseContext,
    HookRegistry,
    HookRegistryState,
    MessageEnrichContext,
    MessageEnvelope,
    ResponseResult,
    SenderKind,
    TurnIntent,
    TurnOrigin,
    TurnTrust,
)
from mindroom.judgment.answers import JudgmentResult
from mindroom.message_target import MessageTarget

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


@pytest.fixture
def plugin():
    return hooks
