"""0067evidence_sign_keys_anchors: frozen DDL, column grants, definer function, RLS."""

import ast
import hashlib
import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command
from tests.app.alembic.test_execution_view_migration import (  # noqa: F401
    _configure_migration,
    isolated_database,
)

BEFORE = "0066mcp_input_requests"
HEAD = "0067evidence_sign_keys_anchors"
PATH = Path("alembic/versions/0067evidence_sign_keys_anchors.py")
API = "opencitadel_execution_api"
KERNEL = "opencitadel_execution_kernel"
# sha256 of the policy statements frozen at this revision (never the live builder).
FROZEN_POLICY_DIGEST = "704ca33e228a7ec8bc0b719f14acaae368c764ae15634ab653b8ab804e1fc07c"


def _migration():
    spec = importlib.util.spec_from_file_location("migration_0067", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_0067_follows_0066_and_imports_no_live_builder():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    assert scripts.get_revision(HEAD).down_revision == BEFORE
    # Present in the single chain (later revisions may follow it).
    (head,) = scripts.get_heads()
    assert HEAD in {revision.revision for revision in scripts.iterate_revisions(head, "base")}
    assert len(HEAD) <= 32  # alembic_version.version_num is varchar(32)
    imported = {
        node.module if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(ast.parse(PATH.read_text()))
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    }
    assert imported == {"sqlalchemy", "alembic"}


def test_frozen_policies_match_their_literal_snapshot():
    statements = _migration().all_policy_statements()
    assert hashlib.sha256("\n".join(statements).encode()).hexdigest() == FROZEN_POLICY_DIGEST
    migration = _migration()
    # Key writes are system-only; auditors never write; reads need a valid context.
    assert "is_admin" not in migration.KEY_WRITE
    assert migration.KEY_SELECT == "opencitadel_authorization_valid()"


def _shape(connection):
    migration = _migration()
    columns = {
        table: {
            row.column_name: row.data_type
            for row in connection.execute(
                sa.text(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = :table"
                ),
                {"table": table},
            )
        }
        for table in (migration.KEYS, migration.ANCHORS)
    }
    table_grants = {
        (row.table_name, row.grantee, row.privilege_type)
        for row in connection.execute(
            sa.text(
                "SELECT table_name, grantee, privilege_type "
                "FROM information_schema.role_table_grants "
                "WHERE table_name IN ('evidence_signing_keys', 'evidence_anchors') "
                "AND grantee LIKE 'opencitadel_execution_%'"
            )
        )
    }
    column_grants = {
        (row.grantee, row.column_name, row.privilege_type)
        for row in connection.execute(
            sa.text(
                "SELECT grantee, column_name, privilege_type "
                "FROM information_schema.column_privileges "
                "WHERE table_name = 'evidence_signing_keys' "
                "AND grantee LIKE 'opencitadel_execution_%' "
                "AND privilege_type IN ('SELECT', 'UPDATE')"
            )
        )
    }
    secured = {
        row.relname: row.secured
        for row in connection.execute(
            sa.text(
                "SELECT relname, relrowsecurity AND relforcerowsecurity AS secured FROM pg_class "
                "WHERE relname IN ('evidence_signing_keys', 'evidence_anchors')"
            )
        )
    }
    executes = {
        role: connection.scalar(
            sa.text(
                "SELECT has_function_privilege(:role, "
                "'public.opencitadel_evidence_signing_private_key()', 'EXECUTE')"
            ),
            {"role": role},
        )
        for role in (API, KERNEL)
    }
    public_execute = connection.scalar(
        sa.text(
            "SELECT bool_or(acl.grantee = 0) FROM pg_proc p, aclexplode(p.proacl) acl "
            "WHERE p.proname = 'opencitadel_evidence_signing_private_key'"
        )
    )
    definer = connection.scalar(
        sa.text(
            "SELECT prosecdef FROM pg_proc WHERE proname = "
            "'opencitadel_evidence_signing_private_key'"
        )
    )
    return columns, table_grants, column_grants, secured, executes, public_execute, definer


def test_fresh_upgrade_secures_private_keys_and_downgrade_guards_issued_keys(
    isolated_database,  # noqa: F811
):
    engine, config = isolated_database
    migration = _migration()
    command.upgrade(config, "head")
    with engine.begin() as connection:
        _configure_migration(connection)
        columns, table_grants, column_grants, secured, executes, public_execute, definer = _shape(
            connection
        )
        indexes = {
            row.indexname: row.indexdef
            for row in connection.execute(
                sa.text("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = :t"),
                {"t": migration.KEYS},
            )
        }
    assert columns == {
        migration.KEYS: migration.KEY_COLUMNS,
        migration.ANCHORS: migration.ANCHOR_COLUMNS,
    }
    # Column-level SELECT/UPDATE are not table grants; the kernel has nothing.
    assert table_grants == {
        ("evidence_signing_keys", API, "INSERT"),
        ("evidence_anchors", API, "SELECT"),
        ("evidence_anchors", API, "INSERT"),
    }
    assert {(column, privilege) for _role, column, privilege in column_grants} == {
        *((column, "SELECT") for column in migration.KEY_PUBLIC_COLUMNS),
        *((column, "UPDATE") for column in migration.KEY_UPDATABLE_COLUMNS),
    }
    assert {role for role, _column, _privilege in column_grants} == {API}
    assert ("private_key_ciphertext", "SELECT") not in {
        (column, privilege) for _role, column, privilege in column_grants
    }
    assert secured == {migration.KEYS: True, migration.ANCHORS: True}
    assert executes == {API: True, KERNEL: False}
    assert not public_execute
    assert definer is True
    assert "WHERE (retired_at IS NULL)" in indexes["uq_evidence_signing_keys_active"]
    assert "UNIQUE" in indexes["uq_evidence_signing_keys_active"]

    # A second active key is impossible; retiring without erasing the key is refused.
    insert = sa.text(
        "INSERT INTO evidence_signing_keys (key_id, algorithm, public_key, "
        "private_key_ciphertext, kek_id) VALUES (:id, 'ed25519', :pk, :ct, :kek)"
    )
    with engine.begin() as connection:
        _configure_migration(connection)
        connection.execute(insert, {"id": "k-1", "pk": b"\x01" * 32, "ct": b"c", "kek": "k1"})
    for statement, params in (
        (insert, {"id": "k-2", "pk": b"\x02" * 32, "ct": b"c", "kek": "k1"}),
        (
            sa.text("UPDATE evidence_signing_keys SET retired_at = now(), valid_until = now()"),
            {},
        ),
        (insert, {"id": "Bad Id", "pk": b"\x02" * 32, "ct": None, "kek": None}),
        (insert, {"id": "k-3", "pk": b"\x02" * 31, "ct": None, "kek": None}),
    ):
        with engine.connect() as connection:
            _configure_migration(connection)
            with pytest.raises(sa.exc.IntegrityError):
                connection.execute(statement, params)
            connection.rollback()

    # Issued keys block the downgrade (their public keys verify issued packages).
    with pytest.raises(RuntimeError, match="evidence_signing_keys holds signing keys"):
        command.downgrade(config, BEFORE)
    with engine.begin() as connection:
        _configure_migration(connection)
        connection.execute(sa.text("DELETE FROM evidence_signing_keys"))
    command.downgrade(config, BEFORE)
    with engine.begin() as connection:
        _configure_migration(connection)
        inspector = sa.inspect(connection)
        assert not inspector.has_table(migration.KEYS)
        assert not inspector.has_table(migration.ANCHORS)
        assert not connection.scalar(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM pg_proc "
                "WHERE proname = 'opencitadel_evidence_signing_private_key')"
            )
        )

    command.upgrade(config, HEAD)
    with engine.begin() as connection:
        _configure_migration(connection)
        assert _shape(connection)[:5] == (
            columns,
            table_grants,
            column_grants,
            secured,
            executes,
        )
