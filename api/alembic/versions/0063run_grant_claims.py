"""Run-grant claims envelope and RLS grant validation (Phase 4, P4-05).

* ``opencitadel_run_grant_valid(encoded, signature)``: verifies the
  independently signed run-grant envelope (HMAC domain
  ``opencitadel:p4:run-grant:v1:``, same secret table and constant-time
  comparison as ``opencitadel_e05_operation`` in 0009), its binding to the
  transaction's claim signature, ``app.run_id`` and ``app.grant_digest``, its
  expiry, and the Run's current grant (unrevoked, unexpired, same digest) and
  requester (active, still a member of the Run's team). Lock-free and STABLE,
  it returns false instead of raising: it is called from RLS predicates.
  Only the API and kernel runtime roles may execute it.
* Every execution root table's write policy gains
  ``COALESCE(app.run_grant_envelope,'') = '' OR opencitadel_run_grant_valid(...)``:
  a transaction that bound an envelope can write only while that Run's grant
  is valid (the envelope binds the transaction, not each written row).

The seven-claim tuple and ``opencitadel_authorization_valid()`` are unchanged.
Everything here is frozen literal SQL (table list, function body, predicates);
the live builders in ``tenant_rls`` / ``run_grant_authorization`` serve only
the 0001 greenfield path, and a test keeps the two equal at this revision.
"""

import sqlalchemy as sa

from alembic import op

revision = "0063run_grant_claims"
down_revision = "0062run_principals_grants"
branch_labels = None
depends_on = None

TABLES = (
    "execution_activity_projection",
    "execution_activity_tasks",
    "execution_approval_audit_outbox",
    "execution_approval_projection",
    "execution_command_inbox",
    "execution_delegated_grants",
    "execution_events",
    "execution_outbox",
    "execution_projector_checkpoints",
    "execution_public_events",
    "execution_resource_build_projection",
    "execution_run_principals",
    "execution_run_projection",
    "execution_scheduled_commands",
    "execution_snapshots",
    "execution_stream_owners",
    "execution_tool_exposure",
)

FUNCTION = r"""CREATE OR REPLACE FUNCTION public.opencitadel_run_grant_valid(encoded text, signature text)
RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    secret text; expected bytea; supplied bytea; difference integer := 0; i integer;
    envelope jsonb; run uuid; current_grant record; principal record;
BEGIN
    IF NOT public.opencitadel_authorization_valid() THEN RETURN false; END IF;
    IF encoded IS NULL OR octet_length(encoded)>4096 OR signature IS NULL
        OR signature !~ '^[0-9a-f]{64}$' THEN RETURN false; END IF;
    SELECT signing_secret INTO secret FROM public.execution_authorization_secrets WHERE singleton;
    IF secret IS NULL THEN RETURN false; END IF;
    expected := public.hmac(convert_to('opencitadel:p4:run-grant:v1:' || encoded,'UTF8'),
        convert_to(secret,'UTF8'),'sha256');
    supplied := decode(signature,'hex');
    FOR i IN 0..31 LOOP
        difference := difference | (get_byte(expected,i) # get_byte(supplied,i));
    END LOOP;
    IF difference<>0 THEN RETURN false; END IF;
    -- Parsed only after the MAC verified: these bytes were produced by the kernel.
    envelope := encoded::jsonb;
    IF envelope->>'authorization_signature' IS DISTINCT FROM current_setting('app.auth_signature',true)
        OR envelope->>'run_id' IS DISTINCT FROM current_setting('app.run_id',true)
        OR envelope->>'grant_digest' IS DISTINCT FROM current_setting('app.grant_digest',true) THEN
        RETURN false;
    END IF;
    IF envelope->>'expires' IS NULL
        OR (envelope->>'expires')::numeric<=extract(epoch FROM clock_timestamp()) THEN
        RETURN false;
    END IF;
    run := (envelope->>'run_id')::uuid;
    SELECT g.digest, g.revoked_at, g.expires_at INTO current_grant
        FROM public.execution_delegated_grants g WHERE g.run_id=run
        ORDER BY g.epoch DESC LIMIT 1;
    IF NOT FOUND OR current_grant.revoked_at IS NOT NULL
        OR current_grant.digest IS DISTINCT FROM envelope->>'grant_digest'
        OR current_grant.expires_at<=clock_timestamp() THEN
        RETURN false;
    END IF;
    SELECT p.requester_user_id, p.team_id INTO principal
        FROM public.execution_run_principals p WHERE p.run_id=run;
    IF NOT FOUND THEN RETURN false; END IF;
    IF NOT EXISTS(SELECT 1 FROM public.users u
        WHERE u.id=principal.requester_user_id AND u.status='active') THEN
        RETURN false;
    END IF;
    IF principal.team_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM public.team_members m
        WHERE m.team_id=principal.team_id AND m.user_id=principal.requester_user_id) THEN
        RETURN false;
    END IF;
    RETURN true;
END $$
"""
SIGNATURE = "public.opencitadel_run_grant_valid(text, text)"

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


def statements(table: str, *, grant: bool) -> list[str]:
    """The tenant policies of one execution root table at this revision."""
    write = f"({OWNER_WRITE}) AND {GRANT_CLAUSE}" if grant else OWNER_WRITE
    select = f"{_AUTHORIZATION_VALID} AND ({_AUDITOR} OR ({OWNER_SELECT}))"
    write = f"{_AUTHORIZATION_VALID} AND (({_NOT_AUDITOR}) AND ({write}))"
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
    op.execute(FUNCTION)
    # As 0009/0019: never PUBLIC; the runtime roles evaluate it in RLS.
    op.execute(f"REVOKE ALL ON FUNCTION {SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {SIGNATURE} TO {quote(api)}, {quote(kernel)}")
    for table in TABLES:
        for statement in statements(table, grant=True):
            op.execute(statement)


def downgrade():
    for table in TABLES:
        for statement in statements(table, grant=False):
            op.execute(statement)
    op.execute(f"DROP FUNCTION IF EXISTS {SIGNATURE}")
