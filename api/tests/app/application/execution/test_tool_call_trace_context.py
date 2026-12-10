"""Tool-call activities expose the W3C traceparent of their execute_tool span (P5-A05)."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.application.execution.activities import tool_call as tool_call_module
from app.application.execution.activities.tool_call import ToolCallActivityHandler
from app.application.ports.trace_context import (
    current_traceparent_value,
    resolve_root_run_id,
    trace_context,
)
from app.domain.execution.activity import ActivityContext, ActivityRequest
from app.domain.execution.tool_contract import ToolApprovalSubject
from app.domain.execution.trace_identity import span_id_for, trace_id_for, traceparent
from tests.app.execution_test_support import run_execution_context_for

ROOT = UUID("90000000-0000-0000-0000-000000000001")
CHILD = UUID("90000000-0000-0000-0000-000000000002")
ACTIVITY = UUID("70000000-0000-0000-0000-000000000001")
INVOCATION = UUID("70000000-0000-0000-0000-0000000000aa")


class _Objects:
    def __init__(self) -> None:
        self.written = []

    async def load_input(self, *, key, expected_digest):
        return {"session_id": "session-1"}

    async def put_result(self, activity_id, payload, **_ownership):
        self.written.append((activity_id, payload))
        return f"result://{activity_id}"


class _Catalog:
    def __init__(self) -> None:
        self.seen: list[str | None] = []

    async def invoke(self, payload, context, *, name, arguments, **_bound):
        self.seen.append(current_traceparent_value())
        return {"success": True, "message": "ok", "data": None}


class _Resolver:
    def __init__(self, roots: dict[UUID, UUID]) -> None:
        self.roots = roots
        self.calls: list[UUID] = []

    async def resolve(self, run_id: UUID) -> UUID:
        self.calls.append(run_id)
        return self.roots.get(run_id, run_id)


class _BrokenResolver:
    async def resolve(self, run_id: UUID) -> UUID:
        raise OSError("database unavailable")


def _context(run_id: UUID) -> ActivityContext:
    return ActivityContext(
        worker_id="worker-1",
        claim_generation=1,
        idempotency_key="activity-1",
        owner_user_id="user-1",
        team_id=None,
        run=run_execution_context_for("agent", run_id=run_id),
    )


def _request(run_id: UUID, *, subject: dict | None = None) -> ActivityRequest:
    payload = {
        "round": 0,
        "tool_call": {"call_id": "call-1", "name": "search_web", "arguments": {"q": 1}},
    }
    if subject is not None:
        payload["subject"] = subject
    return ActivityRequest(
        activity_id=ACTIVITY,
        activity_type="tool.call",
        aggregate_type="run",
        aggregate_id=str(run_id),
        generation=0,
        timeout_at=datetime(2026, 11, 2, tzinfo=UTC),
        input_ref="input://base",
        input_digest="a" * 64,
        input_payload=payload,
    )


def _subject() -> dict:
    return ToolApprovalSubject(
        invocation_id=INVOCATION,
        originating_activity_id=ACTIVITY,
        tool_call_id="call-1",
        tool_name="search_web",
        contract_ref="contract://1",
        contract_object_digest="b" * 64,
        contract_digest="c" * 64,
        arguments_digest="d" * 64,
        target_digest="e" * 64,
        scope_digest="f" * 64,
        authorization_epoch="0" * 63 + "1",
    ).model_dump(mode="json")


@pytest.mark.asyncio
async def test_tool_call_handler_sets_context_for_child_run_root(monkeypatch) -> None:
    async def fake_contract(*_args, **_kwargs):
        return SimpleNamespace(requires_operation=False)

    monkeypatch.setattr(tool_call_module, "load_contract", fake_contract)
    catalog = _Catalog()
    resolver = _Resolver({CHILD: ROOT})
    handler = ToolCallActivityHandler(objects=_Objects(), tools=catalog, root_run_resolver=resolver)

    outcome = await handler.execute(_request(CHILD, subject=_subject()), _context(CHILD))

    assert outcome.status == "succeeded"
    assert resolver.calls == [CHILD]
    # The trace is the root Run's; the parent span is the execute_tool span the
    # projector derives for this Invocation.
    assert catalog.seen == [
        traceparent(trace_id_for(ROOT), span_id_for("invocation", str(INVOCATION)))
    ]
    assert current_traceparent_value() is None


@pytest.mark.asyncio
async def test_tool_call_without_invocation_uses_activity_span_and_own_run_root() -> None:
    catalog = _Catalog()
    handler = ToolCallActivityHandler(objects=_Objects(), tools=catalog)

    await handler.execute(_request(ROOT), _context(ROOT))

    assert catalog.seen == [traceparent(trace_id_for(ROOT), span_id_for("activity", str(ACTIVITY)))]
    assert current_traceparent_value() is None


@pytest.mark.asyncio
async def test_unresolvable_root_falls_back_to_claim_run() -> None:
    assert await resolve_root_run_id(_BrokenResolver(), CHILD) == CHILD
    assert await resolve_root_run_id(None, CHILD) == CHILD
    assert await resolve_root_run_id(_Resolver({CHILD: ROOT}), CHILD) == ROOT


def test_trace_context_is_scoped() -> None:
    assert current_traceparent_value() is None
    with trace_context(root_run_id=ROOT, kind="activity", identity=str(ACTIVITY)):
        assert current_traceparent_value() == traceparent(
            trace_id_for(ROOT), span_id_for("activity", str(ACTIVITY))
        )
    assert current_traceparent_value() is None
