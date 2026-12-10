"""0066mcp_input_requests: frozen table shape, ORM equality, policies and grants (P3-10)."""

import ast
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import postgresql

from alembic import command
from app.infrastructure.models.registry import model_metadata
from app.infrastructure.security import tenant_rls
from tests.app.alembic.test_execution_view_migration import (  # noqa: F401
    _configure_migration,
    isolated_database,
)

BEFORE = "0065run_plans"
HEAD = "0066mcp_input_requests"
TABLE = "execution_mcp_input_requests"
PATH = Path("alembic/versions/0066mcp_input_requests.py")
_INFORMATION_SCHEMA = {
    "UUID": "uuid",
    "VARCHAR(16)": "character varying",
    "VARCHAR(32)": "character varying",
    "TEXT": "text",
    "VARCHAR(255)": "character varying",
    "INTEGER": "integer",
    "JSONB": "jsonb",
    "TIMESTAMP WITH TIME ZONE": "timestamp with time zone",
}
# sha256 of the policy statements frozen at this revision (never the live builder).
FROZEN_POLICY_DIGEST = "a26857bec83414d146b899ff6eee74f349dc950af1bdadc3b34006b66dbc5603"


def _migration():
    spec = importlib.util.spec_from_file_location("migration_0066", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_0066_follows_0065_and_imports_no_live_builder():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    assert scripts.get_revision(HEAD).down_revision == BEFORE
    imported = {
        node.module if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(ast.parse(PATH.read_text()))
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    }
    assert imported == {"sqlalchemy", "alembic"}


def test_frozen_input_request_columns_match_the_orm():
    table = model_metadata.tables[TABLE]
    assert {
        column.name: _INFORMATION_SCHEMA[column.type.compile(dialect=postgresql.dialect())]
        for column in table.columns
    } == _migration().COLUMNS
    assert [column.name for column in table.primary_key.columns] == ["request_id"]
    assert TABLE in tenant_rls.EXECUTION_ROOT_TABLES


def test_frozen_policies_match_their_literal_snapshot_and_0063s_predicates():
    import hashlib

    migration = _migration()
    statements = migration.statements()
    assert hashlib.sha256("\n".join(statements).encode()).hexdigest() == FROZEN_POLICY_DIGEST
    # Same execution-root predicates as 0063 ends with (its frozen copy).
    spec = importlib.util.spec_from_file_location(
        "migration_0063", Path("alembic/versions/0063run_grant_claims.py")
    )
    previous = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(previous)
    assert (migration.OWNER_SELECT, migration.OWNER_WRITE, migration.GRANT_CLAUSE) == (
        previous.OWNER_SELECT,
        previous.OWNER_WRITE,
        previous.GRANT_CLAUSE,
    )
    assert statements == previous.statements(TABLE, grant=True)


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
    policies = {
        row.policyname
        for row in connection.execute(
            sa.text("SELECT policyname FROM pg_policies WHERE tablename = :table"),
            {"table": TABLE},
        )
    }
    return columns, grants, secured, policies


def test_fresh_and_upgrade_paths_create_the_same_secured_table(isolated_database):  # noqa: F811
    engine, config = isolated_database
    command.upgrade(config, "head")
    expected = (
        _migration().COLUMNS,
        {
            ("opencitadel_execution_api", "SELECT"),
            # Column-level UPDATE grants are not table grants; nobody deletes.
            ("opencitadel_execution_kernel", "SELECT"),
            ("opencitadel_execution_kernel", "INSERT"),
        },
        True,
        {f"{TABLE}_tenant_{verb}" for verb in ("select", "insert", "update", "delete")},
    )
    with engine.begin() as connection:
        _configure_migration(connection)
        fresh = _shape(connection)
        updatable = {
            (row.grantee, row.column_name)
            for row in connection.execute(
                sa.text(
                    "SELECT grantee, column_name FROM information_schema.column_privileges "
                    "WHERE table_name = :table AND privilege_type = 'UPDATE' "
                    "AND grantee LIKE 'opencitadel_execution_%'"
                ),
                {"table": TABLE},
            )
        }
    assert fresh == expected
    # The kernel only expires; the API only records the requester's answer.
    assert updatable == {
        ("opencitadel_execution_kernel", "status"),
        ("opencitadel_execution_api", "status"),
        ("opencitadel_execution_api", "answer"),
        ("opencitadel_execution_api", "answered_at"),
        ("opencitadel_execution_api", "answered_by"),
    }

    command.downgrade(config, BEFORE)
    with engine.begin() as connection:
        _configure_migration(connection)
        assert not sa.inspect(connection).has_table(TABLE)

    # An existing 0065 database gets the explicit DDL.
    command.upgrade(config, HEAD)
    with engine.begin() as connection:
        _configure_migration(connection)
        assert _shape(connection) == fresh
