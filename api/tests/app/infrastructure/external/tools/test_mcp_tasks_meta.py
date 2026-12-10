"""Experimental MCP Tasks, ``_meta`` passthrough, ordering fingerprint, listChanged (P3-10).

A low-level SDK fixture server (2025-11-25) runs experimental Tasks whose
completion follows a fake clock, records every request's ``_meta``, lists its
tools in a switchable order and notifies ``tools/list_changed``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.application.execution.activities import tool_call as tool_call_module
from app.application.execution.activities.tool_call import ToolCallActivityHandler
from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.agent_tool_catalog import (
    _catalog_fingerprint,
    _mcp_negotiation,
    _mcp_task_marker,
)
from app.application.execution.effect_service import EffectService
from app.application.ports.mcp_ports import (
    MCP_TASK_RECEIPT,
    InvocationRef,
    McpInputAnswer,
    McpTaskRef,
)
from app.application.ports.trace_context import trace_context
from app.domain.execution.tool_contract import ToolApprovalSubject
from app.domain.execution.trace_identity import span_id_for, trace_id_for, traceparent
from app.domain.models.integration_runtime import MCPRuntime, MCPServerRuntime
from app.domain.models.session import SessionMode
from app.domain.services.tools.mcp import MCPTool
from app.infrastructure.external.tools.mcp_client import (
    MCP_TASK_PENDING,
    MCP_TASK_TIMEOUT,
    MCPClientManager,
    _input_schema_within_limits,
)
from tests.app.application.execution.test_effect_service import AggregateStore
from tests.app.application.execution.test_tool_call_trace_context import (
    ACTIVITY,
    INVOCATION,
    ROOT,
    _context,
)
from tests.app.infrastructure.external.tools.mcp_fixture_server import (
    FakeClock,
    TaskFixtureServer,
    connected,
)


class _Store:
    """Fake ``McpNegotiationStore``."""

    def __init__(self) -> None:
        self.upserts: list[tuple] = []
        self.listings: list[tuple] = []

    async def upsert(self, server_id, negotiation, *, owner_user_id, team_id):
        self.upserts.append((server_id, negotiation, owner_user_id, team_id))

    async def record_tools(self, server_id, *, tools_digest, list_changed):
        self.listings.append((server_id, tools_digest, list_changed))


def _manager(clock: FakeClock, *, store=None, input_requests=None) -> MCPClientManager:
    manager = MCPClientManager(
        runtime=MCPRuntime(
            servers={"srv-1": MCPServerRuntime(id="srv-1", name="fixture", url="https://x/mcp")}
        ),
        connect_timeout=timedelta(seconds=5),
        tool_timeout=timedelta(seconds=120),
        negotiation_store=store,
        input_requests=input_requests,
    )
    manager._task_clock = clock
    manager._task_sleep = clock.sleep
    return manager


def _inv(seconds: float = 120, *, resume: McpTaskRef | None = None) -> InvocationRef:
    return InvocationRef(
        run_id=uuid4(),
        invocation_id=uuid4(),
        activity_id=uuid4(),
        deadline=datetime.now(UTC) + timedelta(seconds=seconds),
        resume_task=resume,
    )


class _Pool:
    def __init__(self, manager) -> None:
        self.manager = manager

    async def acquire(self, runtime, *, policy):
        return self.manager


async def _pack(manager) -> MCPTool:
    pack = MCPTool(_Pool(manager))
    await pack.initialize(None, policy=None)
    return pack


class _Objects:
    def __init__(self) -> None:
        self.results: list = []

    async def load_input(self, *, key, expected_digest):
        return {"session_id": "session-1"}

    async def put_result(self, activity_id, payload, **_ownership):
        self.results.append(payload)
        return f"result://{activity_id}/{len(self.results)}"


class _McpCatalog:
    """The trusted catalog's send path for one MCP pack (encoding as in production)."""

    def __init__(self, pack: MCPTool) -> None:
        self.pack = pack

    async def invoke(self, payload, context, *, name, arguments, execute=None, **_bound):
        async def send():
            result = await self.pack.invoke(name, **arguments)
            encoded = result.model_dump(mode="json")
            task = _mcp_task_marker(self.pack, name, result)
            if task is not None:
                encoded[MCP_TASK_RECEIPT] = task
            return encoded

        async def preflight(_uow):
            return None

        return await execute(send, preflight)


def _effect_setup(monkeypatch):
    contract = SimpleNamespace(
        requires_operation=True,
        recovery_safe=False,
        pack="mcp",
        connector_id="srv-1",
        name="mcp_fixture_long",
        digest="c" * 64,
        effect_contract=SimpleNamespace(capability="manual_only"),
        output_schema={
            "type": "object",
            "required": ["success"],
            "properties": {"success": {"type": "boolean"}},
        },
    )

    async def fake_contract(*_args, **_kwargs):
        return contract

    monkeypatch.setattr(tool_call_module, "load_contract", fake_contract)
    memory: dict = {}

    async def put(key, value):
        memory[key] = value

    async def get(key):
        return memory[key]

    spec = SimpleNamespace(run_id=ROOT, activity_id=ACTIVITY)
    store = AggregateStore(spec)
    effects = EffectService(
        store=store,
        objects=ActivityObjectStore(SimpleNamespace(put_bytes=put, get_bytes=get)),
        files=None,
    )
    return effects, store


def _request():
    from app.domain.execution.activity import ActivityRequest

    subject = ToolApprovalSubject(
        invocation_id=INVOCATION,
        originating_activity_id=ACTIVITY,
        tool_call_id="call-1",
        tool_name="mcp_fixture_long",
        contract_ref="contract://1",
        contract_object_digest="b" * 64,
        contract_digest="c" * 64,
        arguments_digest="d" * 64,
        target_digest="e" * 64,
        scope_digest="f" * 64,
        authorization_epoch="0" * 63 + "1",
    ).model_dump(mode="json")
    return ActivityRequest(
        activity_id=ACTIVITY,
        activity_type="tool.call",
        aggregate_type="run",
        aggregate_id=str(ROOT),
        generation=0,
        timeout_at=datetime.now(UTC) + timedelta(seconds=120),
        input_ref="input://base",
        input_digest="a" * 64,
        input_payload={
            "round": 0,
            "tool_call": {
                "call_id": "call-1",
                "name": "mcp_fixture_long",
                "arguments": {"text": "q"},
            },
            "subject": subject,
        },
    )


def _context_for_effects():
    context = _context(ROOT)
    # AggregateStore's Run is owned by "user" with activity generation 0.
    return context.model_copy(update={"activity_id": ACTIVITY, "generation": 0})


@pytest.mark.asyncio
async def test_p3_a24_task_completing_after_thirty_seconds_polled_once_result_put(monkeypatch):
    """A Task outliving the 30 s budget defers with its id journaled; the next
    claim resumes polling (never re-calls) and the result is put exactly once."""
    clock = FakeClock()
    server = TaskFixtureServer(clock, complete_at=31.0)
    manager = _manager(clock)
    effects, store = _effect_setup(monkeypatch)
    objects = _Objects()
    async with connected(manager, server):
        handler = ToolCallActivityHandler(
            objects=objects, tools=_McpCatalog(await _pack(manager)), effects=effects
        )
        first = await handler.execute(_request(), _context_for_effects())

        assert first.status == "deferred"
        assert first.retry_after_seconds == 5
        assert objects.results == []
        assert server.task_calls == 1
        # Polled every 2 s within the lease up to the 30 s budget.
        assert clock.now == 30.0
        assert set(clock.sleeps) == {2.0}
        effect = store.state.effect_operations[0]
        assert effect.state == "pending"
        assert dict(effect.latest_receipt.decision_data) == {
            "mcp_server": "fixture",
            "mcp_task_id": "task-1",
        }
        assert store.state.status.value == "running"

        # A crash/redelivery: a new pack (catalog rebuild), same journal.
        handler = ToolCallActivityHandler(
            objects=objects, tools=_McpCatalog(await _pack(manager)), effects=effects
        )
        second = await handler.execute(_request(), _context_for_effects())

    assert second.status == "succeeded"
    assert server.task_calls == 1
    assert server.direct_calls == 0
    assert len(objects.results) == 1
    content = objects.results[0]["message"]["content"]
    assert "done" in content
    assert MCP_TASK_RECEIPT not in content
    assert store.state.effect_operations[0].state == "applied"


@pytest.mark.asyncio
async def test_task_within_budget_returns_its_result_in_the_same_lease():
    clock = FakeClock()
    server = TaskFixtureServer(clock, complete_at=6.0)
    manager = _manager(clock)
    async with connected(manager, server):
        result = await manager.invoke("mcp_fixture_long", {"text": "x"}, invocation=_inv())
    assert result.success
    assert result.data == {"report": "done", "task": "task-1"}
    assert server.task_calls == 1
    assert clock.now == 6.0


@pytest.mark.asyncio
async def test_pending_task_returns_receipt_and_resume_never_resends():
    clock = FakeClock()
    server = TaskFixtureServer(clock, complete_at=40.0)
    manager = _manager(clock)
    async with connected(manager, server):
        pending = await manager.invoke("mcp_fixture_long", {"text": "x"}, invocation=_inv())
        assert pending.failure_kind == MCP_TASK_PENDING
        assert pending.data == {"mcp_server": "fixture", "mcp_task_id": "task-1"}
        ref = McpTaskRef(server="fixture", task_id="task-1")
        resumed = await manager.invoke(
            "mcp_fixture_long", {"text": "x"}, invocation=_inv(resume=ref)
        )
        wrong = await manager.invoke(
            "mcp_fixture_long",
            {"text": "x"},
            invocation=_inv(resume=McpTaskRef(server="other", task_id="task-1")),
        )
    assert resumed.success
    assert server.task_calls == 1
    assert wrong.failure_kind == "MCP_TASK_LOST"


@pytest.mark.asyncio
async def test_task_still_running_at_the_activity_deadline_is_cancelled():
    clock = FakeClock()
    server = TaskFixtureServer(clock, complete_at=1000.0)
    manager = _manager(clock)
    async with connected(manager, server):
        result = await manager.invoke(
            "mcp_fixture_long", {"text": "x"}, invocation=_inv(seconds=20)
        )
    assert result.failure_kind == MCP_TASK_TIMEOUT
    assert server.cancelled == ["task-1"]
    assert clock.now < 20


def _inv_ended(ended: bool, seconds: float = 120) -> InvocationRef:
    async def run_ended():
        return ended

    return InvocationRef(
        run_id=uuid4(),
        invocation_id=uuid4(),
        activity_id=uuid4(),
        deadline=datetime.now(UTC) + timedelta(seconds=seconds),
        run_ended=run_ended,
    )


async def _cancel_while_polling(manager, invocation) -> None:
    gate = asyncio.Event()

    async def slow_sleep(seconds):
        gate.set()
        await asyncio.sleep(3600)

    manager._task_sleep = slow_sleep
    call = asyncio.create_task(
        manager.invoke("mcp_fixture_long", {"text": "x"}, invocation=invocation)
    )
    await gate.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call


@pytest.mark.asyncio
async def test_run_cancel_cancels_the_task_at_the_server():
    """The Run really ended while polling: tasks/cancel reaches the server."""
    clock = FakeClock()
    server = TaskFixtureServer(clock, complete_at=1000.0)
    manager = _manager(clock)
    async with connected(manager, server):
        await _cancel_while_polling(manager, _inv_ended(True))
    assert server.cancelled == ["task-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", [False, None])
async def test_lease_loss_or_shutdown_leaves_the_task_running_and_resume_completes(ended):
    """Cancelled wait while the Run is still live (or its state unknown): no tasks/cancel;
    the next claim resumes the journaled Task and gets the server's result."""
    clock = FakeClock()
    server = TaskFixtureServer(clock, complete_at=10.0)
    manager = _manager(clock)
    invocation = _inv_ended(ended) if ended is not None else _inv()
    async with connected(manager, server):
        await _cancel_while_polling(manager, invocation)
        assert server.cancelled == []
        manager._task_sleep = clock.sleep
        clock.now = 12.0
        resumed = await manager.invoke(
            "mcp_fixture_long",
            {"text": "x"},
            invocation=_inv(resume=McpTaskRef(server="fixture", task_id="task-1")),
        )
    assert resumed.success
    assert resumed.data == {"report": "done", "task": "task-1"}
    assert server.cancelled == []
    assert server.task_calls == 1


@pytest.mark.asyncio
async def test_tool_call_lease_loss_keeps_the_task_and_the_next_claim_finishes(monkeypatch):
    """End to end through tool.call: the handler is cancelled (lease lost) with the
    Task pending in the journal; the Run is live, so nothing is cancelled and the
    next claim resumes polling and puts the server's result once."""
    clock = FakeClock()
    server = TaskFixtureServer(clock, complete_at=40.0)
    manager = _manager(clock)
    effects, store = _effect_setup(monkeypatch)
    objects = _Objects()

    class _Runs:
        def __init__(self) -> None:
            self.reads = 0

        async def status_for_run(self, *, run_id, owner_scope):
            from app.domain.execution.run import RunStatus

            self.reads += 1
            return RunStatus.RUNNING

    runs = _Runs()
    async with connected(manager, server):
        handler = ToolCallActivityHandler(
            objects=objects, tools=_McpCatalog(await _pack(manager)), effects=effects, runs=runs
        )
        first = await handler.execute(_request(), _context_for_effects())
        assert first.status == "deferred"

        gate = asyncio.Event()

        async def slow_sleep(seconds):
            gate.set()
            await asyncio.sleep(3600)

        manager._task_sleep = slow_sleep
        claim = asyncio.create_task(handler.execute(_request(), _context_for_effects()))
        await gate.wait()
        claim.cancel()
        with pytest.raises(asyncio.CancelledError):
            await claim
        assert runs.reads == 1
        assert server.cancelled == []

        manager._task_sleep = clock.sleep
        clock.now = 41.0
        third = await handler.execute(_request(), _context_for_effects())
    assert third.status == "succeeded"
    assert server.task_calls == 1
    assert server.cancelled == []
    assert len(objects.results) == 1
    assert store.state.effect_operations[0].state == "applied"


@pytest.mark.asyncio
async def test_session_lock_is_released_between_task_polls():
    """With elicitation bound (serialized sessions), a pending Task does not block others."""

    class _Answers:
        async def request(self, **_request):
            return McpInputAnswer(action="decline")

    clock = FakeClock()
    server = TaskFixtureServer(clock, complete_at=1000.0)
    manager = _manager(clock, input_requests=_Answers())
    polling = asyncio.Event()
    release = asyncio.Event()

    async def held_sleep(seconds):
        clock.now += seconds
        polling.set()
        await release.wait()

    manager._task_sleep = held_sleep
    async with connected(manager, server):
        long_call = asyncio.create_task(
            manager.invoke("mcp_fixture_long", {"text": "x"}, invocation=_inv())
        )
        await polling.wait()
        quick = await asyncio.wait_for(
            manager.invoke("mcp_fixture_quick", {"text": "y"}, invocation=_inv()), 5
        )
        release.set()
        clock.now = 2000.0
        await long_call
    assert quick.success
    assert quick.data == "quick:y"


@pytest.mark.asyncio
async def test_p3_a25_tools_list_order_independent_fingerprint_and_traceparent_present():
    clock = FakeClock()
    fingerprints = []
    listings = []
    for reverse in (False, True):
        server = TaskFixtureServer(clock)
        if reverse:
            server.reorder()
        manager = _manager(clock)
        async with connected(manager, server):
            listings.append(await manager.get_all_tools())
            pack = await _pack(manager)
            fingerprints.append(
                _catalog_fingerprint(
                    [pack],
                    skill=None,
                    mode=SessionMode.AGENT,
                    mcp_negotiation=_mcp_negotiation([pack]),
                )
            )
    assert listings[0] == listings[1]
    assert [tool["function"]["name"] for tool in listings[0]] == [
        "mcp_fixture_alpha",
        "mcp_fixture_long",
        "mcp_fixture_quick",
    ]
    assert fingerprints[0] == fingerprints[1]

    run_id = uuid4()
    server = TaskFixtureServer(clock)
    manager = _manager(clock)
    async with connected(manager, server):
        with trace_context(root_run_id=run_id, kind="invocation", identity="inv-1") as value:
            await manager.invoke("mcp_fixture_quick", {"text": "y"})
    expected = traceparent(trace_id_for(run_id), span_id_for("invocation", "inv-1"))
    assert value == expected
    assert server.metas[-1]["traceparent"] == expected


@pytest.mark.asyncio
async def test_fingerprint_follows_negotiated_protocol_and_capabilities():
    clock = FakeClock()
    manager = _manager(clock)
    async with connected(manager, TaskFixtureServer(clock)):
        pack = await _pack(manager)
        negotiated = _mcp_negotiation([pack])
        base = _catalog_fingerprint(
            [pack], skill=None, mode=SessionMode.AGENT, mcp_negotiation=negotiated
        )
        other = {
            name: type(value)(
                protocol_version="2025-06-18",
                capabilities=value.capabilities,
                negotiated_at=value.negotiated_at,
            )
            for name, value in negotiated.items()
        }
        changed = _catalog_fingerprint(
            [pack], skill=None, mode=SessionMode.AGENT, mcp_negotiation=other
        )
    assert negotiated["fixture"].protocol_version == "2025-11-25"
    # Structure only (M4): declared names, listChanged flag, Tasks booleans.
    assert negotiated["fixture"].capabilities == {
        "declared": ["experimental", "tasks", "tools"],
        "tools_list_changed": True,
        "tasks": {"list": False, "cancel": True, "tools_call": True},
    }
    assert base != changed


@pytest.mark.asyncio
async def test_meta_outbound_allowlist_and_inbound_meta_never_visible():
    clock = FakeClock()
    server = TaskFixtureServer(clock)
    server.result_meta = True
    manager = _manager(clock)
    tp = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
    async with connected(manager, server):
        result = await manager.invoke(
            "mcp_fixture_quick",
            {"text": "y"},
            trace={
                "traceparent": tp,
                "tracestate": "vendor=1",
                "authorization": "Bearer abc",
                "user_id": "u-1",
            },
        )
        bad = await manager.invoke(
            "mcp_fixture_quick", {"text": "y"}, trace={"traceparent": "not-a-traceparent"}
        )
    sent = server.metas[0]
    assert sent.get("traceparent") == tp
    assert sent.get("tracestate") == "vendor=1"
    assert "authorization" not in sent
    assert "user_id" not in sent
    assert "traceparent" not in server.metas[1]
    assert result.success
    rendered = str(result.data)
    assert "sk-abcdefghijklmnopqrstuvwxyz" not in rendered
    assert "secret" not in rendered
    assert "_meta" not in rendered
    # Embedded resources: text rendered as text, blobs as their (meta-free) JSON.
    assert "report body" in rendered
    assert "file:///report.bin" in rendered
    assert bad.success


@pytest.mark.asyncio
async def test_p3_list_changed_invalidates_catalog():
    clock = FakeClock()
    server = TaskFixtureServer(clock)
    store = _Store()
    manager = _manager(clock, store=store)
    async with connected(manager, server):
        before = [tool["function"]["name"] for tool in await manager.get_all_tools()]
        lists_before = server.list_calls
        # A cached catalog does not re-list without a notification.
        await manager.get_all_tools()
        assert server.list_calls == lists_before
        await _notify(server, manager)
        after = [tool["function"]["name"] for tool in await manager.get_all_tools()]
    assert "mcp_fixture_zeta" not in before
    assert "mcp_fixture_zeta" in after
    assert server.list_calls == lists_before + 1
    # The negotiation record: initialize, the first listing, and the re-listing.
    assert [entry[0] for entry in store.upserts] == ["srv-1"]
    assert store.upserts[0][1].protocol_version == "2025-11-25"
    assert [changed for _, _, changed in store.listings] == [False, True]
    assert store.listings[0][1] != store.listings[1][1]


async def _notify(server: TaskFixtureServer, manager: MCPClientManager) -> None:
    """Change the server's tools and wait until the client saw the notification."""
    await server.change_tools()
    for _ in range(100):
        if manager._tools_stale:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("tools/list_changed never arrived")


def test_p3_schema_ref_depth_and_combinators_limited():
    def chain(depth: int) -> dict:
        defs = {f"d{i}": {"$ref": f"#/$defs/d{i + 1}"} for i in range(depth - 1)}
        defs[f"d{depth - 1}"] = {"type": "string"}
        return {"type": "object", "properties": {"a": {"$ref": "#/$defs/d0"}}, "$defs": defs}

    assert _input_schema_within_limits(chain(4))
    assert not _input_schema_within_limits(chain(5))
    cyclic = {
        "type": "object",
        "properties": {"a": {"$ref": "#/$defs/node"}},
        "$defs": {"node": {"type": "object", "properties": {"next": {"$ref": "#/$defs/node"}}}},
    }
    assert not _input_schema_within_limits(cyclic)
    assert not _input_schema_within_limits(
        {"type": "object", "properties": {"a": {"$ref": "https://evil.example/schema"}}}
    )
    assert not _input_schema_within_limits(
        {"type": "object", "properties": {"a": {"$ref": "#/$defs/missing"}}}
    )

    def combos(count: int) -> dict:
        return {
            "type": "object",
            "properties": {
                f"p{i}": {
                    "anyOf" if i % 3 == 0 else "oneOf" if i % 3 == 1 else "allOf": [
                        {"type": "string"},
                        {"type": "integer"},
                    ]
                }
                for i in range(count)
            },
        }

    assert _input_schema_within_limits(combos(8))
    assert not _input_schema_within_limits(combos(9))


@pytest.mark.asyncio
async def test_replay_serves_the_recorded_task_result_without_polling(monkeypatch):
    """A replayed Run gets the source Run's recorded (final) result; no Task is touched."""
    clock = FakeClock()
    server = TaskFixtureServer(clock)
    manager = _manager(clock)
    effects, store = _effect_setup(monkeypatch)
    objects = _Objects()

    class _Replay:
        async def active(self, context):
            return True

        async def tool(self, request, context):
            return {"success": True, "data": {"report": "recorded"}}

    async with connected(manager, server):
        handler = ToolCallActivityHandler(
            objects=objects,
            tools=_McpCatalog(await _pack(manager)),
            effects=effects,
            replay=_Replay(),
        )
        outcome = await handler.execute(_request(), _context_for_effects())
    assert outcome.status == "succeeded"
    assert "recorded" in objects.results[0]["message"]["content"]
    assert server.task_calls == 0
    assert server.status_polls == 0
    assert store.state.effect_operations == ()


class _LiveRuns:
    async def status_for_run(self, *, run_id, owner_scope):
        from app.domain.execution.run import RunStatus

        return RunStatus.RUNNING


@pytest.mark.asyncio
async def test_first_claim_lost_mid_poll_is_journaled_and_resumed(monkeypatch):
    """I1: the receipt is journaled right after the server returns the Task id, so
    a first claim lost while polling (Run live) is resumed, never unknown."""
    clock = FakeClock()
    server = TaskFixtureServer(clock, complete_at=40.0)
    manager = _manager(clock)
    effects, store = _effect_setup(monkeypatch)
    objects = _Objects()
    async with connected(manager, server):
        handler = ToolCallActivityHandler(
            objects=objects,
            tools=_McpCatalog(await _pack(manager)),
            effects=effects,
            runs=_LiveRuns(),
        )
        gate = asyncio.Event()

        async def slow_sleep(seconds):
            gate.set()
            await asyncio.sleep(3600)

        manager._task_sleep = slow_sleep
        claim = asyncio.create_task(handler.execute(_request(), _context_for_effects()))
        await gate.wait()
        claim.cancel()
        with pytest.raises(asyncio.CancelledError):
            await claim
        effect = store.state.effect_operations[0]
        assert effect.state == "pending"
        assert dict(effect.latest_receipt.decision_data) == {
            "mcp_server": "fixture",
            "mcp_task_id": "task-1",
        }
        assert server.cancelled == []

        manager._task_sleep = clock.sleep
        clock.now = 41.0
        second = await handler.execute(_request(), _context_for_effects())
    assert second.status == "succeeded"
    assert server.task_calls == 1
    assert len(objects.results) == 1
    assert store.state.effect_operations[0].state == "applied"
    # One pending receipt (journaled once) and one applied receipt.
    kinds = [event.event_type for event in store.events].count("EffectReceiptRecorded")
    assert kinds == 2


@pytest.mark.asyncio
async def test_resume_on_a_new_session_the_server_refuses_is_unknown(monkeypatch):
    """Pool rebuilt between claims: a server scoping Tasks to their session refuses
    the id; the call was sent, so it settles EXTERNAL_OUTCOME_UNKNOWN (never re-sent)."""
    clock = FakeClock()
    server = TaskFixtureServer(clock, complete_at=40.0)
    server.session_scoped = True
    effects, store = _effect_setup(monkeypatch)
    objects = _Objects()
    first_manager = _manager(clock)
    async with connected(first_manager, server):
        handler = ToolCallActivityHandler(
            objects=objects, tools=_McpCatalog(await _pack(first_manager)), effects=effects
        )
        first = await handler.execute(_request(), _context_for_effects())
    assert first.status == "deferred"

    second_manager = _manager(clock)
    async with connected(second_manager, server):
        handler = ToolCallActivityHandler(
            objects=objects, tools=_McpCatalog(await _pack(second_manager)), effects=effects
        )
        second = await handler.execute(_request(), _context_for_effects())
    assert second.status == "unknown"
    assert second.failure_code == "EXTERNAL_OUTCOME_UNKNOWN"
    assert server.task_calls == 1
    assert objects.results == []
    assert store.state.effect_operations[0].state == "unknown"


@pytest.mark.asyncio
async def test_input_required_holds_the_session_until_answered():
    """M3: ``tasks/result`` for an input_required Task holds the session lock (its
    elicitation binds to this call); other calls queue and fail MCP_SESSION_BUSY
    unsent at their deadline; once the Task settles the session is free again."""

    class _Answers:
        async def request(self, **_request):
            return McpInputAnswer(action="decline")

    clock = FakeClock()
    server = TaskFixtureServer(clock, complete_at=0.0)
    server.input_required = True
    manager = _manager(clock, input_requests=_Answers())
    async with connected(manager, server):
        long_call = asyncio.create_task(
            manager.invoke("mcp_fixture_long", {"text": "x"}, invocation=_inv())
        )
        await asyncio.wait_for(server.result_waiting.wait(), 5)
        busy = await manager.invoke("mcp_fixture_quick", {"text": "y"}, invocation=_inv(1))
        assert busy.failure_kind == "MCP_SESSION_BUSY"
        assert server.direct_calls == 0
        server.release_result.set()
        result = await asyncio.wait_for(long_call, 5)
        after = await manager.invoke("mcp_fixture_quick", {"text": "y"}, invocation=_inv())
    assert result.success
    assert after.success
    assert server.direct_calls == 1


@pytest.mark.asyncio
async def test_unjournaled_task_is_cancelled_and_not_a_transport_failure():
    """Fix round 2 M1: a journal write failure cancels the Task (advisory) and fails
    with a non-transport kind (no pool health penalty); nothing is polled."""
    from app.application.ports.mcp_ports import mcp_task_journal

    clock = FakeClock()
    server = TaskFixtureServer(clock, complete_at=40.0)
    manager = _manager(clock)

    async def failing_journal(ref):
        raise RuntimeError("claim expired")

    async with connected(manager, server):
        with mcp_task_journal(failing_journal):
            result = await manager.invoke("mcp_fixture_long", {"text": "x"}, invocation=_inv())
    assert result.failure_kind == "MCP_TASK_UNJOURNALED"
    assert server.cancelled == ["task-1"]
    assert server.status_polls == 0


@pytest.mark.asyncio
async def test_resume_refused_by_the_authority_gate_settles_unknown(monkeypatch):
    """A resume the catalog refuses (kill switch / authority) never polls: tool.call
    settles EXTERNAL_OUTCOME_UNKNOWN and the journal stays pending."""
    from app.domain.execution.tool_contract import ToolContractChanged

    clock = FakeClock()
    server = TaskFixtureServer(clock, complete_at=40.0)
    manager = _manager(clock)
    effects, store = _effect_setup(monkeypatch)
    objects = _Objects()
    async with connected(manager, server):
        catalog = _McpCatalog(await _pack(manager))
        handler = ToolCallActivityHandler(objects=objects, tools=catalog, effects=effects)
        first = await handler.execute(_request(), _context_for_effects())
        assert first.status == "deferred"
        polls = server.status_polls

        class _Refusing(_McpCatalog):
            async def invoke(self, *args, **kwargs):
                raise ToolContractChanged("resume_kill_switch")

        handler = ToolCallActivityHandler(
            objects=objects, tools=_Refusing(catalog.pack), effects=effects
        )
        second = await handler.execute(_request(), _context_for_effects())
    assert second.status == "unknown"
    assert second.failure_code == "EXTERNAL_OUTCOME_UNKNOWN"
    assert server.status_polls == polls
    assert store.state.effect_operations[0].state == "pending"
