"""Run principals and delegated grants (Phase 4, P4-05).

* ``execution_run_principals``: one row per Run, its ``agent:{run_id}``
  principal (requester, team, purpose, definition pin digest, delegation
  depth, reserved external IdP ids). Written once at admission.
* ``execution_delegated_grants``: the scoped, expiring grant the requester
  issued the Run at admission (tools, knowledge-base versions, integrations,
  budget, expiry, issuer, epoch, canonical digest). Only ``revoked_at`` and
  ``revoked_reason`` ever change (user revocation, Run cancellation).

Both are execution root tables with owner-scoped tenant RLS. Admission writes
them as the API role (user requests) or the kernel role (child Runs,
evaluation admissions); either role may revoke. Neither role may rewrite a
principal or the scope of a grant. The schema is frozen here as explicit DDL;
a fresh install that already created the tables from live metadata in 0001 is
shape-checked and its grants narrowed.
"""

import sqlalchemy as sa

from alembic import op

revision = "0062run_principals_grants"
down_revision = "0061tool_exposure"
branch_labels = None
depends_on = None

PRINCIPALS = "execution_run_principals"
GRANTS = "execution_delegated_grants"
REVOCATION_COLUMNS = ("revoked_at", "revoked_reason")

# Frozen column shapes (information_schema data types).
PRINCIPAL_COLUMNS = {
    "run_id": "uuid",
    "principal_id": "character varying",
    "requester_user_id": "character varying",
    "purpose": "character varying",
    "definition_pin_digest": "character varying",
    "depth": "integer",
    "external_ids": "jsonb",
    "created_at": "timestamp with time zone",
    "owner_user_id": "character varying",
    "team_id": "character varying",
}
GRANT_COLUMNS = {
    "grant_id": "uuid",
    "run_id": "uuid",
    "tools": "jsonb",
    "kb_versions": "jsonb",
    "integrations": "jsonb",
    "budget": "jsonb",
    "expires_at": "timestamp with time zone",
    "issuer_user_id": "character varying",
    "epoch": "integer",
    "digest": "character varying",
    "created_at": "timestamp with time zone",
    "revoked_at": "timestamp with time zone",
    "revoked_reason": "character varying",
    "owner_user_id": "character varying",
    "team_id": "character varying",
}
CREATE_PRINCIPALS = f"""
CREATE TABLE {PRINCIPALS} (
    run_id uuid PRIMARY KEY,
    principal_id varchar(64) NOT NULL,
    requester_user_id varchar(255) NOT NULL,
    purpose varchar(32) NOT NULL,
    definition_pin_digest varchar(128) NOT NULL,
    depth integer NOT NULL,
    external_ids jsonb NOT NULL,
    created_at timestamptz NOT NULL,
    owner_user_id varchar(255),
    team_id varchar(255),
    CONSTRAINT {PRINCIPALS}_principal_id_key UNIQUE (principal_id),
    CONSTRAINT ck_{PRINCIPALS}_owner_scope CHECK (
        (owner_user_id IS NOT NULL AND team_id IS NULL)
        OR (owner_user_id IS NULL AND team_id IS NOT NULL)
    ),
    CONSTRAINT ck_{PRINCIPALS}_depth CHECK (depth >= 0)
)
"""
CREATE_GRANTS = f"""
CREATE TABLE {GRANTS} (
    grant_id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES {PRINCIPALS} (run_id),
    tools jsonb NOT NULL,
    kb_versions jsonb NOT NULL,
    integrations jsonb NOT NULL,
    budget jsonb NOT NULL,
    expires_at timestamptz NOT NULL,
    issuer_user_id varchar(255) NOT NULL,
    epoch integer NOT NULL,
    digest varchar(64) NOT NULL,
    created_at timestamptz NOT NULL,
    revoked_at timestamptz,
    revoked_reason varchar(64),
    owner_user_id varchar(255),
    team_id varchar(255),
    CONSTRAINT uq_{GRANTS}_run_epoch UNIQUE (run_id, epoch),
    CONSTRAINT ck_{GRANTS}_owner_scope CHECK (
        (owner_user_id IS NOT NULL AND team_id IS NULL)
        OR (owner_user_id IS NULL AND team_id IS NOT NULL)
    ),
    CONSTRAINT ck_{GRANTS}_epoch CHECK (epoch >= 1)
)
"""
INDEXES = tuple(
    f"CREATE INDEX IF NOT EXISTS ix_{table}_{column} ON {table} ({column})"
    for table in (PRINCIPALS, GRANTS)
    for column in ("owner_user_id", "team_id")
)


def _columns(bind, table) -> dict[str, str]:
    return {
        row.column_name: row.data_type
        for row in bind.execute(
            sa.text(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = :table"
            ),
            {"table": table},
        )
    }


def upgrade():
    from app.infrastructure.security.tenant_rls import policy_statements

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

    for table, columns, create in (
        (PRINCIPALS, PRINCIPAL_COLUMNS, CREATE_PRINCIPALS),
        (GRANTS, GRANT_COLUMNS, CREATE_GRANTS),
    ):
        if sa.inspect(bind).has_table(table):
            # A fresh install created it from live metadata in 0001.
            if _columns(bind, table) != columns:
                raise RuntimeError(f"unexpected {table} shape")
        else:
            op.execute(create)
    for statement in INDEXES:
        op.execute(statement)

    revocation = ", ".join(REVOCATION_COLUMNS)
    for table in (PRINCIPALS, GRANTS):
        op.execute(f"REVOKE ALL ON {table} FROM PUBLIC, {quote(api)}, {quote(kernel)}")
        # Admission inserts as either role; nothing rewrites a principal or
        # the scope of a grant.
        op.execute(f"GRANT SELECT, INSERT ON {table} TO {quote(api)}, {quote(kernel)}")
        for statement in policy_statements(table):
            op.execute(statement)
    # Revocation (user revocation via the API, cancellation from either side).
    op.execute(f"GRANT UPDATE ({revocation}) ON {GRANTS} TO {quote(api)}, {quote(kernel)}")


def downgrade():
    op.execute(f"DROP TABLE IF EXISTS {GRANTS}")
    op.execute(f"DROP TABLE IF EXISTS {PRINCIPALS}")
