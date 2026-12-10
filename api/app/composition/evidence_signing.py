"""Evidence manifest signing key ring wiring (Ed25519, ``evidence_signing_keys``).

API composition only: the key ring (and the optional preset private key in
``EvidenceSigningSettings``) exists only in the API process. Kernel, evaluation
and other compositions build no key ring and never load the preset.
"""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.security.authorization_context import authorization_scope
from app.application.services.evidence_signing_keyring import (
    EvidenceSigningKeyring,
    PresetSigningKey,
)
from app.application.services.integration_secret_service import IntegrationSecretService
from app.domain.models.authorization import AuthorizationContext
from app.infrastructure.adapters.ed25519_evidence_signer import Ed25519KeyAlgorithm
from app.infrastructure.repositories.db_evidence_signing_key_repository import (
    evidence_signing_key_store_factory,
)
from app.infrastructure.security.kek_cipher import KekCipher
from core.config import (
    DeploymentSettings,
    EvidenceSigningSettings,
    evidence_signing_private_key,
)


def build_evidence_signing_keyring(
    session_factory: async_sessionmaker[AsyncSession],
    settings: DeploymentSettings,
    integration_secrets: IntegrationSecretService,
    signing: EvidenceSigningSettings,
) -> EvidenceSigningKeyring:
    """Private keys are encrypted under ``SECRETS_KEK``; the KEK is checked against
    its registered key check value first. Without a KEK (development/test) only
    a preset key signs; otherwise packages carry the HMAC signature only."""
    preset = None
    if signing.evidence_signing_key_id:
        raw = evidence_signing_private_key(
            signing.evidence_signing_private_key_b64.get_secret_value()
        )
        if raw is None:  # settings validation already refuses this
            raise ValueError("EVIDENCE_SIGNING_PRIVATE_KEY_B64 is malformed")
        preset = PresetSigningKey(key_id=signing.evidence_signing_key_id, private_key=raw)
    cipher = None
    if settings.secrets_kek:
        cipher = KekCipher(
            kek=settings.secrets_kek,
            kek_id=settings.secrets_kek_id,
            previous=settings.secrets_previous_keks,
        )

    async def key_check() -> None:
        # Registers the current KEK's check value on first use (system scope).
        with authorization_scope(AuthorizationContext.system("evidence-signing-keyring")):
            await integration_secrets.verify_keys()

    return EvidenceSigningKeyring(
        store_factory=evidence_signing_key_store_factory(session_factory),
        algorithm=Ed25519KeyAlgorithm(),
        cipher=cipher,
        preset=preset,
        key_check=key_check if cipher is not None else None,
    )
