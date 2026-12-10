"""P4-A08: an approval decision and its audit entry commit together or not at all.

Real PostgreSQL, real roles: the API's decision unit of work (user mode, API
role) takes the approver lock, writes ``DecideApproval`` into the command inbox
and the ``agent_approval_{decision}`` entry into the approval audit outbox in
one transaction. An injected outbox failure leaves no command, no
``ApprovalDecided`` event and no audit row. On success the kernel's outbox
pass delivers the entry into ``audit_logs`` exactly once, however often it
runs or the client retries.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from tests.app.alembic.test_execution_view_migration import isolated_database  # noqa: F401
from tests.app.execution_database_fixture import isolated_execution_database  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("isolated_execution_database")]

SUBJECT_ORIGIN = UUID("50000000-0000-0000-0000-000000000001")


class _NoopWakeupPublisher:
    async def publish(self, message) -> None:
        del message


def _subject():
    from app.domain.execution.tool_contract import ToolApprovalSubject

    return ToolApprovalSubject(
        invocation_id=uuid4(),
        originating_activity_id=SUBJECT_ORIGIN,
        tool_call_id="call-1",
        tool_name="write_order",
        contract_ref="tool:write_order",
        contract_object_digest="1" * 64,
        contract_digest="2" * 64,
        arguments_digest="3" * 64,
        target_digest="4" * 64,
        scope_digest="5" * 64,
        authorization_epoch="6" * 64,
    )


class _World:
    """One personal Run waiting on a T1 approval, plus the API and kernel sides."""

    def __init__(self, *, tier: str = "T1") -> None:
        from sqlalchemy.engine import make_url
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from app.domain.models.authorization import AuthorizationContext
        from app.domain.models.scope import OwnerScope, Principal
        from app.domain.models.user import GlobalRole
        from core.config import load_deployment_settings
        from tests.app.execution_test_support import (
            authenticated_session_factory,
            execution_kernel_database_uri,
        )

        settings = load_deployment_settings()
        self.settings = settings
        self.owner = f"p4-a08-{uuid4()}"
        self.scope = OwnerScope.personal(self.owner)
        self.principal = Principal(user_id=self.owner, global_role=GlobalRole.USER)
        self.user_auth = AuthorizationContext.for_principal(self.principal, scope=self.scope)
        self.kernel_auth = AuthorizationContext.system("execution-kernel")
        self.kernel_engine = create_async_engine(execution_kernel_database_uri())
        self.kernel = authenticated_session_factory(
            self.kernel_engine, signing_secret=settings.session_secret
        )
        self.api_engine = create_async_engine(make_url(settings.sqlalchemy_database_uri))
        self.api = authenticated_session_factory(
            self.api_engine, signing_secret=settings.session_secret
        )
        self.api_uow_sessions = async_sessionmaker(
            self.api_engine,
            expire_on_commit=False,
            info={
                "database_authorization_signing_secret": (
                    settings.database_authorization_signing_secret
                )
            },
        )
        self.run_id = uuid4()
        self.approval_id = uuid4()
        self.subject = _subject()
        self.tier = tier

    async def close(self) -> None:
        await self.kernel_engine.dispose()
        await self.api_engine.dispose()

    def api_uow(self, *_args):
        from app.infrastructure.repositories.db_uow import DBUnitOfWork
        from app.infrastructure.security.api_key_cipher import ApiKeyCipher

        return DBUnitOfWork(
            self.api_uow_sessions,
            secret_cipher=ApiKeyCipher("p4-a08"),
            audit_signing_key="p4-a08-audit",
            audit_signing_key_id="p4-a08",
            database_authorization_signing_secret=(
                self.settings.database_authorization_signing_secret
            ),
            authorization_context=self.user_auth,
        )

    def orchestrator(self):
        from app.domain.execution.run import RunAggregate
        from app.infrastructure.execution.sqlalchemy_orchestrator import (
            SqlAlchemyExecutionOrchestrator,
        )

        return SqlAlchemyExecutionOrchestrator(
            session_factory=self.kernel,
            authorization=self.kernel_auth,
            aggregates={"run": RunAggregate()},
        )

    def _command(self, command_type: str, payload: dict, *, version: int = 1):
        from app.domain.execution.commands import CommandEnvelope

        return CommandEnvelope(
            command_id=uuid4(),
            command_type=command_type,
            command_schema_version=version,
            stream_type="run",
            stream_id=str(self.run_id),
            owner_user_id=self.owner,
            team_id=None,
            correlation_id=self.run_id,
            causation_id=None,
            issued_at=datetime.now(UTC),
            payload=payload,
        )

    async def seed(self) -> None:
        """Create the Run, request a T1 approval and project it as pending."""
        from app.infrastructure.execution.postgres_formal_projector import (
            PostgresFormalProjector,
        )
        from tests.app.execution_test_support import (
            execution_admin_session,
            run_policy_snapshot_json,
        )

        async with execution_admin_session() as session:
            await session.execute(
                text("INSERT INTO users (id, email, username) VALUES (:id, :email, :id)"),
                {"id": self.owner, "email": f"{self.owner}@example.test"},
            )
            await session.commit()
        orchestrator = self.orchestrator()
        for command in (
            self._command(
                "CreateRun",
                {
                    "family": "agent",
                    "source_entity_type": "session",
                    "source_entity_id": "session-1",
                    "parent_run_id": None,
                    "semantic_payload": {},
                    "public_input": {},
                    "policy_snapshot": run_policy_snapshot_json("agent"),
                },
            ),
            self._command("StartRun", {}),
            self._command(
                "RequestApproval",
                {
                    "approval_id": str(self.approval_id),
                    "subject_activity_id": str(uuid4()),
                    "approval_kind": "tool_effect",
                    "risk_summary": "Write to an external system",
                    "subject_label": "write_order",
                    "subject": self.subject.model_dump(mode="json"),
                    "subject_digest": self.subject.digest,
                    "tier": self.tier,
                    "policy_revision_digest": "sha256:" + "a" * 64,
                    "policy_input_digest": "sha256:" + "b" * 64,
                    "matched_policy_ids": ["baseline-effect"],
                    "self_approval_permitted": True,
                },
                version=3,
            ),
        ):
            result = await orchestrator.handle(command)
            assert result.status == "accepted", result
        await PostgresFormalProjector(
            session_factory=self.kernel, authorization=self.kernel_auth
        ).run_once(self.scope, limit=100)

    def agent_service(self):
        from app.application.execution.command_ingress import CommandIngress
        from app.application.services.agent_service import AgentService
        from app.application.services.approver_eligibility import ApprovalDecisionGate
        from app.domain.runtime_policy.execution import GovernanceExecutionPolicy
        from app.infrastructure.execution.postgres_run_projection import PostgresRunProjection

        async def governance(run_id, owner_scope):
            return GovernanceExecutionPolicy()

        return AgentService(
            uow_factory=self.api_uow,
            admission_service=None,
            command_ingress=CommandIngress(writer=None),
            public_projection=None,
            run_projection=PostgresRunProjection(
                session_factory=self.api, authorization=self.user_auth
            ),
            approval_gate=ApprovalDecisionGate(governance_for_run=governance),
        )

    async def decide(self, *, feedback: str = "Looks fine, ship it.") -> UUID:
        return await self.agent_service().decide_approval(
            approval_id=self.approval_id,
            owner_scope=self.scope,
            decision="approved",
            principal=self.principal,
            feedback=feedback,
            actor_ip="203.0.113.7",
        )

    async def run_kernel_inbox(self):
        from app.application.execution.inbox_worker import InboxWorker
        from app.infrastructure.execution.postgres_inbox_source import PostgresInboxSource

        return await InboxWorker(
            source=PostgresInboxSource(session_factory=self.kernel, authorization=self.kernel_auth),
            handler=self.orchestrator(),
        ).run_once(now=datetime.now(UTC), limit=10)

    async def dispatch_outbox(self):
        from sqlalchemy.exc import SQLAlchemyError

        from app.application.execution.outbox_dispatcher import OutboxDispatcher
        from app.infrastructure.adapters.execution_ports import SqlAlchemyOutboxStore
        from app.infrastructure.execution.postgres_approval_audit import (
            PostgresApprovalAuditDelivery,
        )

        return await OutboxDispatcher(
            store=SqlAlchemyOutboxStore(
                session_factory=self.kernel, authorization=self.kernel_auth
            ),
            publisher=_NoopWakeupPublisher(),
            approval_notifier=_NoopNotifier(),
            approval_audit=PostgresApprovalAuditDelivery(
                session_factory=self.kernel,
                authorization=self.kernel_auth,
                signing_key=self.settings.audit_signing_key,
                signing_key_id=self.settings.audit_signing_key_id,
            ),
            delivery_errors=(OSError, RuntimeError, ValueError, SQLAlchemyError),
        ).dispatch_batch(limit=50, now=datetime.now(UTC))

    async def rows(self, sql: str) -> list:
        from tests.app.execution_test_support import execution_admin_session

        async with execution_admin_session() as session:
            return list(
                (
                    await session.execute(
                        text(sql),
                        {
                            "run": self.run_id,
                            "run_text": str(self.run_id),
                            "approval": str(self.approval_id),
                        },
                    )
                ).all()
            )

    async def decide_commands(self) -> list:
        return await self.rows(
            "SELECT command_id, status FROM execution_command_inbox "
            "WHERE stream_id = :run_text AND command_type = 'DecideApproval'"
        )

    async def outbox_rows(self) -> list:
        return await self.rows(
            "SELECT outbox_id, dedupe_key, payload, delivered_at "
            "FROM execution_approval_audit_outbox WHERE run_id = :run"
        )

    async def decided_events(self) -> list:
        return await self.rows(
            "SELECT event_type FROM execution_events WHERE stream_id = :run_text "
            "AND event_type IN ('ApprovalDecided', 'ApprovalQuorumProgress')"
        )

    async def audit_rows(self) -> list:
        return await self.rows(
            "SELECT id, action, actor_user_id, actor_ip, resource_id, metadata, entry_hash "
            "FROM audit_logs WHERE metadata->>'approval_id' = :approval"
        )


class _NoopNotifier:
    async def approval_waiting(self, notice) -> None:
        del notice


@pytest.fixture
async def world():
    value = _World()
    try:
        await value.seed()
        yield value
    finally:
        await value.close()


async def test_audit_write_failure_rolls_back_decision(world, monkeypatch):  # P4-A08
    from app.infrastructure.execution.postgres_approval_audit import PostgresApprovalAuditOutbox

    original = PostgresApprovalAuditOutbox.append

    async def failing_append(self, **kwargs):
        # The outbox row is written into the decision transaction, then the
        # audit write fails: everything written so far must roll back.
        await original(self, **kwargs)
        raise RuntimeError("injected audit outbox failure")

    monkeypatch.setattr(PostgresApprovalAuditOutbox, "append", failing_append)
    with pytest.raises(RuntimeError, match="injected audit outbox failure"):
        await world.decide()

    assert await world.decide_commands() == []
    assert await world.outbox_rows() == []
    # The kernel has nothing to decide and nothing to audit.
    inbox = await world.run_kernel_inbox()
    assert (inbox.loaded, inbox.accepted) == (0, 0)
    assert await world.decided_events() == []
    stats = await world.dispatch_outbox()
    assert stats.audited == 0
    assert await world.audit_rows() == []
    pending = await world.agent_service()._run_projection.pending_approval(
        approval_id=world.approval_id, owner_scope=world.scope
    )
    assert pending is not None
    assert pending.status == "pending"

    # Without the fault the same decision commits with its audit entry.
    monkeypatch.setattr(PostgresApprovalAuditOutbox, "append", original)
    assert await world.decide() == world.run_id
    assert len(await world.decide_commands()) == 1
    assert len(await world.outbox_rows()) == 1


async def test_decision_audit_is_delivered_once_with_frozen_facts_only(world):
    from app.infrastructure.execution.postgres_approval_audit import approval_audit_outbox_id

    await world.decide()
    # A client retry is the same command: still one command, one audit entry.
    await world.decide()
    (command,) = await world.decide_commands()
    (row,) = await world.outbox_rows()
    assert row.dedupe_key == str(command.command_id)
    assert row.outbox_id == approval_audit_outbox_id(str(command.command_id))
    assert row.delivered_at is None
    # Not in audit_logs until the kernel delivers it.
    assert await world.audit_rows() == []

    inbox = await world.run_kernel_inbox()
    assert inbox.accepted == 1
    assert [event.event_type for event in await world.decided_events()] == ["ApprovalDecided"]

    first = await world.dispatch_outbox()
    assert first.audited == 1
    again = await world.dispatch_outbox()
    assert again.audited == 0
    (audit,) = await world.audit_rows()
    assert audit.id == str(row.outbox_id)
    assert audit.action == "agent_approval_approved"
    assert audit.actor_user_id == world.owner
    assert audit.actor_ip == "203.0.113.7"
    assert audit.resource_id == str(world.run_id)
    assert audit.entry_hash
    assert audit.metadata == {
        "approval_id": str(world.approval_id),
        "decision": "approved",
        "tier": "T1",
        "quorum": None,
        "feedback_provided": True,
    }
    # No tool arguments, subject or feedback text in the audit trail.
    flattened = str(audit.metadata) + str(row.payload)
    assert "Looks fine" not in flattened
    assert world.subject.arguments_digest not in flattened
    (delivered,) = await world.outbox_rows()
    assert delivered.delivered_at is not None


async def test_audit_outbox_grants_are_insert_only_for_api_and_delivery_state_for_kernel(world):
    import os

    from tests.app.execution_test_support import execution_admin_session

    api, kernel = world.settings.postgres_user, os.environ["POSTGRES_KERNEL_USER"]
    table = "execution_approval_audit_outbox"
    async with execution_admin_session() as session:

        async def can(role: str, privilege: str, column: str | None = None) -> bool:
            sql = (
                "SELECT has_column_privilege(:role, :table, :column, :privilege)"
                if column
                else "SELECT has_table_privilege(:role, :table, :privilege)"
            )
            return bool(
                await session.scalar(
                    text(sql),
                    {"role": role, "table": table, "column": column, "privilege": privilege},
                )
            )

        table_privileges = ("SELECT", "INSERT", "UPDATE", "DELETE")
        assert [await can(api, p) for p in table_privileges] == [True, True, False, False]
        # The kernel has no table-wide UPDATE: only the delivery-state columns.
        assert [await can(kernel, p) for p in table_privileges] == [True, False, False, False]
        for column in ("delivered_at", "attempts", "last_error", "next_attempt_at", "parked_at"):
            assert await can(kernel, "UPDATE", column), column
        for column in ("payload", "dedupe_key", "run_id", "owner_user_id", "team_id"):
            assert not await can(kernel, "UPDATE", column), column
            assert not await can(api, "UPDATE", column), column


async def test_aggregate_rejected_decision_is_still_audited_once(world, monkeypatch):
    from app.infrastructure.repositories.db_execution_usage_repository import (
        DBExecutionUsageRepository,
    )

    async def stale_subject(self, scope, run_id, approval_id):
        return "0" * 64  # the reviewer saw a subject that no longer matches

    monkeypatch.setattr(DBExecutionUsageRepository, "approval_subject", stale_subject)
    await world.decide()
    inbox = await world.run_kernel_inbox()
    assert (inbox.accepted, inbox.rejected) == (0, 1)
    assert await world.decided_events() == []
    first = await world.dispatch_outbox()
    assert first.audited == 1
    assert (await world.dispatch_outbox()).audited == 0
    (audit,) = await world.audit_rows()
    assert audit.action == "agent_approval_approved"
    (row,) = await world.outbox_rows()
    assert audit.id == str(row.outbox_id)


async def test_other_team_session_cannot_read_the_audit_outbox_row(world):
    from sqlalchemy import func, select

    from app.domain.models.authorization import AuthorizationContext
    from app.domain.models.scope import OwnerScope, Principal
    from app.domain.models.team import TeamRole
    from app.domain.models.user import GlobalRole
    from app.infrastructure.execution.models import ExecutionApprovalAuditOutboxORM
    from app.infrastructure.security.db_authorization import configure_session_authorization
    from tests.app.execution_test_support import execution_admin_session

    await world.decide()
    team = f"p4-a08-team-{uuid4()}"
    other = Principal(
        user_id=f"other-{uuid4()}",
        global_role=GlobalRole.USER,
        team_roles={team: TeamRole.OWNER},
    )
    async with execution_admin_session() as session:
        await session.execute(
            text("INSERT INTO users (id, email, username) VALUES (:id, :email, :id)"),
            {"id": other.user_id, "email": f"{other.user_id}@example.test"},
        )
        await session.execute(
            text("INSERT INTO teams (id, name, created_by) VALUES (:id, :id, :owner)"),
            {"id": team, "owner": other.user_id},
        )
        await session.execute(
            text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"),
            {"t": team, "u": other.user_id},
        )
        await session.commit()

    async def visible(authorization) -> int:
        async with world.api() as session:
            await configure_session_authorization(session, authorization)
            return await session.scalar(
                select(func.count())
                .select_from(ExecutionApprovalAuditOutboxORM)
                .where(ExecutionApprovalAuditOutboxORM.run_id == world.run_id)
            )

    assert await visible(world.user_auth) == 1
    assert (
        await visible(
            AuthorizationContext.for_principal(other, scope=OwnerScope.team(other.user_id, team))
        )
        == 0
    )


async def test_poison_rows_back_off_and_park_without_blocking_newer_audit(world):
    from datetime import timedelta

    from prometheus_client import REGISTRY

    from app.infrastructure.execution.postgres_approval_audit import (
        MAX_DELIVERY_ATTEMPTS,
        PostgresApprovalAuditDelivery,
    )
    from tests.app.execution_test_support import execution_admin_session

    limit = 3
    early = datetime(2026, 1, 1, tzinfo=UTC)
    async with execution_admin_session() as session:
        for index in range(limit):
            # Older than any real decision and undeliverable (no action).
            await session.execute(
                text(
                    "INSERT INTO execution_approval_audit_outbox "
                    "(outbox_id, dedupe_key, run_id, payload, owner_user_id, created_at) "
                    "VALUES (:id, :key, :run, '{}'::jsonb, :owner, :created)"
                ),
                {
                    "id": uuid4(),
                    "key": f"poison-{index}-{uuid4()}",
                    "run": world.run_id,
                    "owner": world.owner,
                    "created": early,
                },
            )
        await session.commit()
    await world.decide()
    delivery = PostgresApprovalAuditDelivery(
        session_factory=world.kernel,
        authorization=world.kernel_auth,
        signing_key=world.settings.audit_signing_key,
        signing_key_id=world.settings.audit_signing_key_id,
    )
    now = datetime.now(UTC)
    # ``limit`` failing rows sit at the head: the good row is still delivered.
    assert await delivery.deliver_pending(limit=limit, now=now) == 1
    assert REGISTRY.get_sample_value("execution_approval_audit_parked_rows") == 0
    (audit,) = await world.audit_rows()
    assert audit.action == "agent_approval_approved"
    poison = "SELECT attempts, next_attempt_at, parked_at, last_error FROM " + (
        "execution_approval_audit_outbox WHERE dedupe_key LIKE 'poison-%' AND run_id = :run"
    )
    rows = await world.rows(poison)
    assert len(rows) == limit
    assert all(row.attempts == 1 and row.parked_at is None for row in rows)
    assert all(row.next_attempt_at > now and row.last_error == "KeyError" for row in rows)
    # Not due yet: the next pass leaves them alone.
    assert await delivery.deliver_pending(limit=limit, now=now) == 0
    assert all(row.attempts == 1 for row in await world.rows(poison))
    # Each later, due pass retries them until the cutoff parks them.
    for step in range(2, MAX_DELIVERY_ATTEMPTS + 1):
        await delivery.deliver_pending(limit=limit, now=now + timedelta(hours=step))
    rows = await world.rows(poison)
    assert all(row.attempts == MAX_DELIVERY_ATTEMPTS for row in rows)
    assert all(row.parked_at is not None for row in rows)
    # The parked rows are visible as a gauge, not only as a log line.
    assert REGISTRY.get_sample_value("execution_approval_audit_parked_rows") == limit
    # Parked rows are kept (undelivered, flagged) and never offered again.
    assert await delivery.deliver_pending(limit=limit, now=now + timedelta(days=30)) == 0
    assert all(row.attempts == MAX_DELIVERY_ATTEMPTS for row in await world.rows(poison))
    assert len(await world.audit_rows()) == 1


async def test_any_row_exception_backs_off_and_never_blocks_the_good_row(world, monkeypatch):
    from app.infrastructure.execution import postgres_approval_audit as module
    from app.infrastructure.repositories.db_audit_repository import DBAuditRepository
    from tests.app.execution_test_support import execution_admin_session

    poison_id = uuid4()
    async with execution_admin_session() as session:
        # A well-formed, older entry whose audit write raises RuntimeError.
        await session.execute(
            text(
                "INSERT INTO execution_approval_audit_outbox "
                "(outbox_id, dedupe_key, run_id, payload, owner_user_id, created_at) "
                "VALUES (:id, :key, :run, CAST(:payload AS jsonb), :owner, :created)"
            ),
            {
                "id": poison_id,
                "key": f"runtime-{uuid4()}",
                "run": world.run_id,
                "payload": '{"action": "agent_approval_approved"}',
                "owner": world.owner,
                "created": datetime(2026, 1, 1, tzinfo=UTC),
            },
        )
        await session.commit()
    await world.decide()
    original_add = DBAuditRepository.add

    async def add(self, log):
        if log.id == str(poison_id):
            raise RuntimeError("audit chain unavailable")
        await original_add(self, log)

    monkeypatch.setattr(DBAuditRepository, "add", add)
    delivery = module.PostgresApprovalAuditDelivery(
        session_factory=world.kernel,
        authorization=world.kernel_auth,
        signing_key=world.settings.audit_signing_key,
        signing_key_id=world.settings.audit_signing_key_id,
    )
    now = datetime.now(UTC)
    poison = (
        "SELECT attempts, next_attempt_at, last_error FROM execution_approval_audit_outbox "
        f"WHERE outbox_id = '{poison_id}'"
    )
    assert await delivery.deliver_pending(limit=1, now=now) == 1
    (audit,) = await world.audit_rows()
    assert audit.action == "agent_approval_approved"
    (row,) = await world.rows(poison)
    assert (row.attempts, row.last_error) == (1, "RuntimeError")
    assert row.next_attempt_at > now

    # Even when recording the failure fails, the pass logs it and moves on.
    later = now + timedelta(hours=1)

    def broken_delay(attempts):
        raise RuntimeError("backoff store down")

    monkeypatch.setattr(module, "retry_delay", broken_delay)
    assert await delivery.deliver_pending(limit=1, now=later) == 0
    (row,) = await world.rows(poison)
    assert row.attempts == 1
