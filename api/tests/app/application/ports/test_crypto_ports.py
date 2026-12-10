from pathlib import Path

from app.application.ports.crypto import (
    CredentialClassifier,
    PasswordHashPort,
    ServiceKeyPort,
    TokenCodecPort,
    VersionedSecretCipher,
)
from app.infrastructure.adapters.security_ports import (
    HeuristicCredentialClassifier,
    JwtTokenCodecAdapter,
)
from app.infrastructure.security.api_key_cipher import ApiKeyCipher
from app.infrastructure.security.jwt_service import JwtService
from app.infrastructure.security.password_hasher import PasswordHasher
from app.infrastructure.security.service_api_key import ServiceApiKeyHasher


def test_crypto_ports_are_runtime_checkable() -> None:
    cipher = ApiKeyCipher("x" * 32)

    assert isinstance(PasswordHasher(), PasswordHashPort)
    assert isinstance(JwtTokenCodecAdapter(JwtService("x" * 32)), TokenCodecPort)
    assert isinstance(ServiceApiKeyHasher(), ServiceKeyPort)
    assert isinstance(cipher, VersionedSecretCipher)
    assert isinstance(HeuristicCredentialClassifier(), CredentialClassifier)


def test_credential_classifier_flags_only_sensitive_values() -> None:
    classifier = HeuristicCredentialClassifier()

    assert classifier.is_credential("Authorization", "Bearer secret")
    assert not classifier.is_credential("region", "cn")
    assert classifier.url_has_credentials("https://user:password@example.test/path?token=secret")
    assert not classifier.url_has_credentials("https://example.test/path")


def test_crypto_consumers_do_not_import_security_or_settings_implementations() -> None:
    service_root = Path(__file__).resolve().parents[4] / "app/application/services"
    names = (
        "auth_service.py",
        "bootstrap_service.py",
        "team_service.py",
        "service_api_key_service.py",
        "inference_endpoint_service.py",
        "integration_server_service.py",
        "scheduled_job_service.py",
        "patrol_run_service.py",
    )
    sources = "\n".join((service_root / name).read_text() for name in names)

    assert "app.infrastructure.security" not in sources
    assert "core.config" not in sources
