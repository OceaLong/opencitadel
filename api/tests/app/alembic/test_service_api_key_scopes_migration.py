"""0058service_api_key_scopes: legacy marking, and a downgrade that fails closed.

Upgrading marks every live pre-scope key ``legacy_full`` (unchanged behaviour).
Downgrading drops the scopes and the team binding, so every scoped key is
revoked first: after a downgrade/upgrade round trip such a key cannot
authenticate and is never re-marked ``legacy_full`` (no privilege widening).
"""

import sqlalchemy as sa

from alembic import command
from tests.app.alembic.test_execution_view_migration import (  # noqa: F401
    _configure_migration,
    isolated_database,
)

BEFORE = "0057approval_audit_outbox"


def _keys(connection) -> dict[str, dict]:
    columns = {c["name"] for c in sa.inspect(connection).get_columns("service_api_keys")}
    selected = ", ".join(
        name for name in ("id", "revoked_at", "legacy_full", "team_id") if name in columns
    )
    return {
        row["id"]: dict(row)
        for row in connection.execute(
            sa.text(f"SELECT {selected} FROM service_api_keys")
        ).mappings()
    }


def test_round_trip_revokes_scoped_keys_and_never_widens_them(isolated_database):  # noqa: F811
    engine, config = isolated_database
    command.upgrade(config, BEFORE)
    with engine.begin() as connection:
        _configure_migration(connection)
        connection.execute(
            sa.text("INSERT INTO users (id, email, username) VALUES ('u1', 'u1@test.local', 'u1')")
        )
        connection.execute(sa.text("INSERT INTO teams (id, name) VALUES ('team-a', 'A')"))
        connection.execute(
            sa.text(
                "INSERT INTO service_api_keys (id, owner_user_id, name, key_hash, prefix) "
                "VALUES ('old', 'u1', 'old', 'h-old', 'oc_'), "
                "('old-revoked', 'u1', 'r', 'h-revoked', 'oc_')"
            )
        )
        connection.execute(
            sa.text("UPDATE service_api_keys SET revoked_at = now() WHERE id = 'old-revoked'")
        )

    command.upgrade(config, "head")
    with engine.begin() as connection:
        _configure_migration(connection)
        keys = _keys(connection)
        assert keys["old"]["legacy_full"] is True
        # A revoked key never authenticates again; it is not marked.
        assert keys["old-revoked"]["legacy_full"] is False
        connection.execute(
            sa.text(
                "INSERT INTO service_api_keys (id, owner_user_id, name, key_hash, prefix, team_id) "
                "VALUES ('scoped', 'u1', 'scoped', 'h-scoped', 'oc_', 'team-a')"
            )
        )
        connection.execute(
            sa.text(
                "INSERT INTO service_api_key_scopes (key_id, scope) VALUES ('scoped', 'runs:read')"
            )
        )
        indexes = {i["name"] for i in sa.inspect(connection).get_indexes("service_api_keys")}
        assert "ix_service_api_keys_team_id" in indexes
        api, kernel = connection.execute(
            sa.text(
                "SELECT current_setting('app.runtime_database_role'),"
                "current_setting('app.execution_runtime_role')"
            )
        ).one()
        privilege = "SELECT has_table_privilege(:role, :table, :p)"
        for table, api_allowed in (
            ("service_api_key_scopes", {"SELECT", "INSERT", "DELETE"}),
            ("service_api_key_tasks", {"SELECT", "INSERT"}),
        ):
            for permission in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                params = {"table": table, "p": permission}
                assert connection.scalar(sa.text(privilege), {"role": api, **params}) is (
                    permission in api_allowed
                )
                assert connection.scalar(sa.text(privilege), {"role": kernel, **params}) is False

    command.downgrade(config, BEFORE)
    with engine.begin() as connection:
        _configure_migration(connection)
        keys = _keys(connection)
        assert "legacy_full" not in keys["scoped"]
        assert not sa.inspect(connection).has_table("service_api_key_tasks")
        # Fail closed: the scoped key stops working instead of becoming unscoped.
        assert keys["scoped"]["revoked_at"] is not None
        assert keys["old"]["revoked_at"] is None

    command.upgrade(config, "head")
    with engine.begin() as connection:
        _configure_migration(connection)
        keys = _keys(connection)
        assert keys["scoped"]["revoked_at"] is not None
        assert keys["scoped"]["legacy_full"] is False
        assert keys["old"]["legacy_full"] is True
        assert keys["old"]["revoked_at"] is None
        # The authentication lookup (revoked_at IS NULL) no longer finds it.
        assert (
            connection.scalar(
                sa.text(
                    "SELECT count(*) FROM service_api_keys "
                    "WHERE key_hash = 'h-scoped' AND revoked_at IS NULL"
                )
            )
            == 0
        )
