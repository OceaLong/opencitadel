"""Activity projection facts the GenAI span deriver needs (call start, invocation)."""

from alembic import op

revision = "0046observability_projection"
down_revision = "0045execution_object_retention"
branch_labels = None
depends_on = None


def upgrade():
    # Forward-owned columns. The greenfield revision builds live ORM metadata,
    # so a fresh database already has them; IF NOT EXISTS keeps both paths
    # equal. Table-level grants and RLS policies already cover new columns.
    op.execute("""
ALTER TABLE execution_activity_projection
 ADD COLUMN IF NOT EXISTS started_at timestamptz,
 ADD COLUMN IF NOT EXISTS invocation_id uuid
""")


def downgrade():
    op.execute("""
ALTER TABLE execution_activity_projection
 DROP COLUMN IF EXISTS invocation_id,
 DROP COLUMN IF EXISTS started_at
""")
