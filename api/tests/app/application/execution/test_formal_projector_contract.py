"""Contracts for projections derived only from the formal event store."""

import inspect
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.domain.execution.events import StoredEvent
from app.infrastructure.execution.models import ExecutionRunProjectionORM
from app.infrastructure.execution.postgres_formal_projector import (
    PostgresFormalProjector as FormalProjector,
)
from app.infrastructure.execution.postgres_run_projection import PostgresRunProjection


def test_formal_projector_reads_one_event_store_and_writes_all_query_models() -> None:
    source = inspect.getsource(FormalProjector)

    assert "PostgresEventStore" in source
    assert "ExecutionRunProjectionORM" in source
    assert "ExecutionResourceBuildProjectionORM" in source
    assert "ExecutionPublicEventORM" in source
    assert "ExecutionActivityProjectionORM" in source
    assert "ExecutionApprovalProjectionORM" in source
    assert "event.public_payload" in source
    assert "session_events" not in source
    assert "execution_facts" not in source
    assert "execution_shadow" not in source


def test_api_run_projection_never_reads_the_private_event_store() -> None:
    source = inspect.getsource(PostgresRunProjection)

    assert "ExecutionEventORM" not in source
    assert "PostgresEventStore" not in source


def test_run_projection_requires_execution_policy_audit_metadata() -> None:
    table = ExecutionRunProjectionORM.__table__

    assert table.c.execution_policy_revision_id.nullable is False
    assert table.c.execution_policy_digest.nullable is False


def test_checkpoint_and_projection_commit_share_one_transaction() -> None:
    source = inspect.getsource(FormalProjector.run_once)

    assert "await session.commit()" in source
    assert source.index("_project_event") < source.index("await session.commit()")


def test_checkpoint_integrity_binds_scope_and_last_position() -> None:
    class _Session:
        record = None

        def add(self, record) -> None:
            self.record = record

    session = _Session()
    FormalProjector._write_checkpoint(
        session,
        checkpoint=None,
        key="user:user-1",
        owner_user_id="user-1",
        team_id=None,
        last_position=17,
    )
    assert session.record is not None
    session.record.last_position = 99

    with pytest.raises(ValueError, match="checkpoint integrity"):
        FormalProjector._validate_checkpoint(session.record, "user:user-1")


def _event(event_type: str, payload: dict) -> StoredEvent:
    return StoredEvent(
        event_id=UUID("91000000-0000-0000-0000-000000000001"),
        stream_type="run",
        stream_id="92000000-0000-0000-0000-000000000001",
        stream_version=1,
        position=1,
        event_type=event_type,
        event_schema_version=1,
        public_payload=payload,
        internal_payload={},
        secret_ref=None,
        owner_user_id="user-1",
        team_id=None,
        correlation_id=UUID("93000000-0000-0000-0000-000000000001"),
        causation_id=None,
        occurred_at=datetime(2026, 8, 24, tzinfo=UTC),
        prev_hash="0" * 64,
        event_hash="a" * 64,
    )


def test_public_projection_exposes_product_events_not_kernel_protocol() -> None:
    created = FormalProjector._public_shape(
        _event(
            "RunCreated",
            {
                "family": "agent",
                "source_entity_type": "session",
                "source_entity_id": "session-1",
                "parent_run_id": None,
                "input": {"role": "user", "message": "hello"},
            },
        )
    )
    completed = FormalProjector._public_shape(
        _event(
            "ActivityCompleted",
            {
                "activity_id": "94000000-0000-0000-0000-000000000001",
                "generation": 0,
                "result_ref": "object://answer",
                "result_summary": "answer",
                "public_data": {
                    "kind": "message",
                    "role": "assistant",
                    "message": "answer",
                },
            },
        )
    )

    assert created is not None
    assert created[0] == "message"
    assert created[1]["role"] == "user"
    assert "policy_snapshot" not in created[1]
    assert completed is not None
    assert completed[0] == "message"
    assert completed[1]["message"] == "answer"


@pytest.mark.asyncio
async def test_historical_unknown_generation_projects_at_baseline_zero() -> None:
    class _Session:
        statement = None

        async def get(self, _model, _identity, **_options):
            return None

        async def execute(self, statement):
            self.statement = statement

    session = _Session()
    event = _event(
        "ActivityRequested",
        {
            "activity_id": "94000000-0000-0000-0000-000000000001",
            "activity_type": "tool.call",
            "generation": None,
        },
    )
    await FormalProjector._project_activity(
        FormalProjector.__new__(FormalProjector),
        session,
        event,
        SimpleNamespace(run_id=UUID(event.stream_id)),
    )

    values = session.statement.compile().params
    assert values["generation"] == 0
    assert values["state"]["generation"] == 0


class _RecordingSession:
    """Fake projector session: records statements, finds no prior rows."""

    def __init__(self) -> None:
        self.statements: list = []

    async def get(self, _model, _identity, **_options):
        return None

    async def scalar(self, _statement):
        return None

    async def execute(self, statement):
        self.statements.append(statement)
        return SimpleNamespace(scalars=list)

    def writes(self, table: str) -> list[dict]:
        from sqlalchemy.dialects import postgresql

        return [
            statement.compile(dialect=postgresql.dialect()).params
            for statement in self.statements
            if getattr(getattr(statement, "table", None), "name", None) == table
        ]


def _p3_batch():
    from tests.app.domain.execution.test_approval_batch_aggregate import FIVE, declare_round_batch

    return declare_round_batch(**FIVE)


async def _flushed_pending_count(state, events) -> int:
    from app.infrastructure.execution.postgres_formal_projector import _RunTracker

    session = _RecordingSession()
    tracker = _RunTracker(state=state, created_at=events[0].occurred_at, last_event=events[-1])
    await FormalProjector._flush_run(FormalProjector.__new__(FormalProjector), session, tracker)
    (row,) = session.writes("execution_run_projection")
    return row["pending_approval_count"]


@pytest.mark.asyncio
async def test_p3_projection_pending_approval_count_tracks_set() -> None:
    from tests.app.domain.execution.test_approval_batch_aggregate import BATCH_ID, _decide, after

    base = _p3_batch()
    state, events = base
    assert await _flushed_pending_count(state, events) == 3

    decided = after(base, _decide(1, "approved", batch_id=str(BATCH_ID)))
    assert len(decided.pending_approvals) == 2
    assert await _flushed_pending_count(decided, events) == 2


@pytest.mark.asyncio
async def test_p3_approval_batch_requested_projects_one_row_per_subject() -> None:
    from app.infrastructure.execution.postgres_formal_projector import _RunTracker
    from tests.app.domain.execution.test_approval_batch_aggregate import BATCH_ID, _approval

    state, events = _p3_batch()
    (event,) = [item for item in events if item.event_type == "ApprovalBatchRequested"]
    projector = FormalProjector.__new__(FormalProjector)
    session = _RecordingSession()
    tracker = _RunTracker(state=state, created_at=events[0].occurred_at, last_event=event)
    lineage = await projector._approval_lineage(session, tracker, {})
    await FormalProjector._project_approval(session, event, state, lineage=lineage)

    rows = session.writes("execution_approval_projection")
    assert [row["approval_id"] for row in rows] == [_approval(index) for index in range(3)]
    for index, row in enumerate(rows):
        assert row["status"] == "pending"
        assert row["batch_id"] == BATCH_ID
        assert row["invocation_id"] == UUID(f"70000000-0000-0000-0000-{index:012d}")
        assert row["root_run_id"] == state.run_id
        assert row["parent_run_id"] is None
        assert row["delegation_id"] is None
        assert row["request_event_position"] == event.position


@pytest.mark.asyncio
async def test_p3_declined_with_feedback_is_a_distinct_settled_status() -> None:
    from tests.app.domain.execution.test_approval_batch_aggregate import _approval, _decide, after

    base = _p3_batch()
    state = after(base, _decide(0, "declined_with_feedback", feedback="use another path"))
    event = base[1][-1]
    assert event.event_type == "ApprovalDecided"
    session = _RecordingSession()
    await FormalProjector._project_approval(session, event, state)

    (update_row,) = session.writes("execution_approval_projection")
    assert update_row["status"] == "declined_with_feedback"
    assert update_row["decision"] == "declined_with_feedback"
    assert update_row["feedback"] == "use another path"
    (read_row,) = session.writes("notifications")
    assert str(_approval(0)) in read_row["approval_id_1"]


@pytest.mark.asyncio
async def test_p3_approval_batch_expired_marks_every_listed_row_expired() -> None:
    from tests.app.domain.execution.test_approval_batch_aggregate import (
        _approval,
        _expire_batch,
        after,
    )

    base = _p3_batch()
    state = after(base, _expire_batch())
    (event,) = [item for item in base[1] if item.event_type == "ApprovalBatchExpired"]
    session = _RecordingSession()
    await FormalProjector._project_approval(session, event, state)

    (update_row,) = session.writes("execution_approval_projection")
    assert update_row["status"] == "expired"
    assert sorted(update_row["approval_id_1"]) == sorted(_approval(index) for index in range(3))
    (read_row,) = session.writes("notifications")
    assert sorted(read_row["approval_id_1"]) == sorted(str(_approval(i)) for i in range(3))


def test_p3_batch_request_notifies_each_subject_like_a_single_approval() -> None:
    from tests.app.domain.execution.test_approval_batch_aggregate import _approval

    state, events = _p3_batch()
    (event,) = [item for item in events if item.event_type == "ApprovalBatchRequested"]
    notices = FormalProjector._collect_approval_notice(event, state, None)
    assert [(n.approval_id, n.kind, n.user_id, n.team_id) for n in notices] == [
        (_approval(index), "approval_waiting", "user-1", None) for index in range(3)
    ]
    assert {n.subject_label for n in notices} == {"write_file"}
    assert {n.session_id for n in notices} == {"session-1"}
    team_event = event.model_copy(update={"owner_user_id": None, "team_id": "team-1"})
    team_notices = FormalProjector._collect_approval_notice(team_event, state, None)
    assert {(n.user_id, n.team_id) for n in team_notices} == {(None, "team-1")}
    # Batch expiry adds no notice of its own: each item's ApprovalExpired does.
    (expired,) = [
        item for item in _p3_expired_events() if item.event_type == "ApprovalBatchExpired"
    ]
    assert FormalProjector._collect_approval_notice(expired, state, None) == ()


def _p3_expired_events():
    from tests.app.domain.execution.test_approval_batch_aggregate import _expire_batch, after

    base = _p3_batch()
    after(base, _expire_batch())
    return base[1]
