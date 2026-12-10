"""Evaluation response captures, trajectories and model cassettes (scoped, immutable)."""

import sqlalchemy as sa

from alembic import op

revision = "0049evaluation_trajectories"
down_revision = "0048round_batches"
branch_labels = None
depends_on = None

_SCOPE = """owner_user_id varchar(255), team_id varchar(255),
 scope_key varchar(261) GENERATED ALWAYS AS (CASE WHEN owner_user_id IS NOT NULL THEN 'user:' || owner_user_id ELSE 'team:' || team_id END) STORED,
 created_by varchar(255) NOT NULL, created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
 CHECK ((owner_user_id IS NOT NULL AND team_id IS NULL) OR (owner_user_id IS NULL AND team_id IS NOT NULL))"""
_DIGEST = "digest varchar(64) NOT NULL CHECK(digest ~ '^[0-9a-f]{64}$')"
TABLES = {
    "evaluation_model_response_captures": f"""call_identity varchar(255) NOT NULL, run_id uuid NOT NULL, body jsonb NOT NULL CHECK(pg_column_size(body)<=1048576), {_DIGEST}, {_SCOPE}, PRIMARY KEY(scope_key,call_identity)""",
    "evaluation_trajectories": f"""id uuid NOT NULL, run_id uuid NOT NULL, job_id uuid NOT NULL, body jsonb NOT NULL, {_DIGEST}, {_SCOPE}, PRIMARY KEY(scope_key,id), UNIQUE(scope_key,digest)""",
    "evaluation_model_cassettes": f"""id uuid NOT NULL, run_id uuid NOT NULL, job_id uuid NOT NULL, body jsonb NOT NULL, {_DIGEST}, entry_count integer NOT NULL CHECK(entry_count>=0), {_SCOPE}, PRIMARY KEY(scope_key,id), UNIQUE(scope_key,digest)""",
}
INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_evaluation_response_captures_run ON evaluation_model_response_captures(scope_key,run_id)",
    "CREATE INDEX IF NOT EXISTS ix_evaluation_trajectories_run ON evaluation_trajectories(scope_key,run_id)",
    "CREATE INDEX IF NOT EXISTS ix_evaluation_model_cassettes_run ON evaluation_model_cassettes(scope_key,run_id)",
]
# Response captures are written only by the kernel settlement path.
KERNEL_ONLY = {"evaluation_model_response_captures"}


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
    # Same immutable-fact trigger function as 0007 recordings.
    bind.execute(
        sa.text(
            "CREATE OR REPLACE FUNCTION public.opencitadel_e03_immutable() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'immutable recording fact'; END $$"
        )
    )
    for name, ddl in TABLES.items():
        bind.execute(sa.text(f"CREATE TABLE IF NOT EXISTS {name} ({ddl})"))
        for statement in policy_statements(name):
            bind.execute(sa.text(statement))
        bind.execute(sa.text(f"REVOKE ALL ON {name} FROM PUBLIC,{quote(api)},{quote(kernel)}"))
        bind.execute(sa.text(f"GRANT SELECT,INSERT ON {name} TO {quote(kernel)}"))
        bind.execute(
            sa.text(
                f"GRANT {'SELECT' if name in KERNEL_ONLY else 'SELECT,INSERT'} ON {name} TO {quote(api)}"
            )
        )
        bind.execute(sa.text(f"DROP TRIGGER IF EXISTS e03_immutable ON {name}"))
        bind.execute(
            sa.text(
                f"CREATE TRIGGER e03_immutable BEFORE UPDATE OR DELETE ON {name} FOR EACH ROW EXECUTE FUNCTION public.opencitadel_e03_immutable()"
            )
        )
    for statement in INDEXES:
        bind.execute(sa.text(statement))


def downgrade():
    for name in reversed(TABLES):
        op.execute(f"DROP TABLE IF EXISTS {name}")
