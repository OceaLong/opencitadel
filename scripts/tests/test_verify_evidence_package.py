# ruff: noqa: PT009, PT027 -- stdlib unittest suite (run by `unittest discover` in CI)

"""Offline evidence package verifier: trust model, tampering, anchors, hostile archives."""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import evidence_fixture as fx

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "verify_evidence_package", ROOT / "scripts" / "verify_evidence_package.py"
)
verifier = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = verifier
_SPEC.loader.exec_module(verifier)

TRUSTED = verifier.parse_trusted_keys(fx.endpoint_keys())
TSA_ROOTS = verifier.load_tsa_roots((fx.FIXTURE_DIR / "tsa-root.pem").read_bytes())
OTHER_ROOTS = verifier.load_tsa_roots((fx.FIXTURE_DIR / "other-root.pem").read_bytes())
OTHER_SEED = bytes(range(1, 33))


def verify(entries, **kwargs):
    return verifier.verify_package(io.BytesIO(fx.zip_bytes(entries)), **kwargs)


class TrustedVerificationTest(unittest.TestCase):
    def test_fixture_manifest_is_the_receipt_subject(self):
        self.assertEqual(fx.anchored_manifest(), (fx.FIXTURE_DIR / "manifest.json").read_bytes())

    def test_verify_reports_signature_chain_anchor_separately(self):
        report = verify(
            fx.package_entries(anchor_kind="rfc3161"),
            trusted_keys=TRUSTED,
            hmac_key=fx.HMAC_KEY,
            tsa_roots=TSA_ROOTS,
        )
        self.assertEqual(report.exit_code, verifier.EXIT_OK)
        self.assertEqual(
            report.lines,
            [
                "signature: ed25519 OK (fixture-ed25519-1)",
                "signature: hmac-sha256 OK (fixture-hmac)",
                "chain: 5 files OK",
                "anchor: rfc3161 OK (chain verified) issued_at=2026-12-04T03:41:55Z",
                "result: VERIFIED",
            ],
        )

    def test_report_is_deterministic(self):
        package = fx.zip_bytes(fx.package_entries(anchor_kind="rfc3161"))
        first = verifier.verify_package(io.BytesIO(package), trusted_keys=TRUSTED)
        second = verifier.verify_package(io.BytesIO(package), trusted_keys=TRUSTED)
        self.assertEqual(first, second)

    def test_rfc3161_chain_without_tsa_root_is_reported_unverified(self):
        report = verify(fx.package_entries(anchor_kind="rfc3161"), trusted_keys=TRUSTED)
        self.assertEqual(
            report.lines[-2], "anchor: rfc3161 OK (UNVERIFIED CHAIN) issued_at=2026-12-04T03:41:55Z"
        )
        self.assertEqual(report.lines[-1], "result: NOT FULLY TRUSTED")
        self.assertEqual(report.exit_code, verifier.EXIT_UNTRUSTED)

    def test_rfc3161_chain_from_another_root_fails(self):
        report = verify(
            fx.package_entries(anchor_kind="rfc3161"), trusted_keys=TRUSTED, tsa_roots=OTHER_ROOTS
        )
        self.assertTrue(report.lines[-2].startswith("anchor: FAIL (TSA certificate chain"))
        self.assertEqual(report.exit_code, verifier.EXIT_FAILED)

    def test_unanchored_and_unavailable_anchors_are_absent(self):
        report = verify(fx.package_entries(), trusted_keys=TRUSTED)
        self.assertEqual(report.lines[-2:], ["anchor: absent (not_requested)", "result: VERIFIED"])


class TamperingTest(unittest.TestCase):
    def test_tampering_any_file_fails_verification(self):
        entries = fx.package_entries(anchor_kind="rfc3161")
        for name in (
            "audit.json",
            "governance-profile.json",
            "execution/runs/run-1/events.json",
            "artifacts/artifact-1.md",
            "signing-keys.json",
        ):
            with self.subTest(member=name):
                data = dict(entries)[name]
                flipped = bytes([data[0] ^ 0x01]) + data[1:]
                report = verify(fx.replace(entries, name, flipped), trusted_keys=TRUSTED)
                self.assertEqual(report.exit_code, verifier.EXIT_FAILED)
                self.assertIn(f"chain: FAIL (hash mismatch: '{name}')", report.lines)

    def test_tampered_manifest_fails_every_signature(self):
        entries = fx.package_entries()
        manifest = dict(entries)["manifest.json"].replace(b"fixture-session", b"fixture-sessiom")
        report = verify(
            fx.replace(entries, "manifest.json", manifest),
            trusted_keys=TRUSTED,
            hmac_key=fx.HMAC_KEY,
        )
        self.assertEqual(report.exit_code, verifier.EXIT_FAILED)
        self.assertEqual(
            report.lines[:2],
            [
                "signature: ed25519 FAIL ('fixture-ed25519-1': signature does not verify)",
                "signature: hmac-sha256 FAIL ('fixture-hmac': wrong key or tampered manifest)",
            ],
        )

    def test_extra_member_fails(self):
        entries = [*fx.package_entries(), ("notes/extra.txt", b"added later")]
        report = verify(entries, trusted_keys=TRUSTED)
        self.assertIn("chain: FAIL (unlisted member 'notes/extra.txt')", report.lines)
        self.assertEqual(report.exit_code, verifier.EXIT_FAILED)

    def test_anchor_members_are_accepted_only_for_an_anchored_manifest(self):
        receipt = (fx.FIXTURE_DIR / "receipt.tsr").read_bytes()
        entries = [*fx.package_entries(), ("anchor/receipt.bin", receipt)]
        report = verify(entries, trusted_keys=TRUSTED)
        self.assertIn("chain: FAIL (unlisted member 'anchor/receipt.bin')", report.lines)

    def test_missing_member_fails(self):
        entries = [entry for entry in fx.package_entries() if entry[0] != "audit.json"]
        report = verify(entries, trusted_keys=TRUSTED)
        self.assertIn("chain: FAIL (missing member 'audit.json')", report.lines)

    def test_duplicate_member_fails(self):
        entries = [*fx.package_entries(), ("audit.json", b"{}")]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            report = verify(entries, trusted_keys=TRUSTED)
        self.assertEqual(
            report.lines, ["package: FAIL (duplicate member 'audit.json')", "result: FAILED"]
        )

    def test_duplicate_signature_entry_fails(self):
        entries = fx.package_entries()
        signatures = json.loads(dict(entries)["signatures.json"])
        doubled = json.dumps([signatures[0], *signatures]).encode()
        report = verify(fx.replace(entries, "signatures.json", doubled), trusted_keys=TRUSTED)
        self.assertEqual(report.exit_code, verifier.EXIT_FAILED)
        self.assertIn("duplicate signature", report.lines[0])


class KeyTrustTest(unittest.TestCase):
    def test_wrong_key_fails(self):
        # Signed and embedded with a key the operator never published.
        report = verify(fx.package_entries(seed=OTHER_SEED, key_id="rogue-1"), trusted_keys=TRUSTED)
        self.assertEqual(
            report.lines[0],
            "signature: ed25519 FAIL (embedded key 'rogue-1' does not match the trusted keys)",
        )
        self.assertEqual(report.exit_code, verifier.EXIT_FAILED)

    def test_substituted_key_under_a_published_id_fails(self):
        report = verify(fx.package_entries(seed=OTHER_SEED), trusted_keys=TRUSTED)
        self.assertEqual(report.exit_code, verifier.EXIT_FAILED)
        self.assertIn("does not match the trusted keys", report.lines[0])

    def test_untrusted_embedded_keys(self):
        report = verify(fx.package_entries(anchor_kind="rfc3161"), tsa_roots=TSA_ROOTS)
        self.assertEqual(report.lines[0], "signature: ed25519 OK (UNTRUSTED: embedded keys)")
        self.assertEqual(report.lines[-1], "result: NOT FULLY TRUSTED")
        self.assertEqual(report.exit_code, verifier.EXIT_UNTRUSTED)

    def test_untrusted_embedded_keys_plus_hmac_is_verified(self):
        report = verify(fx.package_entries(), hmac_key=fx.HMAC_KEY)
        self.assertEqual(report.exit_code, verifier.EXIT_OK)
        self.assertEqual(report.lines[-1], "result: VERIFIED (trusted via HMAC)")

    def test_retired_and_active_keys_in_endpoint_response_are_both_trusted(self):
        trusted = verifier.parse_trusted_keys(
            fx.endpoint_keys(fx.key_entry(OTHER_SEED, "older-1"), fx.key_entry())
        )
        report = verify(fx.package_entries(), trusted_keys=trusted)
        self.assertEqual(report.exit_code, verifier.EXIT_OK)


class AnchorMismatchTest(unittest.TestCase):
    def test_receipt_over_another_manifest_fails(self):
        # Same receipt in a package whose manifest differs (other signing key).
        entries = fx.package_entries(anchor_kind="rfc3161", seed=OTHER_SEED, key_id="other-1")
        trusted = verifier.parse_trusted_keys(fx.endpoint_keys(fx.key_entry(OTHER_SEED, "other-1")))
        report = verify(entries, trusted_keys=trusted)
        self.assertEqual(
            report.lines[-2],
            "anchor: FAIL (time-stamp imprint does not match sha256(manifest.json))",
        )
        self.assertEqual(report.exit_code, verifier.EXIT_FAILED)

    def test_receipt_json_digest_mismatch_fails(self):
        entries = fx.package_entries(anchor_kind="rfc3161")
        details = json.loads(dict(entries)["anchor/receipt.json"])
        details["digest_hex"] = hashlib.sha256(b"x").hexdigest()
        report = verify(
            fx.replace(entries, "anchor/receipt.json", json.dumps(details).encode()),
            trusted_keys=TRUSTED,
        )
        self.assertEqual(
            report.lines[-2], "anchor: FAIL (receipt digest does not match manifest.json)"
        )

    def test_anchored_manifest_without_receipt_fails(self):
        entries = [
            e for e in fx.package_entries(anchor_kind="rfc3161") if not e[0].startswith("anchor/")
        ]
        report = verify(entries, trusted_keys=TRUSTED)
        self.assertTrue(report.lines[-2].startswith("anchor: FAIL (manifest says anchored"))

    def test_transparency_log_receipt_is_never_fully_trusted(self):
        manifest = dict(fx.package_entries(anchor_kind="transparency_log", receipt=b"x"))[
            "manifest.json"
        ]
        body = json.dumps({"digest_hex": hashlib.sha256(manifest).hexdigest()}).encode()
        report = verify(
            fx.package_entries(anchor_kind="transparency_log", receipt=body), trusted_keys=TRUSTED
        )
        self.assertEqual(
            report.lines[-2:],
            [
                "anchor: transparency_log OK (RECEIPT NOT VERIFIED OFFLINE)",
                "result: NOT FULLY TRUSTED",
            ],
        )
        self.assertEqual(report.exit_code, verifier.EXIT_UNTRUSTED)

    def test_transparency_log_receipt_without_the_digest_fails(self):
        for body in (b"opaque receipt", b'{"entry": 7}', b"[" * 50_000):
            with self.subTest(body=body[:20]):
                report = verify(
                    fx.package_entries(anchor_kind="transparency_log", receipt=body),
                    trusted_keys=TRUSTED,
                )
                self.assertEqual(
                    report.lines[-2],
                    "anchor: FAIL (transparency log receipt does not name the manifest digest)",
                )
                self.assertEqual(report.exit_code, verifier.EXIT_FAILED)

    def test_rfc3161_nonce_must_match_receipt_json(self):
        entries = fx.package_entries(anchor_kind="rfc3161")
        details = json.loads(dict(entries)["anchor/receipt.json"])
        self.assertEqual(details["nonce"], fx.FIXTURE_NONCE)
        details["nonce"] = fx.FIXTURE_NONCE + 1
        report = verify(
            fx.replace(entries, "anchor/receipt.json", json.dumps(details).encode()),
            trusted_keys=TRUSTED,
            tsa_roots=TSA_ROOTS,
        )
        self.assertEqual(
            report.lines[-2], "anchor: FAIL (time-stamp nonce does not match anchor/receipt.json)"
        )

    def test_transparency_log_receipt_for_another_digest_fails(self):
        entries = fx.package_entries(
            anchor_kind="transparency_log", receipt=b'{"digest_hex": "' + b"0" * 64 + b'"}'
        )
        report = verify(entries, trusted_keys=TRUSTED)
        self.assertEqual(
            report.lines[-2], "anchor: FAIL (transparency log entry is for another digest)"
        )

    def test_missing_rfc3161_client_is_not_fully_trusted(self):
        with mock.patch.dict(sys.modules, {"rfc3161_client": None}):
            report = verify(fx.package_entries(anchor_kind="rfc3161"), trusted_keys=TRUSTED)
        self.assertEqual(
            report.lines[-2], "anchor: rfc3161 UNCHECKED (install rfc3161-client to verify)"
        )
        self.assertEqual(report.exit_code, verifier.EXIT_UNTRUSTED)


class LegacyTest(unittest.TestCase):
    def test_verify_accepts_legacy_hmac_only_package(self):
        report = verify(fx.package_entries(legacy=True), hmac_key=fx.HMAC_KEY)
        self.assertEqual(
            report.lines,
            [
                "signature: hmac-sha256 OK (fixture-hmac)",
                "chain: 4 files OK",
                "anchor: absent (not_requested)",
                "result: VERIFIED",
            ],
        )

    def test_legacy_package_without_key_or_with_wrong_key_fails(self):
        report = verify(fx.package_entries(legacy=True))
        self.assertTrue(report.lines[0].startswith("signature: FAIL (no verifiable signature"))
        self.assertEqual(report.exit_code, verifier.EXIT_FAILED)
        report = verify(fx.package_entries(legacy=True), hmac_key="wrong")
        self.assertEqual(report.exit_code, verifier.EXIT_FAILED)


def _zip_with(name: str, data: bytes, *, mode: int | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for member, body in fx.package_entries():
            zf.writestr(member, body)
        info = zipfile.ZipInfo(name)
        info.compress_type = zipfile.ZIP_DEFLATED
        if mode is not None:
            info.external_attr = mode << 16
        zf.writestr(info, data)
    return buffer.getvalue()


class HostileArchiveTest(unittest.TestCase):
    def check(self, package: bytes, message: str) -> None:
        report = verifier.verify_package(io.BytesIO(package), trusted_keys=TRUSTED)
        self.assertEqual(report.exit_code, verifier.EXIT_FAILED)
        self.assertEqual(report.lines[-1], "result: FAILED")
        self.assertIn(message, report.lines[0])

    def test_path_traversal_and_absolute_names(self):
        for name in ("../evil.json", "/etc/passwd", "a/../../b", "c:\\x", "dir/", "a//b"):
            with self.subTest(name=name):
                self.check(_zip_with(name, b"x"), "unsafe member name")

    def test_symlink_member(self):
        self.check(
            _zip_with("link", b"/etc/passwd", mode=stat.S_IFLNK | 0o777), "not a regular file"
        )

    def test_zip_bomb_is_stopped_while_inflating(self):
        bomb = b"\0" * (4 * 1024 * 1024)
        entries = fx.replace(fx.package_entries(), "artifacts/artifact-1.md", bomb)
        with (
            mock.patch.object(verifier, "COMPRESSION_RATIO_FLOOR", 1024),
            mock.patch.object(verifier, "MAX_COMPRESSION_RATIO", 50),
        ):
            report = verify(entries, trusted_keys=TRUSTED)
        self.assertEqual(report.exit_code, verifier.EXIT_FAILED)
        self.assertIn(
            "chain: FAIL (member 'artifacts/artifact-1.md' exceeds the compression ratio limit)",
            report.lines,
        )

    def test_oversized_member_and_member_count(self):
        package = _zip_with("big.bin", b"x" * 2048)
        with mock.patch.object(verifier, "MAX_MEMBER_BYTES", 1024):
            self.check(package, "is too large")
        with mock.patch.object(verifier, "MAX_MEMBERS", 3):
            self.check(package, "too many members")

    def test_not_a_zip(self):
        self.check(b"PK\x03\x04 definitely not a zip", "not a valid ZIP")

    def test_ratio_uses_compressed_bytes_actually_read_not_the_header(self):
        bomb = b"\0" * (4 * 1024 * 1024)
        package = fx.zip_bytes(fx.replace(fx.package_entries(), "artifacts/artifact-1.md", bomb))
        with (
            mock.patch.object(verifier, "COMPRESSION_RATIO_FLOOR", 1024),
            mock.patch.object(verifier, "MAX_COMPRESSION_RATIO", 50),
        ):
            safe = verifier.SafePackage(io.BytesIO(package))
            self.addCleanup(safe.close)
            info = safe.infos["artifacts/artifact-1.md"]
            # A lying header: the declared compressed size equals the inflated size,
            # so a header-based ratio would never trigger.
            info.compress_size = info.file_size
            info._end_offset = None  # let zipfile read past the real data, as a forger would
            with self.assertRaisesRegex(verifier.Failed, "compression ratio"):
                safe.sha256("artifacts/artifact-1.md")


DEEP = b"[" * 100_000 + b"]" * 100_000


class HostileJsonTest(unittest.TestCase):
    def test_deeply_nested_json_members_fail_cleanly(self):
        for name, expected in (
            ("manifest.json", "package: FAIL (manifest.json is not valid JSON (invalid JSON"),
            ("signatures.json", "package: FAIL (signatures.json is not valid JSON (invalid JSON"),
            ("signing-keys.json", "signature: ed25519 FAIL (signing-keys.json: invalid JSON"),
        ):
            with self.subTest(member=name):
                report = verify(fx.replace(fx.package_entries(), name, DEEP), trusted_keys=TRUSTED)
                self.assertEqual(report.exit_code, verifier.EXIT_FAILED)
                self.assertTrue(report.lines[0].startswith(expected), report.lines)
                self.assertEqual(report.lines[-1], "result: FAILED")

    def test_deeply_nested_public_keys_are_a_usage_error(self):
        with self.assertRaisesRegex(verifier.UsageError, "malformed"):
            verifier.parse_trusted_keys(DEEP)

    def test_unexpected_error_becomes_a_failed_report(self):
        with mock.patch.object(verifier, "_verify", side_effect=TypeError("boom")):
            report = verify(fx.package_entries(), trusted_keys=TRUSTED)
        self.assertEqual(
            report.lines, ["package: FAIL (unverifiable: TypeError)", "result: FAILED"]
        )
        self.assertEqual(report.exit_code, verifier.EXIT_FAILED)


class KeysUrlTest(unittest.TestCase):
    def serve(self, handler_class):
        import http.server
        import threading

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_class)
        server.daemon_threads = True
        server.block_on_close = False  # a dripping handler must not hold the cleanup
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/api/compliance/signing-keys"

    def test_plain_http_is_refused_except_on_loopback(self):
        for url in ("http://keys.example.com/api/compliance/signing-keys", "ftp://x/y", "keys"):
            with self.subTest(url=url), self.assertRaisesRegex(verifier.UsageError, "https"):
                verifier.fetch_trusted_keys(url)

    def test_loopback_fetch_and_cookie(self):
        import http.server

        seen = []

        class Keys(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.headers.get("Cookie"))
                body = fx.endpoint_keys()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        url = self.serve(Keys)
        with mock.patch.dict(os.environ, {"OPENCITADEL_COOKIE": "session=abc"}):
            self.assertEqual(verifier.fetch_trusted_keys(url), TRUSTED)
        self.assertEqual(seen, ["session=abc"])

    def test_slow_drip_server_is_cut_off_at_the_overall_deadline(self):
        import http.server
        import time

        class Drip(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "1000")
                self.end_headers()
                try:
                    for _ in range(1000):  # one byte every 0.2 s: each read is "fast"
                        self.wfile.write(b" ")
                        self.wfile.flush()
                        time.sleep(0.2)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        url = self.serve(Drip)
        started = time.monotonic()
        with self.assertRaisesRegex(verifier.UsageError, "did not answer within 1s"):
            verifier.fetch_trusted_keys(url, timeout=1.0)
        self.assertLess(time.monotonic() - started, 2.0)

    def test_malformed_http_response_is_a_usage_error(self):
        import socket
        import threading

        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)

        def answer_garbage():
            connection, _ = listener.accept()
            with connection:
                connection.recv(65536)
                connection.sendall(b"garbage\r\n\r\n")

        threading.Thread(target=answer_garbage, daemon=True).start()
        port = listener.getsockname()[1]
        with self.assertRaisesRegex(verifier.UsageError, "could not fetch trusted keys"):
            verifier.fetch_trusted_keys(f"http://127.0.0.1:{port}/keys", timeout=5.0)
        code = verifier.main(
            ["verify_evidence_package.py", "x.zip", "--keys-url", "http://127.0.0.1:1/keys"]
        )
        self.assertEqual(code, verifier.EXIT_USAGE)

    def test_redirects_are_refused(self):
        import http.server

        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:1/elsewhere")
                self.end_headers()

            def log_message(self, *args):
                pass

        with self.assertRaisesRegex(verifier.UsageError, "redirect"):
            verifier.fetch_trusted_keys(self.serve(Redirect))


class CommandLineTest(unittest.TestCase):
    def run_main(self, *args, env=None):
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, env or {}, clear=False),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            if not env:
                os.environ.pop("AUDIT_SIGNING_KEY", None)
            code = verifier.main(["verify_evidence_package.py", *args])
        return code, out.getvalue()

    def test_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp, "evidence.zip")
            package.write_bytes(fx.zip_bytes(fx.package_entries(anchor_kind="rfc3161")))
            keys = Path(tmp, "keys.json")
            keys.write_bytes(fx.endpoint_keys())
            root = str(fx.FIXTURE_DIR / "tsa-root.pem")

            code, out = self.run_main(str(package), "--public-keys", str(keys), "--tsa-root", root)
            self.assertEqual((code, out.splitlines()[-1]), (0, "result: VERIFIED"))
            code, out = self.run_main(str(package))
            self.assertEqual(
                (code, out.splitlines()[0]), (3, "signature: ed25519 OK (UNTRUSTED: embedded keys)")
            )
            code, _ = self.run_main(str(package), "--public-keys", str(Path(tmp, "missing.json")))
            self.assertEqual(code, 2)
            big = Path(tmp, "big.json")
            big.write_bytes(b" " * (verifier.MAX_KEYS_BYTES + 1))
            code, _ = self.run_main(str(package), "--public-keys", str(big))
            self.assertEqual(code, 2)
            code, _ = self.run_main(str(package), "--tsa-root", str(big))
            self.assertEqual(code, 2)
            with self.assertRaisesRegex(verifier.UsageError, "too large"):
                verifier.parse_trusted_keys(big.read_bytes())
            with self.assertRaisesRegex(verifier.UsageError, "too large"):
                verifier.load_tsa_roots(big.read_bytes())
            keys.write_bytes(b'{"keys": [{"key_id": "k"}]}')
            code, _ = self.run_main(str(package), "--public-keys", str(keys))
            self.assertEqual(code, 2)
            code, _ = self.run_main()
            self.assertEqual(code, 2)

            package.write_bytes(fx.zip_bytes(fx.package_entries(legacy=True)))
            code, out = self.run_main(str(package), env={"AUDIT_SIGNING_KEY": fx.HMAC_KEY})
            self.assertEqual((code, out.splitlines()[-1]), (0, "result: VERIFIED"))


if __name__ == "__main__":
    unittest.main()
