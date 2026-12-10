"""0060approval_preview_fields: frozen shape equals the ORM, and it is the head."""

import importlib.util
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import postgresql

from app.infrastructure.models.registry import model_metadata

_TYPES = {"VARCHAR(32)": "varchar(32)", "TEXT": "text"}


def _migration():
    spec = importlib.util.spec_from_file_location(
        "migration_0060", Path("alembic/versions/0060approval_preview_fields.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_0060_follows_0059():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    revision = scripts.get_revision("0060approval_preview_fields")
    assert revision.down_revision == "0059integration_secrets"


def test_frozen_preview_columns_match_the_orm():
    migration = _migration()
    table = model_metadata.tables["execution_approval_projection"]
    for name, (_, ddl) in migration.COLUMNS.items():
        column = table.columns[name]
        assert column.nullable
        assert _TYPES[column.type.compile(dialect=postgresql.dialect())] == ddl
