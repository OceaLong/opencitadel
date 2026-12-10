"""Delegation projection (Phase 3, P3-07).

``execution_delegations``: one row per delegation of a parent Run --
``root_run_id``, ``parent_run_id``, ``child_run_id``, the delegate call's
``invocation_id`` / ``activity_id``, its public ``brief``, ``budget_fraction``,
``status`` (``started|completed|failed|unknown``), ``started_at`` /
``finished_at``, ``failure_code`` and ``replayed`` (a replayed evaluation Run's
delegation: served from its recording, no child Run exists). A formal projection: rebuilt from
``DelegationStarted/Completed/Failed`` (and the delegating activity's
``ActivityOutcomeUnknown``) with the rest of the scope, written by the kernel
role, read by the API role. Tenant RLS as an execution root table at 0063
(owner / team columns plus the run-grant envelope clause on writes).

Everything here is frozen literal SQL (DDL, grants and policies); a test keeps
the policies equal to the live greenfield builder at this revision. A fresh
install that already created the table from live metadata in 0001 is
shape-checked and its grants narrowed.
"""

import sqlalchemy as sa

from alembic import op

revision = "0064delegations"
down_revision = "0063run_grant_claims"
branch_labels = None
depends_on = None

TABLE = "execution_delegations"
# Frozen column shapes (information_schema data types).
COLUMNS = {
    "delegation_id": "uuid",
    "root_run_id": "uuid",
    "parent_run_id": "uuid",
    "child_run_id": "uuid",
    "invocation_id": "uuid",
    "activity_id": "uuid",
    "brief": "text",
    "budget_fraction": "numeric",
    "status": "character varying",
    "started_at": "timestamp with time zone",
    "finished_at": "timestamp with time zone",
    "failure_code": "character varying",
    "replayed": "boolean",
    "owner_user_id": "character varying",
    "team_id": "character varying",
}
CREATE = """
CREATE TABLE execution_delegations (
    delegation_id uuid NOT NULL,
    root_run_id uuid NOT NULL,
    parent_run_id uuid NOT NULL,
    child_run_id uuid NOT NULL,
    invocation_id uuid NOT NULL,
    activity_id uuid NOT NULL,
    brief text DEFAULT '' NOT NULL,
    budget_fraction numeric(4, 3) NOT NULL,
    status varchar(16) NOT NULL,
    started_at timestamptz NOT NULL,
    finished_at timestamptz,
    failure_code varchar(128),
    replayed boolean DEFAULT false NOT NULL,
    owner_user_id varchar(255),
    team_id varchar(255),
    PRIMARY KEY (delegation_id),
    CONSTRAINT ck_execution_delegations_owner_scope CHECK (
        (owner_user_id IS NOT NULL AND team_id IS NULL)
        OR (owner_user_id IS NULL AND team_id IS NOT NULL)
    ),
    CONSTRAINT ck_execution_delegations_status CHECK (
        status IN ('started', 'completed', 'failed', 'unknown')
    ),
    CONSTRAINT ck_execution_delegations_budget_fraction CHECK (
        budget_fraction > 0 AND budget_fraction <= 1
    )
)
"""
INDEXES = tuple(
    f"CREATE INDEX IF NOT EXISTS ix_execution_delegations_{column} "
    f"ON execution_delegations ({column})"
    for column in ("parent_run_id", "root_run_id", "child_run_id", "owner_user_id", "team_id")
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

    # The formal projector (kernel role) writes and rebuilds; execution reads
    # (API role) only select.
    op.execute(f"REVOKE ALL ON {TABLE} FROM PUBLIC, {quote(api)}, {quote(kernel)}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {TABLE} TO {quote(kernel)}")
    op.execute(f"GRANT SELECT ON {TABLE} TO {quote(api)}")
    for statement in statements():
        op.execute(statement)


def downgrade():
    op.execute(f"DROP TABLE IF EXISTS {TABLE}")
