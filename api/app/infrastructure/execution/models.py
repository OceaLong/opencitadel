"""SQLAlchemy persistence models for the execution-kernel foundation."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.models.base import Base


def _owner_scope_constraint(table: str) -> CheckConstraint:
    return CheckConstraint(
        "(owner_user_id IS NOT NULL AND team_id IS NULL) OR "
        "(owner_user_id IS NULL AND team_id IS NOT NULL)",
        name=f"ck_{table}_owner_scope",
    )


_OWNER_SCOPE_KEY_SQL = (
    "CASE WHEN owner_user_id IS NOT NULL THEN 'user:' || owner_user_id ELSE 'team:' || team_id END"
)


class ExecutionStreamOwnerORM(Base):
    """Database-enforced immutable OwnerScope for one execution stream."""

    __tablename__ = "execution_stream_owners"
    __table_args__ = (
        UniqueConstraint(
            "stream_type",
            "stream_id",
            "owner_scope_key",
            name="uq_execution_stream_owners_scope",
        ),
        _owner_scope_constraint("execution_stream_owners"),
    )

    stream_type: Mapped[str] = mapped_column(String(64), primary_key=True)
    stream_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    owner_scope_key: Mapped[str] = mapped_column(
        String(261),
        Computed(_OWNER_SCOPE_KEY_SQL, persisted=True),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class ExecutionEventORM(Base):
    __tablename__ = "execution_events"
    __table_args__ = (
        UniqueConstraint("event_id", name="uq_execution_events_event_id"),
        UniqueConstraint(
            "stream_type",
            "stream_id",
            "stream_version",
            name="uq_execution_events_stream_version",
        ),
        ForeignKeyConstraint(
            ("stream_type", "stream_id", "owner_scope_key"),
            (
                "execution_stream_owners.stream_type",
                "execution_stream_owners.stream_id",
                "execution_stream_owners.owner_scope_key",
            ),
            name="fk_execution_events_stream_owner",
            ondelete="RESTRICT",
        ),
        CheckConstraint("stream_version > 0", name="ck_execution_events_stream_version"),
        CheckConstraint(
            "event_schema_version > 0",
            name="ck_execution_events_schema_version",
        ),
        _owner_scope_constraint("execution_events"),
        Index(
            "ix_execution_events_stream",
            "stream_type",
            "stream_id",
            "stream_version",
        ),
        Index(
            "ix_execution_events_owner_position",
            "owner_user_id",
            "position",
            postgresql_where=text("owner_user_id IS NOT NULL"),
        ),
        Index(
            "ix_execution_events_team_position",
            "team_id",
            "position",
            postgresql_where=text("team_id IS NOT NULL"),
        ),
        Index("ix_execution_events_type_position", "event_type", "position"),
    )

    position: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    event_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    stream_type: Mapped[str] = mapped_column(String(64), nullable=False)
    stream_id: Mapped[str] = mapped_column(String(255), nullable=False)
    stream_version: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(128), nullable=False)
    event_schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    public_payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    internal_payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    secret_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    owner_scope_key: Mapped[str] = mapped_column(
        String(261),
        Computed(_OWNER_SCOPE_KEY_SQL, persisted=True),
        nullable=False,
    )
    correlation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    causation_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    prev_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    event_hash: Mapped[str] = mapped_column(String(64), nullable=False)


class ExecutionCommandInboxORM(Base):
    __tablename__ = "execution_command_inbox"
    __table_args__ = (
        CheckConstraint(
            "status IN ('received', 'processing', 'accepted', 'rejected', 'dead_lettered')",
            name="ck_execution_command_inbox_status",
        ),
        CheckConstraint(
            "expected_stream_version IS NULL OR expected_stream_version >= 0",
            name="ck_execution_command_inbox_expected_version",
        ),
        _owner_scope_constraint("execution_command_inbox"),
        Index(
            "ix_execution_command_inbox_claim",
            "status",
            "claim_deadline",
            "received_at",
        ),
        Index(
            "ix_execution_command_inbox_stream",
            "stream_type",
            "stream_id",
            "received_at",
        ),
    )

    command_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    command_type: Mapped[str] = mapped_column(String(128), nullable=False)
    command_schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    stream_type: Mapped[str] = mapped_column(String(64), nullable=False)
    stream_id: Mapped[str] = mapped_column(String(255), nullable=False)
    expected_stream_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    correlation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    causation_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    payload_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload_digest: Mapped[str | None] = mapped_column(String(128), nullable=True)
    activity_lease_proof: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="received")
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    processing_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claim_generation: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # Real processing deliveries (PostgresInbox.claim only). claim_generation
    # also climbs on the kernel's batch pre-claim (PostgresInboxSource), so it
    # fences leases but over-counts deliveries; the dead-letter cap uses this.
    delivery_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    claim_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_event_position: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_event_position: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    rejection_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)


class ExecutionOutboxORM(Base):
    __tablename__ = "execution_outbox"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_execution_outbox_dedupe_key"),
        _owner_scope_constraint("execution_outbox"),
        Index(
            "ix_execution_outbox_delivery",
            "delivered_at",
            "available_at",
            "claim_deadline",
        ),
    )

    outbox_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    event_position: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "execution_events.position",
            name="fk_execution_outbox_event_position",
            ondelete="RESTRICT",
        ),
        nullable=False,
        index=True,  # execution_events RESTRICT FK integrity scan
    )
    destination: Mapped[str] = mapped_column(String(64), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    # Optional destination-specific message body (K4-2). Wakeup hints carry no
    # payload (NULL); durable approval notices persist the notice data here so
    # the dispatcher can redeliver after a crash without re-reading projections.
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    claim_generation: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    claim_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class ExecutionScheduledCommandORM(Base):
    __tablename__ = "execution_scheduled_commands"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'fired', 'cancelled', 'dead_lettered')",
            name="ck_execution_scheduled_commands_status",
        ),
        _owner_scope_constraint("execution_scheduled_commands"),
        Index(
            "ix_execution_scheduled_commands_due",
            "status",
            "due_at",
            "claim_deadline",
        ),
    )

    timer_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    command_envelope: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    cancellation_event_types: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    cancellation_activity_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), nullable=True
    )
    cancellation_event_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="pending")
    claimed_generation: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    claim_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    fired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ExecutionActivityTaskORM(Base):
    __tablename__ = "execution_activity_tasks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'claimed', 'call_started', 'succeeded', "
            "'failed', 'unknown', 'cancelled', 'dead_lettered')",
            name="ck_execution_activity_tasks_status",
        ),
        _owner_scope_constraint("execution_activity_tasks"),
        Index(
            "ix_execution_activity_tasks_claim",
            "status",
            "available_at",
            "claim_deadline",
        ),
        Index(
            "ix_execution_activity_tasks_aggregate",
            "aggregate_type",
            "aggregate_id",
            "created_at",
        ),
    )

    activity_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    run_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    aggregate_type: Mapped[str] = mapped_column(String(64), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(255), nullable=False)
    activity_type: Mapped[str] = mapped_column(String(128), nullable=False)
    definition_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    handler_version: Mapped[str | None] = mapped_column(String(96), nullable=True)
    request_event_position: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "execution_events.position",
            name="fk_execution_activity_request_event",
            ondelete="RESTRICT",
        ),
        nullable=False,
        index=True,  # execution_events RESTRICT FK integrity scan
    )
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="pending")
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    request_generation: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    claim_generation: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # Poison-pill guard: total number of worker claims (including lease-expiry
    # reclaims). ``attempt`` only counts call_started transitions, so a task
    # that crashes the worker *before* call start would otherwise be reclaimed
    # forever. Once claim_attempts exceeds the configured cap the store parks
    # the row as ``dead_lettered`` instead of claiming it again.
    claim_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    claimed_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    claim_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    call_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    timeout_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    request_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    request_digest: Mapped[str] = mapped_column(String(128), nullable=False)
    request_payload: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    result_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_digest: Mapped[str | None] = mapped_column(String(128), nullable=True)
    result_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Full decision payload of a succeeded activity (e.g. model tool_calls),
    # written in the settlement transaction. The ActivityCompleted event keeps
    # only a digest of this value; the decision source rehydrates and verifies
    # it before planning.
    decision_payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    failure_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class ExecutionPoisonedRunORM(Base):
    """Kernel-internal quarantine for Run projections that fail to decode.

    A single corrupt projection row (state-hash mismatch, stale policy metadata,
    or invalid state) must never abort the whole decision batch or crash every
    kernel replica in a CrashLoopBackOff. The decision source records the
    offending Run here, skips it, and excludes it from future ``load_ready``
    scans so healthy Runs keep progressing. This is an operator diagnostic /
    control table (no tenant RLS), written only by the execution kernel.
    """

    __tablename__ = "execution_poisoned_runs"
    __table_args__ = (Index("ix_execution_poisoned_runs_last_seen", "last_seen_at"),)

    run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reason: Mapped[str] = mapped_column(String(128), nullable=False)
    last_error: Mapped[str] = mapped_column(Text, nullable=False)
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class ExecutionPoisonedScopeORM(Base):
    """Kernel-internal quarantine for owner scopes whose projection keeps failing.

    One corrupt projection row (or a scope-local bug) must never stall the whole
    formal-projection loop: after N consecutive per-scope failures the kernel
    records the scope here and ``list_pending`` stops offering it, so every
    other scope keeps projecting (D12/P1-13). The row doubles as the rebuild
    marker: ``rebuilding = true`` while an operator-driven projection rebuild is
    in flight, letting the run-context source hand out a retryable signal
    instead of a permanent policy failure. Operator diagnostic / control table
    (no tenant RLS), mirroring ``execution_poisoned_runs``.
    """

    __tablename__ = "execution_poisoned_scopes"
    __table_args__ = (Index("ix_execution_poisoned_scopes_last_seen", "last_seen_at"),)

    owner_scope_key: Mapped[str] = mapped_column(String(261), primary_key=True)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reason: Mapped[str] = mapped_column(String(128), nullable=False)
    last_error: Mapped[str] = mapped_column(Text, nullable=False)
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    rebuilding: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class ExecutionScopeHeadORM(Base):
    """Per owner-scope high-water mark of appended event positions.

    The formal projector's owner-scope discovery must never re-aggregate the
    ever-growing ``execution_events`` table on every idle poll. The append path
    keeps this compact head row (one per owner scope) current inside the same
    transaction that writes the events, so ``list_pending`` degrades to an
    indexed ``head_position > checkpoint`` lookup that is flat in the event
    count. Kernel-internal control table (no tenant RLS, mirroring
    ``execution_poisoned_runs``); it carries no event payload, only a
    monotonically advancing position marker keyed by the owner-scope key.
    """

    __tablename__ = "execution_scope_head"

    owner_scope_key: Mapped[str] = mapped_column(String(261), primary_key=True)
    head_position: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class ExecutionSnapshotORM(Base):
    __tablename__ = "execution_snapshots"
    __table_args__ = (
        CheckConstraint("stream_version >= 0", name="ck_execution_snapshots_stream_version"),
        CheckConstraint(
            "serializer_version > 0",
            name="ck_execution_snapshots_serializer_version",
        ),
        _owner_scope_constraint("execution_snapshots"),
        Index(
            "ix_execution_snapshots_latest",
            "stream_type",
            "stream_id",
            text("stream_version DESC"),
        ),
    )

    stream_type: Mapped[str] = mapped_column(String(64), primary_key=True)
    stream_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    stream_version: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    state: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    state_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    last_event_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    serializer_version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class ExecutionProjectorCheckpointORM(Base):
    __tablename__ = "execution_projector_checkpoints"
    __table_args__ = (
        CheckConstraint(
            "last_position >= 0",
            name="ck_execution_projector_checkpoints_position",
        ),
        _owner_scope_constraint("execution_projector_checkpoints"),
    )

    projector_name: Mapped[str] = mapped_column(String(128), primary_key=True)
    owner_scope_key: Mapped[str] = mapped_column(String(512), primary_key=True)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_position: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    state: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    state_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class ExecutionRunProjectionORM(Base):
    """Rebuildable query projection for the universal Run aggregate."""

    __tablename__ = "execution_run_projection"
    __table_args__ = (
        _owner_scope_constraint("execution_run_projection"),
        CheckConstraint("stream_version > 0", name="ck_execution_run_projection_version"),
        Index(
            "ix_execution_run_projection_owner_status",
            "owner_user_id",
            "status",
            "updated_at",
            postgresql_where=text("owner_user_id IS NOT NULL"),
        ),
        Index(
            "ix_execution_run_projection_team_status",
            "team_id",
            "status",
            "updated_at",
            postgresql_where=text("team_id IS NOT NULL"),
        ),
        Index(
            "ix_execution_run_projection_source",
            "source_entity_type",
            "source_entity_id",
        ),
        # Decision-readiness scan: load_ready reads only armed rows in due order.
        Index(
            "ix_execution_run_projection_decision_due",
            "decision_due_at",
            "run_id",
            postgresql_where=text("decision_due_at IS NOT NULL AND terminal = false"),
        ),
    )

    run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    family: Mapped[str] = mapped_column(String(32), nullable=False)
    definition_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    source_entity_id: Mapped[str] = mapped_column(String(255), nullable=False)
    execution_policy_revision_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    execution_policy_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    status: Mapped[str] = mapped_column(String(64), nullable=False)
    terminal: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    # Decision-readiness model (D4 / P0-1): the projector maintains these three
    # columns from the evolved RunState so ``load_ready`` filters decidable Runs
    # in SQL instead of decoding every non-terminal projection row per poll.
    # ``decision_due_at`` is armed whenever the projection says the Run needs a
    # decision (queued, or running with no active activities) and cleared by the
    # decision worker once a decision round found nothing to do (disarm).
    wait_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    active_activity_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # len(state.pending_approvals): undecided approvals, batched or single.
    pending_approval_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    decision_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    parent_run_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    correlation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    stream_version: Mapped[int] = mapped_column(Integer, nullable=False)
    last_event_position: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    state_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    last_event_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    terminal_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ExecutionResourceBuildProjectionORM(Base):
    """Rebuildable product projection for knowledge-base build runs."""

    __tablename__ = "execution_resource_build_projection"
    __table_args__ = (
        _owner_scope_constraint("execution_resource_build_projection"),
        CheckConstraint(
            "stream_version > 0",
            name="ck_execution_resource_build_projection_version",
        ),
        CheckConstraint(
            "progress >= 0 AND progress <= 100",
            name="ck_execution_resource_build_projection_progress",
        ),
        Index(
            "ix_execution_resource_build_projection_resource",
            "resource_kind",
            "resource_id",
            "updated_at",
        ),
        Index(
            "ix_execution_resource_build_projection_owner_status",
            "owner_user_id",
            "status",
            "updated_at",
            postgresql_where=text("owner_user_id IS NOT NULL"),
        ),
        Index(
            "ix_execution_resource_build_projection_team_status",
            "team_id",
            "status",
            "updated_at",
            postgresql_where=text("team_id IS NOT NULL"),
        ),
    )

    build_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    resource_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(64), nullable=False)
    phase: Mapped[str | None] = mapped_column(String(64), nullable=True)
    progress: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    active_version_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    candidate_version_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    stream_version: Mapped[int] = mapped_column(Integer, nullable=False)
    last_event_position: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    state_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    terminal_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ExecutionPublicEventORM(Base):
    """Sanitized durable event feed for the user-facing SSE/history stream.

    Rows come from two producers: the formal projector (shaped from
    ``execution_events``, carrying the source event's global ``position``) and
    the activity worker's progress sink (ephemeral telemetry that never enters
    the hash-chained aggregate stream, ``position`` is NULL). The feed's total
    order — and the public cursor — is the table's own ``seq``.
    """

    __tablename__ = "execution_public_events"
    __table_args__ = (
        UniqueConstraint("event_id", name="uq_execution_public_events_event_id"),
        _owner_scope_constraint("execution_public_events"),
        Index(
            "ix_execution_public_events_stream",
            "stream_type",
            "stream_id",
            "seq",
        ),
        Index(
            "ix_execution_public_events_source",
            "source_entity_type",
            "source_entity_id",
            "seq",
        ),
        Index(
            "ix_execution_public_events_owner_seq",
            "owner_user_id",
            "seq",
            postgresql_where=text("owner_user_id IS NOT NULL"),
        ),
        Index(
            "ix_execution_public_events_team_seq",
            "team_id",
            "seq",
            postgresql_where=text("team_id IS NOT NULL"),
        ),
    )

    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # Source position in execution_events for projector-derived rows; NULL for
    # off-stream telemetry rows (activity progress).
    position: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    event_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    run_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    source_entity_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_entity_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    stream_type: Mapped[str] = mapped_column(String(64), nullable=False)
    stream_id: Mapped[str] = mapped_column(String(255), nullable=False)
    # 0 for off-stream telemetry rows, which have no aggregate stream version.
    stream_version: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ExecutionActivityProjectionORM(Base):
    """Rebuildable operator-facing projection of durable activities."""

    __tablename__ = "execution_activity_projection"
    __table_args__ = (
        _owner_scope_constraint("execution_activity_projection"),
        CheckConstraint(
            "stream_version > 0",
            name="ck_execution_activity_projection_version",
        ),
        Index(
            "ix_execution_activity_projection_run",
            "run_id",
            "updated_at",
        ),
        Index(
            "ix_execution_activity_projection_owner_status",
            "owner_user_id",
            "status",
            "updated_at",
            postgresql_where=text("owner_user_id IS NOT NULL"),
        ),
        Index(
            "ix_execution_activity_projection_team_status",
            "team_id",
            "status",
            "updated_at",
            postgresql_where=text("team_id IS NOT NULL"),
        ),
    )

    activity_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    activity_type: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(64), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    generation: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    result_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    stream_version: Mapped[int] = mapped_column(Integer, nullable=False)
    last_event_position: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    state_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    terminal_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # GenAI span facts (phase 5): call start of the current attempt and the
    # tool invocation the request carried; terminal events carry neither.
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    invocation_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)


class ExecutionApprovalProjectionORM(Base):
    """Rebuildable approval lifecycle projected from Run events."""

    __tablename__ = "execution_approval_projection"
    __table_args__ = (
        _owner_scope_constraint("execution_approval_projection"),
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'declined_with_feedback', "
            "'cancelled', 'expired')",
            name="ck_execution_approval_projection_status",
        ),
        Index(
            "ix_execution_approval_projection_run",
            "run_id",
            "requested_at",
        ),
        Index(
            "ix_execution_approval_projection_owner_status",
            "owner_user_id",
            "status",
            "requested_at",
            postgresql_where=text("owner_user_id IS NOT NULL"),
        ),
        Index(
            "ix_execution_approval_projection_team_status",
            "team_id",
            "status",
            "requested_at",
            postgresql_where=text("team_id IS NOT NULL"),
        ),
        Index("ix_execution_approval_projection_batch", "batch_id"),
    )

    approval_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    source_entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    source_entity_id: Mapped[str] = mapped_column(String(255), nullable=False)
    approval_kind: Mapped[str] = mapped_column(String(64), nullable=False)
    subject_activity_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    subject_label: Mapped[str] = mapped_column(String(255), nullable=False)
    risk_summary: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    decision: Mapped[str | None] = mapped_column(String(32), nullable=True)
    decided_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    feedback: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    request_event_position: Mapped[int] = mapped_column(BigInteger, nullable=False)
    decision_event_position: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Approval batch (P3-02): every subject of one ApprovalBatchRequested
    # shares its batch_id; single approvals leave it NULL.
    batch_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    # Lineage of the requesting Run; delegation_id stays NULL until delegated
    # child Runs carry one in their semantic payload.
    root_run_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    parent_run_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    delegation_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    # Tool invocation the approved subject binds (from the private subject).
    invocation_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    # Frozen PolicyDecision the approval was requested under (Phase 4, 0054);
    # NULL on approvals requested before it was recorded.
    tier: Mapped[str | None] = mapped_column(String(8), nullable=True)
    self_approval_permitted: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # T2 quorum (Phase 4, 0055): approvals the request needs, and the user ids
    # of the approvals counted so far while it is pending. NULL on rows
    # projected before they were recorded (one approval, no votes).
    quorum_required: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    quorum_approvers: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    # Approval card (Phase 4, 0057), frozen on the request: the policy ids the
    # PolicyDecision matched, and the integration credential scopes the call
    # would use ([{integration_name, scope}] -- names only, never values).
    # NULL on rows projected before they were recorded.
    matched_policy_ids: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    credential_scopes: Mapped[list[dict[str, str]] | None] = mapped_column(JSONB, nullable=True)
    # Tool preview frozen on the request (Phase 4, 0060): ready /
    # preview_unavailable / none, and the sanitized summary (<= 2048 chars) of a
    # ready preview. NULL on rows projected before they were recorded (none).
    preview_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    preview_summary: Mapped[str | None] = mapped_column(Text, nullable=True)


class ExecutionApprovalAuditOutboxORM(Base):
    """Approval-decision audit entries awaiting delivery into ``audit_logs`` (Phase 4).

    The API writes one row in the transaction that writes the decision command
    (``dedupe_key`` = that command's id, so a retried command adds nothing);
    the kernel delivers it into the audit chain, using ``outbox_id`` as the
    audit row id and marking the row delivered in the same transaction.
    """

    __tablename__ = "execution_approval_audit_outbox"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_execution_approval_audit_outbox_dedupe_key"),
        _owner_scope_constraint("execution_approval_audit_outbox"),
        Index(
            "ix_execution_approval_audit_outbox_pending",
            "created_at",
            postgresql_where=text("delivered_at IS NULL AND parked_at IS NULL"),
        ),
    )

    outbox_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    # The audit entry: actor, action, resource and metadata (no tool arguments,
    # no reviewer feedback text).
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_error: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Backoff after a failed delivery (NULL: due now), and when the row was
    # parked after too many failures (kept undelivered, no longer retried).
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    parked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


__all__ = [
    "ExecutionActivityProjectionORM",
    "ExecutionActivityTaskORM",
    "ExecutionApprovalAuditOutboxORM",
    "ExecutionApprovalProjectionORM",
    "ExecutionCommandInboxORM",
    "ExecutionDelegatedGrantORM",
    "ExecutionDelegationORM",
    "ExecutionEventORM",
    "ExecutionOutboxORM",
    "ExecutionPoisonedRunORM",
    "ExecutionPoisonedScopeORM",
    "ExecutionProjectorCheckpointORM",
    "ExecutionPublicEventORM",
    "ExecutionResourceBuildProjectionORM",
    "ExecutionRunPrincipalORM",
    "ExecutionRunProjectionORM",
    "ExecutionScheduledCommandORM",
    "ExecutionScopeHeadORM",
    "ExecutionSnapshotORM",
    "ExecutionStreamOwnerORM",
    "ExecutionToolExposureORM",
]


class ExecutionRecoveryRequestORM(Base):
    """Admin intent processed only by the execution kernel, never by API workers."""

    __tablename__ = "execution_recovery_requests"
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    owner_scope_key: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    requested_by: Mapped[str] = mapped_column(String(255), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="pending")
    result: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ExecutionToolExposureORM(Base):
    """Rebuildable projection of the tools each Run exposed (P3-06).

    One row per (Run, tool): ``core`` from the round's exposure plan, ``search``
    from ``ToolExposureChanged``; ``round_index`` is the first round that
    exposed it. Frozen as explicit DDL in 0061tool_exposure.
    """

    __tablename__ = "execution_tool_exposure"
    __table_args__ = (
        _owner_scope_constraint("execution_tool_exposure"),
        CheckConstraint(
            "source IN ('core', 'search')",
            name="ck_execution_tool_exposure_source",
        ),
        CheckConstraint("round_index >= 0", name="ck_execution_tool_exposure_round"),
        Index("ix_execution_tool_exposure_owner_user_id", "owner_user_id"),
        Index("ix_execution_tool_exposure_team_id", "team_id"),
    )

    run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tool_name: Mapped[str] = mapped_column(String(255), primary_key=True)
    round_index: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)


class ExecutionRunPrincipalORM(Base):
    """A Run's ``agent:{run_id}`` principal, created at admission (P4-05).

    Frozen as explicit DDL in 0062run_principals_grants. Owner-scoped RLS like
    every execution root table.
    """

    __tablename__ = "execution_run_principals"
    __table_args__ = (
        _owner_scope_constraint("execution_run_principals"),
        CheckConstraint("depth >= 0", name="ck_execution_run_principals_depth"),
        Index("ix_execution_run_principals_owner_user_id", "owner_user_id"),
        Index("ix_execution_run_principals_team_id", "team_id"),
    )

    run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    principal_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    requester_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    definition_pin_digest: Mapped[str] = mapped_column(String(128), nullable=False)
    depth: Mapped[int] = mapped_column(Integer, nullable=False)
    external_ids: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)


class ExecutionDelegatedGrantORM(Base):
    """The scoped, expiring grant a requester issued a Run (P4-05).

    ``digest`` is the canonical grant digest (it enters the Run's
    authorization epoch); only ``revoked_at`` / ``revoked_reason`` ever change.
    Frozen as explicit DDL in 0062run_principals_grants.
    """

    __tablename__ = "execution_delegated_grants"
    __table_args__ = (
        _owner_scope_constraint("execution_delegated_grants"),
        CheckConstraint("epoch >= 1", name="ck_execution_delegated_grants_epoch"),
        UniqueConstraint("run_id", "epoch", name="uq_execution_delegated_grants_run_epoch"),
        Index("ix_execution_delegated_grants_owner_user_id", "owner_user_id"),
        Index("ix_execution_delegated_grants_team_id", "team_id"),
    )

    grant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    run_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("execution_run_principals.run_id"),
        nullable=False,
    )
    tools: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    kb_versions: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    integrations: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    budget: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    issuer_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)


class ExecutionDelegationORM(Base):
    """Rebuildable projection of a parent Run's delegations (P3-07).

    One row per ``delegation_id`` from ``DelegationStarted`` /
    ``DelegationCompleted`` / ``DelegationFailed`` (``unknown`` from the
    delegating activity's ``ActivityOutcomeUnknown``); ``brief`` is the
    delegate call's public brief. Frozen as explicit DDL in 0064delegations.
    """

    __tablename__ = "execution_delegations"
    __table_args__ = (
        _owner_scope_constraint("execution_delegations"),
        CheckConstraint(
            "status IN ('started', 'completed', 'failed', 'unknown')",
            name="ck_execution_delegations_status",
        ),
        CheckConstraint(
            "budget_fraction > 0 AND budget_fraction <= 1",
            name="ck_execution_delegations_budget_fraction",
        ),
        Index("ix_execution_delegations_parent_run_id", "parent_run_id"),
        Index("ix_execution_delegations_root_run_id", "root_run_id"),
        Index("ix_execution_delegations_child_run_id", "child_run_id"),
        Index("ix_execution_delegations_owner_user_id", "owner_user_id"),
        Index("ix_execution_delegations_team_id", "team_id"),
    )

    delegation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    root_run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    parent_run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    child_run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    invocation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    activity_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    brief: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    budget_fraction: Mapped[Any] = mapped_column(Numeric(4, 3), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # A replayed evaluation Run's delegation: served from its recording, no child.
    replayed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)


class ExecutionRunPlanORM(Base):
    """Content-addressed ``RunPlan`` versions of a Run (P3-08).

    One immutable row per ``digest``; a repeated put of the same version is a
    no-op (``activity_id`` keeps the first call that stored it). Written by the plan tools (kernel role), read by them and by the
    API role. Frozen as explicit DDL in 0065run_plans.
    """

    __tablename__ = "execution_run_plans"
    __table_args__ = (
        _owner_scope_constraint("execution_run_plans"),
        CheckConstraint("version >= 1", name="ck_execution_run_plans_version"),
        CheckConstraint("created_from_round >= 0", name="ck_execution_run_plans_round"),
        Index("ix_execution_run_plans_run_id_version", "run_id", "version"),
        Index("ix_execution_run_plans_run_id_activity_id", "run_id", "activity_id"),
        Index("ix_execution_run_plans_owner_user_id", "owner_user_id"),
        Index("ix_execution_run_plans_team_id", "team_id"),
    )

    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    plan_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_from_round: Mapped[int] = mapped_column(Integer, nullable=False)
    # The plan call (Activity) that stored this version first.
    activity_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    body: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)


class ExecutionMcpInputRequestORM(Base):
    """Server-initiated MCP input requests (elicitation) of a tool invocation (P3-10).

    One row per request, bound to its Run, invocation, Activity and MCP server.
    The kernel role inserts it ``pending`` and marks it ``expired``; the API
    role records the requester's answer (``answered``). Not a projection and
    never rebuilt from events. Frozen as explicit DDL in 0066mcp_input_requests.
    """

    __tablename__ = "execution_mcp_input_requests"
    __table_args__ = (
        _owner_scope_constraint("execution_mcp_input_requests"),
        CheckConstraint(
            "status IN ('pending', 'answered', 'expired')",
            name="ck_execution_mcp_input_requests_status",
        ),
        CheckConstraint("kind = 'elicitation'", name="ck_execution_mcp_input_requests_kind"),
        CheckConstraint(
            "(status = 'answered') = (answer IS NOT NULL AND answered_at IS NOT NULL)",
            name="ck_execution_mcp_input_requests_answer",
        ),
        Index("ix_execution_mcp_input_requests_run_id_status", "run_id", "status", "created_at"),
        Index("ix_execution_mcp_input_requests_invocation_id", "invocation_id"),
        Index("ix_execution_mcp_input_requests_owner_user_id", "owner_user_id"),
        Index("ix_execution_mcp_input_requests_team_id", "team_id"),
    )

    request_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    invocation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    activity_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    # The integration's MCP server name the request came from (the answer goes
    # back only to that server's session).
    server_name: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    # Sanitized (redacted, bounded) display text and schema.
    message: Mapped[str] = mapped_column(Text, nullable=False)
    requested_schema: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    answer: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    answered_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    owner_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
