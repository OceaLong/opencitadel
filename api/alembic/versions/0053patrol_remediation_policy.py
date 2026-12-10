"""Record the policy verdict a Patrol remediation was proposed under (Phase 4).

Both columns are nullable: proposals made before remediations were policy
evaluated keep NULL and still load. Table grants cover added columns.
"""

import sqlalchemy as sa

from alembic import op

revision = "0053patrol_remediation_policy"
down_revision = "0052evaluation_pairwise"
branch_labels = None
depends_on = None

TABLE = "patrol_remediations"
COLUMNS = (("policy_tier", 8), ("policy_revision_digest", 128))


def upgrade():
    bind = op.get_bind()
    actual = {c["name"]: c for c in sa.inspect(bind).get_columns(TABLE)}
    for name, length in COLUMNS:
        if name not in actual:
            op.add_column(TABLE, sa.Column(name, sa.String(length), nullable=True))
            continue
        found = actual[name]
        if (
            not isinstance(found["type"], sa.String)
            or found["type"].length != length
            or not found["nullable"]
        ):
            raise RuntimeError(f"unexpected Patrol remediation policy shape: {name}")


def downgrade():
    for name, _ in reversed(COLUMNS):
        op.drop_column(TABLE, name)
