"""Evidence signing keys and anchors (Phase 4, P4-08).

* ``evidence_signing_keys(key_id, algorithm, public_key, private_key_ciphertext,
  kek_id, valid_from, valid_until, retired_at)``: the Ed25519 key ring that
  signs evidence manifests. Global (no tenant columns). At most one active key
  (``retired_at IS NULL``; unique partial index). The active key's private key
  is encrypted under the deployment KEK (``kek_id``); a deployment-preset key
  stores none, and retiring a key erases it (check constraint), keeping only
  the public key so earlier packages still verify.
  - Every authorized caller (auditors included) reads the public columns; only
    the system scope writes (the API's key ring). The API role has column-level
    SELECT that excludes ``private_key_ciphertext``; the active key's ciphertext
    is read only through ``opencitadel_evidence_signing_private_key()``
    (SECURITY DEFINER, system scope only, EXECUTE for the API role). The kernel
    role has no access.
* ``evidence_anchors(id, package_digest, kind, status, receipt, created_at)``:
  external timestamp / transparency-log receipts for a package's manifest
  digest. Readable by auditors and system/admin scopes, written by system/admin
  scopes; API role SELECT/INSERT, kernel none.

Everything here is frozen literal SQL (DDL, grants, function and policies).
Downgrade refuses while signing keys exist: their public keys are the trust
anchors of packages already issued.
"""

import sqlalchemy as sa

from alembic import op

revision = "0067evidence_sign_keys_anchors"
down_revision = "0066mcp_input_requests"
branch_labels = None
depends_on = None

KEYS = "evidence_signing_keys"
ANCHORS = "evidence_anchors"
FUNCTION = "opencitadel_evidence_signing_private_key()"

KEY_COLUMNS = {
    "key_id": "text",
    "algorithm": "text",
    "public_key": "bytea",
    "private_key_ciphertext": "bytea",
    "kek_id": "text",
    "valid_from": "timestamp with time zone",
    "valid_until": "timestamp with time zone",
    "retired_at": "timestamp with time zone",
}
# The API role may read every column but the private key's ciphertext.
KEY_PUBLIC_COLUMNS = (
    "key_id",
    "algorithm",
    "public_key",
    "kek_id",
    "valid_from",
    "valid_until",
    "retired_at",
)
# Retirement and KEK re-encryption; key identity and public key never change.
KEY_UPDATABLE_COLUMNS = ("private_key_ciphertext", "kek_id", "valid_until", "retired_at")
ANCHOR_COLUMNS = {
    "id": "uuid",
    "package_digest": "text",
    "kind": "text",
    "status": "text",
    "receipt": "bytea",
    "created_at": "timestamp with time zone",
}

CREATE_KEYS = """
CREATE TABLE evidence_signing_keys (
    key_id text PRIMARY KEY,
    algorithm text NOT NULL,
    public_key bytea NOT NULL,
    private_key_ciphertext bytea,
    kek_id text,
    valid_from timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    valid_until timestamptz,
    retired_at timestamptz,
    CONSTRAINT ck_evidence_signing_keys_key_id CHECK (key_id ~ '^[a-z0-9][a-z0-9_.-]{0,63}$'),
    CONSTRAINT ck_evidence_signing_keys_algorithm CHECK (algorithm = 'ed25519'),
    CONSTRAINT ck_evidence_signing_keys_public_key CHECK (octet_length(public_key) = 32),
    CONSTRAINT ck_evidence_signing_keys_kek CHECK (
        (private_key_ciphertext IS NULL) = (kek_id IS NULL) AND (kek_id IS NULL OR kek_id <> '')
    ),
    CONSTRAINT ck_evidence_signing_keys_retired_erased CHECK (
        retired_at IS NULL OR private_key_ciphertext IS NULL
    ),
    CONSTRAINT ck_evidence_signing_keys_validity CHECK (
        (valid_until IS NULL OR valid_until >= valid_from)
        AND (retired_at IS NULL OR valid_until IS NOT NULL)
    )
)
"""
KEY_INDEXES = (
    # Exactly one active key per algorithm, even with replicas starting together.
    (
        "CREATE UNIQUE INDEX uq_evidence_signing_keys_active "
        "ON evidence_signing_keys (algorithm) WHERE retired_at IS NULL"
    ),
)
CREATE_ANCHORS = """
CREATE TABLE evidence_anchors (
    id uuid PRIMARY KEY,
    package_digest text NOT NULL,
    kind text NOT NULL,
    status text NOT NULL,
    receipt bytea,
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT ck_evidence_anchors_package_digest CHECK (package_digest ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_evidence_anchors_kind CHECK (kind IN ('rfc3161', 'transparency_log')),
    CONSTRAINT ck_evidence_anchors_status CHECK (status IN ('anchored', 'anchor_unavailable'))
)
"""
ANCHOR_INDEXES = (
    "CREATE INDEX ix_evidence_anchors_package_digest ON evidence_anchors (package_digest)",
)

CREATE_FUNCTION = """
CREATE FUNCTION public.opencitadel_evidence_signing_private_key()
RETURNS TABLE(key_id text, private_key_ciphertext bytea, kek_id text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
 SELECT k.key_id, k.private_key_ciphertext, k.kek_id
 FROM public.evidence_signing_keys k
 WHERE public.opencitadel_authorization_valid()
   AND COALESCE(current_setting('app.auth_mode', true), 'anonymous') = 'system'
   AND k.retired_at IS NULL
   AND k.private_key_ciphertext IS NOT NULL
$$
"""

_AUTHORIZATION_VALID = "opencitadel_authorization_valid()"
_AUDITOR = "COALESCE(current_setting('app.is_auditor', true), 'false') = 'true'"
_SYSTEM = "COALESCE(current_setting('app.auth_mode', true), 'anonymous') = 'system'"
_SYSTEM_OR_ADMIN = (
    "(COALESCE(current_setting('app.auth_mode', true), 'anonymous') = 'system' OR "
    "COALESCE(current_setting('app.is_admin', true), 'false') = 'true')"
)
KEY_SELECT = _AUTHORIZATION_VALID
KEY_WRITE = f"{_AUTHORIZATION_VALID} AND (NOT {_AUDITOR}) AND {_SYSTEM}"
ANCHOR_SELECT = f"{_AUTHORIZATION_VALID} AND ({_AUDITOR} OR {_SYSTEM_OR_ADMIN})"
ANCHOR_WRITE = f"{_AUTHORIZATION_VALID} AND (NOT {_AUDITOR}) AND {_SYSTEM_OR_ADMIN}"


def statements(table: str, select: str, write: str) -> list[str]:
    """The policies of one table at this revision."""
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


def all_policy_statements() -> list[str]:
    return statements(KEYS, KEY_SELECT, KEY_WRITE) + statements(
        ANCHORS, ANCHOR_SELECT, ANCHOR_WRITE
    )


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

    op.execute(CREATE_KEYS)
    for statement in KEY_INDEXES:
        op.execute(statement)
    op.execute(CREATE_ANCHORS)
    for statement in ANCHOR_INDEXES:
        op.execute(statement)

    for table in (KEYS, ANCHORS):
        op.execute(f"REVOKE ALL ON {table} FROM PUBLIC, {quote(api)}, {quote(kernel)}")
    op.execute(f"GRANT SELECT ({', '.join(KEY_PUBLIC_COLUMNS)}) ON {KEYS} TO {quote(api)}")
    op.execute(f"GRANT INSERT ON {KEYS} TO {quote(api)}")
    op.execute(f"GRANT UPDATE ({', '.join(KEY_UPDATABLE_COLUMNS)}) ON {KEYS} TO {quote(api)}")
    op.execute(f"GRANT SELECT, INSERT ON {ANCHORS} TO {quote(api)}")

    op.execute(CREATE_FUNCTION)
    op.execute(f"REVOKE ALL ON FUNCTION public.{FUNCTION} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION public.{FUNCTION} TO {quote(api)}")

    for statement in all_policy_statements():
        op.execute(statement)


def downgrade():
    bind = op.get_bind()
    if bind.execute(sa.text(f"SELECT EXISTS (SELECT 1 FROM {KEYS})")).scalar_one():
        raise RuntimeError(
            "evidence_signing_keys holds signing keys: their public keys verify evidence "
            "packages already issued. Archive GET /api/compliance/signing-keys and delete the "
            "rows explicitly before downgrading."
        )
    op.execute(f"DROP FUNCTION IF EXISTS public.{FUNCTION}")
    op.execute(f"DROP TABLE IF EXISTS {ANCHORS}")
    op.execute(f"DROP TABLE IF EXISTS {KEYS}")
