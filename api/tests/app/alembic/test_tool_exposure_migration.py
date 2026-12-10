"""0061tool_exposure: the frozen projection shape equals the ORM."""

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

BEFORE = "0060approval_preview_fields"
HEAD = "0061tool_exposure"
TABLE = "execution_tool_exposure"
_INFORMATION_SCHEMA = {
    "UUID": "uuid",
    "VARCHAR(255)": "character varying",
    "VARCHAR(16)": "character varying",
    "INTEGER": "integer",
    "TIMESTAMP WITH TIME ZONE": "timestamp with time zone",
}


def _migration():
    spec = importlib.util.spec_from_file_location(
        "migration_0061", Path("alembic/versions/0061tool_exposure.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_0061_follows_0060():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    assert scripts.get_revision(HEAD).down_revision == BEFORE


def test_frozen_tool_exposure_columns_match_the_orm():
    table = model_metadata.tables[TABLE]
    assert {
        column.name: _INFORMATION_SCHEMA[column.type.compile(dialect=postgresql.dialect())]
        for column in table.columns
    } == _migration().COLUMNS
    assert [column.name for column in table.primary_key.columns] == ["run_id", "tool_name"]
    assert TABLE in EXECUTION_ROOT_TABLES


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
        sa.text("SELECT relrowsecurity FROM pg_class WHERE relname = :table"), {"table": TABLE}
    ).scalar_one()
    return columns, grants, secured


def test_fresh_and_upgrade_paths_create_the_same_secured_table(isolated_database):  # noqa: F811
    engine, config = isolated_database
    command.upgrade(config, "head")
    expected_grants = {
        ("opencitadel_execution_api", "SELECT"),
        *(
            ("opencitadel_execution_kernel", privilege)
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE")
        ),
    }
    with engine.begin() as connection:
        _configure_migration(connection)
        fresh = _shape(connection)
    assert fresh == (_migration().COLUMNS, expected_grants, True)

    command.downgrade(config, BEFORE)
    with engine.begin() as connection:
        _configure_migration(connection)
        assert not sa.inspect(connection).has_table(TABLE)

    # An existing 0060 database gets the explicit DDL.
    command.upgrade(config, HEAD)
    with engine.begin() as connection:
        _configure_migration(connection)
        assert _shape(connection) == fresh
        policies = connection.execute(
            sa.text("SELECT count(*) FROM pg_policies WHERE tablename = :table"),
            {"table": TABLE},
        ).scalar_one()
    assert policies > 0
