"""Anchor adapters: RFC 3161 timestamp requests, transparency-log POST, failure modes."""

import asyncio
import builtins
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from rfc3161_client import _rust as rfc3161_rust
from rfc3161_client import decode_timestamp_response

from app.application.ports.anchor import AnchorAdapter, AnchorUnavailable
from app.infrastructure.adapters import anchor_adapters
from app.infrastructure.adapters.anchor_adapters import (
    AnchorDependencyMissing,
    NoneAnchorAdapter,
    Rfc3161AnchorAdapter,
    TransparencyLogAnchorAdapter,
    build_anchor_adapter,
    build_timestamp_request,
)

FIXTURES = (
    Path(__file__).resolve().parents[5] / "scripts" / "tests" / "fixtures" / "evidence_anchor"
)
TSR = (FIXTURES / "receipt.tsr").read_bytes()
MANIFEST = (FIXTURES / "manifest.json").read_bytes()
DIGEST = hashlib.sha256(MANIFEST).digest()
NONCE = decode_timestamp_response(TSR).tst_info.nonce
TSA_URL = "https://tsa.example.test/tsr"


def _client(handler, seen: list[httpx.Request] | None = None):
    def factory(timeout: float) -> httpx.AsyncClient:
        async def record(request: httpx.Request) -> httpx.Response:
            if seen is not None:
                seen.append(request)
            return await handler(request)

        return httpx.AsyncClient(transport=httpx.MockTransport(record), timeout=timeout)

    return factory


def _rfc3161(handler, seen=None, *, timeout: float = 5.0, nonce: int = NONCE):
    return Rfc3161AnchorAdapter(
        TSA_URL, timeout, client_factory=_client(handler, seen), nonce_factory=lambda: nonce
    )


def test_timestamp_request_is_der_over_the_sha256_digest():
    request = rfc3161_rust.parse_timestamp_request(build_timestamp_request(DIGEST, nonce=NONCE))

    assert request.version == 1
    assert request.message_imprint.message == DIGEST
    assert request.message_imprint.hash_algorithm.dotted_string == "2.16.840.1.101.3.4.2.1"
    assert request.nonce == NONCE
    assert request.cert_req is True
    with pytest.raises(ValueError, match="32-byte"):
        build_timestamp_request(b"short", nonce=1)


async def test_rfc3161_receipt_is_the_tsa_response_verbatim():
    seen: list[httpx.Request] = []

    async def tsa(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=TSR, headers={"content-type": "application/timestamp-reply"}
        )

    adapter = _rfc3161(tsa, seen)
    receipt = await adapter.anchor(DIGEST)

    assert isinstance(adapter, AnchorAdapter)
    assert adapter.kind == receipt.kind == "rfc3161"
    assert receipt.receipt == TSR
    assert receipt.nonce == NONCE
    assert receipt.issued_at == decode_timestamp_response(TSR).tst_info.gen_time
    assert receipt.issued_at.tzinfo is not None
    assert "--tsa-root" in receipt.verifier_hint
    (request,) = seen
    assert request.method == "POST"
    assert str(request.url) == TSA_URL
    assert request.headers["content-type"] == "application/timestamp-query"
    assert request.content == build_timestamp_request(DIGEST, nonce=NONCE)


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (httpx.Response(503, content=b"busy"), "HTTP 503"),
        (httpx.Response(200, content=b"not a timestamp response"), "malformed"),
    ],
)
async def test_rfc3161_bad_responses_are_unavailable(response, reason):
    async def tsa(request):
        return response

    with pytest.raises(AnchorUnavailable, match=reason):
        await _rfc3161(tsa).anchor(DIGEST)


async def test_rfc3161_receipt_for_another_digest_is_rejected():
    async def tsa(request):
        return httpx.Response(200, content=TSR)

    with pytest.raises(AnchorUnavailable, match="imprint"):
        await _rfc3161(tsa).anchor(hashlib.sha256(b"other manifest").digest())


async def test_rfc3161_replayed_receipt_with_wrong_nonce_is_rejected():
    async def tsa(request):
        return httpx.Response(200, content=TSR)

    with pytest.raises(AnchorUnavailable, match="nonce"):
        await _rfc3161(tsa, nonce=NONCE + 1).anchor(DIGEST)


async def test_rfc3161_unreachable_is_unavailable():
    async def tsa(request):
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(AnchorUnavailable, match="unreachable"):
        await _rfc3161(tsa).anchor(DIGEST)


async def test_total_timeout_bounds_a_slow_service():
    async def tsa(request):
        await asyncio.sleep(5)
        return httpx.Response(200, content=TSR)

    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(AnchorUnavailable, match="timed out"):
        await _rfc3161(tsa, timeout=0.05).anchor(DIGEST)
    assert loop.time() - started < 1.0


async def test_oversized_response_is_rejected_without_reading_it_all():
    async def tsa(request):
        return httpx.Response(200, content=b"\x30" * (anchor_adapters.MAX_RECEIPT_BYTES + 1))

    with pytest.raises(AnchorUnavailable, match="too large"):
        await _rfc3161(tsa).anchor(DIGEST)


async def test_default_client_applies_the_ssrf_guard():
    adapter = Rfc3161AnchorAdapter("http://127.0.0.1:80/tsr", 2.0)

    with pytest.raises(AnchorUnavailable, match="OutboundURLRejected"):
        await adapter.anchor(DIGEST)


async def test_transparency_log_posts_digest_and_keeps_receipt_verbatim():
    seen: list[httpx.Request] = []
    body = b'{"log_index": 7, "digest_hex": "' + DIGEST.hex().encode() + b'"}'

    async def log(request):
        return httpx.Response(201, content=body)

    adapter = TransparencyLogAnchorAdapter(
        "https://log.example.test/entries", 5.0, client_factory=_client(log, seen)
    )
    before = datetime.now(UTC)
    receipt = await adapter.anchor(DIGEST)

    assert receipt.kind == adapter.kind == "transparency_log"
    assert receipt.receipt == body
    assert receipt.issued_at >= before.replace(microsecond=0)
    (request,) = seen
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {"digest_hex": DIGEST.hex(), "algorithm": "sha256"}


async def test_transparency_log_errors_are_unavailable():
    async def log(request):
        return httpx.Response(500, content=b"down")

    adapter = TransparencyLogAnchorAdapter(
        "https://log.example.test/entries", 5.0, client_factory=_client(log)
    )
    with pytest.raises(AnchorUnavailable, match="HTTP 500"):
        await adapter.anchor(DIGEST)


async def test_none_adapter_never_anchors():
    with pytest.raises(AnchorUnavailable, match="not configured"):
        await NoneAnchorAdapter().anchor(DIGEST)


def test_build_anchor_adapter_selects_the_configured_kind():
    assert isinstance(build_anchor_adapter("none", "", 10.0), NoneAnchorAdapter)
    rfc = build_anchor_adapter("rfc3161", TSA_URL, 3.0)
    assert isinstance(rfc, Rfc3161AnchorAdapter)
    log = build_anchor_adapter("transparency_log", "https://log.example.test/entries", 3.0)
    assert isinstance(log, TransparencyLogAnchorAdapter)
    with pytest.raises(ValueError, match="unknown"):
        build_anchor_adapter("notary", TSA_URL, 3.0)


def test_missing_optional_dependency_fails_fast_with_install_hint(monkeypatch):
    real_import = builtins.__import__

    def no_rfc3161(name, *args, **kwargs):
        if name.startswith("rfc3161_client"):
            raise ImportError("No module named 'rfc3161_client'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_rfc3161)
    with pytest.raises(AnchorDependencyMissing, match="--extra anchor"):
        Rfc3161AnchorAdapter(TSA_URL, 3.0)
    # The other kinds need no optional dependency.
    assert isinstance(build_anchor_adapter("transparency_log", TSA_URL, 3.0), AnchorAdapter)
