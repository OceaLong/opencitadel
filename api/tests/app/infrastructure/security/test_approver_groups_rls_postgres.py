"""PostgreSQL proof: approver groups are team-private and their denials are audited (P4-A23)."""

import asyncio
import contextvars
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command
from app.application.services.approver_group_service import ApproverGroupService
from app.domain.errors import ForbiddenError
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import OwnerScope, Principal
from app.domain.models.team import TeamRole
from app.domain.models.user import GlobalRole
from app.domain.repositories.approver_group_repository import ApproverStanding
from app.infrastructure.repositories.db_uow import DBUnitOfWork
from app.infrastructure.security.api_key_cipher import ApiKeyCipher
from app.infrastructure.security.db_authorization import configure_sync_authorization
from core.config import (
    load_deployment_settings,
    sqlalchemy_sync_database_uri,
    sqlalchemy_sync_migration_database_uri,
)
from tests.app.alembic.test_execution_view_migration import (  # noqa: F401
    _configure_migration,
    isolated_database,
)
from tests.app.execution_test_support import authenticated_session_factory
from tests.app.runtime_policy_cedar_support import RecordingAudit

pytestmark = pytest.mark.usefixtures("postgres_integration")

_TABLES = ("approver_groups", "approver_group_members")
_API_ROLE = "opencitadel_execution_api"
_KERNEL_ROLE = "opencitadel_execution_kernel"


def _secret() -> str:
    return load_deployment_settings().session_secret


def _as(connection, context: AuthorizationContext) -> None:
    configure_sync_authorization(connection, context, signing_secret=_secret())


def _user(user_id: str, *, team: str | None, role=TeamRole.MEMBER, global_role=GlobalRole.USER):
    principal = Principal(
        user_id=user_id, global_role=global_role, team_roles={team: role} if team else {}
    )
    scope = OwnerScope.team(user_id, team) if team else OwnerScope.personal(user_id)
    return principal, AuthorizationContext.for_principal(principal, scope=scope)


@pytest.fixture
def teams():
    marker = uuid4().hex[:10]
    ids = {
        "team_a": f"apg-a-{marker}",
        "team_b": f"apg-b-{marker}",
        "owner": f"apg-owner-{marker}",
        "approver": f"apg-approver-{marker}",
        "outsider": f"apg-outsider-{marker}",
    }
    engine = create_engine(sqlalchemy_sync_database_uri(load_deployment_settings()))
    with engine.begin() as connection:
        _as(connection, AuthorizationContext.system("approver-groups-test-seed"))
        for user in ("owner", "approver", "outsider"):
            connection.execute(
                text("INSERT INTO users (id, email, username) VALUES (:id, :email, :id)"),
                {"id": ids[user], "email": f"{ids[user]}@test.invalid"},
            )
        for team, owner in (("team_a", "owner"), ("team_b", "outsider")):
            connection.execute(
                text("INSERT INTO teams (id, name, created_by) VALUES (:id, :id, :owner)"),
                {"id": ids[team], "owner": ids[owner]},
            )
        for team, user, role in (
            ("team_a", "owner", "owner"),
            ("team_a", "approver", "member"),
            ("team_b", "outsider", "owner"),
        ):
            connection.execute(
                text(
                    "INSERT INTO team_members (team_id, user_id, role) VALUES (:team, :user, :role)"
                ),
                {"team": ids[team], "user": ids[user], "role": role},
            )
    try:
        yield ids
    finally:
        with engine.begin() as connection:
            _as(connection, AuthorizationContext.system("approver-groups-test-cleanup"))
            for team in ("team_a", "team_b"):
                connection.execute(text("DELETE FROM teams WHERE id = :id"), {"id": ids[team]})
            for user in ("owner", "approver", "outsider"):
                connection.execute(text("DELETE FROM users WHERE id = :id"), {"id": ids[user]})
        engine.dispose()


@pytest.fixture
async def service():
    settings = load_deployment_settings()
    engine = create_async_engine(settings.sqlalchemy_database_uri)
    sessions = authenticated_session_factory(engine, signing_secret=_secret())

    def uow_factory(authorization_context=None):
        return DBUnitOfWork(
            sessions,
            secret_cipher=ApiKeyCipher("approver-groups-test"),
            audit_signing_key="approver-groups-test",
            audit_signing_key_id="test",
            database_authorization_signing_secret=_secret(),
            authorization_context=authorization_context,
        )

    audit = RecordingAudit()
    try:
        yield ApproverGroupService(uow_factory=uow_factory, audit_service=audit), audit, uow_factory
    finally:
        await engine.dispose()


def _count(connection, context, table: str, column: str, value: str) -> int:
    _as(connection, context)
    return connection.execute(
        text(f"SELECT count(*) FROM {table} WHERE {column} = :value"), {"value": value}
    ).scalar_one()


async def test_other_team_cannot_read_approver_groups_and_denial_is_audited(teams, service):
    groups, audit, uow_factory = service
    owner, owner_context = _user(teams["owner"], team=teams["team_a"], role=TeamRole.OWNER)
    group = await groups.create_group(team_id=teams["team_a"], name="SRE", actor=owner)
    await groups.add_member(
        team_id=teams["team_a"], group_id=group.id, user_id=teams["approver"], actor=owner
    )
    assert [item.id for item in await groups.list_groups(team_id=teams["team_a"], actor=owner)] == [
        group.id
    ]

    outsider, outsider_context = _user(teams["outsider"], team=teams["team_b"], role=TeamRole.OWNER)
    _, auditor_context = _user("apg-auditor", team=None, global_role=GlobalRole.AUDITOR)
    engine = create_engine(sqlalchemy_sync_database_uri(load_deployment_settings()))
    try:
        with engine.connect() as connection:
            for table in _TABLES:
                rls = connection.execute(
                    text(
                        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                        "WHERE oid = CAST(:table AS regclass)"
                    ),
                    {"table": table},
                ).one()
                assert rls == (True, True), table
            connection.rollback()
            with connection.begin():
                assert _count(connection, outsider_context, "approver_groups", "id", group.id) == 0
            with connection.begin():
                assert (
                    _count(
                        connection, outsider_context, "approver_group_members", "group_id", group.id
                    )
                    == 0
                )
            with connection.begin():
                assert _count(connection, owner_context, "approver_groups", "id", group.id) == 1
            with connection.begin():
                assert _count(connection, auditor_context, "approver_groups", "id", group.id) == 1
            # Another team can neither plant a group nor a member in team A.
            plants = (
                (
                    (
                        "INSERT INTO approver_groups (id, team_id, name, created_by) "
                        "VALUES (:id, :team, 'planted', :user)"
                    ),
                    {"id": str(uuid4()), "team": teams["team_a"], "user": teams["outsider"]},
                ),
                (
                    (
                        "INSERT INTO approver_group_members (group_id, user_id, added_by) "
                        "VALUES (:group, :user, :user)"
                    ),
                    {"group": group.id, "user": teams["outsider"]},
                ),
            )
            # Writes are system/admin only: even team A's OWNER cannot write
            # directly in user mode (the service writes under a system scope).
            for context in (outsider_context, owner_context):
                for statement, values in plants:
                    with connection.begin():
                        _as(connection, context)
                        with pytest.raises(DBAPIError):
                            connection.execute(text(statement), values)
            # Cross-team UPDATE/DELETE see no rows, so change nothing.
            tampering = (
                ("UPDATE approver_groups SET name = 'hijacked' WHERE id = :group", group.id),
                ("DELETE FROM approver_groups WHERE id = :group", group.id),
                ("DELETE FROM approver_group_members WHERE group_id = :group", group.id),
            )
            for statement, group_id in tampering:
                with connection.begin():
                    _as(connection, outsider_context)
                    assert connection.execute(text(statement), {"group": group_id}).rowcount == 0
            # Member rows are never updated: the API role has no UPDATE grant.
            with connection.begin():
                _as(connection, outsider_context)
                with pytest.raises(DBAPIError, match="permission denied"):
                    connection.execute(
                        text("UPDATE approver_group_members SET added_by = 'x'"),
                    )
    finally:
        engine.dispose()

    # Through the service: refused and audited, no rows revealed.
    with pytest.raises(ForbiddenError):
        await groups.list_groups(team_id=teams["team_a"], actor=outsider)
    denial = audit.logs[-1]
    assert denial.action == "approver_group.access_denied"
    assert denial.actor_user_id == teams["outsider"]
    assert denial.team_id == teams["team_a"]
    assert denial.metadata["operation"] == "list"

    # The decision-time standing read sees the live role and group membership.
    approver, approver_context = _user(teams["approver"], team=teams["team_a"])
    async with uow_factory(approver_context) as uow:
        await uow.approver_groups.lock_team_approvers(teams["team_a"], exclusive=False)
        standing = await uow.approver_groups.approver_standing(teams["team_a"], approver.user_id)
    assert standing == ApproverStanding(team_role=TeamRole.MEMBER, group_member=True)
    async with uow_factory(outsider_context) as uow:
        foreign = await uow.approver_groups.approver_standing(teams["team_a"], outsider.user_id)
    assert foreign == ApproverStanding(team_role=None, group_member=False)


def _independently(coro):
    # A fresh context: another request's task, not a nested unit of work.
    return asyncio.create_task(coro, context=contextvars.Context())


async def test_standing_change_waits_for_an_in_flight_decision(teams, service):
    """A decision's shared approver lock blocks a standing change until it commits."""
    _, _, uow_factory = service
    _, approver_context = _user(teams["approver"], team=teams["team_a"])

    async def change(mutate) -> None:
        # A separate task: the concurrent writer has its own unit of work.
        async with uow_factory(AuthorizationContext.system("approver-groups-test")) as uow:
            await uow.db_session.execute(text("SET LOCAL lock_timeout = '200ms'"))
            await mutate(uow)

    async def take_exclusive(uow) -> None:
        await uow.approver_groups.lock_team_approvers(teams["team_a"], exclusive=True)

    async def remove_member(uow) -> None:
        # Removing a team member takes the same lock (DBTeamRepository).
        await uow.team.remove_member(teams["team_a"], teams["approver"])

    async def update_member_role(uow) -> None:
        await uow.team.update_member_role(teams["team_a"], teams["approver"], TeamRole.ADMIN)

    async def admin_disable(uow) -> None:
        # admin_routes disable/anonymize/transfer: every membership is revoked.
        await uow.user.revoke_security_material(teams["approver"])

    async def admin_delete_user(uow) -> None:
        await uow.user.delete_by_id(teams["approver"])

    async def delete_team(uow) -> None:
        await uow.team.delete_by_id(teams["team_a"])

    for mutate in (
        take_exclusive,
        remove_member,
        update_member_role,
        admin_disable,
        admin_delete_user,
        delete_team,
    ):
        async with uow_factory(approver_context) as decision:
            await decision.approver_groups.lock_team_approvers(teams["team_a"], exclusive=False)
            with pytest.raises(DBAPIError, match="lock timeout"):
                await _independently(change(mutate))
    # Without an in-flight decision the change goes through at once.
    await _independently(change(take_exclusive))


async def test_leaving_the_team_drops_approver_group_rows(teams, service):
    groups, _, uow_factory = service
    owner, _ = _user(teams["owner"], team=teams["team_a"], role=TeamRole.OWNER)
    group = await groups.create_group(team_id=teams["team_a"], name="Ops", actor=owner)
    await groups.add_member(
        team_id=teams["team_a"], group_id=group.id, user_id=teams["approver"], actor=owner
    )
    system = AuthorizationContext.system("approver-groups-test")
    async with uow_factory(system) as uow:
        await uow.team.remove_member(teams["team_a"], teams["approver"])
        await uow.commit()
    async with uow_factory(system) as uow:
        # Rejoining re-grants nothing: the group row went with the membership.
        await uow.db_session.execute(
            text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'member')"),
            {"t": teams["team_a"], "u": teams["approver"]},
        )
        await uow.commit()
    async with uow_factory(system) as uow:
        standing = await uow.approver_groups.approver_standing(teams["team_a"], teams["approver"])
    assert standing == ApproverStanding(team_role=TeamRole.MEMBER, group_member=False)


def _assert_api_only_grants(connection) -> None:
    for table in _TABLES:
        api = connection.execute(
            text(
                "SELECT has_table_privilege(:role, :table, 'SELECT'),"
                " has_table_privilege(:role, :table, 'INSERT'),"
                " has_table_privilege(:role, :table, 'DELETE')"
            ),
            {"role": _API_ROLE, "table": table},
        ).one()
        assert api == (True, True, True), table
        # 0056: the kernel reads groups (approval escalation) but never writes.
        kernel = connection.execute(
            text(
                "SELECT has_table_privilege(:role, :table, 'SELECT'),"
                " has_table_privilege(:role, :table, 'INSERT'),"
                " has_table_privilege(:role, :table, 'UPDATE'),"
                " has_table_privilege(:role, :table, 'DELETE')"
            ),
            {"role": _KERNEL_ROLE, "table": table},
        ).one()
        assert kernel == (True, False, False, False), table


def test_runtime_grants_are_api_only() -> None:
    engine = create_engine(sqlalchemy_sync_migration_database_uri(load_deployment_settings()))
    try:
        with engine.connect() as connection:
            _assert_api_only_grants(connection)
    finally:
        engine.dispose()


def test_fresh_install_narrows_create_all_grants(isolated_database) -> None:  # noqa: F811
    engine, config = isolated_database
    command.upgrade(config, "head")
    with engine.begin() as connection:
        _configure_migration(connection)
        _assert_api_only_grants(connection)
        for table in _TABLES:
            policies = connection.execute(
                text("SELECT count(*) FROM pg_policies WHERE tablename = :table"),
                {"table": table},
            ).scalar_one()
            assert policies == 4, table
        columns = {
            row[0]
            for row in connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'execution_approval_projection'"
                )
            )
        }
        assert {"tier", "self_approval_permitted"} <= columns
    command.downgrade(config, "0053patrol_remediation_policy")
    with engine.begin() as connection:
        assert (
            connection.execute(text("SELECT to_regclass('approver_groups')")).scalar_one() is None
        )
