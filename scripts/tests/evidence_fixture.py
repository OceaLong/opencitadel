"""Deterministic evidence packages for the offline verifier tests.

The layout mirrors ``EvidenceService.build_session_evidence_package``: every
member except ``chain-signature.txt``, ``signatures.json`` and the anchor
receipt members is listed in ``manifest.json`` ``file_hashes``. Inputs are
fixed so ``fixtures/evidence_anchor/receipt.tsr`` (an RFC 3161 response over
``sha256(manifest.json)`` of the anchored package) stays valid; regenerate it
with ``fixtures/evidence_anchor/generate.sh`` after changing this module.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import zipfile
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "evidence_anchor"
SEED = bytes(range(32))
KEY_ID = "fixture-ed25519-1"
HMAC_KEY = "fixture-audit-signing-key"
HMAC_KEY_ID = "fixture-hmac"
ISSUED_AT = "2026-01-01T00:00:00Z"

Entries = list[tuple[str, bytes]]


def private_key(seed: bytes = SEED) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(seed)


def key_entry(seed: bytes = SEED, key_id: str = KEY_ID) -> dict:
    public = private_key(seed).public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return {
        "algorithm": "ed25519",
        "key_id": key_id,
        "public_key_b64": base64.b64encode(public).decode("ascii"),
        "retired_at": None,
        "valid_from": "2026-01-01T00:00:00+00:00",
        "valid_until": None,
    }


def endpoint_keys(*entries: dict) -> bytes:
    """An archived ``GET /api/compliance/signing-keys`` response."""
    return json.dumps({"keys": list(entries) or [key_entry()]}).encode("utf-8")


def _content() -> Entries:
    return [
        ("audit.json", json.dumps({"entries": []}, indent=2).encode("utf-8")),
        ("governance-profile.json", b'{"session":{"id":"fixture-session"}}'),
        ("execution/runs/run-1/events.json", b'[{"seq":1,"type":"RunAccepted"}]'),
        ("artifacts/artifact-1.md", b"# artifact\n"),
    ]


def manifest_bytes(content: Entries, keys_json: bytes | None, anchor: dict | None = None) -> bytes:
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in content}
    if keys_json is not None:
        hashes["signing-keys.json"] = hashlib.sha256(keys_json).hexdigest()
    manifest = {
        "session_id": "fixture-session",
        "generated_at": ISSUED_AT,
        "anchor": anchor or {"requested": False, "status": "not_requested"},
        "file_hashes": dict(sorted(hashes.items())),
    }
    return json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")


def anchored_manifest_section(kind: str = "rfc3161") -> dict:
    return {"requested": True, "status": "anchored", "kind": kind}


FIXTURE_NONCE = 0x0123456789ABCDEF


def receipt_json(
    manifest: bytes, receipt: bytes, kind: str = "rfc3161", nonce: int | None = None
) -> bytes:
    extra = {"nonce": nonce} if nonce is not None else {}
    return json.dumps(
        {
            **extra,
            "digest_algorithm": "sha256",
            "digest_hex": hashlib.sha256(manifest).hexdigest(),
            "issued_at": ISSUED_AT,
            "kind": kind,
            "receipt": "anchor/receipt.bin",
            "receipt_sha256": hashlib.sha256(receipt).hexdigest(),
            "signed": "manifest.json",
            "verifier_hint": "fixture",
        },
        indent=2,
        sort_keys=True,
    ).encode("utf-8")


def package_entries(
    *,
    anchor_kind: str | None = None,
    receipt: bytes | None = None,
    seed: bytes = SEED,
    key_id: str = KEY_ID,
    ed25519: bool = True,
    legacy: bool = False,
) -> Entries:
    """Members of a package, in the service's write order.

    ``anchor_kind`` marks the manifest anchored and adds ``anchor/receipt.*``
    (``receipt`` defaults to ``fixtures/evidence_anchor/receipt.tsr``).
    ``legacy`` builds a pre-Ed25519 package: no ``signing-keys.json`` and no
    ``signatures.json``, HMAC in ``chain-signature.txt`` only.
    """
    content = _content()
    keys_json = None
    if not legacy:
        keys = [key_entry(seed, key_id)] if ed25519 else []
        keys_json = json.dumps(keys, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    anchor = anchored_manifest_section(anchor_kind) if anchor_kind else None
    manifest = manifest_bytes(content, keys_json, anchor)
    entries = list(content)
    if keys_json is not None:
        entries.append(("signing-keys.json", keys_json))
    entries.append(("manifest.json", manifest))
    mac = hmac.new(HMAC_KEY.encode("utf-8"), manifest, hashlib.sha256).hexdigest()
    entries.append(
        (
            "chain-signature.txt",
            (
                f"manifest HMAC-SHA256: {mac}\n"
                f"Verify: HMAC-SHA256(AUDIT_SIGNING_KEY[{HMAC_KEY_ID}], manifest.json bytes)\n"
            ).encode(),
        )
    )
    if not legacy:
        signatures = []
        if ed25519:
            signatures.append(
                {
                    "algorithm": "ed25519",
                    "key_id": key_id,
                    "signature": private_key(seed).sign(manifest).hex(),
                    "signed": "manifest.json",
                }
            )
        signatures.append(
            {
                "algorithm": "hmac-sha256",
                "key_id": HMAC_KEY_ID,
                "signature": mac,
                "signed": "manifest.json",
            }
        )
        entries.append(("signatures.json", json.dumps(signatures, indent=2).encode("utf-8")))
    if anchor_kind:
        body = receipt if receipt is not None else (FIXTURE_DIR / "receipt.tsr").read_bytes()
        entries.append(("anchor/receipt.bin", body))
        nonce = FIXTURE_NONCE if anchor_kind == "rfc3161" else None
        entries.append(("anchor/receipt.json", receipt_json(manifest, body, anchor_kind, nonce)))
    return entries


def replace(entries: Entries, name: str, data: bytes) -> Entries:
    return [(member, data if member == name else body) for member, body in entries]


def zip_bytes(entries: Entries) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data)
    return buffer.getvalue()


def anchored_manifest() -> bytes:
    """``manifest.json`` of the anchored fixture package (the receipt's subject)."""
    return dict(package_entries(anchor_kind="rfc3161", receipt=b""))["manifest.json"]
