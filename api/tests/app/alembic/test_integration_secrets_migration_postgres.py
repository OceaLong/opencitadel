"""0059integration_secrets: MCP credentials move under the deployment KEK.

Upgrade decrypts the ``ApiKeyCipher`` (Fernet) columns and legacy plaintext
secret values of ``mcp_servers``, re-encrypts each under ``SECRETS_KEK`` into
``integration_secrets`` and leaves ``secret://<id>`` in the original column.
Downgrade restores the Fernet columns (KEK required) or refuses; a secret is
never dropped and never left both in plaintext and encrypted.
"""

import importlib.util
import json
from pathlib import Path

import pytest
import sqlalchemy as sa

from alembic import command
from app.domain.models.secret_ref import is_secret_ref, secret_id_from_ref
from app.infrastructure.security.api_key_cipher import ApiKeyCipher
from app.infrastructure.security.kek_cipher import KekCipher
from app.infrastructure.security.secret_dict_cipher import decrypt_secret_dict, decrypt_url
from tests.app.alembic.test_execution_view_migration import (  # noqa: F401
    _configure_migration,
    isolated_database,
)

BEFORE = "0058service_api_key_scopes"
HEAD = "0059integration_secrets"
API_SECRET = "api-key-secret-for-migration-test-0059"
KEK = "qaSkge0pzKeI5nJjTugC5c9AcD-E8AELe2OEy1tBnwds98H-he_2EtGsHD4_pF4h"
ROTATED_KEK = "PkHYv31wsBxMq_E8M1hWeE24vWwWdqTg6eUAIXWsK_bJtXPlZZVHx7LHTECpsJDD"
PLAINTEXTS = {
    "url": "https://mcp.example.test/mcp?api_key=URLKEY-0059",
    "header": "Bearer HDR-0059",
    "env": "ENVTOK-0059",
    "legacy": "Bearer PLAIN-0059",
}


def _settings(config, **updates):
    base = config.attributes["deployment_settings"]
    values = {
        "api_key_secret": API_SECRET,
        "api_key_secret_id": "primary",
        "secrets_kek": KEK,
        "secrets_kek_id": "k1",
        "secrets_previous_keks": {},
    }
    values.update(updates)
    config.attributes["deployment_settings"] = base.model_copy(update=values)


def _version(engine) -> str:
    with engine.connect() as connection:
        return connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()


def _servers(connection) -> dict[str, dict]:
    return {
        row["id"]: dict(row)
        for row in connection.execute(
            sa.text(
                "SELECT id, url, url_encryption, headers, headers_encryption, env, "
                "env_encryption, owner_user_id, team_id FROM mcp_servers"
            )
        ).mappings()
    }


def _seed(connection) -> None:
    fernet = ApiKeyCipher(API_SECRET, key_id="primary")
    connection.execute(
        sa.text("INSERT INTO users (id, email, username) VALUES ('u1', 'u1@test.local', 'u1')")
    )
    connection.execute(sa.text("INSERT INTO teams (id, name) VALUES ('team-a', 'A')"))
    insert = sa.text(
        "INSERT INTO mcp_servers (id, name, transport, url, url_encryption, headers, "
        "headers_encryption, env, env_encryption, owner_user_id, team_id, visibility, command) "
        "VALUES (:id, :id, :transport, :url, :url_enc, CAST(:headers AS jsonb), :headers_enc, "
        "CAST(:env AS jsonb), :env_enc, :owner, :team, :visibility, :command)"
    )
    connection.execute(
        insert,
        {
            "id": "m-fernet",
            "transport": "streamable_http",
            "url": fernet.encrypt_versioned(PLAINTEXTS["url"]),
            "url_enc": "fernet_v2",
            "headers": json.dumps(
                {
                    "Authorization": fernet.encrypt_versioned(PLAINTEXTS["header"]),
                    "X-Trace": "on",
                }
            ),
            "headers_enc": "fernet_v2",
            "env": json.dumps({"API_TOKEN": fernet.encrypt_versioned(PLAINTEXTS["env"])}),
            "env_enc": "fernet_v2",
            "owner": "u1",
            "team": "team-a",
            "visibility": "private",
            "command": None,
        },
    )
    # Legacy row written before the Fernet columns: secrets stored in plaintext.
    connection.execute(
        insert,
        {
            "id": "m-legacy",
            "transport": "streamable_http",
            "url": "https://mcp.example.test/plain",
            "url_enc": "plaintext",
            "headers": json.dumps({"Authorization": PLAINTEXTS["legacy"]}),
            "headers_enc": "plaintext",
            "env": "null",
            "env_enc": "plaintext",
            "owner": None,
            "team": None,
            "visibility": "global",
            "command": None,
        },
    )
    connection.execute(
        insert,
        {
            "id": "m-none",
            "transport": "stdio",
            "url": None,
            "url_enc": "plaintext",
            "headers": "null",
            "headers_enc": "plaintext",
            "env": json.dumps({"MODE": "fast"}),
            "env_enc": "plaintext",
            "owner": "u1",
            "team": None,
            "visibility": "private",
            "command": "npx",
        },
    )


def _assert_externalized(connection) -> dict[str, dict]:
    servers = _servers(connection)
    dumped = json.dumps(servers, default=str)
    for marker in ("URLKEY-0059", "HDR-0059", "ENVTOK-0059", "PLAIN-0059", '"v2.'):
        assert marker not in dumped
    fernet_row = servers["m-fernet"]
    assert is_secret_ref(fernet_row["url"])
    assert is_secret_ref(fernet_row["headers"]["Authorization"])
    assert fernet_row["headers"]["X-Trace"] == "on"
    assert is_secret_ref(fernet_row["env"]["API_TOKEN"])
    assert {
        fernet_row["url_encryption"],
        fernet_row["headers_encryption"],
        fernet_row["env_encryption"],
    } == {"plaintext"}
    assert servers["m-legacy"]["url"] == "https://mcp.example.test/plain"
    assert is_secret_ref(servers["m-legacy"]["headers"]["Authorization"])
    assert servers["m-none"]["env"] == {"MODE": "fast"}

    secrets = {
        row["id"]: dict(row)
        for row in connection.execute(
            sa.text(
                "SELECT id, owner_user_id, team_id, kind, label, ciphertext, kek_id, "
                "created_at, rotated_at FROM integration_secrets"
            )
        ).mappings()
    }
    assert len(secrets) == 4
    kek = KekCipher(kek=KEK, kek_id="k1", previous={})
    expected = {
        fernet_row["url"]: ("mcp_url", "url", PLAINTEXTS["url"], ("u1", "team-a")),
        fernet_row["headers"]["Authorization"]: (
            "mcp_header",
            "headers.Authorization",
            PLAINTEXTS["header"],
            ("u1", "team-a"),
        ),
        fernet_row["env"]["API_TOKEN"]: (
            "mcp_env",
            "env.API_TOKEN",
            PLAINTEXTS["env"],
            ("u1", "team-a"),
        ),
        servers["m-legacy"]["headers"]["Authorization"]: (
            "mcp_header",
            "headers.Authorization",
            PLAINTEXTS["legacy"],
            (None, None),
        ),
    }
    for ref, (kind, label, plaintext, owner) in expected.items():
        row = secrets[secret_id_from_ref(ref)]
        assert (row["kind"], row["label"], row["kek_id"]) == (kind, label, "k1")
        assert (row["owner_user_id"], row["team_id"]) == owner
        assert plaintext.encode() not in bytes(row["ciphertext"])
        assert kek.decrypt(bytes(row["ciphertext"]), "k1").decode() == plaintext
        assert row["created_at"] is not None
        assert row["rotated_at"] is None
    return servers


def _load_migration():
    spec = importlib.util.spec_from_file_location(
        "migration_0059", Path("alembic/versions/0059integration_secrets.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_moves_plaintext_to_secret_refs_and_nulls_columns(isolated_database):  # noqa: F811
    engine, config = isolated_database
    _settings(config)
    command.upgrade(config, BEFORE)
    with engine.begin() as connection:
        _configure_migration(connection)
        _seed(connection)

    # Secrets present but no KEK: refuse (nothing half-migrated).
    _settings(config, secrets_kek="")
    with pytest.raises(RuntimeError, match="SECRETS_KEK"):
        command.upgrade(config, HEAD)
    assert _version(engine) == BEFORE

    _settings(config)
    command.upgrade(config, HEAD)
    assert _version(engine) == HEAD
    with engine.begin() as connection:
        _configure_migration(connection)
        servers = _assert_externalized(connection)
        # Idempotent: a second pass finds nothing to move.
        migration = _load_migration()
        moved = migration.externalize_mcp_secrets(
            connection,
            fernet=ApiKeyCipher(API_SECRET, key_id="primary"),
            kek=KekCipher(kek=KEK, kek_id="k1", previous={}),
        )
        assert moved == 0
        assert _servers(connection) == servers
        assert connection.scalar(sa.text("SELECT count(*) FROM integration_secrets")) == 4

        api, kernel = connection.execute(
            sa.text(
                "SELECT current_setting('app.runtime_database_role'),"
                "current_setting('app.execution_runtime_role')"
            )
        ).one()
        privilege = "SELECT has_table_privilege(:role, 'integration_secrets', :p)"
        for permission in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            assert connection.scalar(sa.text(privilege), {"role": api, "p": permission}) is True
            assert connection.scalar(sa.text(privilege), {"role": kernel, "p": permission}) is (
                permission == "SELECT"
            )
        assert connection.execute(
            sa.text(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE relname = 'integration_secrets'"
            )
        ).one() == (True, True)

        # Key check values: the migration registered k1; keys stay unrecoverable.
        kek = KekCipher(kek=KEK, kek_id="k1", previous={})
        stored = connection.execute(
            sa.text("SELECT kek_id, check_value FROM integration_secret_keks")
        ).all()
        assert [(row.kek_id, bytes(row.check_value)) for row in stored] == [
            ("k1", kek.check_value("k1"))
        ]
        assert KEK.encode() not in bytes(stored[0].check_value)
        privilege = "SELECT has_table_privilege(:role, 'integration_secret_keks', :p)"
        for permission in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            assert connection.scalar(sa.text(privilege), {"role": api, "p": permission}) is (
                permission in {"SELECT", "INSERT"}
            )
            assert connection.scalar(sa.text(privilege), {"role": kernel, "p": permission}) is (
                permission == "SELECT"
            )
        # A new key relabelled with the registered id is refused (id only in the error).
        relabel = KekCipher(kek=ROTATED_KEK, kek_id="k1", previous={})
        with pytest.raises(RuntimeError, match=r"\[k1\]") as caught:
            migration.register_kek_check_values(connection, kek=relabel)
        assert ROTATED_KEK not in str(caught.value)
        assert KEK not in str(caught.value)


def test_downgrade_restores_fernet_columns_or_refuses_without_kek(isolated_database):  # noqa: F811
    engine, config = isolated_database
    _settings(config)
    command.upgrade(config, BEFORE)
    with engine.begin() as connection:
        _configure_migration(connection)
        _seed(connection)
    command.upgrade(config, HEAD)

    # No KEK: the ciphertext cannot be restored, so the downgrade refuses.
    _settings(config, secrets_kek="")
    with pytest.raises(RuntimeError, match="SECRETS_KEK"):
        command.downgrade(config, BEFORE)
    assert _version(engine) == HEAD
    with engine.begin() as connection:
        _configure_migration(connection)
        _assert_externalized(connection)

    # A secret whose owner differs from its referencing record is never restored.
    with engine.begin() as connection:
        _configure_migration(connection)
        legacy_ref = _servers(connection)["m-legacy"]["headers"]["Authorization"]
        connection.execute(
            sa.text("UPDATE integration_secrets SET owner_user_id = 'u1' WHERE id = :id"),
            {"id": secret_id_from_ref(legacy_ref)},
        )
    _settings(config)
    with pytest.raises(RuntimeError, match="another owner scope"):
        command.downgrade(config, BEFORE)
    assert _version(engine) == HEAD
    with engine.begin() as connection:
        _configure_migration(connection)
        connection.execute(
            sa.text("UPDATE integration_secrets SET owner_user_id = NULL WHERE id = :id"),
            {"id": secret_id_from_ref(legacy_ref)},
        )

    # A rotated deployment still downgrades: the old KEK is a previous key.
    _settings(
        config, secrets_kek=ROTATED_KEK, secrets_kek_id="k2", secrets_previous_keks={"k1": KEK}
    )
    command.downgrade(config, BEFORE)
    assert _version(engine) == BEFORE
    fernet = ApiKeyCipher(API_SECRET, key_id="primary")
    with engine.begin() as connection:
        _configure_migration(connection)
        assert not sa.inspect(connection).has_table("integration_secrets")
        assert not sa.inspect(connection).has_table("integration_secret_keks")
        servers = _servers(connection)
        dumped = json.dumps(servers, default=str)
        assert "secret://" not in dumped
        for marker in ("URLKEY-0059", "HDR-0059", "ENVTOK-0059", "PLAIN-0059"):
            assert marker not in dumped
        row = servers["m-fernet"]
        assert decrypt_url(row["url"], row["url_encryption"], fernet) == PLAINTEXTS["url"]
        assert decrypt_secret_dict(row["headers"], row["headers_encryption"], fernet) == {
            "Authorization": PLAINTEXTS["header"],
            "X-Trace": "on",
        }
        assert decrypt_secret_dict(row["env"], row["env_encryption"], fernet) == {
            "API_TOKEN": PLAINTEXTS["env"]
        }
        legacy = servers["m-legacy"]
        assert legacy["headers_encryption"] == "fernet_v2"
        assert decrypt_secret_dict(legacy["headers"], legacy["headers_encryption"], fernet) == {
            "Authorization": PLAINTEXTS["legacy"]
        }
        assert servers["m-none"]["env"] == {"MODE": "fast"}

    # Round trip: upgrading again (table created by this revision) re-externalizes.
    _settings(config)
    command.upgrade(config, HEAD)
    with engine.begin() as connection:
        _configure_migration(connection)
        _assert_externalized(connection)
