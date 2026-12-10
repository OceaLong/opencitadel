"""Real PostgreSQL: the evidence ``execution/`` source never crosses owner scopes.

Rows of a team-A Run are seeded next to forged team-B rows that reuse the same
run id (public feed, captured content). Read through the API role and RLS:

- an auditor exporting the team-A session sees only team-A rows, and the
  package built from them carries no team-B marker;
- a team-B member asking for the team-A Run under the team-A scope gets
  nothing (RLS), so a wrong scope can never leak another workspace.
"""

import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.application.services.evidence_service import EvidenceService
from app.domain.execution.run import RunState
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import OwnerScope, Principal
from app.domain.models.session import Session, SessionStatus
from app.domain.models.team import TeamRole
from app.domain.models.user import GlobalRole
from app.infrastructure.execution.models import (
    ExecutionActivityProjectionORM,
    ExecutionApprovalProjectionORM,
    ExecutionPublicEventORM,
    ExecutionRunProjectionORM,
)
from app.infrastructure.execution.postgres_execution_evidence import (
    PostgresExecutionEvidenceSource,
)
from core.config import load_deployment_settings
from tests.app.application.services.test_evidence_service import (
    _Artifacts,
    _AuditService,
    _Governance,
    _profile,
    _Uow,
)
from tests.app.application_test_support import (
    EmptyEvidenceSessionQuery,
    FakeReportRenderer,
    FixedEvidenceSigner,
)
from tests.app.execution_test_support import (
    authenticated_session_factory,
    execution_admin_session,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("_db_schema")]

NOW = datetime(2026, 12, 3, tzinfo=UTC)


def _run_row(run_id, team_id):
    state = RunState(run_id=run_id).model_dump(mode="json")
    return ExecutionRunProjectionORM(
        run_id=run_id,
        family="agent",
        source_entity_type="session",
        source_entity_id="evidence-pg",
        execution_policy_revision_id=uuid4(),
        execution_policy_digest="sha256:" + "0" * 64,
        status="completed",
        correlation_id=uuid4(),
        stream_version=3,
        last_event_position=3,
        state=state,
        state_hash="0" * 64,
        last_event_hash="0" * 64,
        owner_user_id=None,
        team_id=team_id,
        created_at=NOW,
        updated_at=NOW,
    )


def _event_row(run_id, team_id, *, position, marker):
    return ExecutionPublicEventORM(
        position=position,
        event_id=uuid4(),
        run_id=run_id,
        source_entity_type="session",
        source_entity_id="evidence-pg",
        stream_type="run",
        stream_id=str(run_id),
        stream_version=position % 1000,
        event_type="session_status",
        payload={"status": "running", "reason": marker, "message": "free text " + marker},
        owner_user_id=None,
        team_id=team_id,
        occurred_at=NOW,
    )


async def _insert_content(session, *, run_id, activity_id, team_id, body):
    content_id = uuid4()
    await session.execute(
        text(
            "INSERT INTO execution_public_content(content_id, command_id, run_id, activity_id, "
            "generation, claim_generation, phase, body, content_digest, byte_length, redacted, "
            "team_id, created_by) VALUES (:id, :command, :run, :activity, 0, 1, 'output', "
            ":body, :digest, :length, false, :team, 'evidence-test')"
        ),
        {
            "id": content_id,
            "command": uuid4(),
            "run": run_id,
            "activity": activity_id,
            "body": body,
            "digest": hashlib.sha256(body.encode()).hexdigest(),
            "length": len(body.encode()),
            "team": team_id,
        },
    )
    return content_id


async def test_evidence_source_is_bound_to_run_scope_and_rls():
    suffix = uuid4().hex[:12]
    team_a, team_b = f"ev-team-a-{suffix}", f"ev-team-b-{suffix}"
    run_a, activity_a = uuid4(), uuid4()
    marker_a, marker_b = f"marker-a-{suffix}", f"marker-b-{suffix}"
    settings = load_deployment_settings()
    engine = create_async_engine(settings.sqlalchemy_database_uri)
    sessions = authenticated_session_factory(
        engine, signing_secret=settings.database_authorization_signing_secret
    )
    auditor = AuthorizationContext.for_principal(
        Principal(user_id=f"auditor-{suffix}", global_role=GlobalRole.AUDITOR)
    )
    member_b = AuthorizationContext.for_principal(
        Principal(user_id=f"member-b-{suffix}", team_roles={team_b: TeamRole.MEMBER}),
        scope=OwnerScope.team(f"member-b-{suffix}", team_b),
    )
    scope_a = OwnerScope.team("evidence-auditor", team_a)
    try:
        async with execution_admin_session() as session:
            session.add(_run_row(run_a, team_a))
            session.add(_event_row(run_a, team_a, position=10**15 + 1, marker=marker_a))
            # Forged: another workspace's feed row naming the same run id.
            session.add(_event_row(run_a, team_b, position=10**15 + 2, marker=marker_b))
            session.add(
                ExecutionActivityProjectionORM(
                    activity_id=activity_a,
                    run_id=run_a,
                    activity_type="model.call",
                    status="succeeded",
                    attempt=1,
                    generation=0,
                    owner_user_id=None,
                    team_id=team_a,
                    stream_version=2,
                    last_event_position=2,
                    state={"status": "succeeded"},
                    state_hash="0" * 64,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
            session.add(
                ExecutionApprovalProjectionORM(
                    approval_id=uuid4(),
                    run_id=run_a,
                    source_entity_type="session",
                    source_entity_id="evidence-pg",
                    approval_kind="tool_effect",
                    subject_activity_id=activity_a,
                    invocation_id=uuid4(),
                    subject_label="shell_execute",
                    risk_summary="risk " + marker_a,
                    status="approved",
                    decision="approved",
                    decided_at=NOW,
                    decision_event_position=2,
                    feedback="",
                    owner_user_id=None,
                    team_id=team_a,
                    request_event_position=1,
                    requested_at=NOW,
                    tier="T1",
                    matched_policy_ids=["baseline.t1"],
                )
            )
            await session.flush()
            content_a = await _insert_content(
                session,
                run_id=run_a,
                activity_id=activity_a,
                team_id=team_a,
                body=json.dumps({"text": "answer " + marker_a}),
            )
            await _insert_content(
                session,
                run_id=run_a,
                activity_id=activity_a,
                team_id=team_b,
                body=json.dumps({"text": "answer " + marker_b}),
            )
            await session.commit()

        source = PostgresExecutionEvidenceSource(session_factory=sessions, authorization=auditor)
        records = await source.run_records(run_id=str(run_a), owner_scope=scope_a)
        assert records.state is not None
        assert [row["activity_id"] for row in records.activities] == [str(activity_a)]
        assert [row["matched_policy_ids"] for row in records.approvals] == [["baseline.t1"]]
        assert [ref.content_id for ref in records.content_refs] == [str(content_a)]
        events = await source.public_events(run_id=str(run_a), owner_scope=scope_a, limit=10)
        assert [event["payload"]["reason"] for event in events] == [marker_a]
        assert marker_a in (
            await source.content_body(ref=records.content_refs[0], owner_scope=scope_a)
        )
        # The same ref read under another scope is not served.
        assert (
            await source.content_body(
                ref=records.content_refs[0], owner_scope=OwnerScope.team("x", team_b)
            )
            is None
        )

        # A team-B member cannot read team A's Run even when naming its scope.
        intruder = PostgresExecutionEvidenceSource(session_factory=sessions, authorization=member_b)
        denied = await intruder.run_records(run_id=str(run_a), owner_scope=scope_a)
        assert denied.state is None
        assert denied.content_refs == ()
        assert await intruder.public_events(run_id=str(run_a), owner_scope=scope_a, limit=10) == ()
        assert await intruder.content_body(ref=records.content_refs[0], owner_scope=scope_a) is None

        # The package built from the real source carries no team-B row.
        profile = _profile()
        profile["runs"][0]["run_id"] = str(run_a)
        session_row = Session(
            id="session-1", title="pg", team_id=team_a, status=SessionStatus.COMPLETED
        )
        evidence = EvidenceService(
            lambda: _Uow(session_row),
            _AuditService(),
            _Artifacts(),
            _Governance(profile),
            FakeReportRenderer(None),
            FixedEvidenceSigner(),
            EmptyEvidenceSessionQuery(),
            execution_source=source,
        )
        package = await evidence.build_session_evidence_package(
            "session-1", scope_a, include_content=True
        )
        with zipfile.ZipFile(io.BytesIO(package)) as archive:
            names = archive.namelist()
            blobs = {name: archive.read(name) for name in names}
        assert f"execution/runs/{run_a}/events.json" in names
        assert [name for name in names if name.startswith("execution/content/")] == [
            f"execution/content/{records.content_refs[0].content_digest}.json"
        ]
        assert any(marker_a.encode() in data for data in blobs.values())
        for name, data in blobs.items():
            assert marker_b.encode() not in data, name
    finally:
        await engine.dispose()
        async with execution_admin_session() as session:
            # Captured content is immutable (trigger); its rows carry this
            # test's unique team ids and stay behind harmlessly.
            for table in (
                "execution_public_events",
                "execution_approval_projection",
                "execution_activity_projection",
                "execution_run_projection",
            ):
                await session.execute(
                    text(f"DELETE FROM {table} WHERE team_id IN (:a, :b)"),
                    {"a": team_a, "b": team_b},
                )
            await session.commit()
