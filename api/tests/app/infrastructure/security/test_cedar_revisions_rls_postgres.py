"""PostgreSQL proof: Cedar revisions are a control-plane, immutable table (P4-A23)."""

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command
from app.application.services.runtime_policy_service import RuntimePolicyService
from app.domain.errors import ForbiddenError
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import OwnerScope, Principal
from app.domain.models.team import TeamRole
from app.domain.models.user import GlobalRole
from app.domain.runtime_policy import cedar_revision_digest
from app.infrastructure.repositories.postgres_runtime_policy_repository import (
    PostgresRuntimePolicyRepository,
)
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
from tests.app.infrastructure.repositories.test_postgres_runtime_policy_repository import (
    _seed_policy_head,
)
from tests.app.runtime_policy_cedar_support import RecordingAudit, RecordingHintPublisher

pytestmark = pytest.mark.usefixtures("postgres_integration")

_TABLE = "runtime_policy_cedar_revisions"
_RUNTIME_ROLES = ("opencitadel_execution_api", "opencitadel_execution_kernel")


def _assert_append_only_grants(connection) -> None:
    for role in _RUNTIME_ROLES:
        privileges = connection.execute(
            text(
                "SELECT has_table_privilege(:role, :table, 'SELECT'),"
                " has_table_privilege(:role, :table, 'INSERT'),"
                " has_table_privilege(:role, :table, 'UPDATE'),"
                " has_table_privilege(:role, :table, 'DELETE')"
            ),
            {"role": role, "table": _TABLE},
        ).one()
        assert privileges == (True, True, False, False), role
    trigger = connection.execute(
        text("SELECT count(*) FROM pg_trigger WHERE tgname = :name"),
        {"name": f"{_TABLE}_immutable"},
    ).scalar_one()
    assert trigger == 1


def _user(user_id: str, *, role: GlobalRole = GlobalRole.USER, team: str | None = None):
    principal = Principal(
        user_id=user_id,
        global_role=role,
        team_roles={team: TeamRole.MEMBER} if team else {},
    )
    scope = OwnerScope.team(user_id, team) if team else OwnerScope.personal(user_id)
    return AuthorizationContext.for_principal(principal, scope=scope)


@pytest.fixture
async def published() -> tuple[RuntimePolicyService, RecordingAudit, str]:
    _seed_policy_head()
    settings = load_deployment_settings()
    engine = create_async_engine(settings.sqlalchemy_database_uri)
    repository = PostgresRuntimePolicyRepository(
        session_factory=authenticated_session_factory(
            engine, signing_secret=settings.session_secret
        ),
        authorization=AuthorizationContext.system("runtime-policy-reader"),
    )
    audit = RecordingAudit()
    service = RuntimePolicyService(
        repository=repository, audit_service=audit, hint_publisher=RecordingHintPublisher()
    )
    marker = uuid4().hex
    policy_text = (
        f'@id("rls.{marker}")\npermit(principal, action, resource) '
        'when { context.stage == "invoke" };\n'
    )
    active = await service.get_active_execution()
    try:
        published = await service.publish_cedar(
            text=policy_text,
            note="RLS proof revision",
            actor_user_id="cedar-admin",
            expected_head_version=active.head.version,
            expected_active_revision_id=active.revision.id,
        )
        digest = published.revision.policy.governance.cedar_revision_digest
        assert digest == cedar_revision_digest(policy_text)
        assert (await service.get_cedar(digest)).text == policy_text
        yield service, audit, digest
    finally:
        await engine.dispose()


def _visible(connection, context: AuthorizationContext, digest: str) -> int:
    configure_sync_authorization(
        connection, context, signing_secret=load_deployment_settings().session_secret
    )
    return connection.execute(
        text(f"SELECT count(*) FROM {_TABLE} WHERE digest = :digest"), {"digest": digest}
    ).scalar_one()


def _insert(connection, context: AuthorizationContext) -> None:
    configure_sync_authorization(
        connection, context, signing_secret=load_deployment_settings().session_secret
    )
    marker = uuid4().hex
    connection.execute(
        text(
            f"INSERT INTO {_TABLE} (id, digest, text, schema_digest, created_by, note) "
            "VALUES (:id, :digest, 'x', :digest, 'intruder', 'intrusion')"
        ),
        {"id": uuid4(), "digest": "sha256:" + marker + marker[:32]},
    )


def _rewrite(connection, digest: str) -> None:
    configure_sync_authorization(
        connection,
        AuthorizationContext.system("cedar-immutability-test"),
        signing_secret=load_deployment_settings().session_secret,
    )
    connection.execute(
        text(f"UPDATE {_TABLE} SET note = 'rewritten' WHERE digest = :digest"),
        {"digest": digest},
    )


async def test_other_team_member_select_cedar_revisions_denied_and_audited(published) -> None:
    service, audit, digest = published
    engine = create_engine(sqlalchemy_sync_database_uri(load_deployment_settings()))
    try:
        with engine.connect() as connection:
            rls = connection.execute(
                text(
                    "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                    "WHERE oid = CAST(:table AS regclass)"
                ),
                {"table": _TABLE},
            ).one()
            assert rls == (True, True)
            connection.rollback()
            with connection.begin():
                assert _visible(connection, _user("outsider", team="team-other"), digest) == 0
            with connection.begin():
                assert (
                    _visible(connection, _user("cedar-auditor", role=GlobalRole.AUDITOR), digest)
                    == 1
                )
            with connection.begin():
                assert (
                    _visible(connection, _user("cedar-admin", role=GlobalRole.ADMIN), digest) == 1
                )
            for intruder in (
                _user("outsider", team="team-other"),
                _user("cedar-auditor", role=GlobalRole.AUDITOR),
            ):
                with pytest.raises(DBAPIError), connection.begin():
                    _insert(connection, intruder)
    finally:
        engine.dispose()

    with pytest.raises(ForbiddenError):
        await service.get_current_cedar(actor=Principal(user_id="outsider"))
    assert [log.action for log in audit.logs] == [
        "runtime_policy.cedar.publish",
        "runtime_policy.cedar.read_denied",
    ]
    assert audit.logs[-1].actor_user_id == "outsider"


def test_cedar_revisions_are_append_only_for_runtime_roles(published) -> None:
    _, _, digest = published
    settings = load_deployment_settings()
    engine = create_engine(sqlalchemy_sync_migration_database_uri(settings))
    try:
        with engine.connect() as connection:
            _assert_append_only_grants(connection)
            connection.rollback()
            with pytest.raises(DBAPIError, match="immutable"), connection.begin():
                _rewrite(connection, digest)
    finally:
        engine.dispose()


def test_fresh_install_narrows_create_all_grants(isolated_database) -> None:  # noqa: F811
    # 0001 creates the table from live metadata with full product grants; 0051
    # must still leave it append-only with its trigger and RLS on a fresh install.
    engine, config = isolated_database
    command.upgrade(config, "head")
    with engine.begin() as connection:
        _configure_migration(connection)
        _assert_append_only_grants(connection)
        policies = connection.execute(
            text("SELECT count(*) FROM pg_policies WHERE tablename = :table"),
            {"table": _TABLE},
        ).scalar_one()
        assert policies == 4
