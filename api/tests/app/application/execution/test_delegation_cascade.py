"""P3-07: a cancelled (or revoked) parent cascades to its delegations' child Runs."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pytest

from app.application.execution.delegation_cascade import (
    DELEGATION_CASCADE_DESTINATION,
    PARENT_CANCELLED,
    PARENT_REVOKED,
    RUN_CANCELLED,
    DelegationCascade,
    cascade_cancellations,
    cascade_outbox_rows,
    cascade_revocations,
    decode_cascade,
    deliver_cascade,
)
from app.application.execution.outbox_dispatcher import OutboxDispatcher
from app.application.ports.execution import OutboxClaim
from app.domain.execution.commands import RegisteredCommand
from app.domain.execution.events import StoredEvent
from app.domain.execution.run import DelegationRecord, RunAggregate

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
PARENT = UUID("90000000-0000-0000-0000-000000000001")


def _child(index: int) -> UUID:
    return UUID(int=1000 + index)


def _record(index: int, status: str) -> DelegationRecord:
    return DelegationRecord(
        delegation_id=UUID(int=100 + index),
        invocation_id=UUID(int=200 + index),
        activity_id=UUID(int=300 + index),
        child_run_id=_child(index),
        budget_fraction=0.25,
        status=status,
    )


def _state(*statuses: str):
    state = RunAggregate().initial_state(str(PARENT))
    return state.model_copy(
        update={
            "owner_user_id": "user-1",
            "delegations": tuple(_record(i, status) for i, status in enumerate(statuses)),
        }
    )


def _event(event_type: str, payload: dict | None = None, *, team: bool = False) -> StoredEvent:
    return StoredEvent(
        position=42,
        event_id=UUID("90000000-0000-0000-0000-0000000000ee"),
        stream_type="run",
        stream_id=str(PARENT),
        stream_version=9,
        event_type=event_type,
        event_schema_version=1,
        public_payload=payload or {},
        internal_payload={},
        secret_ref=None,
        owner_user_id=None if team else "user-1",
        team_id="team-1" if team else None,
        correlation_id=PARENT,
        causation_id=None,
        occurred_at=NOW,
        prev_hash="0" * 64,
        event_hash="1" * 64,
    )


def test_p3_parent_cancel_emits_cancel_for_started_children_only():
    state = _state("started", "completed", "failed", "started")
    event = _event("RunCancelled", {"reason": "requested_by_user"})

    commands = cascade_cancellations(state, event)

    assert [command.run_id for command in commands] == [_child(0), _child(3)]
    cancel_version = RunAggregate().command_registry.latest_version("CancelRun")
    for command in commands:
        assert command.command_type == "CancelRun"
        assert command.command_schema_version == cancel_version
        assert command.payload == {"reason": PARENT_CANCELLED}
        assert command.expected_stream_version is None
        assert command.command_id == uuid5(
            NAMESPACE_URL, f"opencitadel:cascade-cancel:{event.event_id}:{command.run_id}"
        )
    # Deterministic: a replayed projection pass derives the same commands.
    assert cascade_cancellations(state, event) == commands


def test_p3_unknown_delegation_child_is_cancelled_too():
    # An unknown child_run.start keeps its child (maybe still running): spec
    # P3-A16 cancels it with the parent.
    commands = cascade_cancellations(
        _state("unknown", "completed"), _event("RunCancelled", {"reason": "x"})
    )
    assert [command.run_id for command in commands] == [_child(0)]


@pytest.mark.parametrize("event_type", ["RunCompleted", "RunFailed", "DelegationStarted"])
def test_p3_only_a_cancellation_cascades(event_type):
    assert cascade_cancellations(_state("started"), _event(event_type)) == ()


def test_p3_another_runs_event_never_cascades():
    other = _event("RunCancelled").model_copy(update={"stream_id": str(uuid4())})
    assert cascade_cancellations(_state("started"), other) == ()


def test_p3_parent_grant_revocation_revokes_unsettled_children():
    state = _state("started", "completed", "unknown")
    event = _event("GrantRevoked", {"grant_id": str(uuid4()), "epoch": 1, "reason": "x"})

    assert cascade_revocations(state, event) == (_child(0), _child(2))
    assert cascade_revocations(state, _event("RunCancelled")) == ()


@pytest.mark.parametrize("team", [False, True])
def test_p3_outbox_rows_round_trip_with_the_parent_scope(team):
    state = _state("started")
    cancelled = _event("RunCancelled", {"reason": "requested_by_user"}, team=team)
    revoked = _event(
        "GrantRevoked", {"grant_id": str(uuid4()), "epoch": 1, "reason": "x"}, team=team
    )

    cancel_row, self_row = cascade_outbox_rows(state, cancelled)
    (revoke_row,) = cascade_outbox_rows(state, revoked)

    cancel = decode_cascade(cancel_row[1])
    assert cancel.action == "cancel"
    assert cancel.child_run_id == _child(0)
    assert cancel.parent_run_id == PARENT
    assert cancel.reason == PARENT_CANCELLED
    assert (cancel.owner_user_id, cancel.team_id) == (
        (None, "team-1") if team else ("user-1", None)
    )
    assert cancel.command == cascade_cancellations(state, cancelled)[0]
    assert cancel_row[0] == f"{DELEGATION_CASCADE_DESTINATION}:{cancel.command.command_id}"
    revoke = decode_cascade(revoke_row[1])
    assert (revoke.action, revoke.child_run_id, revoke.reason, revoke.command) == (
        "revoke",
        _child(0),
        PARENT_REVOKED,
        None,
    )
    assert revoke_row[0] != cancel_row[0]
    # A cancelled Run's own grant is revoked too (any cancel path, I1).
    own = decode_cascade(self_row[1])
    assert (own.action, own.child_run_id, own.reason) == ("revoke", PARENT, RUN_CANCELLED)
    assert cascade_outbox_rows(state, _event("RunCompleted")) == ()


def test_p3_a_cancelled_run_without_delegations_still_revokes_its_own_grant():
    rows = cascade_outbox_rows(_state("completed"), _event("RunCancelled", {"reason": "x"}))
    assert [decode_cascade(payload).child_run_id for _, payload in rows] == [PARENT]


def test_p3_malformed_cascade_row_is_a_value_error():
    with pytest.raises(ValueError, match="delegation cascade"):
        decode_cascade({"action": "cancel"})
    with pytest.raises(ValueError, match="delegation cascade"):
        decode_cascade(None)


class _Port:
    def __init__(self, *, revoke_error: Exception | None = None):
        self.calls: list[tuple[str, UUID]] = []
        self.revoke_error = revoke_error

    async def revoke_child_grant(self, cascade: DelegationCascade) -> bool:
        self.calls.append(("revoke", cascade.child_run_id))
        if self.revoke_error is not None:
            raise self.revoke_error
        return True

    async def submit_cancel(self, cascade: DelegationCascade) -> None:
        self.calls.append(("cancel", cascade.child_run_id))


def _cascade(action: str) -> DelegationCascade:
    state = _state("started")
    event = _event("RunCancelled" if action == "cancel" else "GrantRevoked", {"reason": "x"})
    return decode_cascade(cascade_outbox_rows(state, event)[0][1])


@pytest.mark.asyncio
async def test_p3_cascade_cancel_revokes_the_childs_grant_before_cancelling():
    port = _Port()
    await deliver_cascade(port, _cascade("cancel"))
    assert port.calls == [("revoke", _child(0)), ("cancel", _child(0))]


@pytest.mark.asyncio
async def test_p3_cascade_cancel_proceeds_when_the_revocation_fails():
    # Same rule as stop_session: a failed revocation never blocks the cancel.
    # The cancel still goes out at once; the row then fails so the outbox
    # retries the revocation (M3), and the redelivered CancelRun dedupes.
    port = _Port(revoke_error=RuntimeError("run_grant_send_in_flight"))
    with pytest.raises(RuntimeError, match="revocation pending"):
        await deliver_cascade(port, _cascade("cancel"))
    assert port.calls == [("revoke", _child(0)), ("cancel", _child(0))]
    port.revoke_error = None
    await deliver_cascade(port, _cascade("cancel"))
    assert port.calls[2:] == [("revoke", _child(0)), ("cancel", _child(0))]


@pytest.mark.asyncio
async def test_p3_revoke_only_cascade_failure_is_retried():
    port = _Port(revoke_error=RuntimeError("run_grant_send_in_flight"))
    with pytest.raises(RuntimeError):
        await deliver_cascade(port, _cascade("revoke"))
    assert port.calls == [("revoke", _child(0))]


class _Store:
    def __init__(self, claims):
        self.claims, self.delivered, self.failed = list(claims), [], []

    async def claim_batch(self, *, limit, now, claim_ttl):
        del limit, now, claim_ttl
        claims, self.claims = self.claims, []
        return claims

    async def mark_delivered(self, claim, *, now):
        del now
        self.delivered.append(claim)
        return True

    async def mark_failed(self, claim, *, now, error_type, base_retry_delay, max_retry_delay):
        del now, base_retry_delay, max_retry_delay
        self.failed.append((claim, error_type))
        return True


class _Publisher:
    def __init__(self):
        self.messages = []

    async def publish(self, message):
        self.messages.append(message)


def _claim(state, event) -> OutboxClaim:
    ((dedupe_key, payload), *_own) = cascade_outbox_rows(state, event)
    return OutboxClaim(
        outbox_id=uuid4(),
        event_position=event.position,
        destination=DELEGATION_CASCADE_DESTINATION,
        dedupe_key=dedupe_key,
        generation=1,
        attempt=1,
        payload=payload,
    )


@pytest.mark.asyncio
async def test_p3_dispatcher_delivers_cascade_rows_to_the_cascade_port():
    state = _state("started")
    store = _Store([_claim(state, _event("RunCancelled", {"reason": "x"}))])
    publisher, port = _Publisher(), _Port()
    stats = await OutboxDispatcher(
        store=store, publisher=publisher, delegation_cascade=port
    ).dispatch_batch(limit=10, now=NOW)

    assert (stats.published, stats.failed) == (1, 0)
    assert port.calls == [("revoke", _child(0)), ("cancel", _child(0))]
    # Never a wake-up hint: the row is a command for the child.
    assert publisher.messages == []


@pytest.mark.asyncio
async def test_p3_dispatcher_without_a_cascade_port_leaves_the_row_for_retry():
    state = _state("started")
    store = _Store([_claim(state, _event("RunCancelled", {"reason": "x"}))])
    stats = await OutboxDispatcher(store=store, publisher=_Publisher()).dispatch_batch(
        limit=10, now=NOW
    )
    assert (stats.published, stats.failed) == (0, 1)
    assert store.failed[0][1] == "RuntimeError"


# --- ancestor kill switch (P3-07) --------------------------------------------


def _policy_service(**entries):
    from app.application.execution.policy_evaluation import PolicyEvaluationService
    from tests.app.application.execution.test_kill_switch import _switch
    from tests.app.application.execution.test_policy_evaluation import _Revisions
    from tests.runtime_policy_support import MutablePolicyReader

    return PolicyEvaluationService(
        cedar_revisions=_Revisions(),
        operations=MutablePolicyReader(operations=_switch(**entries)),
    )


@pytest.mark.asyncio
async def test_p3_killed_ancestor_stops_its_descendants_sends():
    root, child, grandchild = uuid4(), uuid4(), uuid4()
    service = _policy_service(run_ids=[root])

    # The root itself, and every Run delegated from it, are denied.
    assert await service.kill_switch_reason(tool_name="lookup", run_id=root) == "KILL_SWITCH"
    assert (
        await service.kill_switch_reason(
            tool_name="lookup", run_id=grandchild, ancestor_run_ids=(root, child)
        )
        == "KILL_SWITCH"
    )
    # A sibling tree, and the killed Run's own ancestors, are not.
    assert await service.kill_switch_reason(tool_name="lookup", run_id=child) is None
    killed_child = _policy_service(run_ids=[child])
    assert await killed_child.kill_switch_reason(tool_name="lookup", run_id=root) is None


def test_p3_run_context_carries_the_frozen_ancestor_chain():
    from app.application.execution.run_context import _ancestor_run_ids

    root, parent, run = uuid4(), uuid4(), uuid4()
    state = RunAggregate().initial_state(str(run))
    assert _ancestor_run_ids(state) == ()
    child = state.model_copy(update={"parent_run_id": root})
    assert _ancestor_run_ids(child) == (root,)
    grandchild = state.model_copy(
        update={"parent_run_id": parent, "semantic_payload": {"ancestor_run_ids": [str(root)]}}
    )
    assert _ancestor_run_ids(grandchild) == (root, parent)


# --- three-level cascade through the real aggregate (M6) ---------------------


def _deliver(state, registered):
    """Decide one command on ``state``; returns the evolved state and its stored events."""
    from app.domain.execution.commands import CommandEnvelope

    aggregate = RunAggregate()
    envelope = CommandEnvelope(
        command_id=registered.command_id,
        command_type=registered.command_type,
        command_schema_version=registered.command_schema_version,
        stream_type="run",
        stream_id=str(state.run_id),
        expected_stream_version=registered.expected_stream_version,
        owner_user_id=state.owner_user_id,
        team_id=state.team_id,
        correlation_id=state.correlation_id,
        causation_id=None,
        issued_at=NOW,
        payload=registered.payload,
    )
    stored = []
    for event in aggregate.decide(state, envelope).events:
        item = StoredEvent(
            **event.model_dump(),
            position=state.stream_version + 1,
            event_id=uuid5(NAMESPACE_URL, f"{state.run_id}:{state.stream_version}"),
            stream_type="run",
            stream_id=str(state.run_id),
            stream_version=state.stream_version + 1,
            owner_user_id=state.owner_user_id,
            team_id=state.team_id,
            correlation_id=state.correlation_id,
            causation_id=None,
            occurred_at=NOW,
            prev_hash="0" * 64,
            event_hash="1" * 64,
        )
        state = aggregate.evolve(state, item)
        stored.append(item)
    return state, stored


def test_p3_cancel_cascades_through_three_levels_and_revokes_every_grant():
    from tests.app.application.execution.test_agent_v3_decisions import _state as running

    root_id, child_id, grandchild_id = (UUID(int=7000 + i) for i in range(3))

    def level(run_id, parent, delegated_to):
        record = _record(0, "started").model_copy(update={"child_run_id": delegated_to})
        return running().model_copy(
            update={
                "run_id": run_id,
                "parent_run_id": parent,
                "delegations": (record,) if delegated_to else (),
            }
        )

    runs = {
        root_id: level(root_id, None, child_id),
        child_id: level(child_id, root_id, grandchild_id),
        grandchild_id: level(grandchild_id, child_id, None),
    }
    revoked: list[tuple[UUID, str]] = []
    queue = [
        RegisteredCommand(
            command_id=uuid4(),
            command_type="CancelRun",
            command_schema_version=RunAggregate().command_registry.latest_version("CancelRun"),
            run_id=root_id,
            payload={"reason": "requested_by_user"},
        )
    ]
    while queue:
        command = queue.pop(0)
        runs[command.run_id], events = _deliver(runs[command.run_id], command)
        # What the projector writes for each event, then the dispatcher delivers.
        for event in events:
            for _key, payload in cascade_outbox_rows(runs[command.run_id], event):
                cascade = decode_cascade(payload)
                if cascade.action == "cancel":
                    queue.append(cascade.command)
                else:
                    revoked.append((cascade.child_run_id, cascade.reason))

    assert {run_id: state.status.value for run_id, state in runs.items()} == {
        root_id: "cancelled",
        child_id: "cancelled",
        grandchild_id: "cancelled",
    }
    # Every level's own grant is revoked as it is cancelled.
    assert sorted(revoked) == sorted(
        [(root_id, RUN_CANCELLED), (child_id, RUN_CANCELLED), (grandchild_id, RUN_CANCELLED)]
    )


# --- projection: replayed delegations (M4) ------------------------------------


class _Session:
    def __init__(self):
        self.params = []

    async def scalar(self, statement, params=None):
        return "Find fact 3. ghp_abcdefghijklmnopqrstuvwxyz0123456789"

    async def execute(self, statement, params=None):
        self.params.append(statement.compile().params)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "replayed"), [("evaluation_recorded_case", True), ("session", False)]
)
async def test_p3_projected_delegation_marks_replay_runs(source, replayed):
    from app.infrastructure.execution.postgres_delegations import project_delegation

    state = _state("started").model_copy(update={"source_entity_type": source})
    record = state.delegations[0]
    event = _event(
        "DelegationStarted",
        {
            "delegation_id": str(record.delegation_id),
            "invocation_id": str(record.invocation_id),
            "activity_id": str(record.activity_id),
            "child_run_id": str(record.child_run_id),
            "budget_fraction": 0.25,
        },
    )
    session = _Session()

    async def root():
        return PARENT

    await project_delegation(session, event, state, root_run_id=root)

    (values,) = session.params
    assert values["replayed"] is replayed
    assert values["root_run_id"] == PARENT
    # The public brief never carries a credential pattern.
    assert "ghp_" not in values["brief"]
    assert values["brief"].startswith("Find fact 3.")
