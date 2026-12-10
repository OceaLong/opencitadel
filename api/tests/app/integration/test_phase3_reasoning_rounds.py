# ruff: noqa: F401,F811 -- owned PostgreSQL fixture graph
"""P3-A11 on real PostgreSQL: thinking on, passthrough declared, two tool rounds.

Admission freezes Anthropic candidates that declare reasoning passthrough and a
thinking budget. Every model request passes the real DurableBudgetDispatchService
permit (payload bound with the thinking parameter, frozen-context payload match,
request snapshot, and the PostgreSQL closure validator that recomputes the
reasoning source). The provider is the real Anthropic adapter over a mocked
transport.
"""

import json
from contextlib import suppress
from dataclasses import replace
from itertools import pairwise
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text

from app.application.execution import activity_types
from app.application.execution.activity_registry import ActivityRegistry
from app.application.execution.decisions.agent_v3 import plan_agent_v3
from app.domain.execution.context_models import ContextCompilation
from app.infrastructure.execution.verified_run_loader import PostgresVerifiedRunLoader
from app.infrastructure.external.llm import anthropic_llm
from tests.app.infrastructure.repositories import (
    test_context_physical_dispatch as physical_dispatch,
)
from tests.app.infrastructure.repositories.test_context_physical_dispatch import (
    budget_binding_fixture,
    compact_runtime,
    configurations,
    datasets,
    fresh_f07_database,
    isolated_database,
    object_sessions,
)
from tests.app.integration.test_phase3_round_batches import RoundTools, _UnusedChildRunStart

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fresh_f07_database")]


@pytest.fixture(autouse=True)
def v3_handler_closure(monkeypatch):
    class Registry(ActivityRegistry):
        def __init__(self):
            super().__init__()
            self.register(_UnusedChildRunStart())

    monkeypatch.setattr(physical_dispatch, "ActivityRegistry", Registry)


def signature(round_index):
    return f"SIG-ROUND-{round_index}-opaque=="


def thought(round_index):
    return f"PRIVATE-THOUGHT-{round_index}"


def _unmarked(value):
    """Cache markers may move freely; they are not part of the bound prefix."""
    if isinstance(value, list):
        return [_unmarked(item) for item in value]
    if isinstance(value, dict):
        return {key: _unmarked(item) for key, item in value.items() if key != "cache_control"}
    return value


def _system_text(system):
    if isinstance(system, list):
        return "\n".join(block["text"] for block in system)
    return system or ""


def _prefix(wire, messages):
    """What a thinking signature binds: system, tool set and every earlier message.

    Earlier thinking blocks are not part of the prefix (each records the previous
    one instead), so they are left out of the comparison.
    """
    return json.dumps(
        {
            "system": _system_text(wire.get("system")),
            "tools": sorted(
                (_unmarked(tool) for tool in wire.get("tools") or ()), key=lambda t: t["name"]
            ),
            "messages": [
                {
                    **message,
                    "content": [
                        block
                        for block in message["content"]
                        if block.get("type") not in {"thinking", "redacted_thinking"}
                    ]
                    if isinstance(message["content"], list)
                    else message["content"],
                }
                for message in _unmarked(messages)
            ],
        },
        sort_keys=True,
    )


def _invalid(message):
    return httpx.Response(
        400, json={"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    )


class ThinkingTurns:
    """Native Anthropic answers: two signed thinking + tool_use turns, then text.

    It enforces the provider rules this path depends on: the first message is
    ``user``, roles alternate, and a replayed signature's prefix is unchanged
    (otherwise the 400 that triggers the adapter's strip-and-retry recovery).
    """

    def __init__(self, base):
        self.base = base
        self.main, self.summary = base.main, base.summary
        self.bound = {}
        self.rejected = []

    def _check(self, wire):
        roles = [message["role"] for message in wire["messages"]]
        if not roles or roles[0] != "user":
            return "messages: first message must use the user role"
        if any(a == b for a, b in pairwise(roles)):
            return 'messages: roles must alternate between "user" and "assistant"'
        for position, message in enumerate(wire["messages"]):
            for index, block in enumerate(message["content"]):
                if not isinstance(block, dict) or block.get("type") != "thinking":
                    continue
                if self.bound.get(block["signature"]) != _prefix(wire, wire["messages"][:position]):
                    return (
                        f"messages.{position}.content.{index}: Invalid `signature` in "
                        "`thinking` block. The block is bound to a different conversation."
                    )
        return None

    def anthropic(self, wire):
        problem = self._check(wire)
        if problem is not None:
            self.rejected.append(problem)
            return _invalid(problem)
        if wire["max_tokens"] == 1024:
            content = self.base.message(
                {"max_completion_tokens": 1024, "messages": physical_dispatch.anthropic_texts(wire)}
            )["content"]
            blocks, stop = [{"type": "text", "text": content}], "end_turn"
        else:
            ordinal = len(self.main)
            self.main.append(wire)
            if ordinal < 2:
                self.bound[signature(ordinal)] = _prefix(wire, wire["messages"])
                blocks = [
                    {
                        "type": "thinking",
                        "thinking": thought(ordinal),
                        "signature": signature(ordinal),
                    },
                    {
                        "type": "tool_use",
                        "id": f"read-{ordinal}",
                        "name": "lookup",
                        "input": {"item": ordinal},
                    },
                ]
                stop = "tool_use"
            else:
                blocks, stop = [{"type": "text", "text": "Both facts reviewed."}], "end_turn"
        return {
            "id": "msg",
            "type": "message",
            "role": "assistant",
            "model": wire["model"],
            "content": blocks,
            "stop_reason": stop,
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 10},
        }


@pytest.mark.parametrize("budget_binding_fixture", [{"thinking_anthropic": True}], indirect=True)
@pytest.mark.parametrize(
    "compact_runtime",
    [
        {
            "ordinary": True,
            "ready": True,
            "real_preparation": True,
            "code_definition": True,
            "capture_content": True,
            "iterations": 3,
            "anthropic_thinking": True,
            "message": "Look up the two facts.",
            "response_factory": ThinkingTurns,
            **extra,
        }
        for extra in (
            {},
            # A long fixed history forces durable compaction while thinking is on.
            {
                "provided_history": [
                    {
                        "role": "user",
                        "content": f"Archive {index}: amount=7341; do not renew. "
                        + "Routine evidence. " * 100,
                    }
                    for index in range(48)
                ]
            },
        )
    ],
    indirect=True,
    ids=["plain", "compacted"],
)
async def test_p3_a11_reasoning_round_trip_through_real_permits(
    compact_runtime, request, monkeypatch
):
    r = compact_runtime
    dropped = []
    monkeypatch.setattr(
        anthropic_llm,
        "_REASONING_DROPPED",
        SimpleNamespace(add=lambda amount, attributes: dropped.append((amount, attributes))),
    )
    # The head is v3, v4 (phase 4: v3 planner + tool.preview) or v5
    # (v4 + safety.classify).
    assert r.definition.definition_version in {3, 4, 5}
    key = (r.definition.family, r.definition.definition_version)
    entry = r.definitions._definitions[key]
    r.definitions._definitions[key] = replace(entry, planner=plan_agent_v3)
    tools = RoundTools()
    build = r.catalog._build

    async def with_round_tools(payload, context):
        built = await build(payload, context)
        built.packs.append(tools)
        return built

    r.catalog._build = with_round_tools
    for _ in range(150):
        await r.kernel.run_inbox_once(limit=10)
        await r.kernel.run_projector_once(r.scope, limit=200)
        decisions = await r.kernel.run_decisions_once(limit=4)
        activities = await r.kernel.run_activities_once(limit=4)
        assert not decisions.errors, decisions
        assert not activities.failed, activities
        assert not activities.unknown, activities
        if not decisions.submitted and not activities.claimed:
            break
    await r.kernel.run_projector_once(r.scope, limit=200)
    async with r.uow(r.auth) as work:
        state = (
            await PostgresVerifiedRunLoader(work.db_session).load(
                r.binding.run_id, owner_scope=(r.scope.user_id, None)
            )
        ).replay.state
        dispatches = (
            (
                await work.db_session.execute(
                    text(
                        "SELECT request_snapshot FROM execution_model_dispatches ORDER BY created_at"
                    )
                )
            )
            .scalars()
            .all()
        )
        public = (
            (await work.db_session.execute(text("SELECT body FROM execution_public_content")))
            .scalars()
            .all()
        )
        checkpoints = (
            (
                await work.db_session.execute(
                    text("SELECT row_to_json(c)::text FROM execution_context_checkpoints c")
                )
            )
            .scalars()
            .all()
        )
    assert state.status.value == "completed", (state.status, state.activity_failure_codes)
    # Two tool rounds settled.
    assert len([kind for _, kind, _ in state.requested_activities if kind == "tool.call"]) == 2

    # Every model request passed a real permit; each replays only the preceding
    # round's signed block, verbatim, at the head of that round's assistant turn.
    main = r.responses.main
    assert len(main) == 3
    assert len(dispatches) == len(r.sends)
    # Valid order and an unchanged bound prefix on every request: the provider
    # never rejected one, so the strip-and-retry recovery never fired.
    assert r.responses.rejected == []
    assert dropped == []
    # The request only grows: each round appends its assistant turn and ONE user
    # turn holding that round's results; earlier messages never move (only the
    # expired, leading thinking block is removed, which Anthropic allows).
    if "plain" in request.node.callspec.id:
        for before, after in pairwise(main):
            grown = len(before["messages"])
            assert _prefix(after, after["messages"][:grown]) == _prefix(before, before["messages"])
            assert [m["role"] for m in after["messages"][grown:]] == ["assistant", "user"]
    # Both rounds' tool results reach the final request, one result per user turn.
    results = [
        json.loads(block["content"])
        for message in main[2]["messages"]
        if message["role"] == "user" and isinstance(message["content"], list)
        for block in message["content"]
        if block.get("type") == "tool_result"
    ]
    assert [(item["status"], item["data"]) for item in results] == [
        ("success", {"fact": "fact-0", "item": 0}),
        ("success", {"fact": "fact-1", "item": 1}),
    ]

    def carried(wire):
        return [index for index in range(2) if signature(index) in json.dumps(wire)]

    assert [carried(wire) for wire in main] == [[], [0], [1]]
    for wire in main:
        assert wire["thinking"] == {"type": "enabled", "budget_tokens": 2048}
        assert "temperature" not in wire
    # The system prompt and tool set are byte-stable across the rounds of one Run.
    assert len({json.dumps([wire["system"], wire["tools"]], sort_keys=True) for wire in main}) == 1
    assistant = [m for m in main[2]["messages"] if m["role"] == "assistant"]
    assert assistant[-1]["content"][0] == {
        "type": "thinking",
        "thinking": thought(1),
        "signature": signature(1),
    }
    assert all(block["type"] != "thinking" for block in assistant[0]["content"])

    # The prepared manifests record the reasoning reference for rounds 1 and 2.
    manifests = []
    for _identity, _generation, ref, *_rest in state.activity_results:
        document = None
        with suppress(Exception):  # model/tool results are not context documents
            document = await r.objects.load_context_document(ref)
        if isinstance(document, dict) and document.get("kind") == "context_prepare":
            compilation = ContextCompilation.model_validate(document["compilation"])
            if compilation.manifest is not None:
                manifests.append(compilation.manifest)
    assert [[ref.round_index for ref in m.reasoning_refs] for m in manifests] == [[], [0], [1]]

    # Nothing public, no dispatch evidence, checkpoint or summary has signed text.
    published = json.dumps(
        {
            "dispatches": dispatches,
            "public": public,
            "checkpoints": checkpoints,
            "summaries": r.responses.summary,
        },
        ensure_ascii=False,
    )
    assert public
    assert len(r.sends) == 3 + len(r.responses.summary)
    if "compacted" in request.node.callspec.id:
        # Summaries ran and a checkpoint was published while thinking was on.
        assert r.responses.summary
        assert checkpoints
    for index in range(2):
        assert signature(index) not in published
        assert thought(index) not in published
