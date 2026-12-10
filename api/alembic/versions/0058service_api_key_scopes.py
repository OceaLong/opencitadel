"""Service API key scopes, team binding and the legacy_full marker (Phase 4, P4-06).

* ``service_api_key_scopes(key_id, scope)``: the scopes a key declared at
  creation (``a2a:invoke``, ``runs:read``, ``approvals:decide``,
  ``kb:read:{id}``). RLS follows the parent key (owner only); the API role
  reads and writes it, the kernel role has no access.
* ``service_api_key_tasks(key_id, session_id)``: the A2A tasks (sessions) a
  key started. A key holding ``a2a:invoke`` but not ``runs:read`` may read
  only these. Same RLS and grants as the scope table (no DELETE: rows go with
  their key or session).
* ``service_api_keys.team_id``: the team a key is bound to (NULL: the owner's
  personal workspace only; indexed); removing the team removes its keys.
* ``service_api_keys.legacy_full``: keys minted before scopes existed. Every
  live key without a declared scope is marked here and keeps its full
  pre-upgrade behaviour (no breakage on upgrade); new keys must declare scopes.
  Revoked keys never authenticate again and are not marked.

Downgrade fails closed: dropping scopes and team bindings would turn a scoped
or team-bound key into an unrestricted one (and a later upgrade would mark it
``legacy_full``), so every live non-legacy key is revoked first.

The schema is frozen here as explicit DDL. A fresh install that already
created it from live metadata in 0001 is shape-checked and its broad kernel
grant on the scope table is removed.
"""

import logging

import sqlalchemy as sa

from alembic import op

revision = "0058service_api_key_scopes"
down_revision = "0057approval_audit_outbox"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

KEYS = "service_api_keys"
SCOPES = "service_api_key_scopes"
TASKS = "service_api_key_tasks"

SCOPE_COLUMNS = {"key_id": "character varying", "scope": "text"}
TASK_COLUMNS = {"key_id": "character varying", "session_id": "character varying"}
KEY_COLUMNS = {"team_id": ("character varying", "YES"), "legacy_full": ("boolean", "NO")}

CREATE_SCOPES = f"""
CREATE TABLE {SCOPES} (
    key_id varchar(255) NOT NULL REFERENCES {KEYS} (id) ON DELETE CASCADE,
    scope text NOT NULL,
    PRIMARY KEY (key_id, scope)
)
"""
CREATE_TASKS = f"""
CREATE TABLE {TASKS} (
    key_id varchar(255) NOT NULL REFERENCES {KEYS} (id) ON DELETE CASCADE,
    session_id varchar(255) NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
    PRIMARY KEY (key_id, session_id)
)
"""
ADD_KEY_COLUMNS = (
    f"ALTER TABLE {KEYS} ADD COLUMN team_id varchar(255) REFERENCES teams (id) ON DELETE CASCADE",
    f"ALTER TABLE {KEYS} ADD COLUMN legacy_full boolean NOT NULL DEFAULT false",
)
TEAM_INDEX = f"CREATE INDEX IF NOT EXISTS ix_service_api_keys_team_id ON {KEYS} (team_id)"
MARK_LEGACY = (
    f"UPDATE {KEYS} SET legacy_full = true "
    "WHERE revoked_at IS NULL "
    f"AND NOT EXISTS (SELECT 1 FROM {SCOPES} WHERE {SCOPES}.key_id = {KEYS}.id)"
)
REVOKE_SCOPED = (
    f"UPDATE {KEYS} SET revoked_at = now() WHERE legacy_full = false AND revoked_at IS NULL"
)


def _columns(bind, table: str) -> dict[str, tuple[str, str]]:
    return {
        row.column_name: (row.data_type, row.is_nullable)
        for row in bind.execute(
            sa.text(
                "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = :table"
            ),
            {"table": table},
        )
    }


def upgrade():
    from app.infrastructure.security.tenant_rls import child_predicate, policy_statements

    bind = op.get_bind()
    api, kernel = bind.execute(
        sa.text(
            "SELECT current_setting('app.runtime_database_role'),"
            "current_setting('app.execution_runtime_role')"
        )
    ).one()
    if not api or not kernel or api == kernel:
        raise RuntimeError("distinct runtime roles required")
    quote = bind.dialect.identifier_preparer.quote

    found = _columns(bind, KEYS)
    present = [name for name in KEY_COLUMNS if name in found]
    if not present:
        for statement in ADD_KEY_COLUMNS:
            op.execute(statement)
    elif {name: found[name] for name in present} != KEY_COLUMNS:
        # A fresh install created both from live metadata in 0001.
        raise RuntimeError(f"unexpected {KEYS} shape")
    op.execute(TEAM_INDEX)

    # Keys are an API concern; the kernel never authenticates service keys.
    for table, columns, create, privileges in (
        (SCOPES, SCOPE_COLUMNS, CREATE_SCOPES, "SELECT, INSERT, DELETE"),
        (TASKS, TASK_COLUMNS, CREATE_TASKS, "SELECT, INSERT"),
    ):
        if sa.inspect(bind).has_table(table):
            # A fresh install created it from live metadata in 0001.
            shape = {name: kind for name, (kind, _) in _columns(bind, table).items()}
            if shape != columns:
                raise RuntimeError(f"unexpected {table} shape")
        else:
            op.execute(create)
        op.execute(f"REVOKE ALL ON {table} FROM PUBLIC, {quote(api)}, {quote(kernel)}")
        op.execute(f"GRANT {privileges} ON {table} TO {quote(api)}")
        for statement in policy_statements(
            table, inherited_predicate=child_predicate(table, KEYS, "key_id", "id")
        ):
            op.execute(statement)

    # Existing keys (none declares a scope yet) keep their full behaviour.
    op.execute(MARK_LEGACY)


def downgrade():
    # Fail closed before the scopes / team binding disappear (never widen a key).
    revoked = op.get_bind().execute(sa.text(REVOKE_SCOPED)).rowcount
    logger.warning("0058 downgrade revoked %d scoped service API key(s)", revoked)
    op.execute(f"DROP TABLE IF EXISTS {TASKS}")
    op.execute(f"DROP TABLE IF EXISTS {SCOPES}")
    op.execute(f"ALTER TABLE {KEYS} DROP COLUMN IF EXISTS legacy_full")
    op.execute(f"ALTER TABLE {KEYS} DROP COLUMN IF EXISTS team_id")
