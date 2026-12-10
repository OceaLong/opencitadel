"""0070delegated_usage_summary: summary usage links delegated children; downgrade restores 0014."""

import ast
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command
from tests.app.alembic.test_execution_view_migration import (  # noqa: F401
    _configure_migration,
    isolated_database,
)

BEFORE = "0069session_skill_bindings"
HEAD = "0070delegated_usage_summary"
PATH = Path("alembic/versions/0070delegated_usage_summary.py")
ORIGINAL = Path("alembic/versions/0014evaluation_summary.py")


def _module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_0070_follows_0069_and_is_literal_sql():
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
    migration = _module(PATH, "migration_0070")
    # Downgrade restores exactly the 0014 body; upgrade only adds the delegated link.
    original = _module(ORIGINAL, "migration_0014").FUNCTION
    restored = original.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
    assert restored == migration.PREVIOUS
    assert "b.body->>'source_entity_type'='delegation'" in migration.FUNCTION
    assert "delegation" not in migration.PREVIOUS


def _body(connection):
    return connection.execute(
        sa.text("SELECT prosrc FROM pg_proc WHERE proname='opencitadel_e11_snapshot'")
    ).scalar_one()


def _owner_and_grants(connection):
    return connection.execute(
        sa.text(
            "SELECT pg_get_userbyid(proowner), proacl::text, prosecdef FROM pg_proc "
            "WHERE proname='opencitadel_e11_snapshot'"
        )
    ).one()


def test_upgrade_links_delegated_children_and_downgrade_restores(isolated_database):  # noqa: F811
    engine, config = isolated_database
    command.upgrade(config, "head")
    with engine.begin() as connection:
        _configure_migration(connection)
        assert "'delegation'" in _body(connection)
        upgraded = _owner_and_grants(connection)
    command.downgrade(config, BEFORE)
    with engine.begin() as connection:
        _configure_migration(connection)
        assert "'delegation'" not in _body(connection)
        # Same owner, ACL and SECURITY DEFINER either way (CREATE OR REPLACE).
        assert _owner_and_grants(connection) == upgraded
    command.upgrade(config, HEAD)
    with engine.begin() as connection:
        _configure_migration(connection)
        assert "'delegation'" in _body(connection)
