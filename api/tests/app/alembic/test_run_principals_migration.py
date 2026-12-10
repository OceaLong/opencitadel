"""0062run_principals_grants: frozen shapes equal the ORM; it follows 0061."""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import postgresql

from alembic import command
from app.infrastructure.models.registry import model_metadata
from app.infrastructure.security.tenant_rls import EXECUTION_ROOT_TABLES
from tests.app.alembic.test_execution_view_migration import (  # noqa: F401
    _configure_migration,
    isolated_database,
)

BEFORE = "0061tool_exposure"
HEAD = "0062run_principals_grants"
API, KERNEL = "opencitadel_execution_api", "opencitadel_execution_kernel"
_INFORMATION_SCHEMA = {
    "UUID": "uuid",
    "VARCHAR(255)": "character varying",
    "VARCHAR(128)": "character varying",
    "VARCHAR(64)": "character varying",
    "VARCHAR(32)": "character varying",
    "INTEGER": "integer",
    "JSONB": "jsonb",
    "TIMESTAMP WITH TIME ZONE": "timestamp with time zone",
}


def _migration():
    spec = importlib.util.spec_from_file_location(
        "migration_0062", Path("alembic/versions/0062run_principals_grants.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_0062_follows_0061():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    assert scripts.get_revision(HEAD).down_revision == BEFORE


def test_frozen_columns_match_the_orm_and_tables_are_execution_roots():
    migration = _migration()
    for table, frozen in (
        (migration.PRINCIPALS, migration.PRINCIPAL_COLUMNS),
        (migration.GRANTS, migration.GRANT_COLUMNS),
    ):
        columns = model_metadata.tables[table].columns
        assert {
            column.name: _INFORMATION_SCHEMA[column.type.compile(dialect=postgresql.dialect())]
            for column in columns
        } == frozen
        assert table in EXECUTION_ROOT_TABLES


def _shape(connection, table):
    columns = {
        row.column_name: row.data_type
        for row in connection.execute(
            sa.text(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = :table"
            ),
            {"table": table},
        )
    }
    grants = {
        (row.grantee, row.privilege_type)
        for row in connection.execute(
            sa.text(
                "SELECT grantee, privilege_type FROM information_schema.role_table_grants "
                "WHERE table_name = :table AND grantee LIKE 'opencitadel_execution_%'"
            ),
            {"table": table},
        )
    }
    updatable = {
        (row.grantee, row.column_name)
        for row in connection.execute(
            sa.text(
                "SELECT grantee, column_name FROM information_schema.column_privileges "
                "WHERE table_name = :table AND privilege_type = 'UPDATE' "
                "AND grantee LIKE 'opencitadel_execution_%'"
            ),
            {"table": table},
        )
    }
    secured = connection.execute(
        sa.text("SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE relname = :t"),
        {"t": table},
    ).scalar_one()
    policies = connection.execute(
        sa.text("SELECT count(*) FROM pg_policies WHERE tablename = :table"), {"table": table}
    ).scalar_one()
    return columns, grants, updatable, secured, policies


def test_fresh_and_upgrade_paths_create_the_same_secured_tables(isolated_database):  # noqa: F811
    migration = _migration()
    engine, config = isolated_database
    command.upgrade(config, "head")
    read_insert = {(role, p) for role in (API, KERNEL) for p in ("SELECT", "INSERT")}
    expected = {
        migration.PRINCIPALS: (migration.PRINCIPAL_COLUMNS, read_insert, set(), True, 4),
        migration.GRANTS: (
            migration.GRANT_COLUMNS,
            read_insert,
            {(role, c) for role in (API, KERNEL) for c in ("revoked_at", "revoked_reason")},
            True,
            4,
        ),
    }
    with engine.begin() as connection:
        _configure_migration(connection)
        fresh = {table: _shape(connection, table) for table in expected}
    assert fresh == expected

    command.downgrade(config, BEFORE)
    with engine.begin() as connection:
        _configure_migration(connection)
        assert not any(sa.inspect(connection).has_table(table) for table in expected)

    # An existing 0061 database gets the explicit DDL.
    command.upgrade(config, HEAD)
    with engine.begin() as connection:
        _configure_migration(connection)
        assert {table: _shape(connection, table) for table in expected} == expected
