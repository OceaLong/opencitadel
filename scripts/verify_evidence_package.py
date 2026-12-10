#!/usr/bin/env python3
"""Verify an OpenCitadel evidence package ZIP offline.

Standalone: needs only the standard library and ``cryptography``; RFC 3161
anchors additionally need the optional ``rfc3161-client`` package. Nothing from
the platform is imported and nothing is extracted to disk.

Trust model (see ``api/app/application/services/evidence_service.py``):

* Trusted Ed25519 public keys come from ``--public-keys <file>`` (an archived
  copy of ``GET /api/compliance/signing-keys``) or ``--keys-url`` (that
  endpoint; the session cookie may be passed in ``OPENCITADEL_COOKIE``). Every
  key listed in the package's own ``signing-keys.json`` must match that set.
* Without trusted keys the signature is checked against the embedded keys
  only; the report says ``UNTRUSTED: embedded keys`` and the exit code is 3.
* Signatures in ``signatures.json`` are matched by ``(algorithm, key_id)``.
  The HMAC-SHA256 compatibility signature is checked when ``AUDIT_SIGNING_KEY``
  is set (it is the only signature of legacy packages).
* Every member except ``manifest.json``, ``signatures.json`` and
  ``chain-signature.txt`` must be listed in ``manifest.file_hashes`` with a
  matching SHA-256. The anchor receipt members (``anchor/receipt.bin``,
  ``anchor/receipt.json``) are accepted unlisted only when the manifest's
  anchor status is ``anchored``. Duplicate, unlisted, unsafe or oversized
  members fail verification.
* Anchor: the receipt must cover ``sha256(manifest.json)`` (and carry the
  request nonce recorded in ``anchor/receipt.json``; that nonce comparison is
  a consistency check, not tamper protection). An RFC 3161 receipt's TSA
  certificate chain is verified when ``--tsa-root <PEM>`` is given; otherwise
  the anchor is reported ``OK (UNVERIFIED CHAIN)`` and the package is not fully
  trusted. A transparency-log receipt must be JSON naming the manifest digest
  (``digest_hex``); its inclusion cannot be proven offline, so it is reported
  ``OK (RECEIPT NOT VERIFIED OFFLINE)`` and is not fully trusted either.
* ``--keys-url`` accepts https (http only for loopback hosts), never follows
  redirects and is bounded by one overall deadline.

Report (deterministic, one line per section, then the result)::

    signature: ed25519 OK (<key_id>)
    signature: hmac-sha256 OK (<key_id>)      # when AUDIT_SIGNING_KEY is set
    chain: <N> files OK
    anchor: rfc3161 OK (chain verified) issued_at=<time> | absent (<status>) | FAIL (...)
    result: VERIFIED

Exit codes:
    0  VERIFIED: signatures (trusted keys or HMAC), file hashes and anchor
       (absent, or an RFC 3161 receipt whose chain verified against
       ``--tsa-root``) all OK
    1  FAILED: any check failed (tampered, unlisted or duplicate member, wrong
       key, anchor mismatch, hostile archive or JSON, no verifiable signature)
    2  usage or configuration error (arguments; unreadable, oversized or
       malformed trusted keys / TSA roots; refused or failed --keys-url)
    3  NOT FULLY TRUSTED: nothing failed, but the signature was checked only
       against the embedded keys, or the anchor could not be fully checked
       offline (RFC 3161 chain without ``--tsa-root``, rfc3161-client missing,
       transparency-log receipt)

Usage:
    python scripts/verify_evidence_package.py evidence.zip --public-keys signing-keys.json \\
        [--tsa-root tsa-root.pem]
    AUDIT_SIGNING_KEY=<key> python scripts/verify_evidence_package.py evidence.zip
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import os
import re
import stat
import struct
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from typing import Any, BinaryIO

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_UNTRUSTED = 3

MAX_PACKAGE_BYTES = 2 * 1024**3
MAX_MEMBERS = 200_000
MAX_CENTRAL_DIRECTORY_BYTES = 64 * 1024**2
MAX_MEMBER_BYTES = 512 * 1024**2
MAX_TOTAL_BYTES = 4 * 1024**3
MAX_METADATA_BYTES = 16 * 1024**2
MAX_RECEIPT_BYTES = 1024**2
MAX_KEYS_BYTES = 4 * 1024**2
MAX_COMPRESSION_RATIO = 1000
COMPRESSION_RATIO_FLOOR = 1024**2
_CHUNK = 1024 * 1024

MANIFEST = "manifest.json"
SIGNATURES = "signatures.json"
CHAIN_SIGNATURE = "chain-signature.txt"
SIGNING_KEYS = "signing-keys.json"
RECEIPT = "anchor/receipt.bin"
RECEIPT_JSON = "anchor/receipt.json"
ALWAYS_UNLISTED = frozenset({MANIFEST, SIGNATURES, CHAIN_SIGNATURE})
ANCHOR_MEMBERS = frozenset({RECEIPT, RECEIPT_JSON})
SHA256_OID = "2.16.840.1.101.3.4.2.1"

_SIG_RE = re.compile(r"manifest HMAC-SHA256:\s*([0-9a-f]{64})")
_KEY_ID_RE = re.compile(r"AUDIT_SIGNING_KEY\[([^\]\n]{1,128})\]")
_HEX64 = re.compile(r"[0-9a-f]{64}")


class Failed(Exception):
    """A verification failure (exit 1)."""


class UsageError(Exception):
    """Bad arguments or unreadable trust inputs (exit 2)."""


TrustedKeys = dict[tuple[str, str], bytes]


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    exit_code: int = EXIT_OK


def _short(value: object) -> str:
    text = repr(value)
    return text if len(text) <= 80 else text[:77] + "..."


# ----------------------------------------------------------------- trust inputs


def _public_key(entry: Any) -> tuple[str, str, bytes]:
    if not isinstance(entry, dict):
        raise ValueError("key entry is not an object")  # noqa: TRY004 - reported as malformed
    algorithm, key_id = entry.get("algorithm"), entry.get("key_id")
    if not isinstance(algorithm, str) or not isinstance(key_id, str) or not key_id:
        raise ValueError("key entry needs algorithm and key_id")
    try:
        public = base64.b64decode(str(entry.get("public_key_b64", "")), validate=True)
    except (binascii.Error, ValueError):
        raise ValueError(f"key {_short(key_id)} has malformed public_key_b64") from None
    if algorithm == "ed25519" and len(public) != 32:
        raise ValueError(f"key {_short(key_id)} is not a 32-byte Ed25519 public key")
    return algorithm, key_id, public


def loads(raw: bytes) -> Any:
    """``json.loads`` for untrusted bytes: every parse failure is a ``ValueError``."""
    try:
        return json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError, TypeError) as error:
        raise ValueError(f"invalid JSON ({type(error).__name__})") from None


def parse_keys(raw: bytes) -> TrustedKeys:
    """Keys from ``{"keys": [...]}`` (the endpoint) or a bare list (``signing-keys.json``)."""
    document = loads(raw)
    entries = document.get("keys") if isinstance(document, dict) else document
    if not isinstance(entries, list):
        raise ValueError("expected a key list or an object with a 'keys' list")  # noqa: TRY004
    keys: TrustedKeys = {}
    for entry in entries:
        algorithm, key_id, public = _public_key(entry)
        if (algorithm, key_id) in keys:
            raise ValueError(f"duplicate key {_short(key_id)}")
        keys[(algorithm, key_id)] = public
    return keys


def parse_trusted_keys(raw: bytes) -> TrustedKeys:
    if len(raw) > MAX_KEYS_BYTES:
        raise UsageError(f"trusted public keys are too large (limit {MAX_KEYS_BYTES} bytes)")
    try:
        return parse_keys(raw)
    except (ValueError, UnicodeDecodeError, RecursionError, TypeError) as error:
        raise UsageError(f"trusted public keys are malformed: {error}") from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise UsageError(f"--keys-url answered a redirect (HTTP {code}); redirects are refused")


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def fetch_trusted_keys(url: str, *, timeout: float = 10.0) -> TrustedKeys:
    """GET the signing-keys endpoint: https (http only on loopback), no redirects,
    one overall deadline across connect and the capped read."""
    parts = urllib.parse.urlsplit(url)
    if not parts.hostname or parts.scheme not in ("https", "http"):
        raise UsageError("--keys-url must be an absolute https URL")
    if parts.scheme == "http" and not _is_loopback(parts.hostname):
        raise UsageError("--keys-url must use https (http is allowed only for loopback hosts)")
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    cookie = os.environ.get("OPENCITADEL_COOKIE", "")
    if cookie:
        request.add_header("Cookie", cookie)
    opener = urllib.request.build_opener(_NoRedirect)
    outcome: dict[str, Any] = {}

    def fetch() -> None:
        # Socket timeouts bound each operation; the join below bounds the whole
        # fetch, so a server dripping bytes cannot hold the verifier.
        try:
            with opener.open(request, timeout=timeout) as response:
                body = response.read(MAX_KEYS_BYTES + 1)
            if len(body) > MAX_KEYS_BYTES:
                raise UsageError(
                    f"trusted key response is too large (limit {MAX_KEYS_BYTES} bytes)"
                )
            outcome["body"] = body
        except UsageError as error:
            outcome["error"] = error
        except Exception as error:  # noqa: BLE001 - incl. http.client.HTTPException
            outcome["error"] = UsageError(
                f"could not fetch trusted keys: {type(error).__name__}: {error}"
            )

    worker = threading.Thread(target=fetch, name="keys-url-fetch", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        # Abandoned: the daemon thread dies with the process.
        raise UsageError(f"--keys-url did not answer within {timeout:g}s")
    if "error" in outcome:
        raise outcome["error"]
    if "body" not in outcome:
        raise UsageError("could not fetch trusted keys: no response")
    return parse_trusted_keys(outcome["body"])


def load_tsa_roots(pem: bytes) -> list[Any]:
    from cryptography import x509

    if len(pem) > MAX_KEYS_BYTES:
        raise UsageError(f"--tsa-root is too large (limit {MAX_KEYS_BYTES} bytes)")
    try:
        roots = x509.load_pem_x509_certificates(pem)
    except ValueError as error:
        raise UsageError(f"--tsa-root is not a PEM certificate bundle: {error}") from None
    if not roots:
        raise UsageError("--tsa-root contains no certificate")
    return roots


# ---------------------------------------------------------------- safe archive


def _raw_position(source: Any) -> int | None:
    """Offset of the underlying archive stream behind a ``ZipExtFile`` (CPython)."""
    try:
        return int(source._fileobj.tell())
    except (AttributeError, OSError, ValueError):
        return None


def _check_name(name: str) -> None:
    if (
        not name
        or name.startswith("/")
        or "\\" in name
        or ":" in name
        or "\x00" in name
        or name.endswith("/")
        or any(part in ("", ".", "..") for part in name.split("/"))
        or any(ord(ch) < 0x20 for ch in name)
    ):
        raise Failed(f"unsafe member name {_short(name)}")


class SafePackage:
    """Bounded, read-only access to an untrusted ZIP (never extracted)."""

    def __init__(self, stream: BinaryIO) -> None:
        stream.seek(0, os.SEEK_END)
        if stream.tell() > MAX_PACKAGE_BYTES:
            raise Failed("package is too large")
        stream.seek(0)
        try:
            # The end record ZipFile itself will use, bounded before it parses
            # the central directory (same guard as the evaluation bundle import).
            record = zipfile._EndRecData(stream)
        except (OSError, ValueError, EOFError, struct.error) as error:
            raise Failed(f"package is not a valid ZIP ({type(error).__name__})") from None
        if record is None:
            raise Failed("package is not a valid ZIP")
        if record[zipfile._ECD_ENTRIES_TOTAL] > MAX_MEMBERS:
            raise Failed(f"package has too many members (limit {MAX_MEMBERS})")
        if record[zipfile._ECD_SIZE] > MAX_CENTRAL_DIRECTORY_BYTES:
            raise Failed("package central directory is too large")
        stream.seek(0)
        try:
            self._zip = zipfile.ZipFile(stream)
        except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, ValueError) as error:
            raise Failed(f"package is not a valid ZIP ({type(error).__name__})") from None
        self._total = 0
        self.infos: dict[str, zipfile.ZipInfo] = {}
        declared = 0
        for info in self._zip.infolist():
            name = info.filename
            if name in self.infos:
                raise Failed(f"duplicate member {_short(name)}")
            _check_name(name)
            kind = stat.S_IFMT(info.external_attr >> 16)
            if kind not in (0, stat.S_IFREG):
                raise Failed(f"member {_short(name)} is not a regular file")
            if info.flag_bits & 0x1:
                raise Failed(f"member {_short(name)} is encrypted")
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise Failed(f"member {_short(name)} uses an unsupported compression")
            if info.file_size > MAX_MEMBER_BYTES:
                raise Failed(f"member {_short(name)} is too large")
            declared += info.file_size
            if declared > MAX_TOTAL_BYTES:
                raise Failed("package is too large when inflated")
            self.infos[name] = info

    def close(self) -> None:
        self._zip.close()

    def _chunks(self, name: str, cap: int):
        info = self.infos[name]
        written = 0
        try:
            with self._zip.open(info) as source:
                start = _raw_position(source)
                while chunk := source.read(_CHUNK):
                    written += len(chunk)
                    self._total += len(chunk)
                    if written > info.file_size or written > cap:
                        raise Failed(f"member {_short(name)} is larger than declared or allowed")
                    if self._total > MAX_TOTAL_BYTES:
                        raise Failed("package is too large when inflated")
                    # Compressed bytes actually consumed, not the (attacker-set) header size.
                    consumed = _raw_position(source) - start if start is not None else None
                    if consumed is None or consumed < 0:
                        consumed = info.compress_size
                    if (
                        written > COMPRESSION_RATIO_FLOOR
                        and written > max(consumed, 1) * MAX_COMPRESSION_RATIO
                    ):
                        raise Failed(f"member {_short(name)} exceeds the compression ratio limit")
                    yield chunk
        except (zipfile.BadZipFile, EOFError, OSError, ValueError, RuntimeError) as error:
            if isinstance(error, Failed):
                raise
            raise Failed(f"member {_short(name)} is corrupt ({type(error).__name__})") from None
        if written != info.file_size:
            raise Failed(f"member {_short(name)} size does not match its header")

    def read(self, name: str, cap: int = MAX_METADATA_BYTES) -> bytes:
        return b"".join(self._chunks(name, cap))

    def sha256(self, name: str) -> str:
        digest = hashlib.sha256()
        for chunk in self._chunks(name, MAX_MEMBER_BYTES):
            digest.update(chunk)
        return digest.hexdigest()


def _json_bytes(name: str, raw: bytes) -> Any:
    try:
        return loads(raw)
    except ValueError as error:
        raise Failed(f"{name} is not valid JSON ({error})") from None


def _json(package: SafePackage, name: str, cap: int = MAX_METADATA_BYTES) -> Any:
    return _json_bytes(name, package.read(name, cap))


# ---------------------------------------------------------------- the checks


@dataclass
class _Outcome:
    line: str
    failed: bool = False
    trusted: bool = False
    incomplete: bool = False


def _check_chain(package: SafePackage, manifest: dict, anchored: bool) -> _Outcome:
    file_hashes = manifest.get("file_hashes")
    if not isinstance(file_hashes, dict):
        return _Outcome("chain: FAIL (manifest.file_hashes missing or malformed)", failed=True)
    allowed = ALWAYS_UNLISTED | (ANCHOR_MEMBERS if anchored else frozenset())
    try:
        for name in sorted(package.infos):
            if name not in file_hashes and name not in allowed:
                raise Failed(f"unlisted member {_short(name)}")
        for name in sorted(file_hashes):
            expected = file_hashes[name]
            if name in ALWAYS_UNLISTED or name in ANCHOR_MEMBERS:
                raise Failed(f"manifest lists a signature member {_short(name)}")
            if name not in package.infos:
                raise Failed(f"missing member {_short(name)}")
            if not isinstance(expected, str) or not _HEX64.fullmatch(expected):
                raise Failed(f"malformed hash for {_short(name)}")
            if not hmac.compare_digest(package.sha256(name), expected):
                raise Failed(f"hash mismatch: {_short(name)}")
    except Failed as error:
        return _Outcome(f"chain: FAIL ({error})", failed=True)
    return _Outcome(f"chain: {len(file_hashes)} files OK")


def _signature_entries(package: SafePackage) -> dict[tuple[str, str], dict]:
    if SIGNATURES not in package.infos:
        return {}
    document = _json(package, SIGNATURES)
    if not isinstance(document, list):
        raise Failed("signatures.json is not a list")
    entries: dict[tuple[str, str], dict] = {}
    for entry in document:
        if not isinstance(entry, dict):
            raise Failed("signatures.json entry is not an object")
        key = (str(entry.get("algorithm", "")), str(entry.get("key_id", "")))
        if key in entries:
            raise Failed(f"duplicate signature for {_short(key)}")
        if entry.get("signed") != MANIFEST:
            raise Failed(f"signature {_short(key)} does not cover manifest.json")
        entries[key] = entry
    return entries


def _check_ed25519(
    package: SafePackage,
    manifest_bytes: bytes,
    entries: dict[tuple[str, str], dict],
    trusted_keys: TrustedKeys | None,
) -> _Outcome | None:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PublicKey,
    )

    signed = sorted(key for key in entries if key[0] == "ed25519")
    embedded: TrustedKeys = {}
    if SIGNING_KEYS in package.infos:
        try:
            embedded = parse_keys(package.read(SIGNING_KEYS))
        except ValueError as error:
            return _Outcome(f"signature: ed25519 FAIL (signing-keys.json: {error})", failed=True)
    if trusted_keys is not None:
        for key, public in sorted(embedded.items()):
            if trusted_keys.get(key) != public:
                return _Outcome(
                    f"signature: ed25519 FAIL (embedded key {_short(key[1])} "
                    "does not match the trusted keys)",
                    failed=True,
                )
    if not signed:
        return None
    keys = trusted_keys if trusted_keys is not None else embedded
    for key in signed:
        public = keys.get(key)
        if public is None:
            source = "trusted" if trusted_keys is not None else "embedded"
            return _Outcome(
                f"signature: ed25519 FAIL ({_short(key[1])}: not among the {source} keys)",
                failed=True,
            )
        try:
            Ed25519PublicKey.from_public_bytes(public).verify(
                bytes.fromhex(str(entries[key].get("signature", ""))), manifest_bytes
            )
        except (InvalidSignature, ValueError):
            return _Outcome(
                f"signature: ed25519 FAIL ({_short(key[1])}: signature does not verify)",
                failed=True,
            )
    if trusted_keys is None:
        return _Outcome("signature: ed25519 OK (UNTRUSTED: embedded keys)", incomplete=True)
    return _Outcome(f"signature: ed25519 OK ({', '.join(key[1] for key in signed)})", trusted=True)


def _check_hmac(
    package: SafePackage,
    manifest_bytes: bytes,
    entries: dict[tuple[str, str], dict],
    hmac_key: str,
) -> _Outcome:
    if CHAIN_SIGNATURE not in package.infos:
        return _Outcome("signature: hmac-sha256 FAIL (chain-signature.txt missing)", failed=True)
    text = package.read(CHAIN_SIGNATURE).decode("utf-8", "replace")
    match = _SIG_RE.search(text)
    expected = hmac.new(hmac_key.encode("utf-8"), manifest_bytes, hashlib.sha256).hexdigest()
    hmac_entries = [entry for key, entry in sorted(entries.items()) if key[0] == "hmac-sha256"]
    id_match = _KEY_ID_RE.search(text)
    key_id = (
        str(hmac_entries[0].get("key_id"))
        if hmac_entries
        else (id_match.group(1) if id_match else "legacy")
    )
    if match is None or not hmac.compare_digest(expected, match.group(1)):
        return _Outcome(
            f"signature: hmac-sha256 FAIL ({_short(key_id)}: wrong key or tampered manifest)",
            failed=True,
        )
    for entry in hmac_entries:
        if not hmac.compare_digest(expected, str(entry.get("signature", ""))):
            return _Outcome(
                f"signature: hmac-sha256 FAIL ({_short(key_id)}: signatures.json disagrees)",
                failed=True,
            )
    return _Outcome(f"signature: hmac-sha256 OK ({key_id})", trusted=True)


def _check_anchor(
    package: SafePackage, manifest: dict, manifest_bytes: bytes, tsa_roots: list[Any] | None
) -> _Outcome:
    section = manifest.get("anchor")
    status = section.get("status") if isinstance(section, dict) else None
    if status != "anchored":
        return _Outcome(f"anchor: absent ({status})" if status else "anchor: absent")
    kind = section.get("kind")
    try:
        for name in sorted(ANCHOR_MEMBERS):
            if name not in package.infos:
                raise Failed(f"manifest says anchored but {name} is missing")
        receipt = package.read(RECEIPT, MAX_RECEIPT_BYTES)
        details = _json(package, RECEIPT_JSON)
        digest = hashlib.sha256(manifest_bytes).digest()
        if not isinstance(details, dict):
            raise Failed("anchor/receipt.json is not an object")
        if details.get("kind") != kind or kind not in ("rfc3161", "transparency_log"):
            raise Failed("receipt kind does not match the manifest")
        if details.get("signed") != MANIFEST or details.get("digest_algorithm") != "sha256":
            raise Failed("receipt does not cover sha256(manifest.json)")
        if not hmac.compare_digest(str(details.get("digest_hex", "")), digest.hex()):
            raise Failed("receipt digest does not match manifest.json")
        if not hmac.compare_digest(
            str(details.get("receipt_sha256", "")), hashlib.sha256(receipt).hexdigest()
        ):
            raise Failed("anchor/receipt.bin does not match anchor/receipt.json")
        if kind == "transparency_log":
            return _check_transparency_log(receipt, digest)
        return _check_rfc3161(receipt, digest, tsa_roots, details.get("nonce"))
    except Failed as error:
        return _Outcome(f"anchor: FAIL ({error})", failed=True)


def _check_transparency_log(receipt: bytes, digest: bytes) -> _Outcome:
    try:
        body = loads(receipt)
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("digest_hex"), str):
        raise Failed("transparency log receipt does not name the manifest digest")
    if not hmac.compare_digest(body["digest_hex"], digest.hex()):
        raise Failed("transparency log entry is for another digest")
    return _Outcome("anchor: transparency_log OK (RECEIPT NOT VERIFIED OFFLINE)", incomplete=True)


def _check_rfc3161(
    receipt: bytes, digest: bytes, tsa_roots: list[Any] | None, nonce: Any
) -> _Outcome:
    try:
        import rfc3161_client
    except ImportError:
        return _Outcome(
            "anchor: rfc3161 UNCHECKED (install rfc3161-client to verify)", incomplete=True
        )
    try:
        response = rfc3161_client.decode_timestamp_response(receipt)
        status = int(response.status)
        info = response.tst_info if status in (0, 1) else None
    except Exception:  # noqa: BLE001 - any parser error means a malformed receipt
        raise Failed("malformed RFC 3161 time-stamp response") from None
    if info is None:
        raise Failed(f"time-stamp response was not granted (status {status})")
    imprint = info.message_imprint
    if imprint.hash_algorithm.dotted_string != SHA256_OID or not hmac.compare_digest(
        imprint.message, digest
    ):
        raise Failed("time-stamp imprint does not match sha256(manifest.json)")
    # Consistency check only: receipt.json is not signed, so whoever can rewrite
    # the package can rewrite this nonce too. It catches a receipt swapped from
    # another export; the imprint and TSA signature are the tamper protection.
    if nonce is not None and (not isinstance(nonce, int) or info.nonce != nonce):
        raise Failed("time-stamp nonce does not match anchor/receipt.json")
    issued = info.gen_time
    issued_text = issued.strftime("%Y-%m-%dT%H:%M:%SZ")
    if tsa_roots is None:
        return _Outcome(
            f"anchor: rfc3161 OK (UNVERIFIED CHAIN) issued_at={issued_text}", incomplete=True
        )
    builder = rfc3161_client.VerifierBuilder()
    for root in tsa_roots:
        builder = builder.add_root_certificate(root)
    try:
        builder.build().verify(response, digest)
    except Exception as error:  # noqa: BLE001 - any verifier error fails the anchor
        raise Failed(f"TSA certificate chain does not verify ({type(error).__name__})") from None
    return _Outcome(f"anchor: rfc3161 OK (chain verified) issued_at={issued_text}")


def verify_package(
    source: str | BinaryIO,
    *,
    trusted_keys: TrustedKeys | None = None,
    hmac_key: str | None = None,
    tsa_roots: list[Any] | None = None,
) -> Report:
    """Verify a package; ``source`` is a path or a seekable binary stream."""
    if isinstance(source, str):
        with open(source, "rb") as stream:
            return verify_package(
                stream, trusted_keys=trusted_keys, hmac_key=hmac_key, tsa_roots=tsa_roots
            )
    try:
        package = SafePackage(source)
    except Failed as error:
        return Report([f"package: FAIL ({error})", "result: FAILED"], EXIT_FAILED)
    except Exception as error:  # noqa: BLE001 - a hostile package must never crash the report
        return Report(
            [f"package: FAIL (unreadable package: {type(error).__name__})", "result: FAILED"],
            EXIT_FAILED,
        )
    try:
        outcomes = _verify(package, trusted_keys, hmac_key, tsa_roots)
    except Exception as error:  # noqa: BLE001 - a hostile package must never crash the report
        outcomes = [_Outcome(f"package: FAIL (unverifiable: {type(error).__name__})", failed=True)]
    finally:
        package.close()
    lines = [outcome.line for outcome in outcomes]
    signatures = [o for o in outcomes if o.line.startswith("signature:")]
    if any(outcome.failed for outcome in outcomes):
        return Report([*lines, "result: FAILED"], EXIT_FAILED)
    # An embedded-key signature is enough only with a trusted one beside it (HMAC).
    unchecked = [o for o in outcomes if o.incomplete and o not in signatures]
    if not any(o.trusted for o in signatures) or unchecked:
        return Report([*lines, "result: NOT FULLY TRUSTED"], EXIT_UNTRUSTED)
    if any(o.incomplete for o in signatures):
        # Ed25519 was checked against embedded keys; the HMAC authenticated them.
        return Report([*lines, "result: VERIFIED (trusted via HMAC)"], EXIT_OK)
    return Report([*lines, "result: VERIFIED"], EXIT_OK)


def _verify(
    package: SafePackage,
    trusted_keys: TrustedKeys | None,
    hmac_key: str | None,
    tsa_roots: list[Any] | None,
) -> list[_Outcome]:
    try:
        if MANIFEST not in package.infos:
            raise Failed("manifest.json missing")
        manifest_bytes = package.read(MANIFEST)
        manifest = _json_bytes(MANIFEST, manifest_bytes)
        if not isinstance(manifest, dict):
            raise Failed("manifest.json is not an object")
        entries = _signature_entries(package)
    except Failed as error:
        return [_Outcome(f"package: FAIL ({error})", failed=True)]

    outcomes: list[_Outcome] = []
    try:
        ed25519 = _check_ed25519(package, manifest_bytes, entries, trusted_keys)
    except Failed as error:
        ed25519 = _Outcome(f"signature: ed25519 FAIL ({error})", failed=True)
    if ed25519 is not None:
        outcomes.append(ed25519)
    if hmac_key:
        try:
            outcomes.append(_check_hmac(package, manifest_bytes, entries, hmac_key))
        except Failed as error:
            outcomes.append(_Outcome(f"signature: hmac-sha256 FAIL ({error})", failed=True))
    if not outcomes:
        outcomes.append(
            _Outcome(
                "signature: FAIL (no verifiable signature: the package has no Ed25519 "
                "signature and AUDIT_SIGNING_KEY is not set)",
                failed=True,
            )
        )
    section = manifest.get("anchor")
    anchored = isinstance(section, dict) and section.get("status") == "anchored"
    outcomes.append(_check_chain(package, manifest, anchored))
    outcomes.append(_check_anchor(package, manifest, manifest_bytes, tsa_roots))
    return outcomes


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="verify_evidence_package.py",
        description="Verify an OpenCitadel evidence package offline (exit codes: see module doc).",
    )
    parser.add_argument("package", help="evidence package ZIP")
    keys = parser.add_mutually_exclusive_group()
    keys.add_argument(
        "--public-keys", help="archived GET /api/compliance/signing-keys response (trusted keys)"
    )
    keys.add_argument("--keys-url", help="<api>/api/compliance/signing-keys (trusted keys)")
    parser.add_argument("--tsa-root", help="PEM bundle of trusted RFC 3161 TSA root certificates")
    try:
        args = parser.parse_args(argv[1:])
    except SystemExit as exit_:
        return EXIT_OK if exit_.code == 0 else EXIT_USAGE
    try:
        trusted_keys = None
        if args.public_keys:
            with open(args.public_keys, "rb") as handle:
                trusted_keys = parse_trusted_keys(handle.read(MAX_KEYS_BYTES + 1))
        elif args.keys_url:
            trusted_keys = fetch_trusted_keys(args.keys_url)
        tsa_roots = None
        if args.tsa_root:
            with open(args.tsa_root, "rb") as handle:
                tsa_roots = load_tsa_roots(handle.read(MAX_KEYS_BYTES + 1))
        report = verify_package(
            args.package,
            trusted_keys=trusted_keys,
            hmac_key=os.environ.get("AUDIT_SIGNING_KEY") or None,
            tsa_roots=tsa_roots,
        )
    except UsageError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_USAGE
    except OSError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_USAGE
    print("\n".join(report.lines))
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
