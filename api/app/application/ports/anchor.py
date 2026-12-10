"""Evidence package anchoring: external timestamp / transparency-log receipts.

An anchor adapter requests a receipt over ``sha256(manifest.json bytes)`` of an
evidence package. Anchoring is best effort: any failure raises
``AnchorUnavailable`` and the export continues with the manifest marked
``anchor_unavailable``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

ANCHOR_KIND_NONE = "none"
ANCHOR_KIND_RFC3161 = "rfc3161"
ANCHOR_KIND_TRANSPARENCY_LOG = "transparency_log"

ANCHOR_STATUS_ANCHORED = "anchored"
ANCHOR_STATUS_UNAVAILABLE = "anchor_unavailable"


class AnchorUnavailable(RuntimeError):
    """The anchoring service could not issue a valid receipt (never blocks an export)."""


@dataclass(frozen=True)
class AnchorReceipt:
    kind: str
    # The service's response, byte for byte (DER ``TimeStampResp`` for RFC 3161).
    receipt: bytes
    issued_at: datetime
    # How to check the receipt offline (shown in ``anchor/receipt.json``).
    verifier_hint: str
    # RFC 3161 request nonce (recorded so offline verification can re-check it).
    nonce: int | None = None


@runtime_checkable
class AnchorAdapter(Protocol):
    kind: str

    async def anchor(self, digest: bytes) -> AnchorReceipt:
        """A receipt over the 32-byte SHA-256 ``digest``; raises ``AnchorUnavailable``."""
        ...


class EvidenceAnchorRecorderPort(Protocol):
    """Persists anchoring outcomes (``evidence_anchors``)."""

    async def record(
        self, *, package_digest: str, kind: str, status: str, receipt: bytes | None
    ) -> None: ...
