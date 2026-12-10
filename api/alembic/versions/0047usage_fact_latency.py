"""Usage facts: cache token categories, stage latency and the replay marker."""

from alembic import op

revision = "0047usage_fact_latency"
down_revision = "0046observability_projection"
branch_labels = None
depends_on = None


def upgrade():
    # Forward-owned columns. The greenfield revision builds live ORM metadata,
    # so a fresh database already has them; IF NOT EXISTS keeps both paths
    # equal. Table-level grants and RLS policies already cover new columns.
    op.execute("""
ALTER TABLE execution_usage_facts
 ADD COLUMN IF NOT EXISTS cache_read_tokens bigint,
 ADD COLUMN IF NOT EXISTS cache_write_tokens bigint,
 ADD COLUMN IF NOT EXISTS queue_wait_ms bigint,
 ADD COLUMN IF NOT EXISTS ttft_ms bigint,
 ADD COLUMN IF NOT EXISTS stream_ms bigint,
 ADD COLUMN IF NOT EXISTS total_ms bigint,
 ADD COLUMN IF NOT EXISTS replayed boolean NOT NULL DEFAULT false
""")
    op.execute("""
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conname = 'ck_execution_usage_facts_latency_cache'
      AND conrelid = 'execution_usage_facts'::regclass
  ) THEN
    ALTER TABLE execution_usage_facts ADD CONSTRAINT ck_execution_usage_facts_latency_cache
      CHECK (cache_read_tokens >= 0 AND cache_write_tokens >= 0 AND queue_wait_ms >= 0
             AND ttft_ms >= 0 AND stream_ms >= 0 AND total_ms >= 0);
  END IF;
END $$
""")


def downgrade():
    op.execute("""
ALTER TABLE execution_usage_facts
 DROP CONSTRAINT IF EXISTS ck_execution_usage_facts_latency_cache,
 DROP COLUMN IF EXISTS replayed,
 DROP COLUMN IF EXISTS total_ms,
 DROP COLUMN IF EXISTS stream_ms,
 DROP COLUMN IF EXISTS ttft_ms,
 DROP COLUMN IF EXISTS queue_wait_ms,
 DROP COLUMN IF EXISTS cache_write_tokens,
 DROP COLUMN IF EXISTS cache_read_tokens
""")
