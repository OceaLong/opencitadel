"""P4-A06 projection and the decide path's authoritative voter read.

The real formal projector writes ``quorum_required`` / ``quorum_approvers``
onto the approval projection for display (inbox entry and response). The
decide path never trusts it for earlier votes: ``approval_quorum`` reads them
from the event stream and the command inbox. The execution view facts carry
the tier and ``quorum_progress`` too, and a remediation proposal exposes its
``policy_tier``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from app.application.dto.execution_view import ApprovalView
from app.application.execution.view_facts import to_view_facts
from app.domain.models.patrol import PatrolRemediation
from app.domain.services.policy.model import RiskTier
from app.infrastructure.execution.postgres_run_projection import PostgresRunProjection
from app.interfaces.endpoints.approval_routes import _quorum_progress
from app.interfaces.schemas.patrol import PatrolRemediationResponse
from tests.app.alembic.test_execution_view_migration import isolated_database  # noqa: F401
from tests.app.domain.execution.test_approval_quorum import Run, _approval_id, _request, _vote
from tests.app.execution_database_fixture import (
    isolated_execution_database as _db_schema,  # noqa: F401
)


def _quorum_run() -> Run:
    run = Run()
    _request(run)
    run.apply(_vote(0, "admin-a"))
    return run


def _patches(run: Run, event_type: str) -> list[dict]:
    (event,) = [item for item in run.events if item.event_type == event_type]
    return [fact.patch for fact in to_view_facts(event) if fact.kind == "approval"]


def test_view_facts_carry_tier_and_quorum_progress():
    run = _quorum_run()
    (requested,) = _patches(run, "ApprovalRequested")
    (progress,) = _patches(run, "ApprovalQuorumProgress")
    assert requested["tier"] == "T2"
    assert progress == {
        "approval_id": str(_approval_id(0)),
        "status": "waiting",
        "quorum_progress": {"approvals": 1, "required": 2},
    }
    # Approver ids stay off the public view.
    assert "approvers" not in str(progress)
    view = ApprovalView(**{**requested, **progress})
    assert (view.tier, view.quorum_progress.approvals, view.quorum_progress.required) == (
        "T2",
        1,
        2,
    )


def test_patrol_remediation_response_exposes_policy_tier():
    remediation = PatrolRemediation(
        pack_id="pack",
        run_id="run",
        finding_id="f",
        check_result_id="c",
        fingerprint="fp",
        action="rollback_workload",
        target_namespace="prod",
        target_workload="api",
        params_hash="h",
        idempotency_key="k",
        created_by="proposer",
        policy_tier=RiskTier.T2,
    )
    assert PatrolRemediationResponse.from_domain(remediation).policy_tier == "T2"
    legacy = remediation.model_copy(update={"policy_tier": None})
    assert PatrolRemediationResponse.from_domain(legacy).policy_tier is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("_db_schema")
async def test_quorum_progress_round_trip_against_postgres() -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.domain.execution.events import NewEvent
    from app.domain.execution.store import StreamRef
    from app.domain.models.authorization import AuthorizationContext
    from app.domain.models.scope import OwnerScope
    from app.infrastructure.execution.postgres_event_store import PostgresEventStore
    from app.infrastructure.execution.postgres_formal_projector import PostgresFormalProjector
    from app.infrastructure.security.db_authorization import configure_session_authorization
    from core.config import load_deployment_settings
    from tests.app.execution_test_support import (
        authenticated_session_factory,
        execution_kernel_database_uri,
    )
    from tests.app.infrastructure.execution.test_approval_closed_loop import (
        _cleanup,
        _context,
        _seed_user,
    )

    run = Run()
    _request(run)
    requested = len(run.events)
    run.apply(_vote(0, "admin-a"))
    first_vote = len(run.events)
    run.apply(_vote(0, "admin-b"))
    events = run.events
    assert events[-1].event_type == "RunResumed"

    owner = f"p4-quorum-{uuid4()}"
    scope = OwnerScope.personal(owner)
    run_id = uuid4()
    stream = StreamRef(stream_type="run", stream_id=str(run_id))
    engine = create_async_engine(execution_kernel_database_uri())
    factory = authenticated_session_factory(
        engine, signing_secret=load_deployment_settings().session_secret
    )
    projection = PostgresRunProjection(
        session_factory=factory, authorization=AuthorizationContext.system("p4-quorum-reader")
    )
    projector = PostgresFormalProjector(
        session_factory=factory, authorization=AuthorizationContext.system("p4-quorum-projector")
    )

    async def append_and_project(start: int, stop: int) -> None:
        async with factory() as session:
            await configure_session_authorization(
                session, AuthorizationContext.system("p4-quorum-append")
            )
            await PostgresEventStore(session).append(
                stream,
                start,
                tuple(
                    NewEvent(
                        event_type=item.event_type,
                        event_schema_version=item.event_schema_version,
                        public_payload=item.public_payload,
                        internal_payload=item.internal_payload,
                    )
                    for item in events[start:stop]
                ),
                _context(owner),
            )
            await session.commit()
        await projector.run_once(scope, limit=100)

    async def entry():
        return await projection.pending_approval(approval_id=_approval_id(0), owner_scope=scope)

    try:
        await _seed_user(owner)
        await append_and_project(0, requested)
        pending = await entry()
        assert (pending.tier, pending.quorum_required, pending.quorum_approvers) == ("T2", 2, ())
        assert _quorum_progress(pending).model_dump() == {"approvals": 0, "required": 2}

        # First approval: still pending, one vote counted.
        await append_and_project(requested, first_vote)
        pending = await entry()
        assert pending.status == "pending"
        assert pending.quorum_approvers == ("admin-a",)
        assert _quorum_progress(pending).model_dump() == {"approvals": 1, "required": 2}
        (listed,) = await projection.list_approvals(
            owner_scope=scope, status="pending", limit=10, offset=0
        )
        assert listed.quorum_approvers == ("admin-a",)

        # Second distinct approval decides it.
        await append_and_project(first_vote, len(events))
        assert await entry() is None
        (decided,) = await projection.list_approvals(
            owner_scope=scope, status="approved", limit=10, offset=0
        )
        assert decided.decided_by_user_id == "admin-b"
        # The row keeps its voters for audit, but a decided T2 shows no progress.
        assert decided.quorum_approvers == ("admin-a",)
        assert _quorum_progress(decided) is None
    finally:
        await _cleanup([owner])
        await engine.dispose()


def test_single_approval_rows_show_no_quorum_progress():
    from app.application.ports.queries import ApprovalInboxEntry

    entry = ApprovalInboxEntry(
        approval_id=UUID(int=1),
        run_id=UUID(int=2),
        source_entity_type="session",
        source_entity_id="s",
        approval_kind="tool_effect",
        subject_activity_id=UUID(int=3),
        subject_label="write_file",
        risk_summary="r",
        status="pending",
        decision=None,
        decided_by_user_id=None,
        requested_at=datetime(2026, 12, 1, tzinfo=UTC),
        decided_at=None,
        tier="T1",
        quorum_required=1,
    )
    assert _quorum_progress(entry) is None
    # Rows projected before 0055 carry no requirement.
    legacy = ApprovalInboxEntry(**{**entry.__dict__, "quorum_required": None})
    assert _quorum_progress(legacy) is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("_db_schema")
async def test_decide_path_reads_earlier_votes_from_the_stream_not_the_projection() -> None:
    """The voter read sees applied and in-flight votes before any projection runs.

    It returns each voter's current global role and status, and a second vote
    that revokes nobody completes the quorum in the real orchestrator although
    the approval projection was never written.
    """
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.domain.execution.commands import CommandEnvelope
    from app.domain.execution.run import RunAggregate
    from app.domain.models.authorization import AuthorizationContext
    from app.domain.models.scope import OwnerScope, Principal
    from app.domain.repositories.execution_usage_repository import QuorumVoter
    from app.infrastructure.execution.sqlalchemy_orchestrator import (
        SqlAlchemyExecutionOrchestrator,
    )
    from app.infrastructure.repositories.db_execution_usage_repository import (
        DBExecutionUsageRepository,
    )
    from app.infrastructure.security.db_authorization import configure_session_authorization
    from core.config import load_deployment_settings
    from tests.app.domain.execution.test_approval_quorum import _approval, _snapshot
    from tests.app.execution_test_support import (
        authenticated_session_factory,
        execution_admin_session,
        execution_kernel_database_uri,
    )
    from tests.app.infrastructure.execution.test_approval_closed_loop import _cleanup, _seed_user

    settings = load_deployment_settings()
    engine = create_async_engine(execution_kernel_database_uri())
    sessions = authenticated_session_factory(engine, signing_secret=settings.session_secret)
    api_engine = create_async_engine(settings.sqlalchemy_database_uri)
    api_sessions = authenticated_session_factory(
        api_engine, signing_secret=settings.database_authorization_signing_secret
    )
    owner = f"p4-quorum-read-{uuid4()}"
    voter_a, voter_b, voter_c = (f"{owner}-{name}" for name in ("a", "b", "c"))
    scope = OwnerScope.personal(owner)
    run_id = uuid4()
    approval_id = _approval_id(0)
    handler = SqlAlchemyExecutionOrchestrator(
        session_factory=sessions,
        aggregates={"run": RunAggregate()},
        authorization=AuthorizationContext.system("execution-kernel"),
    )

    async def send(name, payload, *, version=1):
        result = await handler.handle(
            CommandEnvelope(
                command_id=uuid4(),
                command_type=name,
                command_schema_version=version,
                stream_type="run",
                stream_id=str(run_id),
                owner_user_id=owner,
                team_id=None,
                correlation_id=run_id,
                causation_id=None,
                issued_at=datetime.now(UTC),
                payload=payload,
            )
        )
        assert result.status == "accepted", result
        return result

    def vote(actor: str, revoked: tuple[str, ...] = ()) -> dict:
        subject = _approval(0, "T2")
        return {
            "approval_id": str(approval_id),
            "decision": "approved",
            "actor_user_id": actor,
            "feedback": "",
            "expected_subject_digest": subject["subject_digest"],
            "batch_id": None,
            "revoked_approvers": list(revoked),
        }

    async def read() -> tuple[QuorumVoter, ...]:
        async with api_sessions() as session:
            await configure_session_authorization(
                session, AuthorizationContext.for_principal(Principal(user_id=owner), scope=scope)
            )
            return await DBExecutionUsageRepository(session).approval_quorum(
                scope, run_id, approval_id
            )

    try:
        for user in (owner, voter_a, voter_b, voter_c):
            await _seed_user(user)
        await send(
            "CreateRun",
            {
                "family": "agent",
                "source_entity_type": "quorum-read",
                "source_entity_id": str(run_id),
                "semantic_payload": {},
                "policy_snapshot": _snapshot(2),
            },
        )
        await send("StartRun", {})
        await send("RequestApproval", _approval(0, "T2"), version=3)
        assert await read() == ()

        await send("DecideApproval", vote(voter_a), version=4)
        # An approved vote of voter_b still waiting in the command inbox.
        async with execution_admin_session() as session:
            await session.execute(
                text(
                    "INSERT INTO execution_command_inbox (command_id, command_type, "
                    "command_schema_version, stream_type, stream_id, owner_user_id, "
                    "correlation_id, issued_at, payload) VALUES (:id, 'DecideApproval', 4, "
                    "'run', :run, :owner, :run_uuid, now(), CAST(:payload AS jsonb))"
                ),
                {
                    "id": uuid4(),
                    "run": str(run_id),
                    "run_uuid": run_id,
                    "owner": owner,
                    "payload": json.dumps(vote(voter_b)),
                },
            )
            await session.execute(
                text("UPDATE users SET global_role='auditor' WHERE id=:id"), {"id": voter_a}
            )
            await session.commit()
        # Nothing was projected: the read comes from the stream and the inbox.
        assert await read() == (
            QuorumVoter(user_id=voter_a, global_role="auditor", status="active"),
            QuorumVoter(user_id=voter_b, global_role="user", status="active"),
        )
        # Another workspace sees nothing.
        async with api_sessions() as session:
            other = OwnerScope.personal(f"{owner}-other")
            await configure_session_authorization(
                session,
                AuthorizationContext.for_principal(Principal(user_id=other.user_id), scope=other),
            )
            assert (
                await DBExecutionUsageRepository(session).approval_quorum(
                    other, run_id, approval_id
                )
                == ()
            )

        # A second vote that revokes nobody completes the quorum, unprojected.
        result = await send("DecideApproval", vote(voter_c), version=4)
        async with execution_admin_session() as session:
            types = (
                await session.scalars(
                    text(
                        "SELECT event_type FROM execution_events WHERE stream_id=:run "
                        "ORDER BY stream_version"
                    ),
                    {"run": str(run_id)},
                )
            ).all()
            projected = await session.scalar(
                text("SELECT count(*) FROM execution_approval_projection WHERE run_id=:run"),
                {"run": run_id},
            )
        assert result.status == "accepted"
        assert types[-3:] == ["ApprovalQuorumProgress", "ApprovalDecided", "RunResumed"]
        assert projected == 0
    finally:
        async with execution_admin_session() as session:
            await session.execute(
                text("DELETE FROM execution_command_inbox WHERE stream_id=:run"),
                {"run": str(run_id)},
            )
            await session.commit()
        await _cleanup([owner, voter_a, voter_b, voter_c])
        await engine.dispose()
        await api_engine.dispose()


def test_settled_t2_shows_no_quorum_progress():
    from app.application.ports.queries import ApprovalInboxEntry
    from app.application.services.execution_view_service import _approval_view

    decided = ApprovalInboxEntry(
        approval_id=UUID(int=1),
        run_id=UUID(int=2),
        source_entity_type="session",
        source_entity_id="s",
        approval_kind="tool_effect",
        subject_activity_id=UUID(int=3),
        subject_label="rollback",
        risk_summary="r",
        status="approved",
        decision="approved",
        decided_by_user_id="admin-b",
        requested_at=datetime(2026, 12, 1, tzinfo=UTC),
        decided_at=datetime(2026, 12, 1, tzinfo=UTC),
        tier="T2",
        quorum_required=2,
        quorum_approvers=("admin-a",),
    )
    assert _quorum_progress(decided) is None
    pending = ApprovalInboxEntry(
        **{**decided.__dict__, "status": "pending", "decision": None, "decided_at": None}
    )
    assert _quorum_progress(pending).model_dump() == {"approvals": 1, "required": 2}

    # View: the last progress fact stays in the journal, but a settled
    # approval does not show it.
    run = _quorum_run()
    progress = {
        **_patches(run, "ApprovalRequested")[0],
        **_patches(run, "ApprovalQuorumProgress")[0],
    }
    waiting = _approval_view(str(_approval_id(0)), progress)
    assert waiting.quorum_progress is not None
    settled = _approval_view(str(_approval_id(0)), {**progress, "status": "decided"})
    assert (settled.status, settled.quorum_progress) == ("decided", None)
