import logging

import pytest

from app.infrastructure.security.kek_cipher import (
    KekCipher,
    KekDecryptError,
    KekUnavailableError,
)
from core.config import DeploymentSettings

# Test-only key material (URL-safe base64 of 48 random bytes).
OLD = "iOlx6peqAM_nipeiHyMeIfjaE4B9BdTIrH_ZAbssLvTuz_6F0WEutY1idTXcKHte"
NEW = "RzGUEP-7MXuzOhaUbwMvShNJ1zLLx_qdmDKrndPqXcEjg-eYQnz3RHyy2b2DEc0k"
THIRD = "qaSkge0pzKeI5nJjTugC5c9AcD-E8AELe2OEy1tBnwds98H-he_2EtGsHD4_pF4h"
FOURTH = "PkHYv31wsBxMq_E8M1hWeE24vWwWdqTg6eUAIXWsK_bJtXPlZZVHx7LHTECpsJDD"


def test_kek_round_trip_and_previous_kek_decrypts():
    old = KekCipher(kek=OLD, kek_id="k1", previous={})
    ciphertext, kek_id = old.encrypt(b"sk-live-credential")
    assert kek_id == "k1"
    assert b"sk-live-credential" not in ciphertext
    assert old.decrypt(ciphertext, "k1") == b"sk-live-credential"

    rotated = KekCipher(kek=NEW, kek_id="k2", previous={"k1": OLD})
    assert rotated.current_kek_id == "k2"
    assert rotated.decrypt(ciphertext, "k1") == b"sk-live-credential"
    fresh, fresh_id = rotated.encrypt(b"other")
    assert fresh_id == "k2"
    assert rotated.decrypt(fresh, "k2") == b"other"
    assert rotated.readable_kek_ids == frozenset({"k1", "k2"})


def test_decrypt_errors_are_typed_and_never_carry_ciphertext():
    cipher = KekCipher(kek=NEW, kek_id="k2", previous={})
    ciphertext, _ = KekCipher(kek=OLD, kek_id="k2", previous={}).encrypt(b"secret-value")

    with pytest.raises(KekDecryptError) as wrong_key:
        cipher.decrypt(ciphertext, "k2")
    with pytest.raises(KekDecryptError) as unknown_id:
        cipher.decrypt(ciphertext, "retired")

    for error in (wrong_key.value, unknown_id.value):
        rendered = f"{error} {error!r} {error.__cause__!r} {error.__context__!r}"
        assert ciphertext.decode() not in rendered
        assert "secret-value" not in rendered
        assert error.__cause__ is None
    assert unknown_id.value.kek_id == "retired"


def test_missing_kek_is_a_clear_error_at_first_use():
    with pytest.raises(KekUnavailableError, match="SECRETS_KEK"):
        KekCipher(kek="", kek_id="primary", previous={})
    with pytest.raises(ValueError, match="kek id"):
        KekCipher(kek=NEW, kek_id="bad id!", previous={})
    with pytest.raises(ValueError, match="k1"):
        KekCipher(kek=NEW, kek_id="k2", previous={"k1": ""})
    with pytest.raises(ValueError, match="当前 kek id"):
        KekCipher(kek=NEW, kek_id="k2", previous={"k2": OLD})


def test_kek_material_never_appears_in_repr_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    cipher = KekCipher(kek=NEW, kek_id="k2", previous={"k1": OLD})
    cipher.decrypt(cipher.encrypt(b"x")[0], "k2")
    rendered = f"{cipher!r} {cipher}"
    assert not hasattr(cipher, "__dict__")
    for key in (NEW, OLD):
        assert key not in rendered
        assert key not in caplog.text


def _production_settings(**updates):
    values = {
        "env": "production",
        "api_key_secret": "a" * 32,
        "audit_signing_key": "b" * 32,
        "jwt_secret": "c" * 32,
        "session_secret": "d" * 32,
        "sandbox_token_seed": "e" * 32,
        "secrets_kek": THIRD,
        "cookie_secure": True,
        "bootstrap_admin_password": "strong-bootstrap-password",
        "postgres_password": "strong-postgres-password",
        "redis_password": "strong-redis-password",
    }
    values.update(updates)
    return DeploymentSettings(**values)


def test_production_without_kek_fails_fast():
    assert _production_settings().secrets_kek == THIRD
    with pytest.raises(ValueError, match="secrets_kek"):
        _production_settings(secrets_kek="")
    with pytest.raises(ValueError, match="secrets_kek"):
        _production_settings(secrets_kek="short")
    with pytest.raises(ValueError, match="secrets_kek"):
        _production_settings(secrets_kek="replace-with-a-real-key-change-me-0000")
    with pytest.raises(ValueError, match="distinct"):
        _production_settings(api_key_secret=THIRD)
    with pytest.raises(ValueError, match="secrets_kek_id"):
        _production_settings(secrets_kek_id=" ")


def test_development_allows_missing_kek_and_reads_env(monkeypatch):
    monkeypatch.setenv("SECRETS_KEK", FOURTH)
    monkeypatch.setenv("SECRETS_KEK_ID", "k2")
    monkeypatch.setenv("SECRETS_PREVIOUS_KEKS", '{"k1": "' + OLD + '"}')
    settings = DeploymentSettings(env="development")
    assert settings.secrets_kek == FOURTH
    assert settings.secrets_kek_id == "k2"
    assert settings.secrets_previous_keks == {"k1": OLD}
    monkeypatch.delenv("SECRETS_KEK")
    assert DeploymentSettings(env="test").secrets_kek == ""


PASSPHRASE_LIKE = (
    "short",
    "a" * 44,  # repeated character
    "0123456789abcdef" * 4,  # hex text, not random bytes
    "Correct-Horse-Battery-Staple-Mountain-River",  # words
    "SECRETPHRASE-correct-horse-battery-staple-x",
    "replace-with-a-real-key-change-me-0000-0000",  # placeholder
    "not base64 at all !!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!",
)


@pytest.mark.parametrize("weak", PASSPHRASE_LIKE)
def test_weak_or_passphrase_keks_are_rejected_at_startup_without_echo(weak):
    for settings in ({"secrets_kek": weak}, {"secrets_previous_keks": {"old": weak}}):
        with pytest.raises(ValueError, match="secrets_") as caught:
            DeploymentSettings(env="development", **settings)
        assert weak not in str(caught.value)
    with pytest.raises(ValueError, match="SECRETS_KEK") as caught:
        KekCipher(kek=weak, kek_id="k1", previous={})
    assert weak not in str(caught.value)
    with pytest.raises(ValueError, match="old"):
        KekCipher(kek=NEW, kek_id="k1", previous={"old": weak})


def test_generated_keys_are_accepted():
    import secrets

    for _ in range(200):
        key = secrets.token_urlsafe(48)
        assert DeploymentSettings(env="development", secrets_kek=key).secrets_kek == key


def test_swapped_previous_map_never_prints_the_key():
    swapped = {OLD: "k1"}  # {key: id} instead of {id: key}
    with pytest.raises(ValueError, match="invalid kek id") as settings_error:
        DeploymentSettings(env="development", secrets_kek=NEW, secrets_previous_keks=swapped)
    with pytest.raises(ValueError, match="kek id") as cipher_error:
        KekCipher(kek=NEW, kek_id="k2", previous=swapped)
    for error in (settings_error.value, cipher_error.value):
        assert OLD not in str(error)
        assert OLD not in repr(error)


@pytest.mark.parametrize(
    "kek_id",
    ["", "UPPER", "has space", "-leading", "x" * 33, OLD[:32].upper(), "a/b"],
)
def test_kek_ids_are_short_lowercase_tokens(kek_id):
    with pytest.raises(ValueError, match="invalid kek id") as caught:
        DeploymentSettings(env="development", secrets_kek_id=kek_id)
    assert kek_id not in str(caught.value) or not kek_id
    with pytest.raises(ValueError, match="kek id"):
        KekCipher(kek=NEW, kek_id=kek_id, previous={})
    for valid in ("primary", "k2", "kek-2026_12"):
        assert DeploymentSettings(env="development", secrets_kek_id=valid).secrets_kek_id == valid


def test_check_value_identifies_the_key_without_revealing_it():
    first = KekCipher(kek=OLD, kek_id="k1", previous={})
    again = KekCipher(kek=NEW, kek_id="k2", previous={"k1": OLD})
    other = KekCipher(kek=NEW, kek_id="k1", previous={})
    assert first.check_value("k1") == again.check_value("k1")
    assert first.check_value("k1") != other.check_value("k1")
    assert OLD.encode() not in first.check_value("k1")
    # Bound to the id: the same key under another id has another value.
    assert again.check_value("k2") != KekCipher(kek=NEW, kek_id="k3", previous={}).check_value("k3")
