"""MCP negotiation record (Phase 3, P3-10).

``integration_mcp_negotiation``: one row per MCP server (``server_id``, the
integration runtime id) holding what its latest session negotiated at
``initialize`` -- ``protocol_version``, the server ``capabilities`` (bounded
JSON) and ``negotiated_at`` -- plus its latest tool listing (``tools_digest``,
order-insensitive, ``tools_listed_at``) and the ``notifications/tools/
list_changed`` it sent (``list_changed_at``, ``list_changed_count``).
``owner_user_id`` / ``team_id`` are copied from the integration (both NULL for
a global one). A runtime record, not a projection.

Only the execution kernel writes it, under the system authorization; the API
role may read it. RLS: system/admin read and write, auditors read; no user
workspace access (frozen literal predicates below).

Everything here is frozen literal SQL (DDL, grants and policies).
"""

import sqlalchemy as sa

from alembic import op

revision = "0068mcp_negotiation"
down_revision = "0067evidence_sign_keys_anchors"
branch_labels = None
depends_on = None

TABLE = "integration_mcp_negotiation"
# Frozen column shapes (information_schema data types).
COLUMNS = {
    "server_id": "character varying",
    "owner_user_id": "character varying",
    "team_id": "character varying",
    "protocol_version": "character varying",
    "capabilities": "jsonb",
    "negotiated_at": "timestamp with time zone",
    "tools_digest": "character varying",
    "tools_listed_at": "timestamp with time zone",
    "list_changed_at": "timestamp with time zone",
    "list_changed_count": "integer",
}
CREATE = """
CREATE TABLE integration_mcp_negotiation (
    server_id varchar(255) NOT NULL,
    owner_user_id varchar(255),
    team_id varchar(255),
    protocol_version varchar(64) NOT NULL,
    capabilities jsonb NOT NULL,
    negotiated_at timestamptz NOT NULL,
    tools_digest varchar(64),
    tools_listed_at timestamptz,
    list_changed_at timestamptz,
    list_changed_count integer DEFAULT 0 NOT NULL,
    PRIMARY KEY (server_id),
    CONSTRAINT ck_integration_mcp_negotiation_owner_scope CHECK (
        owner_user_id IS NULL OR team_id IS NULL
    ),
    CONSTRAINT ck_integration_mcp_negotiation_list_changed CHECK (list_changed_count >= 0),
    CONSTRAINT ck_integration_mcp_negotiation_capabilities CHECK (
        jsonb_typeof(capabilities) = 'object'
    )
)
"""

# Frozen predicates (system/admin; auditors read only), as of this revision.
_AUTHORIZATION_VALID = "opencitadel_authorization_valid()"
_AUDITOR = "COALESCE(current_setting('app.is_auditor', true), 'false') = 'true'"
_SYSTEM_OR_ADMIN = (
    "(COALESCE(current_setting('app.auth_mode', true), 'anonymous') = 'system' OR "
    "COALESCE(current_setting('app.is_admin', true), 'false') = 'true')"
)


def statements(table: str = TABLE) -> list[str]:
    """The tenant policies of the table at this revision."""
    select = f"{_AUTHORIZATION_VALID} AND ({_AUDITOR} OR ({_SYSTEM_OR_ADMIN}))"
    write = f"{_AUTHORIZATION_VALID} AND ((NOT {_AUDITOR}) AND ({_SYSTEM_OR_ADMIN}))"
    prefix = f"{table}_tenant"
    return [
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
        f"DROP POLICY IF EXISTS {prefix}_select ON {table}",
        f"DROP POLICY IF EXISTS {prefix}_insert ON {table}",
        f"DROP POLICY IF EXISTS {prefix}_update ON {table}",
        f"DROP POLICY IF EXISTS {prefix}_delete ON {table}",
        f"CREATE POLICY {prefix}_select ON {table} FOR SELECT USING ({select})",
        f"CREATE POLICY {prefix}_insert ON {table} FOR INSERT WITH CHECK ({write})",
        f"CREATE POLICY {prefix}_update ON {table} FOR UPDATE USING ({write}) WITH CHECK ({write})",
        f"CREATE POLICY {prefix}_delete ON {table} FOR DELETE USING ({write})",
    ]


def _columns(bind) -> dict[str, str]:
    return {
        row.column_name: row.data_type
        for row in bind.execute(
            sa.text(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = :table"
            ),
            {"table": TABLE},
        )
    }


def upgrade():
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

    if sa.inspect(bind).has_table(TABLE):
        if _columns(bind) != COLUMNS:
            raise RuntimeError(f"unexpected {TABLE} shape")
    else:
        op.execute(CREATE)

    # The kernel records negotiations and listings; the API may read them.
    # Nobody deletes (a removed server's row is inert).
    op.execute(f"REVOKE ALL ON {TABLE} FROM PUBLIC, {quote(api)}, {quote(kernel)}")
    op.execute(f"GRANT SELECT, INSERT ON {TABLE} TO {quote(kernel)}")
    op.execute(
        f"GRANT UPDATE (owner_user_id, team_id, protocol_version, capabilities, negotiated_at, "
        f"tools_digest, tools_listed_at, list_changed_at, list_changed_count) "
        f"ON {TABLE} TO {quote(kernel)}"
    )
    op.execute(f"GRANT SELECT ON {TABLE} TO {quote(api)}")
    for statement in statements():
        op.execute(statement)


def downgrade():
    op.execute(f"DROP TABLE IF EXISTS {TABLE}")
