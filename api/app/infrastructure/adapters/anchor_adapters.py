"""Evidence anchor adapters: RFC 3161 time-stamp authority and transparency log.

* ``Rfc3161AnchorAdapter`` POSTs a DER ``TimeStampReq`` (RFC 3161 section 2.4.1)
  whose message imprint is the given SHA-256 digest itself, with a random nonce
  and ``certReq`` set, and keeps the DER ``TimeStampResp`` verbatim. The
  response is parsed with the optional ``rfc3161-client`` dependency (extra
  ``anchor``); it must be granted, carry the same imprint and nonce. The
  dependency is imported when the adapter is built, so a configured but
  missing dependency fails API startup instead of degrading silently.
* ``TransparencyLogAnchorAdapter`` POSTs ``{"digest_hex", "algorithm"}`` JSON
  and keeps the response body verbatim (no service-specific parsing).

Every request goes through the SSRF-guarded outbound client (DNS pinned,
private ranges and non-allowed ports refused, no redirects) and is bounded by
one total timeout covering connect, upload and the capped response read.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.application.ports.anchor import (
    ANCHOR_KIND_NONE,
    ANCHOR_KIND_RFC3161,
    ANCHOR_KIND_TRANSPARENCY_LOG,
    AnchorAdapter,
    AnchorReceipt,
    AnchorUnavailable,
)
from app.application.ports.crypto import OutboundNetworkPolicy
from app.infrastructure.security.outbound_http import create_ssrf_safe_async_client

logger = logging.getLogger(__name__)

MAX_RECEIPT_BYTES = 1024 * 1024
SHA256_OID = "2.16.840.1.101.3.4.2.1"
# DER of AlgorithmIdentifier { id-sha256, NULL }.
_SHA256_ALGORITHM_IDENTIFIER = bytes.fromhex("300d060960864801650304020105 00".replace(" ", ""))
# PKIStatus granted / grantedWithMods.
_GRANTED = frozenset({0, 1})

ClientFactory = Callable[[float], httpx.AsyncClient]


class AnchorDependencyMissing(RuntimeError):
    """``EVIDENCE_ANCHOR=rfc3161`` without the optional ``rfc3161-client`` package."""


def load_rfc3161_client() -> Any:
    """Import ``rfc3161_client`` lazily (optional dependency group ``anchor``)."""
    try:
        import rfc3161_client
    except ImportError:
        raise AnchorDependencyMissing(
            "EVIDENCE_ANCHOR=rfc3161 requires the optional rfc3161-client package: "
            "install the API with `uv sync --extra anchor` (or pip install 'rfc3161-client>=1.0')"
        ) from None
    return rfc3161_client


def _der(tag: int, content: bytes) -> bytes:
    length = len(content)
    if length < 0x80:
        encoded = bytes([length])
    else:
        octets = length.to_bytes((length.bit_length() + 7) // 8, "big")
        encoded = bytes([0x80 | len(octets)]) + octets
    return bytes([tag]) + encoded + content


def _der_integer(value: int) -> bytes:
    if value < 0:
        raise ValueError("negative INTEGER is not used here")
    body = value.to_bytes(max(1, (value.bit_length() + 8) // 8), "big")
    return _der(0x02, body)


def build_timestamp_request(digest: bytes, *, nonce: int) -> bytes:
    """DER ``TimeStampReq`` v1 over a SHA-256 ``digest`` with ``nonce`` and ``certReq``."""
    if len(digest) != 32:
        raise ValueError("a 32-byte SHA-256 digest is required")
    imprint = _der(0x30, _SHA256_ALGORITHM_IDENTIFIER + _der(0x04, digest))
    cert_req = _der(0x01, b"\xff")
    return _der(0x30, _der_integer(1) + imprint + _der_integer(nonce) + cert_req)


def _new_nonce() -> int:
    return secrets.randbits(63)


def _host(url: str) -> str:
    return urlsplit(url).hostname or "?"


def _check_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("evidence anchor URL must be an absolute http(s) URL")
    return url


class _HttpAnchor:
    def __init__(
        self,
        url: str,
        timeout: float,
        *,
        outbound_policy: OutboundNetworkPolicy | None = None,
        client_factory: ClientFactory | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("evidence anchor timeout must be positive")
        self._url = _check_url(url)
        self._timeout = timeout
        self._client_factory = client_factory or (
            lambda limit: create_ssrf_safe_async_client(
                timeout=httpx.Timeout(limit), outbound_policy=outbound_policy
            )
        )

    async def _post(self, content: bytes, content_type: str, accept: str) -> bytes:
        """POST and read at most ``MAX_RECEIPT_BYTES``, all within one total timeout."""
        try:
            async with asyncio.timeout(self._timeout):
                async with self._client_factory(self._timeout) as client:
                    async with client.stream(
                        "POST",
                        self._url,
                        content=content,
                        headers={"content-type": content_type, "accept": accept},
                    ) as response:
                        if not 200 <= response.status_code < 300:
                            raise AnchorUnavailable(
                                f"anchor service answered HTTP {response.status_code}"
                            )
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body += chunk
                            if len(body) > MAX_RECEIPT_BYTES:
                                raise AnchorUnavailable("anchor receipt is too large")
                        return bytes(body)
        except AnchorUnavailable:
            raise
        except TimeoutError:
            raise AnchorUnavailable(
                f"anchor service {_host(self._url)} timed out after {self._timeout:g}s"
            ) from None
        except Exception as error:  # noqa: BLE001 - network, TLS, SSRF guard: all "unavailable"
            raise AnchorUnavailable(
                f"anchor service {_host(self._url)} unreachable ({type(error).__name__})"
            ) from None


class NoneAnchorAdapter:
    kind = ANCHOR_KIND_NONE

    async def anchor(self, digest: bytes) -> AnchorReceipt:
        raise AnchorUnavailable("evidence anchoring is not configured (EVIDENCE_ANCHOR=none)")


class Rfc3161AnchorAdapter(_HttpAnchor):
    kind = ANCHOR_KIND_RFC3161

    def __init__(
        self,
        url: str,
        timeout: float,
        *,
        outbound_policy: OutboundNetworkPolicy | None = None,
        client_factory: ClientFactory | None = None,
        nonce_factory: Callable[[], int] = _new_nonce,
    ) -> None:
        self._rfc3161 = load_rfc3161_client()
        super().__init__(
            url, timeout, outbound_policy=outbound_policy, client_factory=client_factory
        )
        self._nonce_factory = nonce_factory

    async def anchor(self, digest: bytes) -> AnchorReceipt:
        nonce = self._nonce_factory()
        body = await self._post(
            build_timestamp_request(digest, nonce=nonce),
            "application/timestamp-query",
            "application/timestamp-reply",
        )
        try:
            response = self._rfc3161.decode_timestamp_response(body)
            status = int(response.status)
            info = response.tst_info if status in _GRANTED else None
        except Exception:  # noqa: BLE001 - any parser error means a malformed response
            raise AnchorUnavailable("malformed RFC 3161 time-stamp response") from None
        if info is None:
            raise AnchorUnavailable(f"time-stamp authority refused the request (status {status})")
        imprint = info.message_imprint
        if imprint.hash_algorithm.dotted_string != SHA256_OID or imprint.message != digest:
            raise AnchorUnavailable("time-stamp response imprint does not match the manifest")
        if info.nonce != nonce:
            raise AnchorUnavailable("time-stamp response nonce does not match the request")
        issued_at = info.gen_time
        if issued_at.tzinfo is None:
            issued_at = issued_at.replace(tzinfo=UTC)
        return AnchorReceipt(
            kind=self.kind,
            receipt=body,
            issued_at=issued_at,
            verifier_hint=(
                "RFC 3161 TimeStampResp (DER) over sha256(manifest.json); verify offline with "
                "scripts/verify_evidence_package.py --tsa-root <TSA root certificate PEM>"
            ),
            nonce=nonce,
        )


class TransparencyLogAnchorAdapter(_HttpAnchor):
    kind = ANCHOR_KIND_TRANSPARENCY_LOG

    async def anchor(self, digest: bytes) -> AnchorReceipt:
        if len(digest) != 32:
            raise ValueError("a 32-byte SHA-256 digest is required")
        payload = json.dumps({"digest_hex": digest.hex(), "algorithm": "sha256"}).encode()
        body = await self._post(payload, "application/json", "application/json")
        return AnchorReceipt(
            kind=self.kind,
            receipt=body,
            issued_at=datetime.now(UTC).replace(microsecond=0),
            verifier_hint=(
                f"transparency log entry from {_host(self._url)} for sha256(manifest.json); "
                "the receipt is the service response verbatim"
            ),
        )


def build_anchor_adapter(
    kind: str,
    url: str,
    timeout: float,
    *,
    outbound_policy: OutboundNetworkPolicy | None = None,
) -> AnchorAdapter:
    """The adapter for ``EVIDENCE_ANCHOR``; ``rfc3161`` fails fast without its dependency."""
    if kind == ANCHOR_KIND_NONE:
        return NoneAnchorAdapter()
    if kind == ANCHOR_KIND_RFC3161:
        return Rfc3161AnchorAdapter(url, timeout, outbound_policy=outbound_policy)
    if kind == ANCHOR_KIND_TRANSPARENCY_LOG:
        return TransparencyLogAnchorAdapter(url, timeout, outbound_policy=outbound_policy)
    raise ValueError(f"unknown evidence anchor kind [{kind}]")
