"""Run plan versions (Phase 3, P3-08).

``execution_run_plans``: one immutable row per content-addressed ``RunPlan``
version -- ``digest`` (sha256, primary key), ``run_id``, ``plan_id``,
``version``, ``created_from_round``, ``activity_id`` (the plan call that first
stored it; a re-run of that call gets the row back), the verified ``body`` and
``created_at``.
Written by the plan tools (kernel role: insert, read), read by the API role.
Not a projection: ``PlanVersionProduced`` only names the recorded digest.
Tenant RLS as an execution root table (owner / team columns plus the
run-grant envelope clause on writes, the same predicates 0064 freezes).

Everything here is frozen literal SQL (DDL, grants and policies); a test keeps
the policies equal to 0063's frozen predicates. A fresh install that already
created the table from live metadata in 0001 is shape-checked and its grants
narrowed.
"""

import sqlalchemy as sa

from alembic import op

revision = "0065run_plans"
down_revision = "0064delegations"
branch_labels = None
depends_on = None

TABLE = "execution_run_plans"
# Frozen column shapes (information_schema data types).
COLUMNS = {
    "digest": "character varying",
    "run_id": "uuid",
    "plan_id": "uuid",
    "version": "integer",
    "created_from_round": "integer",
    "activity_id": "uuid",
    "body": "jsonb",
    "created_at": "timestamp with time zone",
    "owner_user_id": "character varying",
    "team_id": "character varying",
}
CREATE = """
CREATE TABLE execution_run_plans (
    digest varchar(64) NOT NULL,
    run_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    version integer NOT NULL,
    created_from_round integer NOT NULL,
    activity_id uuid NOT NULL,
    body jsonb NOT NULL,
    created_at timestamptz DEFAULT now() NOT NULL,
    owner_user_id varchar(255),
    team_id varchar(255),
    PRIMARY KEY (digest),
    CONSTRAINT ck_execution_run_plans_owner_scope CHECK (
        (owner_user_id IS NOT NULL AND team_id IS NULL)
        OR (owner_user_id IS NULL AND team_id IS NOT NULL)
    ),
    CONSTRAINT ck_execution_run_plans_version CHECK (version >= 1),
    CONSTRAINT ck_execution_run_plans_round CHECK (created_from_round >= 0)
)
"""
INDEXES = (
    (
        "CREATE INDEX IF NOT EXISTS ix_execution_run_plans_run_id_version "
        "ON execution_run_plans (run_id, version)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS ix_execution_run_plans_run_id_activity_id "
        "ON execution_run_plans (run_id, activity_id)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS ix_execution_run_plans_owner_user_id "
        "ON execution_run_plans (owner_user_id)"
    ),
    "CREATE INDEX IF NOT EXISTS ix_execution_run_plans_team_id ON execution_run_plans (team_id)",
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

    # Versions are immutable: the kernel role inserts and reads (no update or
    # delete); the API role only selects.
    op.execute(f"REVOKE ALL ON {TABLE} FROM PUBLIC, {quote(api)}, {quote(kernel)}")
    op.execute(f"GRANT SELECT, INSERT ON {TABLE} TO {quote(kernel)}")
    op.execute(f"GRANT SELECT ON {TABLE} TO {quote(api)}")
    for statement in statements():
        op.execute(statement)


def downgrade():
    op.execute(f"DROP TABLE IF EXISTS {TABLE}")
