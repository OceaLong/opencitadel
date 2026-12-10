"""Platform-admin KEK rotation: re-encrypt everything under the current ``SECRETS_KEK``.

After an operator configures a new ``SECRETS_KEK``/``SECRETS_KEK_ID`` (old pair
in ``SECRETS_PREVIOUS_KEKS``) on every API and kernel process, ``rotate``
re-encrypts the ``integration_secrets`` rows and the stored evidence signing
private key under the current KEK; ``usage`` reports what still sits under
each previous kek id. The old KEK may be removed once ``usage`` is complete.

* One rotator cluster-wide: ``rotate`` holds a database advisory lock for its
  whole run and refuses (``KEK_ROTATION_IN_PROGRESS``) while another holds it.
* Idempotent and resumable: work is done in committed batches that only
  rewrite a row still under the KEK it was read under; a run that fails or
  stops at ``max_rows`` is picked up by the next one.
* Confirmation: the caller names the kek id it expects to be current; a
  mismatch (typo, or a replica still on the old configuration) is refused
  before anything is read.

No key material, plaintext or ciphertext reaches a result, log or error; only
kek ids and counts.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Protocol

from app.application.security.authorization_context import authorization_scope
from app.application.services.evidence_signing_keyring import EvidenceSigningKeyError
from app.application.services.integration_secret_service import (
    IntegrationSecretKeyMismatch,
    IntegrationSecretService,
    IntegrationSecretsUnavailable,
)
from app.domain.errors import AppException, BadRequestError, ConflictError
from app.domain.models.authorization import AuthorizationContext

logger = logging.getLogger(__name__)

_SYSTEM = AuthorizationContext.system("kek-rotation")


class KekRotationLock(Protocol):
    def hold(self) -> AbstractAsyncContextManager[bool]:
        """Try to take the cluster-wide rotation lock; yields whether it was taken.

        Held until the context exits (released also when the holder dies)."""
        ...

    async def held_elsewhere(self) -> bool:
        """Whether some process holds the rotation lock right now."""
        ...


class SigningKeyReencryption(Protocol):
    async def kek_usage(self) -> dict[str, int]: ...

    async def reencrypt_under_current_kek(self) -> int: ...


def _typed(error: AppException, code: str) -> AppException:
    error.data = {"code": code}
    return error


def rotation_in_progress() -> AppException:
    return _typed(
        ConflictError("KEK 重加密正在进行中，请稍后再查看状态", error_key=None),
        "KEK_ROTATION_IN_PROGRESS",
    )


def confirmation_mismatch() -> AppException:
    return _typed(
        BadRequestError(
            "confirm_kek_id 与本服务当前的 SECRETS_KEK_ID 不一致；确认所有副本已切换到新 KEK 后重试",
            error_key=None,
        ),
        "KEK_ROTATION_CONFIRMATION_MISMATCH",
    )


def kek_not_configured() -> AppException:
    return _typed(
        BadRequestError("SECRETS_KEK 未配置，无法执行 KEK 重加密", error_key=None),
        "KEK_NOT_CONFIGURED",
    )


def key_mismatch(error: IntegrationSecretKeyMismatch) -> AppException:
    # The message names only a kek id (IntegrationSecretService guarantees it).
    return _typed(ConflictError(str(error), error_key=None), "KEK_KEY_MISMATCH")


@dataclass(frozen=True, slots=True)
class KekUsage:
    """Rows per kek id; ``remaining`` counts everything not under the current KEK."""

    current_kek_id: str
    readable_kek_ids: tuple[str, ...]
    integration_secrets: Mapping[str, int] = field(default_factory=dict)
    signing_keys: Mapping[str, int] = field(default_factory=dict)
    running: bool = False

    @property
    def remaining_by_kek_id(self) -> dict[str, int]:
        remaining: dict[str, int] = {}
        for usage in (self.integration_secrets, self.signing_keys):
            for kek_id, count in usage.items():
                if kek_id != self.current_kek_id and count:
                    remaining[kek_id] = remaining.get(kek_id, 0) + count
        return dict(sorted(remaining.items()))

    @property
    def unconfigured_kek_ids(self) -> tuple[str, ...]:
        """Kek ids that still hold data but no configured KEK can read."""
        return tuple(
            kek_id for kek_id in self.remaining_by_kek_id if kek_id not in self.readable_kek_ids
        )

    @property
    def complete(self) -> bool:
        return not self.remaining_by_kek_id


@dataclass(frozen=True, slots=True)
class KekRotationOutcome:
    integration_secrets_rotated: int
    integration_secrets_unreadable: int
    signing_keys_reencrypted: int
    usage: KekUsage

    @property
    def complete(self) -> bool:
        return self.integration_secrets_unreadable == 0 and self.usage.complete


@dataclass(slots=True)
class KekRotationProgress:
    """Work committed so far by one ``rotate`` call (ids and counts only)."""

    integration_secrets_rotated: int = 0
    integration_secrets_unreadable: int = 0
    signing_keys_reencrypted: int = 0
    # Set once the run finished and re-read the usage; None if it never got there.
    remaining_by_kek_id: dict[str, int] | None = None


class KekRotationService:
    def __init__(
        self,
        *,
        integration_secrets: IntegrationSecretService,
        signing_keys: SigningKeyReencryption | None,
        lock: KekRotationLock,
    ) -> None:
        self._secrets = integration_secrets
        self._signing_keys = signing_keys
        self._lock = lock

    def _kek_ids(self) -> tuple[str, tuple[str, ...]]:
        try:
            return self._secrets.current_kek_id, tuple(sorted(self._secrets.readable_kek_ids))
        except IntegrationSecretsUnavailable:
            raise kek_not_configured() from None

    async def usage(self) -> KekUsage:
        """What sits under which kek id now, and whether a rotation is running."""
        current, readable = self._kek_ids()
        return await self._read_usage(current, readable, running=await self._lock.held_elsewhere())

    async def _read_usage(
        self, current: str, readable: tuple[str, ...], *, running: bool
    ) -> KekUsage:
        with authorization_scope(_SYSTEM):
            secrets = await self._secrets.kek_usage()
            signing = await self._signing_keys.kek_usage() if self._signing_keys else {}
        return KekUsage(
            current_kek_id=current,
            readable_kek_ids=readable,
            integration_secrets=secrets,
            signing_keys=signing,
            running=running,
        )

    async def rotate(
        self,
        *,
        confirm_kek_id: str,
        batch_size: int = 200,
        max_rows: int | None = None,
        progress: KekRotationProgress | None = None,
    ) -> KekRotationOutcome:
        """``progress`` (optional) is updated as batches commit, so a caller can
        audit the work done even when this raises or is cancelled."""
        progress = progress if progress is not None else KekRotationProgress()

        def on_batch(rotated: int, skipped: int) -> None:
            progress.integration_secrets_rotated += rotated
            progress.integration_secrets_unreadable += skipped

        current, readable = self._kek_ids()
        if confirm_kek_id != current:
            raise confirmation_mismatch()
        async with self._lock.hold() as acquired:
            if not acquired:
                raise rotation_in_progress()
            try:
                with authorization_scope(_SYSTEM):
                    report = await self._secrets.rotate_kek(
                        batch_size=batch_size, max_rows=max_rows, on_batch=on_batch
                    )
                    # The final report also counts rows under unconfigured ids.
                    progress.integration_secrets_unreadable = report.unreadable
                    moved = (
                        await self._signing_keys.reencrypt_under_current_kek()
                        if self._signing_keys is not None
                        else 0
                    )
                    progress.signing_keys_reencrypted = moved
            except IntegrationSecretKeyMismatch as error:
                raise key_mismatch(error) from None
            except IntegrationSecretsUnavailable:
                raise kek_not_configured() from None
            except EvidenceSigningKeyError as error:
                # Names only key / kek ids, never material.
                raise _typed(
                    ConflictError(str(error), error_key=None), "SIGNING_KEY_REENCRYPTION_FAILED"
                ) from None
            # Read while still holding the lock: nothing else rotates meanwhile.
            usage = await self._read_usage(current, readable, running=False)
            progress.remaining_by_kek_id = usage.remaining_by_kek_id
        outcome = KekRotationOutcome(
            integration_secrets_rotated=report.rotated,
            integration_secrets_unreadable=report.unreadable,
            signing_keys_reencrypted=moved,
            usage=usage,
        )
        logger.info(
            "KEK rotation to kek id %s: %d secret(s), %d signing key(s) re-encrypted; "
            "remaining per kek id %s",
            current,
            report.rotated,
            moved,
            usage.remaining_by_kek_id,
        )
        return outcome


__all__ = [
    "KekRotationLock",
    "KekRotationOutcome",
    "KekRotationProgress",
    "KekRotationService",
    "KekUsage",
    "SigningKeyReencryption",
]
