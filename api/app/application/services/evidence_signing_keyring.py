"""Evidence-manifest signing keys (``evidence_signing_keys``, Ed25519).

The API process signs evidence manifests, so it holds the active private key in
memory. At rest the private key is encrypted under the deployment KEK
(``SECRETS_KEK``, the integration-secret KEK); only the active key keeps one --
retiring a key erases its private key and keeps its public key so packages it
signed still verify. Alternatively the deployment presets the key
(``EVIDENCE_SIGNING_PRIVATE_KEY_B64`` / ``EVIDENCE_SIGNING_KEY_ID``): then only
the public key is stored and the deployment Secret stays the sole holder of the
private key.

``ensure_active_key`` (API startup, and whenever another replica changed the
active key) runs under a database lock, so replicas starting together end with
exactly one active key (a unique partial index enforces it too). ``rotate``
creates a new active key and retires the old one. Private key bytes, plaintext
or encrypted, never reach a log line, an exception, a public-key listing or an
evidence package.

Memory hygiene is best effort: transient private key buffers are
``bytearray``s cleared once the signer is built, but CPython cannot guarantee
erasure -- ``cryptography`` keeps the key inside its own object for the
process lifetime, Fernet encryption/decryption needs immutable ``bytes``
copies that are only freed by the garbage collector, and a preset key stays in
memory so the key ring can reload it. Only the API process ever holds it.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import secrets
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from app.application.ports.crypto import SecretCipherError
from app.application.ports.reporting import EvidenceSignerPort
from app.application.security.authorization_context import get_authorization_context
from app.domain.errors import ForbiddenError
from app.domain.models.authorization import AuthorizationMode

logger = logging.getLogger(__name__)


class EvidenceSigningKeyError(RuntimeError):
    """The evidence signing key cannot be loaded or created (fail closed)."""


class EvidenceSigningKeyMismatch(EvidenceSigningKeyError):
    """A configured private key is not the key registered under its key id."""


@dataclass(frozen=True, slots=True)
class SigningKeyRecord:
    """Public columns of one key (never the private key)."""

    key_id: str
    algorithm: str
    public_key: bytes
    # KEK the stored private key is encrypted under; None when the key has no
    # stored private key (preset by the deployment, or retired).
    kek_id: str | None
    valid_from: datetime
    valid_until: datetime | None = None
    retired_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class EncryptedPrivateKey:
    key_id: str
    ciphertext: bytes = field(repr=False)
    kek_id: str


@dataclass(frozen=True, slots=True)
class PresetSigningKey:
    """A deployment-provided key (validated by settings: 32 raw bytes, key id)."""

    key_id: str
    private_key: bytearray = field(repr=False)


class SigningKeyStore(Protocol):
    async def lock(self) -> None:
        """Serialize key-ring changes across processes until commit."""

    async def active(self) -> SigningKeyRecord | None: ...

    async def get(self, key_id: str) -> SigningKeyRecord | None: ...

    async def active_private_key(self) -> EncryptedPrivateKey | None: ...

    async def insert(
        self, record: SigningKeyRecord, *, ciphertext: bytes | None, kek_id: str | None
    ) -> None: ...

    async def retire(self, key_id: str, *, at: datetime) -> None:
        """Set ``retired_at``/``valid_until`` and erase the stored private key."""

    async def replace_ciphertext(
        self, key_id: str, *, expected_kek_id: str, ciphertext: bytes, kek_id: str
    ) -> bool: ...

    async def list_all(self) -> list[SigningKeyRecord]: ...

    async def commit(self) -> None: ...


class SigningKeyCipher(Protocol):
    """The deployment KEK (``KekCipher``)."""

    @property
    def current_kek_id(self) -> str: ...

    @property
    def readable_kek_ids(self) -> frozenset[str]: ...

    def encrypt(self, plain: bytes) -> tuple[bytes, str]: ...

    def decrypt(self, cipher: bytes, kek_id: str) -> bytes: ...


class SigningKeyAlgorithm(Protocol):
    algorithm: str

    def generate_private_key(self) -> bytes: ...

    def public_key(self, private_key: bytes | bytearray) -> bytes: ...

    def signer(self, *, key_id: str, private_key: bytes | bytearray) -> EvidenceSignerPort: ...


def _clear(buffer: bytearray) -> None:
    buffer[:] = bytes(len(buffer))


def _timestamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def public_key_view(record: SigningKeyRecord) -> dict[str, Any]:
    return {
        "key_id": record.key_id,
        "algorithm": record.algorithm,
        "public_key_b64": base64.b64encode(record.public_key).decode("ascii"),
        "valid_from": _timestamp(record.valid_from),
        "valid_until": _timestamp(record.valid_until),
        "retired_at": _timestamp(record.retired_at),
    }


class EvidenceSigningKeyring:
    def __init__(
        self,
        *,
        store_factory: Callable[[], AbstractAsyncContextManager[SigningKeyStore]],
        algorithm: SigningKeyAlgorithm,
        cipher: SigningKeyCipher | None,
        preset: PresetSigningKey | None = None,
        key_check: Callable[[], Awaitable[None]] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """``cipher`` is None when no KEK is configured (development/test): only a
        preset key can sign then. ``key_check`` verifies the KEK against its
        registered key check value before any private key is encrypted or
        decrypted under it."""
        self._store_factory = store_factory
        self._algorithm = algorithm
        self._cipher = cipher
        self._preset = preset
        self._key_check = key_check
        self._clock = clock
        self._signer: EvidenceSignerPort | None = None
        self._lock = asyncio.Lock()

    def __repr__(self) -> str:
        active = self._signer.key_id if self._signer is not None else None
        return (
            f"EvidenceSigningKeyring(active_key_id={active!r}, preset={self._preset is not None})"
        )

    @property
    def enabled(self) -> bool:
        return self._cipher is not None or self._preset is not None

    async def ensure_active_key(self) -> str:
        """Load (or, on first start, create) the active key; returns its key id."""
        async with self._lock:
            signer = await self._ensure()
            self._signer = signer
            return signer.key_id

    async def active_signer(self) -> EvidenceSignerPort | None:
        """The active key's signer, reloaded when another replica rotated it.

        None when signing is not configured (no KEK and no preset key)."""
        if not self.enabled:
            return None
        signer = self._signer
        if signer is not None:
            async with self._store_factory() as store:
                active = await store.active()
            if active is not None and active.key_id == signer.key_id:
                return signer
        await self.ensure_active_key()
        return self._signer

    async def active_key_id(self) -> str | None:
        """The key id currently active in the database (fresh read, any replica)."""
        async with self._store_factory() as store:
            active = await store.active()
        return active.key_id if active is not None else None

    async def rotate(self, note: str) -> str:
        """Create a new active key and retire the previous one (it still verifies)."""
        if get_authorization_context().mode != AuthorizationMode.SYSTEM:
            raise ForbiddenError("evidence signing key rotation requires a system scope")
        if self._preset is not None:
            raise EvidenceSigningKeyError(
                "the evidence signing key is preset by the deployment; rotate by setting a new "
                "EVIDENCE_SIGNING_PRIVATE_KEY_B64 with a new EVIDENCE_SIGNING_KEY_ID"
            )
        cipher = self._require_cipher()
        async with self._lock:
            await self._check_kek()
            async with self._store_factory() as store:
                await store.lock()
                previous = await store.active()
                if previous is not None:
                    await store.retire(previous.key_id, at=self._clock())
                signer = await self._generate(store, cipher)
                await store.commit()
            self._signer = signer
        logger.info(
            "evidence signing key rotated: %s -> %s (note: %s)",
            previous.key_id if previous is not None else None,
            signer.key_id,
            note[:200],
        )
        return signer.key_id

    async def kek_usage(self) -> dict[str, int]:
        """Stored private keys per kek id (only an unretired generated key has one)."""
        async with self._store_factory() as store:
            records = await store.list_all()
        usage: dict[str, int] = {}
        for record in records:
            if record.kek_id is not None:
                usage[record.kek_id] = usage.get(record.kek_id, 0) + 1
        return usage

    async def reencrypt_under_current_kek(self) -> int:
        """Re-encrypt the stored private key under the current KEK (KEK rotation).

        Runs the load path under the key-ring lock, which re-encrypts a key
        found under a previous kek id; returns how many stored keys moved to
        the current KEK (0 or 1). Nothing to do for a preset key or without a
        KEK. Requires a system scope.
        """
        if get_authorization_context().mode != AuthorizationMode.SYSTEM:
            raise ForbiddenError("evidence signing key re-encryption requires a system scope")
        if self._preset is not None or self._cipher is None:
            return 0
        current = self._cipher.current_kek_id
        before = await self.kek_usage()
        stale_before = sum(count for kek_id, count in before.items() if kek_id != current)
        if stale_before == 0:
            return 0
        await self.ensure_active_key()
        after = await self.kek_usage()
        stale_after = sum(count for kek_id, count in after.items() if kek_id != current)
        moved = max(stale_before - stale_after, 0)
        if moved:
            logger.info("evidence signing key re-encrypted under kek id %s", current)
        return moved

    async def public_keys(self) -> list[dict[str, Any]]:
        async with self._store_factory() as store:
            records = await store.list_all()
        return [
            public_key_view(record)
            for record in sorted(records, key=lambda r: (r.valid_from, r.key_id))
        ]

    # -- internals ----------------------------------------------------------

    def _require_cipher(self) -> SigningKeyCipher:
        if self._cipher is None:
            raise EvidenceSigningKeyError(
                "SECRETS_KEK is not configured: evidence signing keys cannot be stored; "
                "configure SECRETS_KEK or preset EVIDENCE_SIGNING_PRIVATE_KEY_B64"
            )
        return self._cipher

    async def _check_kek(self) -> None:
        if self._key_check is not None:
            await self._key_check()

    async def _ensure(self) -> EvidenceSignerPort:
        if self._preset is not None:
            return await self._ensure_preset(self._preset)
        cipher = self._require_cipher()
        await self._check_kek()
        async with self._store_factory() as store:
            await store.lock()
            active = await store.active()
            if active is None:
                signer = await self._generate(store, cipher)
            else:
                signer = await self._load(store, active, cipher)
            await store.commit()
        return signer

    async def _ensure_preset(self, preset: PresetSigningKey) -> EvidenceSignerPort:
        public = self._algorithm.public_key(preset.private_key)
        async with self._store_factory() as store:
            await store.lock()
            existing = await store.get(preset.key_id)
            if existing is not None:
                if existing.algorithm != self._algorithm.algorithm or not hmac.compare_digest(
                    existing.public_key, public
                ):
                    raise EvidenceSigningKeyMismatch(
                        f"EVIDENCE_SIGNING_PRIVATE_KEY_B64 is not the key registered under "
                        f"evidence signing key id [{preset.key_id}]; a new key needs a new "
                        "EVIDENCE_SIGNING_KEY_ID"
                    )
                if existing.retired_at is not None:
                    raise EvidenceSigningKeyError(
                        f"evidence signing key [{preset.key_id}] is retired; a new key needs a "
                        "new EVIDENCE_SIGNING_KEY_ID"
                    )
            else:
                active = await store.active()
                now = self._clock()
                if active is not None:
                    await store.retire(active.key_id, at=now)
                await store.insert(
                    SigningKeyRecord(
                        key_id=preset.key_id,
                        algorithm=self._algorithm.algorithm,
                        public_key=public,
                        kek_id=None,
                        valid_from=now,
                    ),
                    ciphertext=None,
                    kek_id=None,
                )
                logger.info(
                    "evidence signing key %s registered from the deployment (retired: %s)",
                    preset.key_id,
                    active.key_id if active is not None else None,
                )
            await store.commit()
        return self._algorithm.signer(key_id=preset.key_id, private_key=preset.private_key)

    async def _generate(
        self, store: SigningKeyStore, cipher: SigningKeyCipher
    ) -> EvidenceSignerPort:
        now = self._clock()
        key_id = f"{self._algorithm.algorithm}-{now:%Y%m%d}-{secrets.token_hex(4)}"
        private_key = bytearray(self._algorithm.generate_private_key())
        try:
            ciphertext, kek_id = cipher.encrypt(bytes(private_key))
            await store.insert(
                SigningKeyRecord(
                    key_id=key_id,
                    algorithm=self._algorithm.algorithm,
                    public_key=self._algorithm.public_key(private_key),
                    kek_id=kek_id,
                    valid_from=now,
                ),
                ciphertext=ciphertext,
                kek_id=kek_id,
            )
            logger.info("evidence signing key %s created (kek id %s)", key_id, kek_id)
            return self._algorithm.signer(key_id=key_id, private_key=private_key)
        finally:
            _clear(private_key)

    async def _load(
        self, store: SigningKeyStore, active: SigningKeyRecord, cipher: SigningKeyCipher
    ) -> EvidenceSignerPort:
        material = await store.active_private_key()
        if material is None or material.key_id != active.key_id:
            raise EvidenceSigningKeyError(
                f"active evidence signing key [{active.key_id}] is held by the deployment; "
                "configure EVIDENCE_SIGNING_PRIVATE_KEY_B64 / EVIDENCE_SIGNING_KEY_ID on every "
                "API replica"
            )
        try:
            private_key = bytearray(cipher.decrypt(material.ciphertext, material.kek_id))
        except (SecretCipherError, ValueError, RuntimeError):
            # The KEK error names only the kek id; never chain anything here.
            raise EvidenceSigningKeyError(
                f"cannot decrypt evidence signing key [{active.key_id}] with kek id "
                f"[{material.kek_id}]; restore that KEK in SECRETS_KEK / SECRETS_PREVIOUS_KEKS"
            ) from None
        try:
            return await self._verified_signer(store, active, cipher, material, private_key)
        finally:
            _clear(private_key)

    async def _verified_signer(
        self,
        store: SigningKeyStore,
        active: SigningKeyRecord,
        cipher: SigningKeyCipher,
        material: EncryptedPrivateKey,
        private_key: bytearray,
    ) -> EvidenceSignerPort:
        try:
            public = self._algorithm.public_key(private_key)
        except ValueError:
            raise EvidenceSigningKeyMismatch(
                f"stored private key of evidence signing key [{active.key_id}] is malformed"
            ) from None
        if not hmac.compare_digest(public, active.public_key):
            raise EvidenceSigningKeyMismatch(
                f"stored private key of evidence signing key [{active.key_id}] does not match "
                "its public key"
            )
        if material.kek_id != cipher.current_kek_id:
            # Follow a KEK rotation: re-encrypt under the current KEK.
            ciphertext, kek_id = cipher.encrypt(bytes(private_key))
            if await store.replace_ciphertext(
                active.key_id,
                expected_kek_id=material.kek_id,
                ciphertext=ciphertext,
                kek_id=kek_id,
            ):
                logger.info(
                    "evidence signing key %s re-encrypted from kek id %s to %s",
                    active.key_id,
                    material.kek_id,
                    kek_id,
                )
        return self._algorithm.signer(key_id=active.key_id, private_key=private_key)
