"""EvidenceSigningKeyring: first start, concurrency, rotation, presets, no key leaks."""

import asyncio
import base64
import io
import json
import logging
import zipfile
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.application.security.authorization_context import authorization_scope
from app.application.services.evidence_service import EvidenceService
from app.application.services.evidence_signing_keyring import (
    EncryptedPrivateKey,
    EvidenceSigningKeyError,
    EvidenceSigningKeyMismatch,
    EvidenceSigningKeyring,
    PresetSigningKey,
    SigningKeyRecord,
)
from app.domain.errors import ForbiddenError
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.session import Session, SessionStatus
from app.infrastructure.adapters.ed25519_evidence_signer import (
    Ed25519KeyAlgorithm,
    verify_ed25519,
)
from app.infrastructure.security.kek_cipher import KekCipher
from tests.app.application.services.test_evidence_service import (
    _Artifacts,
    _AuditService,
    _Governance,
    _profile,
    _Uow,
)
from tests.app.application_test_support import (
    EmptyEvidenceSessionQuery,
    FakeReportRenderer,
    FixedEvidenceSigner,
)

KEK = "iOlx6peqAM_nipeiHyMeIfjaE4B9BdTIrH_ZAbssLvTuz_6F0WEutY1idTXcKHte"
NEW_KEK = "RzGUEP-7MXuzOhaUbwMvShNJ1zLLx_qdmDKrndPqXcEjg-eYQnz3RHyy2b2DEc0k"
SYSTEM = AuthorizationContext.system("evidence-signing-test")


class MemoryKeyTable:
    """The ``evidence_signing_keys`` table: one active key, cross-store lock."""

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.lock = asyncio.Lock()
        self.inserts = 0

    def active_rows(self) -> list[dict]:
        return [row for row in self.rows.values() if row["retired_at"] is None]


class MemoryKeyStore:
    def __init__(self, table: MemoryKeyTable) -> None:
        self._table = table
        self._locked = False
        self._pending: dict[str, dict] = {}

    def _rows(self) -> dict[str, dict]:
        return {**self._table.rows, **self._pending}

    async def lock(self) -> None:
        await self._table.lock.acquire()
        self._locked = True

    def release(self) -> None:
        if self._locked:
            self._table.lock.release()
            self._locked = False

    @staticmethod
    def _record(row: dict) -> SigningKeyRecord:
        return SigningKeyRecord(
            key_id=row["key_id"],
            algorithm=row["algorithm"],
            public_key=row["public_key"],
            kek_id=row["kek_id"],
            valid_from=row["valid_from"],
            valid_until=row["valid_until"],
            retired_at=row["retired_at"],
        )

    async def active(self):
        active = [row for row in self._rows().values() if row["retired_at"] is None]
        return self._record(active[0]) if active else None

    async def get(self, key_id):
        row = self._rows().get(key_id)
        return self._record(row) if row else None

    async def active_private_key(self):
        for row in self._rows().values():
            if row["retired_at"] is None and row["ciphertext"] is not None:
                return EncryptedPrivateKey(
                    key_id=row["key_id"], ciphertext=row["ciphertext"], kek_id=row["kek_id"]
                )
        return None

    async def insert(self, record, *, ciphertext, kek_id):
        await asyncio.sleep(0)  # let a racing replica interleave
        self._pending[record.key_id] = {
            "key_id": record.key_id,
            "algorithm": record.algorithm,
            "public_key": record.public_key,
            "ciphertext": ciphertext,
            "kek_id": kek_id,
            "valid_from": record.valid_from,
            "valid_until": None,
            "retired_at": None,
        }
        self._table.inserts += 1

    async def retire(self, key_id, *, at):
        row = dict(self._rows()[key_id])
        row.update(retired_at=at, valid_until=at, ciphertext=None, kek_id=None)
        self._pending[key_id] = row

    async def replace_ciphertext(self, key_id, *, expected_kek_id, ciphertext, kek_id):
        row = dict(self._rows()[key_id])
        if row["kek_id"] != expected_kek_id:
            return False
        row.update(ciphertext=ciphertext, kek_id=kek_id)
        self._pending[key_id] = row
        return True

    async def list_all(self):
        return [self._record(row) for row in self._rows().values()]

    async def commit(self):
        merged = {**self._table.rows, **self._pending}
        # The unique partial index: at most one active key.
        assert sum(row["retired_at"] is None for row in merged.values()) <= 1
        self._table.rows = merged
        self._pending = {}


def store_factory(table: MemoryKeyTable):
    @asynccontextmanager
    async def open_store():
        store = MemoryKeyStore(table)
        try:
            yield store
        finally:
            store.release()

    return open_store


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 4, 8, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def _keyring(table, *, kek=KEK, kek_id="k1", previous=None, preset=None, clock=None, checks=None):
    async def key_check():
        if checks is not None:
            checks.append(kek_id)

    return EvidenceSigningKeyring(
        store_factory=store_factory(table),
        algorithm=Ed25519KeyAlgorithm(),
        cipher=KekCipher(kek=kek, kek_id=kek_id, previous=previous or {}) if kek else None,
        preset=preset,
        key_check=key_check,
        clock=clock or Clock(),
    )


def replace_row(row: dict, **changes) -> dict:
    return {**row, **changes}


def evidence_service(keyring: EvidenceSigningKeyring | None) -> EvidenceService:
    session = Session(
        id="session-1",
        title="demo",
        owner_user_id="user-1",
        status=SessionStatus.COMPLETED,
        created_at=datetime(2026, 8, 24, tzinfo=UTC),
        updated_at=datetime(2026, 8, 24, 0, 1, tzinfo=UTC),
    )
    return EvidenceService(
        lambda: _Uow(session),
        _AuditService(),
        _Artifacts(),
        _Governance(_profile()),
        FakeReportRenderer(None),
        FixedEvidenceSigner(),
        EmptyEvidenceSessionQuery(),
        signing_keyring=keyring,
    )


def _public_key(keys: list[dict], key_id: str) -> bytes:
    (view,) = [key for key in keys if key["key_id"] == key_id]
    return base64.b64decode(view["public_key_b64"])


async def test_first_start_generates_key_and_persists_kek_encrypted_private_key():
    table = MemoryKeyTable()
    checks: list[str] = []
    keyring = _keyring(table, checks=checks)

    key_id = await keyring.ensure_active_key()

    assert key_id.startswith("ed25519-20261204-")
    assert checks == ["k1"]  # KEK verified against its KCV before encrypting
    (row,) = table.rows.values()
    assert (row["key_id"], row["algorithm"], row["kek_id"]) == (key_id, "ed25519", "k1")
    assert row["retired_at"] is None
    assert row["valid_until"] is None
    cipher = KekCipher(kek=KEK, kek_id="k1", previous={})
    private_key = cipher.decrypt(row["ciphertext"], "k1")
    assert private_key not in row["ciphertext"]
    assert Ed25519KeyAlgorithm().public_key(private_key) == row["public_key"]

    # A restart loads the same key instead of creating another.
    restarted = _keyring(table)
    assert await restarted.ensure_active_key() == key_id
    signer = await restarted.active_signer()
    assert signer is not None
    assert signer.algorithm == "ed25519"
    assert verify_ed25519(
        public_key=row["public_key"], payload=b"manifest", signature_hex=signer.sign(b"manifest")
    )
    assert table.inserts == 1


async def test_replicas_starting_together_end_with_exactly_one_active_key():
    table = MemoryKeyTable()
    replicas = [_keyring(table) for _ in range(5)]

    key_ids = await asyncio.gather(*(replica.ensure_active_key() for replica in replicas))

    assert len(set(key_ids)) == 1
    assert len(table.active_rows()) == 1
    assert table.inserts == 1


async def test_rotated_key_still_verifies_old_package():
    table = MemoryKeyTable()
    clock = Clock()
    keyring = _keyring(table, clock=clock)
    old_id = await keyring.ensure_active_key()
    old_signer = await keyring.active_signer()
    package = b"old manifest"
    old_signature = old_signer.sign(package)

    clock.now += timedelta(days=30)
    with pytest.raises(ForbiddenError):
        await keyring.rotate("quarterly")
    with authorization_scope(SYSTEM):
        new_id = await keyring.rotate("quarterly")

    assert new_id != old_id
    assert (await keyring.active_signer()).key_id == new_id
    keys = await keyring.public_keys()
    assert [key["key_id"] for key in keys] == [old_id, new_id]
    old_view = keys[0]
    assert old_view["retired_at"] == old_view["valid_until"] == "2027-01-03T08:00:00Z"
    assert keys[1]["retired_at"] is None
    assert keys[1]["valid_from"] == "2027-01-03T08:00:00Z"
    # The retired key's private key is erased; its public key still verifies.
    assert table.rows[old_id]["ciphertext"] is None
    assert table.rows[old_id]["kek_id"] is None
    assert verify_ed25519(
        public_key=_public_key(keys, old_id), payload=package, signature_hex=old_signature
    )
    assert len(table.active_rows()) == 1


async def test_a_replica_follows_a_rotation_made_elsewhere():
    table = MemoryKeyTable()
    first, second = _keyring(table), _keyring(table)
    await first.ensure_active_key()
    await second.ensure_active_key()
    with authorization_scope(SYSTEM):
        new_id = await first.rotate("compromise drill")

    assert (await second.active_signer()).key_id == new_id


async def test_kek_rotation_re_encrypts_the_active_private_key_on_load():
    table = MemoryKeyTable()
    key_id = await _keyring(table).ensure_active_key()

    rotated = _keyring(table, kek=NEW_KEK, kek_id="k2", previous={"k1": KEK})
    assert await rotated.ensure_active_key() == key_id

    assert table.rows[key_id]["kek_id"] == "k2"
    # The old KEK can be dropped now.
    assert await _keyring(table, kek=NEW_KEK, kek_id="k2").ensure_active_key() == key_id


async def test_unreadable_or_mismatched_stored_key_fails_closed_without_material():
    table = MemoryKeyTable()
    key_id = await _keyring(table).ensure_active_key()
    ciphertext = table.rows[key_id]["ciphertext"]

    # The KEK under the stored id is gone.
    with pytest.raises(EvidenceSigningKeyError) as error:
        await _keyring(table, kek=NEW_KEK, kek_id="k2").ensure_active_key()
    assert "k1" in str(error.value)
    assert error.value.__cause__ is None

    # A ciphertext swapped for another key's (same KEK) does not match the public key.
    other = KekCipher(kek=KEK, kek_id="k1", previous={}).encrypt(
        Ed25519KeyAlgorithm().generate_private_key()
    )[0]
    table.rows[key_id] = replace_row(table.rows[key_id], ciphertext=other)
    with pytest.raises(EvidenceSigningKeyMismatch) as mismatch:
        await _keyring(table).ensure_active_key()
    for failure in (error.value, mismatch.value):
        assert ciphertext.decode(errors="ignore") not in str(failure)


async def test_preset_key_is_registered_without_a_stored_private_key_and_pins_its_id():
    table = MemoryKeyTable()
    generated = await _keyring(table).ensure_active_key()
    raw = Ed25519KeyAlgorithm().generate_private_key()
    preset = PresetSigningKey(key_id="hsm-2026", private_key=raw)

    keyring = _keyring(table, kek="", preset=preset)
    assert await keyring.ensure_active_key() == "hsm-2026"

    row = table.rows["hsm-2026"]
    assert row["ciphertext"] is None
    assert row["kek_id"] is None
    assert row["public_key"] == Ed25519KeyAlgorithm().public_key(raw)
    assert table.rows[generated]["retired_at"] is not None
    assert len(table.active_rows()) == 1
    # Every replica with the same preset agrees; a different key under the id is refused.
    assert await _keyring(table, kek="", preset=preset).ensure_active_key() == "hsm-2026"
    relabelled = PresetSigningKey(
        key_id="hsm-2026", private_key=Ed25519KeyAlgorithm().generate_private_key()
    )
    with pytest.raises(EvidenceSigningKeyMismatch):
        await _keyring(table, kek="", preset=relabelled).ensure_active_key()
    # A replica without the preset cannot sign with the deployment-held key.
    with pytest.raises(EvidenceSigningKeyError, match="EVIDENCE_SIGNING_PRIVATE_KEY_B64"):
        await _keyring(table).ensure_active_key()
    # A preset id that was retired cannot come back.
    newer = PresetSigningKey(key_id="hsm-2027", private_key=raw[::-1])
    await _keyring(table, kek="", preset=newer).ensure_active_key()
    with pytest.raises(EvidenceSigningKeyError, match="retired"):
        await _keyring(table, kek="", preset=preset).ensure_active_key()


async def test_without_kek_or_preset_signing_is_disabled():
    keyring = _keyring(MemoryKeyTable(), kek="")
    assert not keyring.enabled
    assert await keyring.active_signer() is None
    with pytest.raises(EvidenceSigningKeyError, match="SECRETS_KEK"):
        await keyring.ensure_active_key()


async def test_private_key_never_appears_in_logs_or_api_responses(caplog):
    caplog.set_level(logging.DEBUG)
    table = MemoryKeyTable()
    keyring = _keyring(table)
    await keyring.ensure_active_key()
    with authorization_scope(SYSTEM):
        await keyring.rotate("scheduled")
    private_keys = [
        KekCipher(kek=KEK, kek_id="k1", previous={}).decrypt(row["ciphertext"], "k1")
        for row in table.rows.values()
        if row["ciphertext"] is not None
    ]
    # The retired key's material was erased; keep the active one to search for.
    (private_key,) = private_keys
    forms = {
        private_key.hex(),
        base64.b64encode(private_key).decode(),
        base64.urlsafe_b64encode(private_key).decode(),
        repr(private_key),
    }
    ciphertexts = {row["ciphertext"] for row in table.rows.values() if row["ciphertext"]}
    forms |= {ciphertext.decode() for ciphertext in ciphertexts}

    package = await evidence_service(keyring).build_session_evidence_package("session-1")
    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        members = {name: archive.read(name).decode() for name in archive.namelist()}
    public = json.dumps(await keyring.public_keys())
    surfaces = [caplog.text, public, repr(keyring), repr(await keyring.active_signer())]
    surfaces += [text for name, text in members.items() if not name.endswith(".pdf")]
    for surface in surfaces:
        for form in forms:
            assert form not in surface
    assert set(json.loads(public)[0]) == {
        "key_id",
        "algorithm",
        "public_key_b64",
        "valid_from",
        "valid_until",
        "retired_at",
    }


def test_records_and_presets_do_not_render_material():
    material = EncryptedPrivateKey(key_id="k", ciphertext=b"secret-ciphertext", kek_id="k1")
    preset = PresetSigningKey(key_id="k", private_key=b"\x07" * 32)
    assert "secret-ciphertext" not in repr(material)
    assert "\\x07" not in repr(preset)
    assert replace(preset, key_id="j").key_id == "j"


async def test_package_signs_exact_manifest_bytes_and_lists_both_signatures():
    import hashlib
    import hmac as hmac_module

    table = MemoryKeyTable()
    keyring = _keyring(table)
    key_id = await keyring.ensure_active_key()

    package = await evidence_service(keyring).build_session_evidence_package("session-1")

    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    manifest = files["manifest.json"]
    signatures = json.loads(files["signatures.json"])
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
            "signature": hmac_module.new(b"test-secret", manifest, hashlib.sha256).hexdigest(),
            "signed": "manifest.json",
        },
    ]
    keys = json.loads(files["signing-keys.json"])
    assert keys == await keyring.public_keys()
    assert verify_ed25519(
        public_key=_public_key(keys, key_id),
        payload=manifest,
        signature_hex=signatures[0]["signature"],
    )
    # The manifest commits to the published key set; the old HMAC file stays.
    assert (
        json.loads(manifest)["file_hashes"]["signing-keys.json"]
        == hashlib.sha256(files["signing-keys.json"]).hexdigest()
    )
    assert "HMAC-SHA256" in files["chain-signature.txt"].decode()
    tampered = manifest.replace(b"session-1", b"session-2")
    assert not verify_ed25519(
        public_key=_public_key(keys, key_id),
        payload=tampered,
        signature_hex=signatures[0]["signature"],
    )


async def test_package_without_signing_keyring_keeps_hmac_only():
    package = await evidence_service(None).build_session_evidence_package("session-1")
    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        signatures = json.loads(archive.read("signatures.json"))
        keys = json.loads(archive.read("signing-keys.json"))
    assert [entry["algorithm"] for entry in signatures] == ["hmac-sha256"]
    assert keys == []


async def test_signing_keys_endpoint_publishes_public_keys_only_with_cache_headers():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.domain.models.scope import Principal
    from app.interfaces.auth_dependencies import get_current_principal
    from app.interfaces.endpoints import compliance_routes
    from app.interfaces.errors.exception_handlers import register_exception_handlers
    from app.interfaces.service_dependencies import get_evidence_service

    table = MemoryKeyTable()
    keyring = _keyring(table)
    await keyring.ensure_active_key()
    with authorization_scope(SYSTEM):
        await keyring.rotate("scheduled")
    (row,) = [row for row in table.rows.values() if row["ciphertext"] is not None]
    private_key = KekCipher(kek=KEK, kek_id="k1", previous={}).decrypt(row["ciphertext"], "k1")

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(compliance_routes.signing_keys_router)
    app.dependency_overrides[get_evidence_service] = lambda: evidence_service(keyring)
    with TestClient(app) as client:
        anonymous = client.get("/compliance/signing-keys")
        app.dependency_overrides[get_current_principal] = lambda: Principal(user_id="u-1")
        response = client.get("/compliance/signing-keys")
        cached = client.get(
            "/compliance/signing-keys", headers={"If-None-Match": response.headers["etag"]}
        )
        etag = response.headers["etag"]
        listed = client.get(
            "/compliance/signing-keys", headers={"If-None-Match": f'"other", W/{etag}'}
        )
        stale = client.get("/compliance/signing-keys", headers={"If-None-Match": '"other"'})

    assert anonymous.status_code == 401
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    keys = response.json()["data"]["keys"]
    assert keys == await keyring.public_keys()
    assert len(keys) == 2
    assert listed.status_code == 304
    assert listed.headers["etag"] == etag
    assert stale.status_code == 200
    assert cached.status_code == 304
    assert cached.content == b""
    for form in (private_key.hex(), base64.b64encode(private_key).decode(), row["ciphertext"]):
        assert (form if isinstance(form, str) else form.decode()) not in response.text


class RotatingOnCheck:
    """Key ring whose key another replica rotates right after the first signature."""

    def __init__(self, keyring: EvidenceSigningKeyring, rotations: int) -> None:
        self._keyring = keyring
        self._rotations = rotations
        self.signers: list[str] = []

    async def active_signer(self):
        signer = await self._keyring.active_signer()
        self.signers.append(signer.key_id)
        return signer

    async def public_keys(self):
        return await self._keyring.public_keys()

    async def active_key_id(self):
        if self._rotations:
            self._rotations -= 1
            with authorization_scope(SYSTEM):
                await self._keyring.rotate("concurrent replica")
        return await self._keyring.active_key_id()


async def test_rotation_during_signing_re_signs_with_the_new_active_key():
    from app.application.services.evidence_service import sign_manifest

    keyring = _keyring(MemoryKeyTable())
    old_id = await keyring.ensure_active_key()
    racing = RotatingOnCheck(keyring, rotations=1)

    keys_json, manifest, entry = await sign_manifest(racing, lambda keys: b"manifest:" + keys)

    new_id = await keyring.active_key_id()
    assert new_id != old_id
    assert racing.signers == [old_id, new_id]
    assert entry["key_id"] == new_id
    assert manifest == b"manifest:" + keys_json
    keys = json.loads(keys_json)
    assert {key["key_id"] for key in keys} == {old_id, new_id}
    assert verify_ed25519(
        public_key=_public_key(keys, new_id), payload=manifest, signature_hex=entry["signature"]
    )


async def test_endless_rotation_during_signing_gives_up():
    from app.application.services.evidence_service import EvidenceSigningRace, sign_manifest

    keyring = _keyring(MemoryKeyTable())
    await keyring.ensure_active_key()

    with pytest.raises(EvidenceSigningRace):
        await sign_manifest(RotatingOnCheck(keyring, rotations=99), lambda keys: keys)
