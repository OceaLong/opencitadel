"""Application-facing report rendering and evidence signing capabilities."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ReportRendererPort(Protocol):
    def render_pdf(self, *, markdown: str, title: str) -> bytes | None: ...


@runtime_checkable
class EvidenceSignerPort(Protocol):
    # Signature algorithm as listed in an evidence package's ``signatures.json``
    # (``"ed25519"``, ``"hmac-sha256"``).
    algorithm: str

    @property
    def key_id(self) -> str: ...

    def sign(self, payload: bytes) -> str: ...


class EvidenceSigningKeysPort(Protocol):
    """The evidence manifest key ring (``EvidenceSigningKeyring``)."""

    async def active_signer(self) -> EvidenceSignerPort | None:
        """The active asymmetric signer; None when signing is not configured."""

    async def public_keys(self) -> list[dict[str, Any]]:
        """Every key (active and retired) with its public key only."""

    async def active_key_id(self) -> str | None:
        """The currently active key id (fresh read; detects a concurrent rotation)."""


@dataclass(frozen=True)
class AuditVerificationKeyring:
    keys: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True)
class ComplianceRuntimeValues:
    sandbox_driver: str
    metrics_token_configured: bool
    audit_signing_key_id: str
    signing_key_is_default: bool
