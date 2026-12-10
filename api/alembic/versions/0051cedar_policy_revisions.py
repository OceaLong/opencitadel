"""Immutable workspace Cedar policy revisions for the Runtime Policy plane."""

import sqlalchemy as sa

from alembic import op

revision = "0051cedar_policy_revisions"
down_revision = "0050replay_settlements"
branch_labels = None
depends_on = None

_TABLE = "runtime_policy_cedar_revisions"


def upgrade():
    from app.infrastructure.models.runtime_policy_cedar import CedarPolicyRevisionORM
    from app.infrastructure.security.tenant_rls import (
        policy_control_plane_predicate,
        policy_statements,
    )

    bind = op.get_bind()
    api, kernel = bind.execute(
        sa.text(
            "SELECT current_setting('app.runtime_database_role'),"
            "current_setting('app.execution_runtime_role')"
        )
    ).one()
    quote = bind.dialect.identifier_preparer.quote
    # A fresh install already created the table from live metadata in 0001.
    CedarPolicyRevisionORM.__table__.create(bind, checkfirst=True)
    sequence = bind.execute(
        sa.text("SELECT pg_get_serial_sequence(:table, 'sequence')"), {"table": _TABLE}
    ).scalar_one()
    roles = f"{quote(api)}, {quote(kernel)}"
    op.execute(f"REVOKE ALL ON {_TABLE} FROM PUBLIC, {roles}")
    op.execute(f"REVOKE ALL ON SEQUENCE {sequence} FROM PUBLIC, {roles}")
    op.execute(f"GRANT SELECT, INSERT ON {_TABLE} TO {roles}")
    op.execute(f"GRANT USAGE, SELECT ON SEQUENCE {sequence} TO {roles}")
    op.execute(f"DROP TRIGGER IF EXISTS {_TABLE}_immutable ON {_TABLE}")
    op.execute(
        f"CREATE TRIGGER {_TABLE}_immutable BEFORE UPDATE OR DELETE ON {_TABLE} "
        "FOR EACH ROW EXECUTE FUNCTION opencitadel_reject_runtime_policy_revision_mutation()"
    )
    for statement in policy_statements(
        _TABLE,
        select_predicate=policy_control_plane_predicate(),
        write_predicate=policy_control_plane_predicate(),
    ):
        op.execute(statement)


def downgrade():
    # Development-only reversal; execution revisions naming a dropped digest
    # fail closed (Runtime Policy unavailable) until the text is republished.
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
