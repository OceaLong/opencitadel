"""Integration secrets encrypted under the deployment KEK (``integration_secrets``).

``store`` encrypts a credential and returns its ``secret://`` reference;
``rotate_kek`` re-encrypts every row under the current KEK. Turning a reference
back into plaintext is deliberately not offered here: it lives in
``integration_secret_resolver`` whose importers are restricted by an
import-linter contract to the credential proxy and the MCP runner startup path.

Key identity: every kek id has a key check value (KCV, an HMAC of a fixed label
under the key) in ``integration_secret_keks``. ``verify_keys`` (startup, before
rotation) and ``store`` compare the configured keys with it, so a different key
relabelled with a known id fails closed instead of silently mis-decrypting.

Scope rule: a secret belongs to exactly one owner scope -- a team, a personal
workspace, or global (``scope=None``, both owner columns NULL, for global
integrations). It resolves only under that same scope.
"""

import hmac
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID, uuid4

from app.application.ports.crypto import SecretCipherError
from app.application.security.authorization_context import get_authorization_context
from app.domain.errors import ForbiddenError
from app.domain.models.authorization import AuthorizationMode
from app.domain.models.scope import OwnerScope, OwnerScopeType
from app.domain.models.secret_ref import SecretRef, secret_ref_for

logger = logging.getLogger(__name__)


class IntegrationSecretNotFound(LookupError):
    """No secret with this reference exists in the requested scope."""


class IntegrationSecretsUnavailable(RuntimeError):
    """No KEK is configured: integration credentials cannot be stored or read."""


class IntegrationSecretKeyMismatch(RuntimeError):
    """A configured KEK is not the key registered under its kek id (fail closed)."""


class IntegrationSecretDecryptError(RuntimeError):
    """The secret exists but cannot be decrypted with the configured KEKs."""


@dataclass(frozen=True, slots=True)
class StoredSecret:
    id: UUID
    owner_user_id: str | None
    team_id: str | None
    kind: str
    label: str
    ciphertext: bytes
    kek_id: str

    def __repr__(self) -> str:
        return f"StoredSecret(id={self.id}, kind={self.kind!r}, kek_id={self.kek_id!r})"


@dataclass(frozen=True, slots=True)
class KekRotationReport:
    rotated: int
    # Rows that could not be re-encrypted: under a KEK that is neither current
    # nor previous, or not decryptable with the key configured for their id.
    unreadable: int
    # Rows still under a non-current KEK once this run stopped, read without
    # skipping locked rows: rows another transaction held, rows left for the
    # next run (``max_rows``) and the unreadable ones. Rotation is complete
    # only when both counts are 0; until then keep the old KEK configured.
    remaining: int = 0

    @property
    def complete(self) -> bool:
        return self.unreadable == 0 and self.remaining == 0


class SecretCipher(Protocol):
    @property
    def current_kek_id(self) -> str: ...

    @property
    def readable_kek_ids(self) -> frozenset[str]: ...

    def check_value(self, kek_id: str) -> bytes: ...

    def encrypt(self, plain: bytes) -> tuple[bytes, str]: ...

    def decrypt(self, cipher: bytes, kek_id: str) -> bytes: ...


class IntegrationSecretStore(Protocol):
    """Persistence of ``integration_secrets`` within one transaction."""

    async def insert(self, secret: StoredSecret) -> None: ...

    async def get(self, secret_id: UUID) -> StoredSecret | None: ...

    async def list_for_rotation(
        self,
        *,
        current_kek_id: str,
        readable_kek_ids: frozenset[str],
        after: UUID | None,
        limit: int,
    ) -> list[StoredSecret]:
        """Rows under a readable non-current KEK with id > ``after``, by id."""
        ...

    async def get_check_value(self, kek_id: str) -> bytes | None: ...

    async def add_check_value(self, kek_id: str, check_value: bytes) -> None:
        """Insert unless the id is already registered (never overwrites)."""
        ...

    async def count_unreadable(self, *, readable_kek_ids: frozenset[str]) -> int: ...

    async def count_by_kek_id(self) -> dict[str, int]:
        """Rows per kek id, all tenants (system scope), locked rows included."""
        ...

    async def replace_ciphertext(
        self, secret_id: UUID, *, expected_kek_id: str, ciphertext: bytes, kek_id: str
    ) -> bool: ...

    async def commit(self) -> None: ...


IntegrationSecretStoreFactory = Callable[[], AbstractAsyncContextManager[IntegrationSecretStore]]


def _owner_columns(scope: OwnerScope | None) -> tuple[str | None, str | None]:
    if scope is None:
        return None, None
    if scope.type == OwnerScopeType.TEAM:
        return scope.user_id, scope.team_id
    return scope.user_id, None


def secret_in_scope(secret: StoredSecret, scope: OwnerScope | None) -> bool:
    if scope is None:
        return secret.owner_user_id is None and secret.team_id is None
    if scope.type == OwnerScopeType.TEAM:
        return secret.team_id is not None and secret.team_id == scope.team_id
    return secret.team_id is None and secret.owner_user_id == scope.user_id


def decrypt_stored_secret(cipher: SecretCipher, secret: StoredSecret) -> bytes:
    try:
        return cipher.decrypt(secret.ciphertext, secret.kek_id)
    except SecretCipherError:
        raise IntegrationSecretDecryptError(
            f"integration secret {secret.id} cannot be decrypted with kek id [{secret.kek_id}]"
        ) from None


class IntegrationSecretService:
    def __init__(
        self,
        *,
        store_factory: IntegrationSecretStoreFactory,
        cipher: SecretCipher,
    ) -> None:
        self._store_factory = store_factory
        self._cipher = cipher

    @property
    def current_kek_id(self) -> str:
        """Raises ``IntegrationSecretsUnavailable`` when no KEK is configured."""
        return self._cipher.current_kek_id

    @property
    def readable_kek_ids(self) -> frozenset[str]:
        return self._cipher.readable_kek_ids

    async def store(
        self,
        *,
        scope: OwnerScope | None,
        kind: str,
        label: str,
        plaintext: str,
        within: IntegrationSecretStore | None = None,
    ) -> SecretRef:
        """Encrypt ``plaintext`` under the KEK and return its reference.

        ``within``: a store bound to the caller's open transaction (e.g. the
        UoW that also writes the integration record); the row then commits or
        rolls back with that transaction. Without it the secret commits alone.
        """
        if not kind or not label:
            raise ValueError("integration secret kind and label are required")
        ciphertext, kek_id = self._cipher.encrypt(plaintext.encode())
        owner_user_id, team_id = _owner_columns(scope)
        secret = StoredSecret(
            id=uuid4(),
            owner_user_id=owner_user_id,
            team_id=team_id,
            kind=kind,
            label=label,
            ciphertext=ciphertext,
            kek_id=kek_id,
        )
        if within is not None:
            await self._verify_current(within)
            await within.insert(secret)
        else:
            async with self._store_factory() as store:
                await self._verify_current(store)
                await store.insert(secret)
                await store.commit()
        return secret_ref_for(secret.id)

    async def verify_keys(self) -> None:
        """Check every configured KEK against its id's KCV (startup, before rotation).

        Registers the current id's KCV when it has none (system/admin scope:
        startup or migration). A previous id without a registered KCV, or any
        mismatch, raises ``IntegrationSecretKeyMismatch`` naming only the id.
        """
        async with self._store_factory() as store:
            current = self._cipher.current_kek_id
            if await store.get_check_value(current) is None:
                await store.add_check_value(current, self._cipher.check_value(current))
            for kek_id in sorted(self._cipher.readable_kek_ids):
                await self._verify(store, kek_id)
            await store.commit()

    async def _verify_current(self, store: IntegrationSecretStore) -> None:
        await self._verify(store, self._cipher.current_kek_id)

    async def _verify(self, store: IntegrationSecretStore, kek_id: str) -> None:
        stored = await store.get_check_value(kek_id)
        if stored is None:
            raise IntegrationSecretKeyMismatch(
                f"kek id [{kek_id}] has no registered key check value; start the API (or run "
                "the migration) with this key so it is registered"
            )
        if not hmac.compare_digest(stored, self._cipher.check_value(kek_id)):
            raise IntegrationSecretKeyMismatch(
                f"the key configured for kek id [{kek_id}] is not the key registered under that "
                "id; restore the original SECRETS_KEK / SECRETS_PREVIOUS_KEKS entry (a new key "
                "needs a new SECRETS_KEK_ID)"
            )

    async def kek_usage(self) -> dict[str, int]:
        """Secrets per kek id across every tenant (system scope)."""
        _require_system_scope("integration secret KEK usage")
        async with self._store_factory() as store:
            return dict(await store.count_by_kek_id())

    async def rotate_kek(
        self,
        *,
        batch_size: int = 100,
        max_rows: int | None = None,
        on_batch: Callable[[int, int], None] | None = None,
    ) -> KekRotationReport:
        """Re-encrypt every secret under the current KEK, one committed batch at a time.

        Resumable and idempotent: each batch commits on its own, rows already
        under the current KEK are never selected again, and a row is only
        rewritten while it still carries the KEK it was read under.
        ``max_rows`` bounds the rows examined by this run (the next run picks
        up the rest). ``remaining`` is counted afterwards without skipping
        locked rows, so a row another transaction held is never reported as
        done. Keep the old KEK in ``SECRETS_PREVIOUS_KEKS`` until the report
        is ``complete``. ``on_batch(rotated, skipped)`` is called after each
        committed batch, so a caller can account for work done before a
        failure or cancellation. Callers serialize rotations cluster-wide
        (``KekRotationService``).
        """
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        if max_rows is not None and max_rows <= 0:
            raise ValueError("max_rows must be positive")
        _require_system_scope("integration secret KEK rotation")
        await self.verify_keys()
        current = self._cipher.current_kek_id
        readable = self._cipher.readable_kek_ids - {current}
        rotated = 0
        skipped = 0
        examined = 0
        after: UUID | None = None
        while True:
            limit = batch_size if max_rows is None else min(batch_size, max_rows - examined)
            if limit <= 0:
                break
            async with self._store_factory() as store:
                batch = await store.list_for_rotation(
                    current_kek_id=current, readable_kek_ids=readable, after=after, limit=limit
                )
                if not batch:
                    break
                batch_rotated = 0
                batch_skipped = 0
                for secret in batch:
                    after = secret.id
                    examined += 1
                    try:
                        plain = decrypt_stored_secret(self._cipher, secret)
                    except IntegrationSecretDecryptError:
                        # Keep going; the row stays under its old KEK and is reported.
                        batch_skipped += 1
                        continue
                    ciphertext, kek_id = self._cipher.encrypt(plain)
                    if await store.replace_ciphertext(
                        secret.id,
                        expected_kek_id=secret.kek_id,
                        ciphertext=ciphertext,
                        kek_id=kek_id,
                    ):
                        batch_rotated += 1
                await store.commit()
            rotated += batch_rotated
            skipped += batch_skipped
            if on_batch is not None:
                on_batch(batch_rotated, batch_skipped)
        async with self._store_factory() as store:
            by_kek_id = await store.count_by_kek_id()
            # Counted on every run, also one stopped early by ``max_rows``.
            unreadable_elsewhere = await store.count_unreadable(
                readable_kek_ids=self._cipher.readable_kek_ids
            )
        remaining = sum(count for kek_id, count in by_kek_id.items() if kek_id != current)
        unreadable = skipped + unreadable_elsewhere
        if unreadable or remaining:
            logger.warning(
                "integration secret KEK rotation incomplete: %d secret(s) still under a previous "
                "KEK, %d of them not re-encryptable (unconfigured KEK or undecryptable under the "
                "configured one)",
                remaining,
                unreadable,
            )
        logger.info("integration secret KEK rotation re-encrypted %d secret(s)", rotated)
        return KekRotationReport(rotated=rotated, unreadable=unreadable, remaining=remaining)


def _require_system_scope(what: str) -> None:
    if get_authorization_context().mode != AuthorizationMode.SYSTEM:
        # Rotation reads and rewrites every tenant's secrets.
        raise ForbiddenError(f"{what} requires a system scope")
