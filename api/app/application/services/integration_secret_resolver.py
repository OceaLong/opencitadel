"""The only path from a ``secret://`` reference to plaintext.

An import-linter ``protected`` contract (``api/pyproject.toml``) limits the
importers of this module to the composition root, the kernel credential proxy
and the MCP runner launcher: a credential is resolved at physical send / runner
start, never in the API, the model context or the sandbox.
"""

import hmac

from app.application.services.integration_secret_service import (
    IntegrationSecretKeyMismatch,
    IntegrationSecretNotFound,
    IntegrationSecretStoreFactory,
    SecretCipher,
    decrypt_stored_secret,
    secret_in_scope,
)
from app.domain.models.scope import OwnerScope
from app.domain.models.secret_ref import secret_id_from_ref


class IntegrationSecretKeyUnregistered(IntegrationSecretKeyMismatch):
    """A configured kek id has no registered check value yet (may appear later)."""


class IntegrationSecretResolver:
    def __init__(
        self,
        *,
        store_factory: IntegrationSecretStoreFactory,
        cipher: SecretCipher,
    ) -> None:
        self._store_factory = store_factory
        self._cipher = cipher

    async def verify_keys(self) -> None:
        """Verify-only key check (kernel side): never registers a check value.

        Every configured kek id must already have a registered KCV (the API
        registers the current one at startup) equal to the configured key's.
        A different KCV raises ``IntegrationSecretKeyMismatch`` naming only the
        id, so a relabelled key never decrypts anything; a missing one raises
        ``IntegrationSecretKeyUnregistered`` (the API may register it later).
        """
        async with self._store_factory() as store:
            for kek_id in sorted(self._cipher.readable_kek_ids):
                stored = await store.get_check_value(kek_id)
                if stored is None:
                    raise IntegrationSecretKeyUnregistered(
                        f"kek id [{kek_id}] has no registered key check value yet"
                    )
                if not hmac.compare_digest(stored, self._cipher.check_value(kek_id)):
                    raise IntegrationSecretKeyMismatch(
                        f"kek id [{kek_id}] does not match its registered key check value"
                    )

    async def resolve(self, ref: str, *, scope: OwnerScope | None) -> str:
        """Plaintext of ``ref``.

        ``scope`` is the owner scope of the integration record holding the
        reference (``None`` for a global integration); the secret must belong
        to exactly that scope. Raises ``IntegrationSecretNotFound`` (unknown,
        malformed or out-of-scope, indistinguishably) or
        ``IntegrationSecretDecryptError`` (no configured KEK decrypts it).
        """
        try:
            secret_id = secret_id_from_ref(ref)
        except ValueError:
            raise IntegrationSecretNotFound("integration secret not found") from None
        async with self._store_factory() as store:
            secret = await store.get(secret_id)
        if secret is None or not secret_in_scope(secret, scope):
            raise IntegrationSecretNotFound("integration secret not found")
        return decrypt_stored_secret(self._cipher, secret).decode()
