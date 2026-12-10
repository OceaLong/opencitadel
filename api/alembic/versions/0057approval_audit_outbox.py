"""Atomic approval audit and approval-card columns (Phase 4).

* ``execution_approval_audit_outbox``: the audit entry of an approval decision
  (or quorum vote), written by the API in the transaction that writes the
  decision command and takes the approver lock, so a failed audit write rolls
  the decision back. The execution kernel delivers each row into
  ``audit_logs`` (row id = audit id, marked delivered in the same
  transaction). Failed deliveries back off (``next_attempt_at``) and park
  after too many attempts (``parked_at``). Owner-scoped RLS like every
  execution root table; the API role may only read and insert, the kernel role
  only read and update the delivery-state columns. The schema is frozen here
  as explicit DDL; a fresh install that already created it from live metadata
  in 0001 is shape-checked and its broad kernel grants are narrowed.
* ``execution_approval_projection.matched_policy_ids`` /
  ``credential_scopes``: the frozen PolicyDecision policy hits and credential
  scopes (integration names and scope strings only) of the approval card.
  Nullable: rows projected before this revision keep NULL.
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0057approval_audit_outbox"
down_revision = "0056approver_groups_kernel_read"
branch_labels = None
depends_on = None

OUTBOX = "execution_approval_audit_outbox"
PROJECTION = "execution_approval_projection"
CARD_COLUMNS = ("matched_policy_ids", "credential_scopes")


# Frozen schema of the outbox (explicit DDL; never derived from live metadata).
KERNEL_UPDATABLE = ("delivered_at", "attempts", "last_error", "next_attempt_at", "parked_at")
COLUMNS = {
    "outbox_id": "uuid",
    "dedupe_key": "character varying",
    "run_id": "uuid",
    "payload": "jsonb",
    "owner_user_id": "character varying",
    "team_id": "character varying",
    "created_at": "timestamp with time zone",
    "delivered_at": "timestamp with time zone",
    "attempts": "integer",
    "last_error": "character varying",
    "next_attempt_at": "timestamp with time zone",
    "parked_at": "timestamp with time zone",
}
CREATE = f"""
CREATE TABLE {OUTBOX} (
    outbox_id uuid PRIMARY KEY,
    dedupe_key varchar(255) NOT NULL,
    run_id uuid NOT NULL,
    payload jsonb NOT NULL,
    owner_user_id varchar(255),
    team_id varchar(255),
    created_at timestamptz NOT NULL,
    delivered_at timestamptz,
    attempts integer NOT NULL DEFAULT 0,
    last_error varchar(128),
    next_attempt_at timestamptz,
    parked_at timestamptz,
    CONSTRAINT uq_execution_approval_audit_outbox_dedupe_key UNIQUE (dedupe_key),
    CONSTRAINT ck_execution_approval_audit_outbox_owner_scope CHECK (
        (owner_user_id IS NOT NULL AND team_id IS NULL)
        OR (owner_user_id IS NULL AND team_id IS NOT NULL)
    )
)
"""
INDEX = (
    "CREATE INDEX IF NOT EXISTS ix_execution_approval_audit_outbox_pending "
    f"ON {OUTBOX} (created_at) WHERE delivered_at IS NULL AND parked_at IS NULL"
)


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
    if sa.inspect(bind).has_table(OUTBOX):
        # A fresh install created it from live metadata in 0001: shape check.
        found = {
            row.column_name: row.data_type
            for row in bind.execute(
                sa.text(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = :table"
                ),
                {"table": OUTBOX},
            )
        }
        if found != COLUMNS:
            raise RuntimeError(f"unexpected {OUTBOX} shape")
    else:
        op.execute(CREATE)
    op.execute(INDEX)
    op.execute(f"REVOKE ALL ON {OUTBOX} FROM PUBLIC, {quote(api)}, {quote(kernel)}")
    op.execute(f"GRANT SELECT, INSERT ON {OUTBOX} TO {quote(api)}")
    # The kernel reads rows and records delivery state; it never rewrites an entry.
    op.execute(f"GRANT SELECT ON {OUTBOX} TO {quote(kernel)}")
    op.execute(f"GRANT UPDATE ({', '.join(KERNEL_UPDATABLE)}) ON {OUTBOX} TO {quote(kernel)}")
    for statement in policy_statements(OUTBOX):
        op.execute(statement)

    actual = {c["name"]: c for c in sa.inspect(bind).get_columns(PROJECTION)}
    for name in CARD_COLUMNS:
        if name not in actual:
            op.add_column(PROJECTION, sa.Column(name, JSONB(), nullable=True))
            continue
        found = actual[name]
        if not isinstance(found["type"], JSONB) or not found["nullable"]:
            raise RuntimeError(f"unexpected approval projection shape: {name}")


def downgrade():
    for name in reversed(CARD_COLUMNS):
        op.drop_column(PROJECTION, name)
    op.execute(f"DROP TABLE IF EXISTS {OUTBOX}")
