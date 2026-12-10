"""0069session_skill_bindings: frozen shape equals the ORM; upgrade backfills, downgrade drops."""

import ast
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import postgresql

from alembic import command
from app.infrastructure.models.registry import model_metadata
from tests.app.alembic.test_execution_view_migration import (  # noqa: F401
    _configure_migration,
    isolated_database,
)

BEFORE = "0068mcp_negotiation"
HEAD = "0069session_skill_bindings"
PATH = Path("alembic/versions/0069session_skill_bindings.py")
_TYPES = {"JSONB": "jsonb", "VARCHAR(255)": "character varying"}


def _migration():
    spec = importlib.util.spec_from_file_location("migration_0069", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_0069_follows_0068_on_the_single_chain_and_imports_no_live_builder():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    assert scripts.get_revision(HEAD).down_revision == BEFORE
    (head,) = scripts.get_heads()
    assert HEAD in {revision.revision for revision in scripts.iterate_revisions(head, "base")}
    assert len(HEAD) <= 32
    imported = {
        node.module if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(ast.parse(PATH.read_text()))
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    }
    assert imported == {"sqlalchemy", "alembic"}


def test_frozen_columns_and_checks_match_the_orm():
    migration = _migration()
    for table, columns in migration.COLUMNS.items():
        orm = model_metadata.tables[table]
        for name, (data_type, nullable, _) in columns.items():
            column = orm.columns[name]
            assert _TYPES[column.type.compile(dialect=postgresql.dialect())] == data_type
            assert column.nullable is (nullable == "YES")
        constraint, expression = migration.CHECKS[table]
        checks = {
            item.name: str(item.sqltext)
            for item in orm.constraints
            if isinstance(item, sa.CheckConstraint)
        }
        assert checks[constraint] == expression


def _columns(connection, table):
    return {
        row.column_name: (row.data_type, row.is_nullable)
        for row in connection.execute(
            sa.text(
                "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = :table"
            ),
            {"table": table},
        )
    }


def test_upgrade_adds_backfills_and_checks_and_downgrade_drops(isolated_database):  # noqa: F811
    engine, config = isolated_database
    command.upgrade(config, "head")
    command.downgrade(config, BEFORE)
    with engine.begin() as connection:
        _configure_migration(connection)
        assert "skill_bindings" not in _columns(connection, "sessions")
        assert "metadata" not in _columns(connection, "skills")
        connection.execute(sa.text("INSERT INTO skills (id, slug) VALUES ('sk-1', 'sk-1')"))
        connection.execute(
            sa.text(
                "INSERT INTO sessions (id, title, skill_id) VALUES "
                "('s-primary', 't', 'sk-1'), ('s-none', 't', NULL)"
            )
        )
    command.upgrade(config, HEAD)
    with engine.begin() as connection:
        _configure_migration(connection)
        for table, columns in _migration().COLUMNS.items():
            found = _columns(connection, table)
            for name, (data_type, nullable, _) in columns.items():
                assert found[name] == (data_type, nullable)
        rows = {
            row.id: row.skill_bindings
            for row in connection.execute(sa.text("SELECT id, skill_bindings FROM sessions"))
        }
        assert rows == {"s-none": [], "s-primary": [{"skill_id": "sk-1", "primary": True}]}
        assert tuple(
            connection.execute(
                sa.text("SELECT metadata, license FROM skills WHERE id = 'sk-1'")
            ).one()
        ) == ({}, None)
    for statement in (
        "UPDATE sessions SET skill_bindings = '{}'::jsonb WHERE id = 's-none'",
        "UPDATE skills SET metadata = '[]'::jsonb WHERE id = 'sk-1'",
    ):
        with engine.begin() as connection:
            _configure_migration(connection)
            try:
                connection.execute(sa.text(statement))
            except sa.exc.IntegrityError:
                continue
            raise AssertionError(f"CHECK did not reject: {statement}")
