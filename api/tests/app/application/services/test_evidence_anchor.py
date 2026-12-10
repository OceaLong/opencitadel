"""Evidence package anchoring: receipt over sha256(manifest.json); failure never blocks."""

import base64
import hashlib
import importlib.util
import io
import json
import sys
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import httpx

from app.application.ports.anchor import AnchorReceipt, AnchorUnavailable
from app.application.services.evidence_service import EvidenceService
from app.domain.models.session import Session, SessionStatus
from app.infrastructure.adapters.anchor_adapters import Rfc3161AnchorAdapter
from app.infrastructure.adapters.ed25519_evidence_signer import verify_ed25519
from tests.app.application.services.test_evidence_service import (
    _Artifacts,
    _AuditService,
    _Governance,
    _profile,
    _Uow,
)
from tests.app.application.services.test_evidence_signing_keyring import (
    MemoryKeyTable,
    _keyring,
)
from tests.app.application_test_support import (
    EmptyEvidenceSessionQuery,
    FakeReportRenderer,
    FixedEvidenceSigner,
)

ROOT = Path(__file__).resolve().parents[5]


def _verifier():
    spec = importlib.util.spec_from_file_location(
        "verify_evidence_package_under_test", ROOT / "scripts" / "verify_evidence_package.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations via sys.modules
    spec.loader.exec_module(module)
    return module


class Recorder:
    def __init__(self, *, fail: bool = False) -> None:
        self.records: list[dict] = []
        self.fail = fail

    async def record(self, *, package_digest, kind, status, receipt):
        if self.fail:
            raise RuntimeError("database unavailable")
        self.records.append(
            {"package_digest": package_digest, "kind": kind, "status": status, "receipt": receipt}
        )


class FakeAnchor:
    def __init__(self, kind: str = "transparency_log", error: Exception | None = None) -> None:
        self.kind = kind
        self.error = error
        self.digests: list[bytes] = []

    async def anchor(self, digest: bytes) -> AnchorReceipt:
        self.digests.append(digest)
        if self.error is not None:
            raise self.error
        return AnchorReceipt(
            kind=self.kind,
            receipt=b'{"entry":42,"digest_hex":"' + digest.hex().encode() + b'"}',
            issued_at=datetime(2026, 12, 4, 9, 30, tzinfo=UTC),
            verifier_hint="fake log",
        )


async def _service(anchor_adapter, recorder):
    keyring = _keyring(MemoryKeyTable())
    await keyring.ensure_active_key()
    session = Session(
        id="session-1",
        title="demo",
        owner_user_id="user-1",
        status=SessionStatus.COMPLETED,
        created_at=datetime(2026, 8, 24, tzinfo=UTC),
        updated_at=datetime(2026, 8, 24, 0, 1, tzinfo=UTC),
    )
    service = EvidenceService(
        lambda: _Uow(session),
        _AuditService(),
        _Artifacts(),
        _Governance(_profile()),
        FakeReportRenderer(None),
        FixedEvidenceSigner(),
        EmptyEvidenceSessionQuery(),
        signing_keyring=keyring,
        anchor_adapter=anchor_adapter,
        anchor_recorder=recorder,
    )
    return service, keyring


def _members(package: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(package)) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


async def _assert_signed_over(members: dict[str, bytes], keyring) -> None:
    manifest = members["manifest.json"]
    (entry, _hmac) = json.loads(members["signatures.json"])
    (key,) = [k for k in await keyring.public_keys() if k["key_id"] == entry["key_id"]]
    assert verify_ed25519(
        public_key=base64.b64decode(key["public_key_b64"]),
        payload=manifest,
        signature_hex=entry["signature"],
    )


async def test_rfc3161_unreachable_marks_anchor_unavailable_and_export_succeeds():  # P4-A18
    def unreachable(timeout):
        async def refuse(request):
            raise httpx.ConnectError("connection refused", request=request)

        return httpx.AsyncClient(transport=httpx.MockTransport(refuse), timeout=timeout)

    adapter = Rfc3161AnchorAdapter("https://tsa.example.test/tsr", 2.0, client_factory=unreachable)
    recorder = Recorder()
    service, keyring = await _service(adapter, recorder)

    package = await service.build_session_evidence_package("session-1", anchor=True)

    members = _members(package)
    manifest = json.loads(members["manifest.json"])
    assert manifest["anchor"] == {
        "requested": True,
        "status": "anchor_unavailable",
        "kind": "rfc3161",
    }
    assert not [name for name in members if name.startswith("anchor/")]
    # The manifest was re-signed after the anchor status changed.
    await _assert_signed_over(members, keyring)
    assert recorder.records == [
        {
            "package_digest": hashlib.sha256(members["manifest.json"]).hexdigest(),
            "kind": "rfc3161",
            "status": "anchor_unavailable",
            "receipt": None,
        }
    ]


async def test_anchored_package_carries_receipt_over_the_signed_manifest():
    adapter = FakeAnchor()
    recorder = Recorder()
    service, keyring = await _service(adapter, recorder)

    package = await service.build_session_evidence_package("session-1", anchor=True)

    members = _members(package)
    manifest_bytes = members["manifest.json"]
    digest = hashlib.sha256(manifest_bytes).digest()
    assert adapter.digests == [digest]
    manifest = json.loads(manifest_bytes)
    assert manifest["anchor"] == {
        "requested": True,
        "status": "anchored",
        "kind": "transparency_log",
    }
    # The receipt members sign the manifest, so they are outside file_hashes.
    assert not {"anchor/receipt.bin", "anchor/receipt.json"} & set(manifest["file_hashes"])
    receipt = members["anchor/receipt.bin"]
    assert receipt == b'{"entry":42,"digest_hex":"' + digest.hex().encode() + b'"}'
    assert json.loads(members["anchor/receipt.json"]) == {
        "digest_algorithm": "sha256",
        "digest_hex": digest.hex(),
        "issued_at": "2026-12-04T09:30:00Z",
        "kind": "transparency_log",
        "receipt": "anchor/receipt.bin",
        "receipt_sha256": hashlib.sha256(receipt).hexdigest(),
        "signed": "manifest.json",
        "verifier_hint": "fake log",
    }
    await _assert_signed_over(members, keyring)
    assert recorder.records == [
        {
            "package_digest": digest.hex(),
            "kind": "transparency_log",
            "status": "anchored",
            "receipt": receipt,
        }
    ]

    # The offline verifier accepts it against the published keys.
    verifier = _verifier()
    report = verifier.verify_package(
        io.BytesIO(package),
        trusted_keys=verifier.parse_trusted_keys(
            json.dumps({"keys": await keyring.public_keys()}, default=str).encode()
        ),
    )
    # Inclusion in a transparency log cannot be proven offline: not fully trusted.
    assert report.exit_code == verifier.EXIT_UNTRUSTED, report.lines
    assert report.lines[0].startswith("signature: ed25519 OK (")
    assert report.lines[-2] == "anchor: transparency_log OK (RECEIPT NOT VERIFIED OFFLINE)"


async def test_unexpected_adapter_error_or_recorder_failure_never_blocks_export():
    service, _ = await _service(FakeAnchor(error=RuntimeError("bug")), Recorder())
    package = await service.build_session_evidence_package("session-1", anchor=True)
    assert json.loads(_members(package)["manifest.json"])["anchor"]["status"] == (
        "anchor_unavailable"
    )

    service, _ = await _service(FakeAnchor(), Recorder(fail=True))
    package = await service.build_session_evidence_package("session-1", anchor=True)
    members = _members(package)
    assert json.loads(members["manifest.json"])["anchor"]["status"] == "anchored"
    assert "anchor/receipt.bin" in members


async def test_anchor_not_requested_or_not_configured_never_calls_a_service():
    adapter = FakeAnchor()
    recorder = Recorder()
    service, _ = await _service(adapter, recorder)
    package = await service.build_session_evidence_package("session-1")
    assert json.loads(_members(package)["manifest.json"])["anchor"] == {
        "requested": False,
        "status": "not_requested",
    }

    service, _ = await _service(None, recorder)
    package = await service.build_session_evidence_package("session-1", anchor=True)
    assert json.loads(_members(package)["manifest.json"])["anchor"] == {
        "requested": True,
        "status": "anchor_unavailable",
        "kind": "none",
    }
    assert adapter.digests == []
    assert recorder.records == []


async def test_anchor_unavailable_error_message_is_not_exported():
    adapter = FakeAnchor(kind="rfc3161", error=AnchorUnavailable("tsa.internal secret path"))
    service, _ = await _service(adapter, Recorder())
    package = await service.build_session_evidence_package("session-1", anchor=True)
    assert b"secret path" not in b"".join(_members(package).values())
