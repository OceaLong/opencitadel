"""PostgreSQL proof: integration secrets are tenant-scoped and leave with their integration."""

from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.application.security.authorization_context import authorization_scope
from app.application.services.integration_secret_resolver import IntegrationSecretResolver
from app.application.services.integration_secret_service import (
    IntegrationSecretKeyMismatch,
    IntegrationSecretNotFound,
    IntegrationSecretService,
)
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.inference import ResourceVisibility
from app.domain.models.integration_server import MCPServerRecord
from app.domain.models.scope import OwnerScope, Principal
from app.domain.models.secret_ref import secret_id_from_ref
from app.domain.models.team import TeamRole
from app.infrastructure.repositories.db_integration_secret_repository import (
    DBIntegrationSecretRepository,
)
from app.infrastructure.repositories.db_integration_server_repository import DBMCPServerRepository
from app.infrastructure.security.api_key_cipher import ApiKeyCipher
from app.infrastructure.security.db_authorization import (
    configure_session_authorization,
    configure_sync_authorization,
)
from app.infrastructure.security.kek_cipher import KekCipher
from core.config import load_deployment_settings, sqlalchemy_sync_database_uri
from tests.app.execution_test_support import authenticated_session_factory

pytestmark = pytest.mark.usefixtures("postgres_integration")

FIRST_KEK = "E7eOJ4O16HXxk0cF6W2fkuQASAXW95bZ5KW0ZiEAGPkslFB5xpyphtFBWbGG6dpQ"
SECOND_KEK = "-XCkICxaly4dKJ9T5jA7QZV1a4zvnkSzwEJBeKhweYsXANSR14bolc3tncpk3BjR"
KEK = KekCipher(kek=FIRST_KEK, kek_id="test", previous={})


def _secret() -> str:
    return load_deployment_settings().database_authorization_signing_secret


def _context(user_id: str, team_id: str | None) -> AuthorizationContext:
    principal = Principal(user_id=user_id, team_roles={team_id: TeamRole.MEMBER} if team_id else {})
    scope = OwnerScope.team(user_id, team_id) if team_id else OwnerScope.personal(user_id)
    return AuthorizationContext.for_principal(principal, scope=scope)


@pytest.fixture
def tenants():
    marker = uuid4().hex[:10]
    ids = {
        "alice": f"isec-alice-{marker}",
        "bob": f"isec-bob-{marker}",
        "team_a": f"isec-a-{marker}",
        "team_b": f"isec-b-{marker}",
    }
    engine = create_engine(sqlalchemy_sync_database_uri(load_deployment_settings()))
    with engine.begin() as connection:
        configure_sync_authorization(
            connection, AuthorizationContext.system("isec-seed"), signing_secret=_secret()
        )
        for user in ("alice", "bob"):
            connection.execute(
                text("INSERT INTO users (id, email, username) VALUES (:id, :email, :id)"),
                {"id": ids[user], "email": f"{ids[user]}@test.invalid"},
            )
        for team, member in (("team_a", "alice"), ("team_b", "bob")):
            connection.execute(
                text("INSERT INTO teams (id, name, created_by) VALUES (:id, :id, :owner)"),
                {"id": ids[team], "owner": ids[member]},
            )
            connection.execute(
                text(
                    "INSERT INTO team_members (team_id, user_id, role) "
                    "VALUES (:team, :user, 'owner')"
                ),
                {"team": ids[team], "user": ids[member]},
            )
    try:
        yield ids
    finally:
        with engine.begin() as connection:
            configure_sync_authorization(
                connection, AuthorizationContext.system("isec-cleanup"), signing_secret=_secret()
            )
            connection.execute(
                text("DELETE FROM mcp_servers WHERE owner_user_id = ANY(:users)"),
                {"users": [ids["alice"], ids["bob"]]},
            )
            for team in ("team_a", "team_b"):
                connection.execute(text("DELETE FROM teams WHERE id = :id"), {"id": ids[team]})
            for user in ("alice", "bob"):
                connection.execute(text("DELETE FROM users WHERE id = :id"), {"id": ids[user]})
        engine.dispose()


@pytest.fixture
async def sessions():
    engine = create_async_engine(load_deployment_settings().sqlalchemy_database_uri)
    try:
        factory = authenticated_session_factory(engine, signing_secret=_secret())
        # What API startup does: register the KEK's check value (system scope).
        await IntegrationSecretService(
            store_factory=_store_factory(factory, AuthorizationContext.system("isec-startup")),
            cipher=KEK,
        ).verify_keys()
        yield factory
    finally:
        await engine.dispose()


def _store_factory(sessions, context: AuthorizationContext):
    @asynccontextmanager
    async def open_store():
        async with sessions() as session:
            await configure_session_authorization(session, context, signing_secret=_secret())
            yield DBIntegrationSecretRepository(session)

    return open_store


def _count(connection, context, secret_id) -> int:
    configure_sync_authorization(connection, context, signing_secret=_secret())
    return connection.execute(
        text("SELECT count(*) FROM integration_secrets WHERE id = :id"), {"id": secret_id}
    ).scalar_one()


async def test_team_secret_is_invisible_to_other_tenants_and_rotates(tenants, sessions):
    alice = _context(tenants["alice"], tenants["team_a"])
    bob = _context(tenants["bob"], tenants["team_b"])
    team_scope = OwnerScope.team(tenants["alice"], tenants["team_a"])
    service = IntegrationSecretService(store_factory=_store_factory(sessions, alice), cipher=KEK)
    ref = await service.store(
        scope=team_scope, kind="mcp_header", label="headers.Authorization", plaintext="Bearer t"
    )
    secret_id = secret_id_from_ref(ref)

    own = IntegrationSecretResolver(store_factory=_store_factory(sessions, alice), cipher=KEK)
    assert await own.resolve(ref, scope=team_scope) == "Bearer t"
    # RLS hides the row from another team even when the scope claim matches.
    other = IntegrationSecretResolver(store_factory=_store_factory(sessions, bob), cipher=KEK)
    with pytest.raises(IntegrationSecretNotFound):
        await other.resolve(ref, scope=team_scope)

    engine = create_engine(sqlalchemy_sync_database_uri(load_deployment_settings()))
    try:
        with engine.connect() as connection:
            with connection.begin():
                assert _count(connection, bob, secret_id) == 0
            with connection.begin():
                assert _count(connection, alice, secret_id) == 1
            with connection.begin():
                configure_sync_authorization(connection, bob, signing_secret=_secret())
                with pytest.raises(DBAPIError):
                    connection.execute(
                        text(
                            "INSERT INTO integration_secrets (id, owner_user_id, team_id, kind, "
                            "label, ciphertext, kek_id) VALUES (:id, :user, :team, 'mcp_env', "
                            "'env.X', 'x', 'test')"
                        ),
                        {"id": uuid4(), "user": tenants["bob"], "team": tenants["team_a"]},
                    )
    finally:
        engine.dispose()

    rotated_kek = KekCipher(kek=SECOND_KEK, kek_id="test-2", previous={"test": FIRST_KEK})
    system = AuthorizationContext.system("isec-rotation")
    rotation = IntegrationSecretService(
        store_factory=_store_factory(sessions, system), cipher=rotated_kek
    )
    with authorization_scope(system):
        report = await rotation.rotate_kek()
    assert report.rotated >= 1
    new_only = IntegrationSecretResolver(
        store_factory=_store_factory(sessions, alice),
        cipher=KekCipher(kek=SECOND_KEK, kek_id="test-2", previous={}),
    )
    assert await new_only.resolve(ref, scope=team_scope) == "Bearer t"


async def test_mcp_repository_releases_secrets_it_stops_referencing(tenants, sessions):
    alice = _context(tenants["alice"], None)
    scope = OwnerScope.personal(tenants["alice"])
    service = IntegrationSecretService(store_factory=_store_factory(sessions, alice), cipher=KEK)
    header_ref = await service.store(
        scope=scope, kind="mcp_header", label="headers.Authorization", plaintext="Bearer h"
    )
    env_ref = await service.store(scope=scope, kind="mcp_env", label="env.TOKEN", plaintext="e")
    record = MCPServerRecord(
        id=f"isec-mcp-{uuid4().hex[:8]}",
        name="isec",
        url="https://mcp.example.test/mcp",
        headers={"Authorization": header_ref},
        env={"TOKEN": env_ref},
        owner_user_id=tenants["alice"],
        visibility=ResourceVisibility.PRIVATE,
    )
    cipher = ApiKeyCipher("isec-api-key-secret-for-tests-only")

    async def save(value: MCPServerRecord) -> None:
        async with sessions() as session:
            await configure_session_authorization(session, alice, signing_secret=_secret())
            await DBMCPServerRepository(session, cipher).save(
                value, value.url, "plaintext", value.headers, "plaintext", value.env, "plaintext"
            )
            await session.commit()

    async def exists(ref: str) -> bool:
        async with sessions() as session:
            await configure_session_authorization(session, alice, signing_secret=_secret())
            return (
                await DBIntegrationSecretRepository(session).get(secret_id_from_ref(ref))
                is not None
            )

    await save(record)
    assert await exists(header_ref)
    assert await exists(env_ref)

    replaced = record.model_copy(update={"headers": {"Authorization": "Bearer new-plain"}})
    await save(replaced)
    assert not await exists(header_ref)
    assert await exists(env_ref)

    async with sessions() as session:
        await configure_session_authorization(session, alice, signing_secret=_secret())
        await DBMCPServerRepository(session, cipher).delete_by_id(record.id)
        await session.commit()
    assert not await exists(env_ref)


async def test_mcp_service_writes_credentials_only_into_integration_secrets(tenants, sessions):
    from app.application.ports.crypto import OutboundNetworkPolicy
    from app.application.services.integration_server_service import MCPServerService
    from app.infrastructure.adapters.security_ports import HeuristicCredentialClassifier
    from app.infrastructure.repositories.db_uow import DBUnitOfWork

    alice = _context(tenants["alice"], tenants["team_a"])
    team_scope = OwnerScope.team(tenants["alice"], tenants["team_a"])

    def uow_factory(authorization_context=None):
        return DBUnitOfWork(
            sessions,
            secret_cipher=ApiKeyCipher("isec-api-key-secret-for-tests-only"),
            audit_signing_key="isec-audit",
            audit_signing_key_id="test",
            database_authorization_signing_secret=_secret(),
            authorization_context=authorization_context or alice,
        )

    service = MCPServerService(
        uow_factory,
        HeuristicCredentialClassifier(),
        OutboundNetworkPolicy(allowed_ports=frozenset({443})),
        secret_service=IntegrationSecretService(
            store_factory=_store_factory(sessions, alice), cipher=KEK
        ),
    )
    server_id = f"isec-write-{uuid4().hex[:8]}"
    await service.create_server(
        MCPServerRecord(
            id=server_id,
            name=server_id,
            url="https://mcp.example.test/mcp?api_key=PG-URL-SECRET",
            headers={"Authorization": "Bearer PG-HDR-SECRET", "X-Trace": "on"},
            env={"API_TOKEN": "PG-ENV-SECRET"},
            visibility=ResourceVisibility.PRIVATE,
        ),
        scope=team_scope,
    )
    await service.update_server(
        server_id,
        MCPServerRecord(
            id=server_id,
            name=server_id,
            url="secret://****",
            headers={"Authorization": "Bearer PG-HDR-SECRET-2", "X-Trace": "on"},
            env={"API_TOKEN": "secret://****"},
            visibility=ResourceVisibility.PRIVATE,
        ),
        scope=team_scope,
    )

    engine = create_engine(sqlalchemy_sync_database_uri(load_deployment_settings()))
    try:
        with engine.begin() as connection:
            configure_sync_authorization(connection, alice, signing_secret=_secret())
            row = (
                connection.execute(
                    text(
                        "SELECT url, url_encryption, headers, headers_encryption, env, "
                        "env_encryption FROM mcp_servers WHERE id = :id"
                    ),
                    {"id": server_id},
                )
                .mappings()
                .one()
            )
            dumped = repr(dict(row))
            for marker in ("PG-URL-SECRET", "PG-HDR-SECRET", "PG-ENV-SECRET", "v2."):
                assert marker not in dumped
            assert {row["url_encryption"], row["headers_encryption"], row["env_encryption"]} == {
                "plaintext"
            }
            refs = [row["url"], row["headers"]["Authorization"], row["env"]["API_TOKEN"]]
            ids = [secret_id_from_ref(ref) for ref in refs]
            secrets = (
                connection.execute(
                    text(
                        "SELECT id, team_id, kind, ciphertext, kek_id FROM integration_secrets "
                        "WHERE team_id = :team"
                    ),
                    {"team": tenants["team_a"]},
                )
                .mappings()
                .all()
            )
        # Exactly the three live credentials: the replaced header secret is gone.
        assert {secret["id"] for secret in secrets} == set(ids)
        plaintexts = {
            secret["id"]: KEK.decrypt(bytes(secret["ciphertext"]), secret["kek_id"]).decode()
            for secret in secrets
        }
        assert [plaintexts[secret_id] for secret_id in ids] == [
            "https://mcp.example.test/mcp?api_key=PG-URL-SECRET",
            "Bearer PG-HDR-SECRET-2",
            "PG-ENV-SECRET",
        ]
    finally:
        engine.dispose()


async def test_a_new_key_under_a_registered_kek_id_is_refused(tenants, sessions):
    system = AuthorizationContext.system("isec-relabel")
    relabelled = IntegrationSecretService(
        store_factory=_store_factory(sessions, system),
        cipher=KekCipher(kek=SECOND_KEK, kek_id="test", previous={}),
    )
    with pytest.raises(IntegrationSecretKeyMismatch, match=r"\[test\]") as caught:
        await relabelled.verify_keys()
    assert SECOND_KEK not in str(caught.value)
    alice = _context(tenants["alice"], None)
    with pytest.raises(IntegrationSecretKeyMismatch):
        await IntegrationSecretService(
            store_factory=_store_factory(sessions, alice),
            cipher=KekCipher(kek=SECOND_KEK, kek_id="test", previous={}),
        ).store(
            scope=OwnerScope.personal(tenants["alice"]),
            kind="mcp_env",
            label="env.X",
            plaintext="x",
        )

    # Users read check values but cannot register one (system/admin only).
    engine = create_engine(sqlalchemy_sync_database_uri(load_deployment_settings()))
    try:
        with engine.connect() as connection:
            with connection.begin():
                configure_sync_authorization(connection, alice, signing_secret=_secret())
                assert (
                    connection.execute(
                        text("SELECT count(*) FROM integration_secret_keks WHERE kek_id = 'test'")
                    ).scalar_one()
                    == 1
                )
            with connection.begin():
                configure_sync_authorization(connection, alice, signing_secret=_secret())
                with pytest.raises(DBAPIError):
                    connection.execute(
                        text(
                            "INSERT INTO integration_secret_keks (kek_id, check_value) "
                            "VALUES ('planted', 'x')"
                        )
                    )
    finally:
        engine.dispose()
