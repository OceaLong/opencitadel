"""MCP input requests (Phase 3, P3-10).

``execution_mcp_input_requests``: one row per server-initiated input request
(MCP ``elicitation/create``) raised during a tool invocation -- ``request_id``
(primary key), the ``run_id`` / ``invocation_id`` / ``activity_id`` /
``server_name`` it is bound to, ``kind`` (``elicitation``), ``status``
(``pending`` / ``answered`` / ``expired``), the sanitized ``message`` and
``requested_schema``, the requester's ``answer`` with ``answered_at`` /
``answered_by``, ``created_at`` and ``expires_at``.
The kernel role inserts pending rows and expires them; the API role records
answers. Not a projection. Tenant RLS as an execution root table (owner /
team columns plus the run-grant envelope clause on writes, the same
predicates 0065 freezes).

Everything here is frozen literal SQL (DDL, grants and policies); a test keeps
the policies equal to 0063's frozen predicates. A fresh install that already
created the table from live metadata in 0001 is shape-checked and its grants
narrowed.
"""

import sqlalchemy as sa

from alembic import op

revision = "0066mcp_input_requests"
down_revision = "0065run_plans"
branch_labels = None
depends_on = None

TABLE = "execution_mcp_input_requests"
# Frozen column shapes (information_schema data types).
COLUMNS = {
    "request_id": "uuid",
    "run_id": "uuid",
    "invocation_id": "uuid",
    "activity_id": "uuid",
    "server_name": "character varying",
    "kind": "character varying",
    "status": "character varying",
    "message": "text",
    "requested_schema": "jsonb",
    "answer": "jsonb",
    "created_at": "timestamp with time zone",
    "expires_at": "timestamp with time zone",
    "answered_at": "timestamp with time zone",
    "answered_by": "character varying",
    "owner_user_id": "character varying",
    "team_id": "character varying",
}
CREATE = """
CREATE TABLE execution_mcp_input_requests (
    request_id uuid NOT NULL,
    run_id uuid NOT NULL,
    invocation_id uuid NOT NULL,
    activity_id uuid NOT NULL,
    server_name varchar(255) NOT NULL,
    kind varchar(32) NOT NULL,
    status varchar(16) NOT NULL,
    message text NOT NULL,
    requested_schema jsonb NOT NULL,
    answer jsonb,
    created_at timestamptz DEFAULT now() NOT NULL,
    expires_at timestamptz NOT NULL,
    answered_at timestamptz,
    answered_by varchar(255),
    owner_user_id varchar(255),
    team_id varchar(255),
    PRIMARY KEY (request_id),
    CONSTRAINT ck_execution_mcp_input_requests_owner_scope CHECK (
        (owner_user_id IS NOT NULL AND team_id IS NULL)
        OR (owner_user_id IS NULL AND team_id IS NOT NULL)
    ),
    CONSTRAINT ck_execution_mcp_input_requests_status CHECK (
        status IN ('pending', 'answered', 'expired')
    ),
    CONSTRAINT ck_execution_mcp_input_requests_kind CHECK (kind = 'elicitation'),
    CONSTRAINT ck_execution_mcp_input_requests_answer CHECK (
        (status = 'answered') = (answer IS NOT NULL AND answered_at IS NOT NULL)
    )
)
"""
INDEXES = (
    (
        "CREATE INDEX IF NOT EXISTS ix_execution_mcp_input_requests_run_id_status "
        "ON execution_mcp_input_requests (run_id, status, created_at)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS ix_execution_mcp_input_requests_invocation_id "
        "ON execution_mcp_input_requests (invocation_id)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS ix_execution_mcp_input_requests_owner_user_id "
        "ON execution_mcp_input_requests (owner_user_id)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS ix_execution_mcp_input_requests_team_id "
        "ON execution_mcp_input_requests (team_id)"
    ),
)

# The execution root tenant predicates as of 0063run_grant_claims.
_AUTHORIZATION_VALID = "opencitadel_authorization_valid()"
_NOT_AUDITOR = "NOT COALESCE(current_setting('app.is_auditor', true), 'false') = 'true'"
_AUDITOR = "COALESCE(current_setting('app.is_auditor', true), 'false') = 'true'"
OWNER_SELECT = (
    "(COALESCE(current_setting('app.auth_mode', true), 'anonymous') = 'system' OR COALESC"
    "E(current_setting('app.is_admin', true), 'false') = 'true') OR (COALESCE(current_set"
    "ting('app.auth_mode', true), 'anonymous') = 'user' AND (((NULLIF(current_setting('ap"
    "p.team_id', true), '') IS NOT NULL AND team_id = NULLIF(current_setting('app.team_id"
    "', true), '')) OR (NULLIF(current_setting('app.team_id', true), '') IS NULL AND team"
    "_id IS NULL AND owner_user_id = NULLIF(current_setting('app.user_id', true), '')))))"
)
OWNER_WRITE = (
    "(COALESCE(current_setting('app.auth_mode', true), 'anonymous') = 'system' OR COALESC"
    "E(current_setting('app.is_admin', true), 'false') = 'true') OR (COALESCE(current_set"
    "ting('app.auth_mode', true), 'anonymous') = 'user' AND ((NULLIF(current_setting('app"
    ".team_id', true), '') IS NOT NULL AND team_id = NULLIF(current_setting('app.team_id'"
    ", true), '')) OR (NULLIF(current_setting('app.team_id', true), '') IS NULL AND team_"
    "id IS NULL AND owner_user_id = NULLIF(current_setting('app.user_id', true), ''))))"
)
GRANT_CLAUSE = (
    "(COALESCE(current_setting('app.run_grant_envelope', true), '') = '' OR opencitadel_r"
    "un_grant_valid(current_setting('app.run_grant_envelope', true), current_setting('app"
    ".run_grant_signature', true)))"
)


def statements(table: str = TABLE) -> list[str]:
    """The tenant policies of the table at this revision."""
    select = f"{_AUTHORIZATION_VALID} AND ({_AUDITOR} OR ({OWNER_SELECT}))"
    write = (
        f"{_AUTHORIZATION_VALID} AND (({_NOT_AUDITOR}) AND (({OWNER_WRITE}) AND {GRANT_CLAUSE}))"
    )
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
        # A fresh install created it from live metadata in 0001.
        if _columns(bind) != COLUMNS:
            raise RuntimeError(f"unexpected {TABLE} shape")
    else:
        op.execute(CREATE)
    for statement in INDEXES:
        op.execute(statement)

    # The kernel role inserts pending requests and expires them; the API role
    # records the requester's answer. Nobody deletes.
    op.execute(f"REVOKE ALL ON {TABLE} FROM PUBLIC, {quote(api)}, {quote(kernel)}")
    op.execute(f"GRANT SELECT, INSERT ON {TABLE} TO {quote(kernel)}")
    op.execute(f"GRANT UPDATE (status) ON {TABLE} TO {quote(kernel)}")
    op.execute(f"GRANT SELECT ON {TABLE} TO {quote(api)}")
    op.execute(
        f"GRANT UPDATE (status, answer, answered_at, answered_by) ON {TABLE} TO {quote(api)}"
    )
    for statement in statements():
        op.execute(statement)


def downgrade():
    op.execute(f"DROP TABLE IF EXISTS {TABLE}")
