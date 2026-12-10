"""P4-05 on real PostgreSQL: signed run-grant envelope, RLS grant check, send=0.

* The envelope (``app.run_grant_envelope`` / ``app.run_grant_signature``) lets a
  transaction write execution root tables only while the Run's grant is valid;
  a tampered, forged, rebound, expired or revoked envelope is refused by RLS.
* ``PostgresRunGrantGuard`` holds the grant row ``FOR SHARE`` from before the
  send preflight until the send returns: a revocation commits before the
  guard (nothing is sent) or waits until the send has returned -- never in
  between (the window after the preflight commit is closed).
* Delegated admission reads the parent grant under the same lock in the
  admission transaction: a revocation after the delegate gate admits no child.
"""

from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.application.ports.run_principals import RunGrantBusyError
from app.domain.execution.principal import DelegatedGrant, RunPrincipal, grant_id_for
from app.domain.models.authorization import AuthorizationContext
from app.infrastructure.execution.postgres_run_principals import PostgresRunPrincipalStore
from app.infrastructure.security.db_authorization import configure_session_authorization
from app.infrastructure.security.run_grant_authorization import (
    PostgresRunGrantGuard,
    bind_run_grant,
    configure_run_grant_authorization,
)
from core.config import load_deployment_settings
from tests.app.execution_test_support import (
    authenticated_session_factory,
    execution_admin_session,
    execution_kernel_database_uri,
)

SYSTEM = AuthorizationContext.system("p4-16-test")


@pytest.fixture
async def db():
    settings = load_deployment_settings()
    secret = settings.database_authorization_signing_secret
    engine = create_async_engine(execution_kernel_database_uri())
    api_engine = create_async_engine(settings.sqlalchemy_database_uri)
    seeded: list[SimpleNamespace] = []
    try:
        yield SimpleNamespace(
            kernel=authenticated_session_factory(engine, signing_secret=secret),
            api=authenticated_session_factory(api_engine, signing_secret=secret),
            secret=secret,
            seeded=seeded,
        )
    finally:
        async with execution_admin_session() as session:
            for item in seeded:
                await session.execute(
                    text("DELETE FROM execution_delegated_grants WHERE run_id = ANY(:runs)"),
                    {"runs": item.runs},
                )
                await session.execute(
                    text("DELETE FROM execution_run_principals WHERE run_id = ANY(:runs)"),
                    {"runs": item.runs},
                )
                if item.team_id:
                    await session.execute(
                        text("DELETE FROM team_members WHERE team_id = :t"), {"t": item.team_id}
                    )
                    await session.execute(
                        text("DELETE FROM teams WHERE id = :t"), {"t": item.team_id}
                    )
                await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": item.user})
            await session.commit()
        await engine.dispose()
        await api_engine.dispose()


def _grant(run_id: UUID, requester: str, *, expires_in=timedelta(hours=1)) -> DelegatedGrant:
    return DelegatedGrant(
        grant_id=grant_id_for(run_id),
        run_id=run_id,
        tools=("*",),
        integrations=("*",),
        kb_versions=("*",),
        expires_at=datetime.now(UTC).replace(microsecond=0) + expires_in,
        issuer=requester,
    )


async def _seed(db, run_id: UUID, *, team: bool = False) -> SimpleNamespace:
    """An active requester (and its team), the Run's principal and grant."""
    user = "p4-16-" + uuid4().hex
    team_id = "p4-16-team-" + uuid4().hex if team else None
    grant = _grant(run_id, user)
    async with execution_admin_session() as session:
        await session.execute(
            text("DELETE FROM execution_delegated_grants WHERE run_id = :r"), {"r": run_id}
        )
        await session.execute(
            text("DELETE FROM execution_run_principals WHERE run_id = :r"), {"r": run_id}
        )
        await session.execute(
            text("INSERT INTO users (id, email, username) VALUES (:id, :email, :id)"),
            {"id": user, "email": f"{user}@test.local"},
        )
        if team_id:
            await session.execute(
                text("INSERT INTO teams (id, name) VALUES (:id, :id)"), {"id": team_id}
            )
            await session.execute(
                text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'member')"),
                {"t": team_id, "u": user},
            )
        await PostgresRunPrincipalStore(session).create(
            RunPrincipal(
                run_id=run_id,
                requester_user_id=user,
                team_id=team_id,
                purpose="production",
                definition_pin_digest="unpinned",
            ),
            grant,
        )
        await session.commit()
    seeded = SimpleNamespace(user=user, team_id=team_id, grant=grant, runs=[run_id])
    db.seeded.append(seeded)
    return seeded


@asynccontextmanager
async def _kernel(db):
    async with db.kernel() as session:
        await configure_session_authorization(session, SYSTEM)
        yield session


async def _revoke(db, run_id: UUID) -> bool:
    """The revocation path (exclusive lock, update, commit) as the kernel."""
    async with _kernel(db) as session:
        store = PostgresRunPrincipalStore(session)
        grant = await store.grant_for(run_id, for_update=True)
        revoked = grant is not None and await store.revoke(grant.grant_id, "requested_by_user")
        await session.commit()
        return revoked


async def _write_principal(session, owner: str) -> UUID:
    """One execution-root write (a principal row of an unrelated Run)."""
    run_id = uuid4()
    await session.execute(
        text(
            "INSERT INTO execution_run_principals (run_id, principal_id, requester_user_id,"
            " purpose, definition_pin_digest, depth, external_ids, created_at, owner_user_id)"
            " VALUES (:run, :principal, :owner, 'production', 'unpinned', 0, '{}'::jsonb,"
            " now(), :owner)"
        ),
        {"run": run_id, "principal": f"agent:{run_id}", "owner": owner},
    )
    return run_id


async def _denied(session, owner: str) -> None:
    with pytest.raises(DBAPIError, match="row-level security"):
        await _write_principal(session, owner)


async def _signature(session) -> str:
    return await session.scalar(text("SELECT current_setting('app.auth_signature', true)"))


@pytest.mark.usefixtures("postgres_integration")
async def test_valid_envelope_allows_kernel_write_and_tampered_denies(db):
    run_id = uuid4()
    row = await _seed(db, run_id)
    later = datetime.now(UTC) + timedelta(minutes=5)

    # No envelope (projector, reconciler, maintenance, admission): unchanged.
    async with _kernel(db) as session:
        await _write_principal(session, row.user)
        await session.rollback()
    # A valid envelope: the kernel writes.
    async with _kernel(db) as session:
        assert await bind_run_grant(session, run_id, signing_secret=db.secret)
        await _write_principal(session, row.user)
        await session.rollback()

    async def bound(session, **changes):
        values = {
            "run_id": run_id,
            "grant_digest": row.grant.digest,
            "expires_at": later,
            "authorization_signature": await _signature(session),
            "signing_secret": db.secret,
        }
        await configure_run_grant_authorization(session, **{**values, **changes})

    tamperings = {
        # Envelope bytes changed after signing (expiry pushed out).
        "envelope": lambda s: s.execute(
            text(
                "SELECT set_config('app.run_grant_envelope', replace(current_setting("
                "'app.run_grant_envelope'), :old, :new), true)"
            ),
            {"old": '"expires":', "new": '"expires":9'},
        ),
        "signature": lambda s: s.execute(
            text("SELECT set_config('app.run_grant_signature', repeat('f', 64), true)")
        ),
        # The envelope names another Run / digest than the transaction claims.
        "run_id": lambda s: s.execute(
            text("SELECT set_config('app.run_id', :other, true)"), {"other": str(uuid4())}
        ),
        "grant_digest": lambda s: s.execute(
            text("SELECT set_config('app.grant_digest', repeat('0', 64), true)")
        ),
    }
    for name, tamper in tamperings.items():
        async with _kernel(db) as session:
            await bound(session)
            await tamper(session)
            await _denied(session, row.user)
        assert name
    # Signed with another secret, bound to other claims, expired, wrong digest.
    for changes in (
        {"signing_secret": "another-secret"},
        {"authorization_signature": "0" * 64},
        {"expires_at": datetime.now(UTC) - timedelta(seconds=1)},
        {"grant_digest": "0" * 64},
    ):
        async with _kernel(db) as session:
            await bound(session, **changes)
            await _denied(session, row.user)

    # A revoked grant: a still-bound envelope can no longer write, and the
    # grant can no longer be bound.
    assert await _revoke(db, run_id)
    async with _kernel(db) as session:
        await bound(session)
        await _denied(session, row.user)
    async with _kernel(db) as session:
        with pytest.raises(PermissionError, match="run_grant_revoked"):
            await bind_run_grant(session, run_id, signing_secret=db.secret)


@pytest.mark.usefixtures("postgres_integration")
async def test_requester_removed_from_team_invalidates_the_grant(db):
    run_id = uuid4()
    row = await _seed(db, run_id, team=True)
    async with _kernel(db) as session:
        assert await bind_run_grant(session, run_id, signing_secret=db.secret)
        await session.rollback()
    async with execution_admin_session() as session:
        await session.execute(
            text("DELETE FROM team_members WHERE team_id = :t AND user_id = :u"),
            {"t": row.team_id, "u": row.user},
        )
        await session.commit()
    async with _kernel(db) as session:
        with pytest.raises(PermissionError, match="run_grant_invalid"):
            await bind_run_grant(session, run_id, signing_secret=db.secret)


def _read(path: str) -> str:
    return Path(path).read_text()


@pytest.mark.usefixtures("postgres_integration")
async def test_existing_seven_tuple_function_unchanged(db):
    """``opencitadel_authorization_valid()`` is byte-for-byte the 0001 body and
    the signed claim tuple still has exactly its seven claims."""
    from app.infrastructure.security import db_authorization

    source = _read("alembic/versions/0001greenfield_initial.py")
    frozen = re.search(
        r"CREATE FUNCTION opencitadel_authorization_valid\(\).*?AS \$\$(.*?)\$\$", source, re.DOTALL
    ).group(1)
    async with _kernel(db) as session:
        live = await session.scalar(
            text(
                "SELECT prosrc FROM pg_proc WHERE proname = 'opencitadel_authorization_valid'"
                " AND pronamespace = 'public'::regnamespace"
            )
        )
    assert " ".join(live.split()) == " ".join(frozen.split())
    claims = re.findall(r"set_config\('(app\.[a-z_]+)'", str(db_authorization._AUTHORIZATION_SQL))
    assert claims == [
        "app.auth_mode",
        "app.user_id",
        "app.team_id",
        "app.is_admin",
        "app.request_id",
        "app.system_actor",
        "app.is_auditor",
        "app.auth_signature",
    ]


def test_only_the_run_grant_module_sets_the_envelope():
    """The RLS escape (empty envelope) is no code path's choice: no other module
    sets or clears the run-grant GUCs."""
    root = Path("app")
    writers = {
        str(path)
        for path in root.rglob("*.py")
        if "app.run_grant_envelope" in path.read_text()
        or "app.run_grant_signature" in path.read_text()
    }
    assert writers == {"app/infrastructure/security/run_grant_authorization.py"}


# --- send path: tool.call through the catalog with the database guard -------


async def _governed_send(db, *, run_id, pack=None, effect=False):
    """A frozen, approved call of ``run_id`` and a sender through tool.call."""
    from app.application.execution.activities.tool_call import ToolCallActivityHandler
    from tests.app.application.execution.test_kill_switch import governed
    from tests.app.application.execution.test_policy_evaluation import (
        _kb_pack,
        _plan,
        _shell_pack,
        _tool_request,
    )
    from tests.runtime_policy_support import MutablePolicyReader

    pack = pack or (_shell_pack() if effect else _kb_pack())
    arguments = {"path_prefix": "ls"} if effect else {"query": "q"}
    setup = await governed(pack, arguments, operations=MutablePolicyReader())
    assert setup.context.run.run_id == run_id
    _, _, payload = _plan(setup)
    setup.catalog._run_grants = PostgresRunGrantGuard(
        db.kernel, authorization=SYSTEM, signing_secret=db.secret
    )

    class _Journal:
        """EffectOperationService ordering: preflight transaction, then send."""

        async def recover(self, spec, context):
            return None

        async def invoke(self, spec, context, send, *, preflight=None):
            async with setup.catalog._uow_factory() as uow:
                await preflight(uow)
            return SimpleNamespace(state="applied", result=await send())

    async def send():
        # The preflight's transaction binds the envelope on a real session.
        async with _kernel(db) as session, setup.catalog._uow_factory() as uow:
            uow.execution_usage.session = session
            handler = ToolCallActivityHandler(
                objects=setup.objects,
                tools=setup.catalog,
                effects=_Journal() if effect else None,
            )
            try:
                return await handler.execute(_tool_request(setup, payload), setup.context)
            finally:
                await session.rollback()

    return pack, send


def _run_id():
    from tests.app.application.execution.test_kill_switch import context_for

    return context_for().run.run_id


def _not_sent(outcome) -> None:
    assert (outcome.status, outcome.failure_code) == ("failed", "TOOL_AUTHORIZATION_CHANGED")
    assert outcome.public_data["status"] == "not_sent"
    assert outcome.public_data["contract_drift"]["reason"] == "authorization_changed"


@pytest.mark.usefixtures("postgres_integration")
async def test_requester_removed_from_team_revokes_grant_send_zero(db):  # P4-A11
    run_id = _run_id()
    row = await _seed(db, run_id, team=True)
    pack, send = await _governed_send(db, run_id=run_id)
    # Control: approved and sent while the requester is a member.
    first = await send()
    assert first.status == "succeeded"
    assert len(pack.sends) == 1
    # Approved, not yet sent: the requester leaves the team. The app-side
    # authority double still says "unchanged"; the database refuses the grant.
    async with execution_admin_session() as session:
        await session.execute(
            text("DELETE FROM team_members WHERE team_id = :t AND user_id = :u"),
            {"t": row.team_id, "u": row.user},
        )
        await session.commit()
    _not_sent(await send())
    assert len(pack.sends) == 1


@pytest.mark.usefixtures("postgres_integration")
@pytest.mark.parametrize("effect", [False, True], ids=["non_effect", "effect"])
async def test_revoked_before_send_sends_nothing(db, effect):
    run_id = _run_id()
    await _seed(db, run_id)
    pack, send = await _governed_send(db, run_id=run_id, effect=effect)
    assert await _revoke(db, run_id)
    _not_sent(await send())
    assert pack.sends == []


@pytest.mark.usefixtures("postgres_integration")
@pytest.mark.parametrize("effect", [False, True], ids=["non_effect", "effect"])
async def test_revocation_after_preflight_commit_waits_for_the_send(db, effect):
    """Window (a): a revocation issued after the preflight committed, before
    the send, cannot commit until the send has returned; later sends are 0."""
    run_id = _run_id()
    await _seed(db, run_id)
    pack, send = await _governed_send(db, run_id=run_id, effect=effect)
    order: list[str] = []
    revocation: list[asyncio.Task] = []
    original = pack.invoke

    async def invoke(name, **arguments):
        # The preflight transaction has committed; the send has not started.
        task = asyncio.create_task(_revoke(db, run_id))
        task.add_done_callback(lambda _: order.append("revoked"))
        revocation.append(task)
        await asyncio.sleep(0.5)
        assert not task.done()  # blocked on the guard's shared lock
        order.append("sent")
        return await original(name, **arguments)

    pack.invoke = invoke
    outcome = await send()
    assert outcome.status == "succeeded"
    assert await asyncio.wait_for(revocation[0], 10)
    assert order == ["sent", "revoked"]
    assert len(pack.sends) == 1
    pack.invoke = original
    _not_sent(await send())
    assert len(pack.sends) == 1


@pytest.mark.usefixtures("postgres_integration")
async def test_revocation_gives_up_while_a_send_holds_the_grant(db):
    run_id = _run_id()
    await _seed(db, run_id)
    pack, send = await _governed_send(db, run_id=run_id)
    original = pack.invoke
    errors: list[BaseException] = []

    async def invoke(name, **arguments):
        try:
            await _revoke(db, run_id)
        except RunGrantBusyError as error:
            errors.append(error)
        return await original(name, **arguments)

    pack.invoke = invoke
    assert (await send()).status == "succeeded"
    assert [str(error) for error in errors] == ["run_grant_send_in_flight"]
    # Nothing was revoked; the next revocation (no send in flight) succeeds.
    assert await _revoke(db, run_id)


# --- window (b): delegate gate -> child admission --------------------------


async def _admit_child(db, session, parent_id: UUID, child_id: UUID, owner: str):
    from app.application.execution.run_grants import issue_run_grant
    from app.domain.execution.run import RunFamily
    from app.domain.models.scope import OwnerScope
    from tests.app.application.execution.test_kill_switch import context_for

    return await issue_run_grant(
        PostgresRunPrincipalStore(session),
        work=SimpleNamespace(),
        run_id=child_id,
        family=RunFamily.AGENT,
        owner_scope=OwnerScope.personal(owner),
        purpose="production",
        pin=None,
        private_input={},
        workflow={},
        policy_snapshot=context_for().run.policy_snapshot,
        parent_run_id=parent_id,
        delegated=True,
        now=datetime.now(UTC),
    )


async def _child_rows(child_id: UUID) -> int:
    async with execution_admin_session() as session:
        return await session.scalar(
            text("SELECT count(*) FROM execution_delegated_grants WHERE run_id = :r"),
            {"r": child_id},
        )


@pytest.mark.usefixtures("postgres_integration")
async def test_parent_revoked_between_gate_and_admission_admits_no_child(db):
    parent_id, child_id = uuid4(), uuid4()
    row = await _seed(db, parent_id)
    row.runs.append(child_id)
    # The delegate gate passed (its own transaction committed); then the
    # parent's grant is revoked before the child's admission transaction.
    assert await _revoke(db, parent_id)
    async with _kernel(db) as session:
        with pytest.raises(PermissionError, match="PARENT_GRANT_REVOKED"):
            await _admit_child(db, session, parent_id, child_id, row.user)
        await session.rollback()
    assert await _child_rows(child_id) == 0


@pytest.mark.usefixtures("postgres_integration")
async def test_child_admission_and_parent_revocation_serialise(db):
    """The admission transaction holds the parent grant (shared) until it
    commits: a concurrent revocation is ordered strictly after the child."""
    parent_id, child_id = uuid4(), uuid4()
    row = await _seed(db, parent_id)
    row.runs.append(child_id)
    async with _kernel(db) as session:
        await _admit_child(db, session, parent_id, child_id, row.user)
        revocation = asyncio.create_task(_revoke(db, parent_id))
        await asyncio.sleep(0.5)
        assert not revocation.done()
        await session.commit()
    assert await asyncio.wait_for(revocation, 10)
    assert await _child_rows(child_id) == 1


# --- fix round 2: requester rows held across the send (I1), pooled GUCs,
# cross-team revocation through the route (M7) ------------------------------


async def _remove_member(db, team_id: str, user: str) -> None:
    """The team-removal write path (``DBTeamRepository.remove_member``)."""
    from app.infrastructure.repositories.db_team_repository import DBTeamRepository

    async with db.api() as session:
        await configure_session_authorization(session, AuthorizationContext.system("team"))
        await DBTeamRepository(db_session=session).remove_member(team_id, user)
        await session.commit()


@pytest.mark.usefixtures("postgres_integration")
@pytest.mark.parametrize("effect", [False, True], ids=["non_effect", "effect"])
async def test_requester_removed_after_preflight_commit_waits_then_send_zero(db, effect):
    """I1: a team removal issued after the preflight committed cannot land
    before the send (it waits on the guard's lock on the membership row); once
    it lands, the next approved call sends nothing. The refusal comes from the
    database guard: the app-side authority double never refuses."""
    run_id = _run_id()
    row = await _seed(db, run_id, team=True)
    pack, send = await _governed_send(db, run_id=run_id, effect=effect)
    order: list[str] = []
    removal: list[asyncio.Task] = []
    original = pack.invoke

    async def invoke(name, **arguments):
        task = asyncio.create_task(_remove_member(db, row.team_id, row.user))
        task.add_done_callback(lambda _: order.append("removed"))
        removal.append(task)
        await asyncio.sleep(0.5)
        assert not task.done()  # blocked on the guard's FOR SHARE
        order.append("sent")
        return await original(name, **arguments)

    pack.invoke = invoke
    assert (await send()).status == "succeeded"
    await asyncio.wait_for(removal[0], 10)
    assert order == ["sent", "removed"]
    pack.invoke = original
    _not_sent(await send())
    assert len(pack.sends) == 1


@pytest.mark.usefixtures("postgres_integration")
async def test_team_removal_is_bounded_while_a_send_holds_the_member(db):
    from app.domain.errors import ConflictError

    run_id = _run_id()
    row = await _seed(db, run_id, team=True)
    pack, send = await _governed_send(db, run_id=run_id)
    original = pack.invoke
    errors: list[BaseException] = []

    async def invoke(name, **arguments):
        try:
            await _remove_member(db, row.team_id, row.user)
        except ConflictError as error:
            errors.append(error)
        return await original(name, **arguments)

    pack.invoke = invoke
    assert (await send()).status == "succeeded"
    assert len(errors) == 1  # 409-style, after the bounded wait; not hung
    async with execution_admin_session() as session:
        assert (
            await session.scalar(
                text("SELECT count(*) FROM team_members WHERE team_id = :t AND user_id = :u"),
                {"t": row.team_id, "u": row.user},
            )
            == 1
        )


@pytest.mark.usefixtures("postgres_integration")
@pytest.mark.parametrize("end", ["commit", "rollback"])
async def test_envelope_gucs_do_not_survive_on_a_pooled_connection(db, end):
    settings = load_deployment_settings()
    engine = create_async_engine(execution_kernel_database_uri(), pool_size=1, max_overflow=0)
    sessions = authenticated_session_factory(
        engine, signing_secret=settings.database_authorization_signing_secret
    )
    run_id = uuid4()
    await _seed(db, run_id)
    names = ("app.run_id", "app.grant_digest", "app.run_grant_envelope", "app.run_grant_signature")
    try:
        async with sessions() as session:
            await configure_session_authorization(session, SYSTEM)
            assert await bind_run_grant(session, run_id, signing_secret=db.secret)
            first = await session.scalar(text("SELECT pg_backend_pid()"))
            await getattr(session, end)()
        async with sessions() as session:
            assert await session.scalar(text("SELECT pg_backend_pid()")) == first
            for name in names:
                value = await session.scalar(
                    text("SELECT current_setting(:name, true)"), {"name": name}
                )
                assert value in (None, "")
    finally:
        await engine.dispose()


@pytest.mark.usefixtures("postgres_integration")
async def test_revoke_route_is_scoped_to_the_runs_workspace(db):
    """M7: through the route and RLS: another team's Run is 404, a plain
    member of the Run's team is 403, the requester revokes."""
    from httpx import ASGITransport, AsyncClient

    from app.application.services.agent_service import AgentService
    from app.domain.models.scope import OwnerScope, Principal, WorkspaceContext
    from app.domain.models.team import TeamRole
    from app.infrastructure.repositories.db_team_repository import DBTeamRepository
    from app.interfaces.auth_dependencies import get_current_principal, get_workspace_context
    from app.interfaces.endpoints.execution_view_routes import router
    from app.interfaces.errors.exception_handlers import register_exception_handlers
    from app.interfaces.service_dependencies import get_agent_service
    from tests.app.application.execution.test_admission_grants import _Commands

    run_id = uuid4()
    row = await _seed(db, run_id, team=True)
    outsider, member = "p4-16-" + uuid4().hex, "p4-16-" + uuid4().hex
    other_team = "p4-16-team-" + uuid4().hex
    async with execution_admin_session() as session:
        for user in (outsider, member):
            await session.execute(
                text("INSERT INTO users (id, email, username) VALUES (:id, :email, :id)"),
                {"id": user, "email": f"{user}@test.local"},
            )
        await session.execute(
            text("INSERT INTO teams (id, name) VALUES (:id, :id)"), {"id": other_team}
        )
        await session.execute(
            text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"),
            {"t": other_team, "u": outsider},
        )
        await session.execute(
            text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'member')"),
            {"t": row.team_id, "u": member},
        )
        await session.commit()
    db.seeded.append(SimpleNamespace(user=outsider, team_id=other_team, runs=[]))
    db.seeded.append(SimpleNamespace(user=member, team_id=None, runs=[]))

    async def call(user: str, team_id: str, role: str):
        principal = Principal(user_id=user, team_roles={team_id: TeamRole(role)})
        scope = OwnerScope.team(user, team_id)
        context = AuthorizationContext.for_principal(principal, scope=scope)

        class _Uow:
            async def __aenter__(self):
                self.session = db.api()
                await configure_session_authorization(self.session, context)
                self.team = DBTeamRepository(db_session=self.session)
                self.execution_commands = object()
                return self

            async def __aexit__(self, *_exc):
                await self.session.close()
                return False

            async def commit(self):
                await self.session.commit()

        service = AgentService(
            uow_factory=_Uow,
            admission_service=None,
            command_ingress=_Commands([]),
            public_projection=None,
            run_projection=None,
            run_principals=lambda uow: PostgresRunPrincipalStore(uow.session),
        )
        app = FastAPI()
        app.include_router(router, prefix="/api")
        register_exception_handlers(app)
        app.dependency_overrides[get_current_principal] = lambda: principal
        app.dependency_overrides[get_workspace_context] = lambda: WorkspaceContext(
            principal=principal, scope=scope
        )
        app.dependency_overrides[get_agent_service] = lambda: service
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as http:
            return await http.post(f"/api/execution-runs/{run_id}/grant/revoke")

    assert (await call(outsider, other_team, "owner")).status_code == 404
    assert (await call(member, row.team_id, "member")).status_code == 403
    granted = await call(row.user, row.team_id, "member")
    assert granted.status_code == 200
    assert granted.json()["data"] == {"revoked": True}


# --- fix round 3: team deletion and user writes against a held send ---------


@pytest.mark.usefixtures("postgres_integration")
async def test_team_deletion_is_busy_not_hung_while_a_member_send_is_held(db):
    """N1: deleting the team takes its membership rows first (bounded): it
    fails as busy (409) while holding nothing, and the held send completes."""
    from app.domain.errors import ConflictError
    from app.infrastructure.repositories.db_team_repository import DBTeamRepository

    run_id = _run_id()
    row = await _seed(db, run_id, team=True)
    pack, send = await _governed_send(db, run_id=run_id)
    original = pack.invoke
    errors: list[BaseException] = []

    async def invoke(name, **arguments):
        async with db.api() as session:
            await configure_session_authorization(session, AuthorizationContext.system("team"))
            try:
                await DBTeamRepository(db_session=session).lock_members_against_sends(row.team_id)
            except ConflictError as error:
                errors.append(error)
        return await original(name, **arguments)

    pack.invoke = invoke
    assert (await send()).status == "succeeded"
    assert len(errors) == 1
    assert len(pack.sends) == 1
    # No send in flight: the same first statement of the deletion goes through.
    async with db.api() as session:
        await configure_session_authorization(session, AuthorizationContext.system("team"))
        await DBTeamRepository(db_session=session).lock_members_against_sends(row.team_id)
        await session.rollback()


@pytest.mark.usefixtures("postgres_integration")
async def test_password_reset_proceeds_and_user_deletion_is_bounded_during_a_send(db):
    """N2: the guard holds the requester's users row only FOR KEY SHARE: an
    (admin) password reset is not starved by the user's own sends, while
    deleting the user still waits and then fails as busy."""
    from app.domain.errors import ConflictError
    from app.infrastructure.repositories.db_user_repository import DBUserRepository

    run_id = _run_id()
    row = await _seed(db, run_id)
    pack, send = await _governed_send(db, run_id=run_id)
    original = pack.invoke
    outcome: dict[str, object] = {}

    async def invoke(name, **arguments):
        async with db.api() as session:
            await configure_session_authorization(session, AuthorizationContext.system("auth"))
            outcome["reset"] = await asyncio.wait_for(
                DBUserRepository(session).replace_password(
                    row.user, expected_hash=None, expected_version=0, password_hash="new-hash"
                ),
                3,
            )
            await session.commit()
        async with db.api() as session:
            await configure_session_authorization(session, AuthorizationContext.system("auth"))
            try:
                await DBUserRepository(session).delete_by_id(row.user)
            except ConflictError as error:
                outcome["delete"] = error
        return await original(name, **arguments)

    pack.invoke = invoke
    assert (await send()).status == "succeeded"
    assert outcome["reset"] is True
    assert isinstance(outcome["delete"], ConflictError)
    async with execution_admin_session() as session:
        assert (
            await session.scalar(
                text("SELECT password_hash FROM users WHERE id = :u"), {"u": row.user}
            )
            == "new-hash"
        )


# --- fix round 4: admin user deletion against a held send -------------------


@pytest.mark.usefixtures("postgres_integration")
@pytest.mark.parametrize("strategy", ["transfer_to_team", "anonymize", "cascade"])
async def test_admin_user_deletion_is_busy_not_hung_while_a_send_is_held(db, strategy):
    """The admin delete takes the user row first (bounded) for every strategy:
    during a held send of that user's Run it fails 409 before touching any of
    the user's resources (no app-level wait cycle with the send's preflight),
    and the send completes."""
    from httpx import ASGITransport, AsyncClient

    from app.infrastructure.repositories.db_uow import DBUnitOfWork
    from app.infrastructure.security.api_key_cipher import ApiKeyCipher
    from tests.app.interfaces.endpoints.test_admin_team_deletion_routes import _app

    run_id = _run_id()
    row = await _seed(db, run_id, team=True)
    skill = "p4-16-skill-" + uuid4().hex
    async with execution_admin_session() as session:
        # A personal skill the transfer strategy would move first.
        await session.execute(
            text(
                "INSERT INTO skills (id, name, slug, owner_user_id, visibility, enabled)"
                " VALUES (:id, :id, :id, :owner, 'private', true)"
            ),
            {"id": skill, "owner": row.user},
        )
        await session.commit()

    def uow_factory(authorization_context=None):
        return DBUnitOfWork(
            db.api,
            secret_cipher=ApiKeyCipher("p4-16-test"),
            audit_signing_key="p4-16-test",
            audit_signing_key_id="test",
            database_authorization_signing_secret=db.secret,
            authorization_context=authorization_context,
        )

    app = _app(uow_factory=uow_factory, audit_service=SimpleNamespace())
    pack, send = await _governed_send(db, run_id=run_id)
    original = pack.invoke
    statuses: list[int] = []

    async def invoke(name, **arguments):
        query = f"strategy={strategy}" + (
            f"&team_id={row.team_id}" if strategy == "transfer_to_team" else ""
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as http:
            response = await asyncio.wait_for(http.delete(f"/admin/users/{row.user}?{query}"), 15)
        statuses.append(response.status_code)
        return await original(name, **arguments)

    pack.invoke = invoke
    try:
        assert (await send()).status == "succeeded"
        assert statuses == [409]
        assert len(pack.sends) == 1
        async with execution_admin_session() as session:
            # Nothing of the user was touched.
            assert (
                await session.scalar(
                    text("SELECT owner_user_id FROM skills WHERE id = :id"), {"id": skill}
                )
                == row.user
            )
            assert (
                await session.scalar(
                    text("SELECT status FROM users WHERE id = :u"), {"u": row.user}
                )
                == "active"
            )
    finally:
        async with execution_admin_session() as session:
            await session.execute(text("DELETE FROM skills WHERE id = :id"), {"id": skill})
            await session.commit()


@pytest.mark.usefixtures("postgres_integration")
async def test_role_change_commits_and_removal_is_busy_during_a_held_send(db):
    """The guard holds the membership row FOR KEY SHARE: a role change (non-key
    UPDATE, behind the approver lock) commits during the send; removal (DELETE)
    still waits and fails 409."""
    from app.domain.errors import ConflictError
    from app.domain.models.team import TeamRole
    from app.infrastructure.repositories.db_team_repository import DBTeamRepository

    run_id = _run_id()
    row = await _seed(db, run_id, team=True)
    pack, send = await _governed_send(db, run_id=run_id)
    original = pack.invoke
    errors: list[BaseException] = []

    async def invoke(name, **arguments):
        async with db.api() as session:
            await configure_session_authorization(session, AuthorizationContext.system("team"))
            await asyncio.wait_for(
                DBTeamRepository(db_session=session).update_member_role(
                    row.team_id, row.user, TeamRole.ADMIN
                ),
                3,
            )
            await session.commit()
        try:
            await _remove_member(db, row.team_id, row.user)
        except ConflictError as error:
            errors.append(error)
        return await original(name, **arguments)

    pack.invoke = invoke
    assert (await send()).status == "succeeded"
    assert len(errors) == 1
    async with execution_admin_session() as session:
        assert (
            await session.scalar(
                text("SELECT role FROM team_members WHERE team_id = :t AND user_id = :u"),
                {"t": row.team_id, "u": row.user},
            )
            == "admin"
        )
