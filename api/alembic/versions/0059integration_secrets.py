"""Integration secrets under the deployment KEK (Phase 4, P4-06).

* ``integration_secrets(id, owner_user_id, team_id, kind, label, ciphertext,
  kek_id, created_at, rotated_at)``: one credential encrypted under
  ``SECRETS_KEK`` (Fernet). Tenant RLS as a private root (owner / team; both
  NULL for a global integration, visible to system/admin only). The API role
  stores, rotates and deletes (SELECT, INSERT, UPDATE, DELETE); the kernel
  role, where the credential proxy resolves at physical send, only reads.
* ``integration_secret_keks(kek_id, check_value, created_at)``: one key check
  value per kek id (HMAC-SHA256 of a fixed label and the id, keyed with the
  derived key; the key cannot be recovered from it). It pins which key an id
  stands for: a different key configured under a registered id fails closed
  (migration, API startup, store, rotation) instead of mis-decrypting. Readable
  by every authorized caller, written by system/admin scopes only; API role
  SELECT/INSERT, kernel role SELECT. The upgrade registers the current KEK's
  value and verifies every configured KEK.
* Data: every MCP credential -- a ``url`` the ``ApiKeyCipher`` encrypted (it
  carries a query or password) and each secret-looking ``headers``/``env``
  value, Fernet-encrypted or legacy plaintext -- is decrypted, re-encrypted
  under the KEK into ``integration_secrets`` and replaced in place by
  ``secret://<id>``; the ``*_encryption`` markers return to ``plaintext``
  (the column now holds a reference, not a credential). One transaction: a
  credential is never both in a column and in ``integration_secrets``. The
  pass is idempotent (references are left alone). ``a2a_servers`` has no
  credential column and the search provider key is a deployment setting, so
  neither has data to move.
* With credentials to move and no ``SECRETS_KEK`` the upgrade refuses.

Downgrade refuses to copy a secret into a record whose owner columns differ
from the secret's. It restores the ``ApiKeyCipher`` columns from the KEK ciphertext (the
current or a previous KEK must be configured) before dropping the table, and
refuses otherwise; it never drops a credential it cannot put back.

The table is frozen here as explicit DDL. A fresh install that already created
it from live metadata in 0001 is shape-checked and its broad grants narrowed.
"""

import json
import logging
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa

from alembic import context, op

revision = "0059integration_secrets"
down_revision = "0058service_api_key_scopes"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

TABLE = "integration_secrets"
KEKS = "integration_secret_keks"
PLAINTEXT = "plaintext"
FERNET_V2 = "fernet_v2"
MCP_KINDS = {"url": "mcp_url", "headers": "mcp_header", "env": "mcp_env"}

COLUMNS = {
    "id": "uuid",
    "owner_user_id": "character varying",
    "team_id": "character varying",
    "kind": "text",
    "label": "text",
    "ciphertext": "bytea",
    "kek_id": "text",
    "created_at": "timestamp with time zone",
    "rotated_at": "timestamp with time zone",
}
CREATE = f"""
CREATE TABLE {TABLE} (
    id uuid PRIMARY KEY,
    owner_user_id varchar(255) REFERENCES users (id) ON DELETE CASCADE,
    team_id varchar(255) REFERENCES teams (id) ON DELETE CASCADE,
    kind text NOT NULL,
    label text NOT NULL,
    ciphertext bytea NOT NULL,
    kek_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    rotated_at timestamptz,
    CONSTRAINT ck_integration_secrets_identity
        CHECK (kind <> '' AND label <> '' AND kek_id <> '')
)
"""
KEK_COLUMNS = {
    "kek_id": "text",
    "check_value": "bytea",
    "created_at": "timestamp with time zone",
}
CREATE_KEKS = f"""
CREATE TABLE {KEKS} (
    kek_id text PRIMARY KEY,
    check_value bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""
INDEXES = (
    f"CREATE INDEX IF NOT EXISTS ix_integration_secrets_owner_user_id ON {TABLE} (owner_user_id)",
    f"CREATE INDEX IF NOT EXISTS ix_integration_secrets_team_id ON {TABLE} (team_id)",
)
SELECT_SERVERS = sa.text(
    "SELECT id, url, url_encryption, headers, headers_encryption, env, env_encryption, "
    "owner_user_id, team_id FROM mcp_servers ORDER BY id FOR UPDATE"
)
UPDATE_SERVER = sa.text(
    "UPDATE mcp_servers SET url = :url, url_encryption = :url_encryption, "
    "headers = CAST(:headers AS jsonb), headers_encryption = :headers_encryption, "
    "env = CAST(:env AS jsonb), env_encryption = :env_encryption WHERE id = :id"
)
INSERT_SECRET = sa.text(
    f"INSERT INTO {TABLE} (id, owner_user_id, team_id, kind, label, ciphertext, kek_id) "
    "VALUES (:id, :owner_user_id, :team_id, :kind, :label, :ciphertext, :kek_id)"
)


def _settings():
    from core.config import load_deployment_settings

    return context.config.attributes.get("deployment_settings") or load_deployment_settings()


def _ciphers(settings):
    from app.infrastructure.security.api_key_cipher import ApiKeyCipher
    from app.infrastructure.security.kek_cipher import KekCipher

    fernet = ApiKeyCipher(
        settings.api_key_secret,
        key_id=settings.api_key_secret_id,
        previous_secrets=settings.api_key_previous_secrets,
    )
    kek = (
        KekCipher(
            kek=settings.secrets_kek,
            kek_id=settings.secrets_kek_id,
            previous=settings.secrets_previous_keks,
        )
        if settings.secrets_kek
        else None
    )
    return fernet, kek


def _columns(bind, table: str = TABLE) -> dict[str, str]:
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


def register_kek_check_values(bind, *, kek) -> None:
    """Register the current KEK's check value; verify every configured KEK's.

    A kek id that already names a different key (e.g. a new key relabelled
    with the stored id) fails closed: rows under that id would decrypt with
    the wrong key.
    """
    import hmac

    for kek_id in sorted(kek.readable_kek_ids):
        expected = kek.check_value(kek_id)
        if kek_id == kek.current_kek_id:
            bind.execute(
                sa.text(
                    f"INSERT INTO {KEKS} (kek_id, check_value) VALUES (:id, :value) "
                    "ON CONFLICT (kek_id) DO NOTHING"
                ),
                {"id": kek_id, "value": expected},
            )
        stored = bind.execute(
            sa.text(f"SELECT check_value FROM {KEKS} WHERE kek_id = :id"), {"id": kek_id}
        ).scalar_one_or_none()
        if stored is None or not hmac.compare_digest(bytes(stored), expected):
            raise RuntimeError(
                f"the key configured for kek id [{kek_id}] is not the key registered under "
                "that id; restore the original SECRETS_KEK / SECRETS_PREVIOUS_KEKS entry"
            )


def _decrypted(row, field: str, fernet) -> Any:
    from app.infrastructure.security.api_key_cipher import ApiKeyCipherError
    from app.infrastructure.security.secret_dict_cipher import decrypt_secret_dict, decrypt_url

    encryption = row[f"{field}_encryption"]
    try:
        if field == "url":
            return decrypt_url(row["url"], encryption, fernet)
        return decrypt_secret_dict(row[field], encryption, fernet)
    except (ApiKeyCipherError, ValueError):
        # Never echo the stored value.
        raise RuntimeError(
            f"mcp_servers[{row['id']}].{field} cannot be decrypted with API_KEY_SECRET "
            "(or API_KEY_PREVIOUS_SECRETS); restore the original key before migrating"
        ) from None


def _json(value: Any) -> str | None:
    return None if value is None else json.dumps(value)


def _write_server(bind, server_id: str, values: dict[str, Any]) -> None:
    bind.execute(
        UPDATE_SERVER,
        {
            "id": server_id,
            "url": values["url"],
            "url_encryption": values["url_encryption"],
            "headers": _json(values["headers"]),
            "headers_encryption": values["headers_encryption"],
            "env": _json(values["env"]),
            "env_encryption": values["env_encryption"],
        },
    )


def externalize_mcp_secrets(bind, *, fernet, kek) -> int:
    """Move MCP credentials into ``integration_secrets``; returns how many moved."""
    from app.domain.models.secret_ref import is_secret_ref, secret_ref_for
    from app.infrastructure.security.secret_dict_cipher import (
        _looks_secret,
        _url_has_sensitive_parts,
    )

    plans: list[tuple[Any, dict[str, Any], list[tuple[UUID, str, str, str]]]] = []
    for row in bind.execute(SELECT_SERVERS).mappings().all():
        moves: list[tuple[UUID, str, str, str]] = []
        values: dict[str, Any] = {}

        url = _decrypted(row, "url", fernet)
        if (
            url
            and not is_secret_ref(url)
            and (row["url_encryption"] != PLAINTEXT or _url_has_sensitive_parts(url))
        ):
            secret_id = uuid4()
            moves.append((secret_id, MCP_KINDS["url"], "url", url))
            url = secret_ref_for(secret_id)
        values["url"] = url

        for field in ("headers", "env"):
            data = _decrypted(row, field, fernet)
            if data:
                data = dict(data)
                for key, value in data.items():
                    if is_secret_ref(value) or not _looks_secret(key, value):
                        continue
                    secret_id = uuid4()
                    moves.append((secret_id, MCP_KINDS[field], f"{field}.{key}", str(value)))
                    data[key] = secret_ref_for(secret_id)
            values[field] = data

        changed = bool(moves) or any(
            row[f"{field}_encryption"] != PLAINTEXT for field in ("url", "headers", "env")
        )
        if changed:
            plans.append((row, values, moves))

    total = sum(len(moves) for _, _, moves in plans)
    if total and kek is None:
        raise RuntimeError(
            f"SECRETS_KEK is required: {total} MCP integration credential(s) must move into "
            f"{TABLE}; configure SECRETS_KEK (and SECRETS_KEK_ID) and re-run the migration"
        )
    for row, values, moves in plans:
        for secret_id, kind, label, plaintext in moves:
            ciphertext, kek_id = kek.encrypt(plaintext.encode())
            bind.execute(
                INSERT_SECRET,
                {
                    "id": secret_id,
                    "owner_user_id": row["owner_user_id"],
                    "team_id": row["team_id"],
                    "kind": kind,
                    "label": label,
                    "ciphertext": ciphertext,
                    "kek_id": kek_id,
                },
            )
        values.update(
            url_encryption=PLAINTEXT, headers_encryption=PLAINTEXT, env_encryption=PLAINTEXT
        )
        _write_server(bind, row["id"], values)
    return total


def restore_mcp_secrets(bind, *, fernet, kek) -> int:
    """Put every referenced credential back into the ``ApiKeyCipher`` columns."""
    from app.domain.models.secret_ref import is_secret_ref, secret_id_from_ref
    from app.infrastructure.security.secret_dict_cipher import (
        _looks_secret,
        encrypt_secret_dict,
        encrypt_url,
    )

    stored = {
        row.id: row
        for row in bind.execute(
            sa.text(f"SELECT id, owner_user_id, team_id, kind, ciphertext, kek_id FROM {TABLE}")
        )
    }
    rows = bind.execute(SELECT_SERVERS).mappings().all()
    # secret id -> owner columns of the record that references it
    referenced: dict[UUID, tuple[str | None, str | None]] = {}
    for row in rows:
        owner = (row["owner_user_id"], row["team_id"])
        url = _decrypted(row, "url", fernet)
        if is_secret_ref(url):
            referenced[secret_id_from_ref(url)] = owner
        for field in ("headers", "env"):
            for key, value in (_decrypted(row, field, fernet) or {}).items():
                if is_secret_ref(value):
                    if not _looks_secret(key, value):
                        raise RuntimeError(
                            f"mcp_servers[{row['id']}].{field}.{key} references a secret under "
                            "a key the previous schema stores in plaintext; clear it first"
                        )
                    referenced[secret_id_from_ref(value)] = owner
    missing = referenced.keys() - stored.keys()
    if missing:
        raise RuntimeError(
            f"{len(missing)} secret reference(s) in mcp_servers point to no {TABLE} row; "
            "clear those values before downgrading"
        )
    # Never copy a credential into a record of another owner (a borrowed ref).
    foreign_owner = sum(
        1
        for secret_id, owner in referenced.items()
        if (stored[secret_id].owner_user_id, stored[secret_id].team_id) != owner
    )
    if foreign_owner:
        raise RuntimeError(
            f"{foreign_owner} secret reference(s) in mcp_servers belong to another owner scope; "
            "refusing to restore them into the referencing record"
        )
    foreign = sorted(
        {row.kind for key, row in stored.items() if key not in referenced} - set(MCP_KINDS.values())
    )
    if foreign:
        raise RuntimeError(
            f"{TABLE} holds credential kind(s) {foreign} the previous schema cannot store; "
            "refusing to drop them"
        )
    if referenced and kek is None:
        raise RuntimeError(
            f"SECRETS_KEK is required: {len(referenced)} integration credential(s) must be "
            "restored before integration_secrets is dropped; configure SECRETS_KEK (or the "
            "KEK they were written under in SECRETS_PREVIOUS_KEKS)"
        )

    def plaintext(ref: str) -> str:
        from app.application.ports.crypto import SecretCipherError

        secret = stored[secret_id_from_ref(ref)]
        try:
            return kek.decrypt(bytes(secret.ciphertext), secret.kek_id).decode()
        except SecretCipherError:
            raise RuntimeError(
                f"{TABLE}[{secret.id}] cannot be decrypted: configure kek id "
                f"[{secret.kek_id}] in SECRETS_KEK or SECRETS_PREVIOUS_KEKS"
            ) from None

    for row in rows:
        url = _decrypted(row, "url", fernet)
        headers = _decrypted(row, "headers", fernet)
        env = _decrypted(row, "env", fernet)
        refs = [url, *(headers or {}).values(), *(env or {}).values()]
        if not any(is_secret_ref(value) for value in refs):
            continue
        if is_secret_ref(url):
            url = plaintext(url)
        headers = (
            {k: plaintext(v) if is_secret_ref(v) else v for k, v in headers.items()}
            if headers
            else headers
        )
        env = {k: plaintext(v) if is_secret_ref(v) else v for k, v in env.items()} if env else env
        url_value, url_encryption = encrypt_url(url, fernet)
        headers_value, headers_encryption = encrypt_secret_dict(headers, fernet)
        env_value, env_encryption = encrypt_secret_dict(env, fernet)
        _write_server(
            bind,
            row["id"],
            {
                "url": url_value,
                "url_encryption": url_encryption,
                "headers": headers_value,
                "headers_encryption": headers_encryption,
                "env": env_value,
                "env_encryption": env_encryption,
            },
        )
    orphans = len(stored) - len(referenced)
    if orphans:
        logger.warning("0059 downgrade drops %d unreferenced MCP secret row(s)", orphans)
    return len(referenced)


def upgrade():
    from app.infrastructure.security.tenant_rls import (
        policy_statements,
        system_or_admin_predicate,
    )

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

    if sa.inspect(bind).has_table(TABLE):
        # A fresh install created it from live metadata in 0001.
        if _columns(bind) != COLUMNS:
            raise RuntimeError(f"unexpected {TABLE} shape")
    else:
        op.execute(CREATE)
    for statement in INDEXES:
        op.execute(statement)

    op.execute(f"REVOKE ALL ON {TABLE} FROM PUBLIC, {quote(api)}, {quote(kernel)}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {TABLE} TO {quote(api)}")
    op.execute(f"GRANT SELECT ON {TABLE} TO {quote(kernel)}")
    for statement in policy_statements(TABLE):
        op.execute(statement)

    # Key check values: readable by every authorized caller (not secret), written
    # only by system/admin scopes (startup / migration register the current id).
    if sa.inspect(bind).has_table(KEKS):
        if _columns(bind, KEKS) != KEK_COLUMNS:
            raise RuntimeError(f"unexpected {KEKS} shape")
    else:
        op.execute(CREATE_KEKS)
    op.execute(f"REVOKE ALL ON {KEKS} FROM PUBLIC, {quote(api)}, {quote(kernel)}")
    op.execute(f"GRANT SELECT, INSERT ON {KEKS} TO {quote(api)}")
    op.execute(f"GRANT SELECT ON {KEKS} TO {quote(kernel)}")
    for statement in policy_statements(
        KEKS, select_predicate="true", write_predicate=system_or_admin_predicate()
    ):
        op.execute(statement)

    fernet, kek = _ciphers(_settings())
    if kek is not None:
        register_kek_check_values(bind, kek=kek)
    moved = externalize_mcp_secrets(bind, fernet=fernet, kek=kek)
    logger.info("0059 moved %d MCP integration credential(s) into %s", moved, TABLE)


def downgrade():
    bind = op.get_bind()
    if sa.inspect(bind).has_table(TABLE):
        fernet, kek = _ciphers(_settings())
        restored = restore_mcp_secrets(bind, fernet=fernet, kek=kek)
        logger.info("0059 downgrade restored %d MCP integration credential(s)", restored)
    op.execute(f"DROP TABLE IF EXISTS {TABLE}")
    op.execute(f"DROP TABLE IF EXISTS {KEKS}")
