"""Pairwise Judge preferences, kept apart from pointwise evaluation scores (scoped, immutable)."""

import sqlalchemy as sa

from alembic import op

revision = "0052evaluation_pairwise"
down_revision = "0051cedar_policy_revisions"
branch_labels = None
depends_on = None

_SCOPE = """owner_user_id varchar(255), team_id varchar(255),
 scope_key varchar(261) GENERATED ALWAYS AS (CASE WHEN owner_user_id IS NOT NULL THEN 'user:' || owner_user_id ELSE 'team:' || team_id END) STORED,
 created_by varchar(255) NOT NULL, created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
 CHECK ((owner_user_id IS NOT NULL AND team_id IS NULL) OR (owner_user_id IS NULL AND team_id IS NOT NULL))"""
TABLE = "evaluation_pairwise_results"
# The brief's UNIQUE(scope_key,batch_id,case_revision_id,config_a,config_b,evaluation_revision)
# cannot reject a duplicate preference: every insert takes a fresh evaluation_revision.
# The real guards are UNIQUE(scope_key,judge_run_id) plus the one-ordinary-Judge-intent-per-
# result rule (ix_judge_initial), with each pair's intent keyed by the challenger's result.
DDL = f"""id uuid NOT NULL, batch_id uuid NOT NULL, case_revision_id uuid NOT NULL,
  repetition integer NOT NULL CHECK(repetition BETWEEN 0 AND 4),
  config_a uuid NOT NULL, config_b uuid NOT NULL, result_a uuid NOT NULL, result_b uuid NOT NULL,
  preference varchar(4) NOT NULL CHECK(preference IN ('a','b','tie')),
  reason varchar(2000) NOT NULL, swapped boolean NOT NULL, judge_run_id uuid NOT NULL,
  evaluation_revision bigint NOT NULL CHECK(evaluation_revision>0), CHECK(config_a<>config_b),
  {_SCOPE}, PRIMARY KEY(scope_key,id),
  UNIQUE(scope_key,batch_id,case_revision_id,config_a,config_b,evaluation_revision),
  UNIQUE(scope_key,judge_run_id),
  FOREIGN KEY(scope_key,batch_id) REFERENCES evaluation_batches(scope_key,id) ON DELETE RESTRICT,
  FOREIGN KEY(scope_key,result_a) REFERENCES evaluation_batch_results(scope_key,id) ON DELETE RESTRICT,
  FOREIGN KEY(scope_key,result_b) REFERENCES evaluation_batch_results(scope_key,id) ON DELETE RESTRICT"""
INDEX = f"CREATE INDEX IF NOT EXISTS ix_{TABLE}_batch ON {TABLE}(scope_key,batch_id,evaluation_revision)"


def upgrade():
    upgrade_connection(op.get_bind())


def upgrade_connection(bind):
    from app.infrastructure.security.tenant_rls import policy_statements

    api, kernel = bind.execute(
        sa.text(
            "SELECT current_setting('app.runtime_database_role'),current_setting('app.execution_runtime_role')"
        )
    ).one()
    if not api or not kernel or api == kernel:
        raise RuntimeError("distinct runtime roles required")
    quote = bind.dialect.identifier_preparer.quote
    bind.execute(sa.text(f"CREATE TABLE IF NOT EXISTS {TABLE} ({DDL})"))
    for statement in policy_statements(TABLE):
        bind.execute(sa.text(statement))
    # Only the kernel's Judge settlement appends; the API reads. Narrow any broad grant.
    bind.execute(sa.text(f"REVOKE ALL ON {TABLE} FROM PUBLIC,{quote(api)},{quote(kernel)}"))
    bind.execute(sa.text(f"GRANT SELECT,INSERT ON {TABLE} TO {quote(kernel)}"))
    bind.execute(sa.text(f"GRANT SELECT ON {TABLE} TO {quote(api)}"))
    # Same immutable-fact trigger function as 0007 recordings and 0049 trajectories.
    bind.execute(
        sa.text(
            "CREATE OR REPLACE FUNCTION public.opencitadel_e03_immutable() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'immutable recording fact'; END $$"
        )
    )
    bind.execute(sa.text(f"DROP TRIGGER IF EXISTS e03_immutable ON {TABLE}"))
    bind.execute(
        sa.text(
            f"CREATE TRIGGER e03_immutable BEFORE UPDATE OR DELETE ON {TABLE} FOR EACH ROW EXECUTE FUNCTION public.opencitadel_e03_immutable()"
        )
    )
    bind.execute(sa.text(INDEX))
    # Pairing record of a pairwise Judge intent (sides, swap order). Kept out of the
    # Judge-visible materials so the presentation order cannot be undone by the Judge.
    # ADD COLUMN fires no immutable_judge_intent UPDATE trigger; table grants cover it.
    bind.execute(
        sa.text("ALTER TABLE evaluation_judge_intents ADD COLUMN IF NOT EXISTS pairing jsonb")
    )


def downgrade():
    op.execute("ALTER TABLE evaluation_judge_intents DROP COLUMN IF EXISTS pairing")
    op.execute(f"DROP TABLE IF EXISTS {TABLE}")
