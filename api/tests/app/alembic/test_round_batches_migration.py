"""P3-02: approval batch / lineage projection columns (0048round_batches)."""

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

_APPROVAL_COLUMNS = ("batch_id", "root_run_id", "parent_run_id", "delegation_id", "invocation_id")


def _migration():
    spec = importlib.util.spec_from_file_location(
        "round_batches_migration", Path("alembic/versions/0048round_batches.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _shape(connection) -> tuple[dict, dict, set[str], str]:
    inspector = sa.inspect(connection)
    run_columns = {c["name"]: c for c in inspector.get_columns("execution_run_projection")}
    approval_columns = {
        c["name"]: c for c in inspector.get_columns("execution_approval_projection")
    }
    indexes = {i["name"] for i in inspector.get_indexes("execution_approval_projection")}
    status_check = connection.scalar(
        sa.text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'ck_execution_approval_projection_status'"
        )
    )
    return run_columns, approval_columns, indexes, status_check


def test_round_batches_revision_follows_usage_fact_latency():
    migration = _migration()
    assert migration.revision == "0048round_batches"
    assert migration.down_revision == "0047usage_fact_latency"
    # Later revisions may follow; 0048 must stay on the single head's chain.
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    (head,) = script.get_heads()
    assert "0048round_batches" in {rev.revision for rev in script.walk_revisions("base", head)}


def test_upgrade_adds_pending_approval_count_and_batch_columns(isolated_database):  # noqa: F811
    engine, config = isolated_database
    command.upgrade(config, "head")
    with engine.begin() as connection:
        _configure_migration(connection)
        run_columns, approval_columns, indexes, status_check = _shape(connection)
        count = run_columns["pending_approval_count"]
        assert count["nullable"] is False
        assert str(count["default"]) == "0"
        for name in _APPROVAL_COLUMNS:
            assert approval_columns[name]["nullable"] is True
            assert isinstance(approval_columns[name]["type"], sa.UUID)
        assert "ix_execution_approval_projection_batch" in indexes
        assert "declined_with_feedback" in status_check
        kernel = connection.scalar(sa.text("SELECT current_setting('app.execution_runtime_role')"))
        for permission in ("SELECT", "INSERT", "UPDATE"):
            assert connection.scalar(
                sa.text("SELECT has_table_privilege(:role, 'execution_approval_projection', :p)"),
                {"role": kernel, "p": permission},
            )
        assert connection.scalar(
            sa.text("SELECT has_table_privilege(:role, 'execution_run_projection', 'UPDATE')"),
            {"role": kernel},
        )


def test_upgrade_from_previous_head_matches_greenfield_and_is_reversible(isolated_database):  # noqa: F811
    engine, config = isolated_database
    command.upgrade(config, "head")
    with engine.begin() as connection:
        _configure_migration(connection)
        greenfield = _shape(connection)
    # Recreate the 0047 shape, then walk the forward revision again.
    command.downgrade(config, "0047usage_fact_latency")
    with engine.begin() as connection:
        _configure_migration(connection)
        run_columns, approval_columns, indexes, status_check = _shape(connection)
        assert "pending_approval_count" not in run_columns
        assert not set(_APPROVAL_COLUMNS) & approval_columns.keys()
        assert "ix_execution_approval_projection_batch" not in indexes
        assert "declined_with_feedback" not in status_check
    command.upgrade(config, "head")
    with engine.begin() as connection:
        _configure_migration(connection)
        upgraded = _shape(connection)
        # Re-running the idempotent body on the current shape is a no-op.
        _migration().upgrade_connection(connection)
        assert _shape(connection)[2:] == upgraded[2:]
    assert {k: str(v["type"]) for k, v in upgraded[0].items()} == {
        k: str(v["type"]) for k, v in greenfield[0].items()
    }
    assert {k: str(v["type"]) for k, v in upgraded[1].items()} == {
        k: str(v["type"]) for k, v in greenfield[1].items()
    }
    assert upgraded[2:] == greenfield[2:]


def _insert_run(connection, run_id, state: str) -> None:
    connection.execute(
        sa.text(
            "INSERT INTO execution_run_projection (run_id, family, source_entity_type, "
            "source_entity_id, execution_policy_revision_id, execution_policy_digest, status, "
            "correlation_id, owner_user_id, stream_version, last_event_position, state, "
            "state_hash, last_event_hash, created_at, updated_at) VALUES (:run_id, 'agent', "
            "'session', 's-1', :run_id, :digest, 'waiting', :run_id, 'owner-1', 3, 3, "
            "CAST(:state AS jsonb), :digest, :digest, now(), now())"
        ),
        {"run_id": run_id, "state": state, "digest": "0" * 64},
    )


def test_upgrade_backfills_pending_count_of_runs_projected_before_0048(isolated_database):  # noqa: F811
    from uuid import uuid4

    engine, config = isolated_database
    command.upgrade(config, "0047usage_fact_latency")
    waiting, idle, legacy = uuid4(), uuid4(), uuid4()
    pending = [{"approval_id": str(uuid4()), "subject_digest": "a" * 64} for _ in range(2)]
    with engine.begin() as connection:
        _configure_migration(connection)
        import json

        _insert_run(connection, waiting, json.dumps({"pending_approvals": pending}))
        _insert_run(connection, idle, json.dumps({"pending_approvals": []}))
        # A snapshot without the key (or with a non-array value) counts as none.
        _insert_run(connection, legacy, json.dumps({"pending_approval": None}))
    command.upgrade(config, "0048round_batches")

    def counts(connection):
        return dict(
            connection.execute(
                sa.text("SELECT run_id, pending_approval_count FROM execution_run_projection")
            ).all()
        )

    with engine.begin() as connection:
        _configure_migration(connection)
        assert counts(connection) == {waiting: 2, idle: 0, legacy: 0}
        # The pending-approval lookup's prefilter now admits the waiting Run.
        assert (
            connection.scalar(
                sa.text(
                    "SELECT run_id FROM execution_run_projection WHERE pending_approval_count > 0 "
                    "AND state->'pending_approvals' @> CAST(:probe AS jsonb)"
                ),
                {"probe": json.dumps([{"approval_id": pending[1]["approval_id"]}])},
            )
            == waiting
        )
        _migration().upgrade_connection(connection)
        assert counts(connection) == {waiting: 2, idle: 0, legacy: 0}
