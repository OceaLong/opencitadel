import hashlib
import hmac
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.application.patrol_templates import load_patrol_template
from app.application.services.patrol_evidence_service import PatrolEvidenceService
from app.domain.models.patrol import PatrolRun, PatrolRunStatus, PatrolTriggerType
from app.domain.models.scope import OwnerScope
from tests.app.application_test_support import FixedEvidenceSigner


class Repo:
    def __init__(self, run):
        self.run = run

    async def get_run(self, run_id, scope):
        return self.run if run_id == self.run.id and scope.user_id == "user-1" else None

    async def list_check_results(self, run_id, scope):
        return []

    async def list_findings(self, run_id, scope):
        return []


class Uow:
    def __init__(self, repo):
        self.patrol = repo

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


def _base_zip():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("audit.json", b"{}")
        archive.writestr("../escape.txt", b"unsafe")
        archive.writestr("manifest.json", b"old")
        archive.writestr("signatures.json", b'[{"signed": "manifest.json"}]')
    return data.getvalue()


@pytest.mark.asyncio
async def test_patrol_evidence_package_is_owner_scoped_safe_hashed_and_signed():
    config = load_patrol_template("kubernetes-baseline-v1")
    run = PatrolRun(
        pack_id="pack-1",
        session_id="session-1",
        execution_run_id=uuid4(),
        pack_version=1,
        pack_snapshot={"name": "Daily", "config": config.model_dump(mode="json")},
        trigger_type=PatrolTriggerType.MANUAL,
        status=PatrolRunStatus.COMPLETED,
        idempotency_key="trigger-1",
        collector_capability_hash="c" * 64,
    )
    audit = SimpleNamespace(record=AsyncMock())
    evidence = SimpleNamespace(build_session_evidence_package=AsyncMock(return_value=_base_zip()))
    signer = FixedEvidenceSigner(secret="patrol-evidence-secret")
    service = PatrolEvidenceService(lambda: Uow(Repo(run)), evidence, audit, signer)

    payload = await service.build_package(
        run.id, OwnerScope.personal("user-1"), actor_user_id="user-1"
    )
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        names = set(archive.namelist())
        assert "../escape.txt" not in names
        # The session manifest's signatures are replaced by the patrol manifest's own.
        signatures = json.loads(archive.read("signatures.json"))
        assert [entry["algorithm"] for entry in signatures] == ["hmac-sha256"]
        assert {
            "audit.json",
            "patrol/run.json",
            "patrol/pack-snapshot.json",
            "patrol/check-results.json",
            "patrol/findings.json",
            "patrol/report.md",
            "patrol/evidence-index.json",
            "manifest.json",
            "chain-signature.txt",
        }.issubset(names)
        manifest_bytes = archive.read("manifest.json")
        manifest = json.loads(manifest_bytes)
        for name, digest in manifest["file_hashes"].items():
            assert hashlib.sha256(archive.read(name)).hexdigest() == digest
        expected = hmac.new(
            b"patrol-evidence-secret",
            manifest_bytes,
            hashlib.sha256,
        ).hexdigest()
        assert expected.encode() in archive.read("chain-signature.txt")
    audit.record.assert_awaited_once()


def _run() -> PatrolRun:
    config = load_patrol_template("kubernetes-baseline-v1")
    return PatrolRun(
        pack_id="pack-1",
        session_id="session-1",
        execution_run_id=uuid4(),
        pack_version=1,
        pack_snapshot={"name": "Daily", "config": config.model_dump(mode="json")},
        trigger_type=PatrolTriggerType.MANUAL,
        status=PatrolRunStatus.COMPLETED,
        idempotency_key="trigger-1",
        collector_capability_hash="c" * 64,
    )


@pytest.mark.asyncio
async def test_patrol_package_is_ed25519_signed_over_its_own_manifest():
    import base64

    from app.infrastructure.adapters.ed25519_evidence_signer import verify_ed25519
    from tests.app.application.services.test_evidence_signing_keyring import (
        MemoryKeyTable,
        _keyring,
    )

    keyring = _keyring(MemoryKeyTable())
    key_id = await keyring.ensure_active_key()
    run = _run()
    base = io.BytesIO()
    with zipfile.ZipFile(base, "w") as archive:
        archive.writestr("audit.json", b"{}")
        archive.writestr("manifest.json", b"session manifest")
        archive.writestr("signatures.json", b'[{"signed": "manifest.json"}]')
        archive.writestr("signing-keys.json", b"[]")
    evidence = SimpleNamespace(
        build_session_evidence_package=AsyncMock(return_value=base.getvalue())
    )
    service = PatrolEvidenceService(
        lambda: Uow(Repo(run)),
        evidence,
        SimpleNamespace(record=AsyncMock()),
        FixedEvidenceSigner(secret="patrol-evidence-secret"),
        signing_keyring=keyring,
    )

    payload = await service.build_package(
        run.id, OwnerScope.personal("user-1"), actor_user_id="user-1"
    )

    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        manifest_bytes = archive.read("manifest.json")
        signatures = json.loads(archive.read("signatures.json"))
        keys_bytes = archive.read("signing-keys.json")
        chain = archive.read("chain-signature.txt")
    # The base session package is built unsigned (its manifest is replaced here).
    evidence.build_session_evidence_package.assert_awaited_once_with("session-1", signed=False)
    keys = json.loads(keys_bytes)
    assert keys == await keyring.public_keys()
    assert json.loads(manifest_bytes)["file_hashes"]["signing-keys.json"] == (
        hashlib.sha256(keys_bytes).hexdigest()
    )
    hmac_hex = hmac.new(b"patrol-evidence-secret", manifest_bytes, hashlib.sha256).hexdigest()
    assert signatures == [
        {
            "algorithm": "ed25519",
            "key_id": key_id,
            "signature": signatures[0]["signature"],
            "signed": "manifest.json",
        },
        {
            "algorithm": "hmac-sha256",
            "key_id": "test-key",
            "signature": hmac_hex,
            "signed": "manifest.json",
        },
    ]
    assert hmac_hex.encode() in chain
    (key,) = keys
    public_key = base64.b64decode(key["public_key_b64"])
    assert verify_ed25519(
        public_key=public_key, payload=manifest_bytes, signature_hex=signatures[0]["signature"]
    )
    assert not verify_ed25519(
        public_key=public_key,
        payload=manifest_bytes.replace(b"session-1", b"session-2"),
        signature_hex=signatures[0]["signature"],
    )
