"""0068mcp_negotiation: frozen shape, system-only policies, grants, and the store (P3-10)."""

import ast
import hashlib
import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command
from app.infrastructure.security import tenant_rls
from tests.app.alembic.test_execution_view_migration import (  # noqa: F401
    _configure_migration,
    isolated_database,
)

BEFORE = "0067evidence_sign_keys_anchors"
HEAD = "0068mcp_negotiation"
TABLE = "integration_mcp_negotiation"
PATH = Path("alembic/versions/0068mcp_negotiation.py")
# sha256 of the policy statements frozen at this revision (never the live builder).
FROZEN_POLICY_DIGEST = "d350bfb7349ed0f94fc57a316ad66ba217576b9d9d4c3fd61014550022fc76e1"


def _migration():
    spec = importlib.util.spec_from_file_location("migration_0068", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_0068_follows_0067_and_imports_no_live_builder():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    assert scripts.get_revision(HEAD).down_revision == BEFORE
    assert len(HEAD) <= 32
    imported = {
        node.module if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(ast.parse(PATH.read_text()))
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    }
    assert imported == {"sqlalchemy", "alembic"}


def test_frozen_policies_are_system_or_admin_with_auditor_read():
    statements = _migration().statements()
    assert hashlib.sha256("\n".join(statements).encode()).hexdigest() == FROZEN_POLICY_DIGEST
    # Same as the live builder for a system/admin-only table at this revision.
    system = tenant_rls.system_or_admin_predicate()
    assert statements == tenant_rls.policy_statements(
        TABLE, select_predicate=system, write_predicate=system
    )


def _shape(connection):
    columns = {
        row.column_name: row.data_type
        for row in connection.execute(
            sa.text(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = :table"
            ),
            {"table": TABLE},
        )
    }
    grants = {
        (row.grantee, row.privilege_type)
        for row in connection.execute(
            sa.text(
                "SELECT grantee, privilege_type FROM information_schema.role_table_grants "
                "WHERE table_name = :table AND grantee LIKE 'opencitadel_execution_%'"
            ),
            {"table": TABLE},
        )
    }
    secured = connection.execute(
        sa.text("SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE relname = :t"),
        {"t": TABLE},
    ).scalar_one()
    return columns, grants, secured


def test_upgrade_creates_the_secured_table_and_downgrade_drops_it(isolated_database):  # noqa: F811
    engine, config = isolated_database
    command.upgrade(config, "head")
    with engine.begin() as connection:
        _configure_migration(connection)
        shape = _shape(connection)
    assert shape == (
        _migration().COLUMNS,
        {
            ("opencitadel_execution_api", "SELECT"),
            ("opencitadel_execution_kernel", "SELECT"),
            ("opencitadel_execution_kernel", "INSERT"),
        },
        True,
    )
    command.downgrade(config, BEFORE)
    with engine.begin() as connection:
        _configure_migration(connection)
        assert not sa.inspect(connection).has_table(TABLE)
    command.upgrade(config, HEAD)
    with engine.begin() as connection:
        _configure_migration(connection)
        assert _shape(connection) == shape


@pytest.mark.usefixtures("postgres_integration")
async def test_store_records_negotiation_and_listings_under_system_authorization():
    from uuid import uuid4

    from sqlalchemy.ext.asyncio import create_async_engine

    from app.application.ports.mcp_ports import McpNegotiation
    from app.domain.models.authorization import AuthorizationContext
    from app.domain.models.scope import Principal
    from app.infrastructure.execution.postgres_mcp_negotiation import PostgresMcpNegotiationStore
    from core.config import load_deployment_settings
    from tests.app.execution_test_support import (
        authenticated_session_factory,
        execution_kernel_database_uri,
    )

    settings = load_deployment_settings()
    engine = create_async_engine(execution_kernel_database_uri())
    server_id = f"srv-{uuid4()}"
    store = PostgresMcpNegotiationStore(
        session_factory=authenticated_session_factory(
            engine, signing_secret=settings.database_authorization_signing_secret
        ),
        authorization=AuthorizationContext.system("execution-kernel"),
    )
    user_store = PostgresMcpNegotiationStore(
        session_factory=authenticated_session_factory(
            engine, signing_secret=settings.database_authorization_signing_secret
        ),
        authorization=AuthorizationContext.for_principal(Principal(user_id="user-1")),
    )
    negotiated = McpNegotiation(
        protocol_version="2025-11-25",
        capabilities={"tools": {"listChanged": True}},
        negotiated_at=datetime.now(UTC),
    )
    await store.upsert(server_id, negotiated, owner_user_id=None, team_id=None)
    await store.record_tools(server_id, tools_digest="a" * 64, list_changed=False)
    await store.record_tools(server_id, tools_digest="b" * 64, list_changed=True)
    renegotiated = McpNegotiation(
        protocol_version="2025-06-18", capabilities={}, negotiated_at=datetime.now(UTC)
    )
    await store.upsert(server_id, renegotiated, owner_user_id="user-1", team_id=None)
    row = await store.get(server_id)
    assert row["protocol_version"] == "2025-06-18"
    assert row["capabilities"] == {}
    assert row["owner_user_id"] == "user-1"
    assert row["tools_digest"] == "b" * 64
    assert row["list_changed_count"] == 1
    assert row["list_changed_at"] is not None
    # A user workspace never reads the record.
    assert await user_store.get(server_id) is None
    await engine.dispose()
