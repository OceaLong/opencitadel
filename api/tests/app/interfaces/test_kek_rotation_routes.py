"""/admin/secrets/kek: platform admin only, confirmation, typed refusals, audited."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.application.services.integration_secret_service import IntegrationSecretService
from app.application.services.kek_rotation_service import KekRotationService
from app.domain.errors import AppException
from app.domain.models.scope import Principal
from app.domain.models.user import GlobalRole
from app.infrastructure.security.kek_cipher import KekCipher
from app.interfaces.auth_context import set_principal
from app.interfaces.auth_dependencies import (
    enforce_auditor_read_only,
    get_current_principal,
    verify_csrf,
)
from app.interfaces.endpoints import kek_rotation_routes as routes
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.service_dependencies import get_audit_service
from tests.app.application.services.test_kek_rotation_service import (
    NEW,
    OLD,
    MemoryLock,
    _seed,
)
from tests.app.integration_secret_support import MemorySecretStore, register, store_factory


def _service() -> tuple[KekRotationService, MemorySecretStore, MemoryLock]:
    store = MemorySecretStore()
    asyncio.run(_seed(store, 3))
    cipher = KekCipher(kek=NEW, kek_id="k2", previous={"k1": OLD})
    register(store, cipher)
    lock = MemoryLock()
    service = KekRotationService(
        integration_secrets=IntegrationSecretService(
            store_factory=store_factory(store), cipher=cipher
        ),
        signing_keys=None,
        lock=lock,
    )
    return service, store, lock


def _client(role: GlobalRole, service: KekRotationService, audit) -> TestClient:
    app = FastAPI()
    register_exception_handlers(app)
    principal = Principal(user_id="u-1", global_role=role)

    async def _principal():
        set_principal(principal)
        return principal

    # As in production: the authenticated router's auditor read-only guard.
    app.include_router(
        routes.router, prefix="/api", dependencies=[Depends(enforce_auditor_read_only)]
    )
    app.dependency_overrides[get_current_principal] = _principal
    app.dependency_overrides[verify_csrf] = lambda: None
    app.dependency_overrides[routes.get_kek_rotation_service] = lambda: service
    app.dependency_overrides[get_audit_service] = lambda: audit
    return TestClient(app)


def _audit():
    return SimpleNamespace(record=AsyncMock())


def test_admin_reads_status_and_rotates_with_an_audit_entry_without_material():
    service, store, _ = _service()
    audit = _audit()
    client = _client(GlobalRole.ADMIN, service, audit)

    status = client.get("/api/admin/secrets/kek").json()["data"]
    assert status["current_kek_id"] == "k2"
    assert status["remaining_by_kek_id"] == {"k1": 3}
    assert status["complete"] is False

    response = client.post(
        "/api/admin/secrets/kek/rotate", json={"confirm_kek_id": "k2", "batch_size": 2}
    )
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["integration_secrets_rotated"] == 3
    assert body["complete"] is True
    assert body["status"]["remaining_by_kek_id"] == {}
    assert all(row.kek_id == "k2" for row in store.rows.values())

    [entry] = [call.args[0] for call in audit.record.await_args_list]
    assert entry.action == "admin.kek_rotation"
    assert entry.actor_user_id == "u-1"
    assert entry.metadata["outcome"] == "complete"
    assert entry.metadata["integration_secrets_rotated"] == 3
    rendered = f"{entry!r} {response.text}"
    assert NEW not in rendered
    assert OLD not in rendered


@pytest.mark.parametrize("role", [GlobalRole.AUDITOR, GlobalRole.USER])
def test_auditor_and_non_admin_are_refused(role):
    service, store, _ = _service()
    audit = _audit()
    client = _client(role, service, audit)
    assert client.get("/api/admin/secrets/kek").status_code == 403
    response = client.post("/api/admin/secrets/kek/rotate", json={"confirm_kek_id": "k2"})
    assert response.status_code == 403
    assert all(row.kek_id == "k1" for row in store.rows.values())
    audit.record.assert_not_awaited()


def test_wrong_confirmation_is_400_and_audited_as_refused():
    service, store, _ = _service()
    audit = _audit()
    client = _client(GlobalRole.ADMIN, service, audit)
    response = client.post("/api/admin/secrets/kek/rotate", json={"confirm_kek_id": "k1"})
    assert response.status_code == 400
    assert response.json()["data"]["code"] == "KEK_ROTATION_CONFIRMATION_MISMATCH"
    assert all(row.kek_id == "k1" for row in store.rows.values())
    [entry] = [call.args[0] for call in audit.record.await_args_list]
    assert entry.metadata["outcome"] == "refused"
    assert entry.metadata["code"] == "KEK_ROTATION_CONFIRMATION_MISMATCH"


def test_a_key_pasted_as_the_confirmation_never_reaches_the_audit_log():
    service, _, _ = _service()
    audit = _audit()
    client = _client(GlobalRole.ADMIN, service, audit)
    response = client.post("/api/admin/secrets/kek/rotate", json={"confirm_kek_id": NEW[:32]})
    assert response.status_code == 422
    audit.record.assert_not_awaited()


def test_rotation_while_another_runs_is_409():
    service, _, lock = _service()
    audit = _audit()
    client = _client(GlobalRole.ADMIN, service, audit)
    # Another process holds the cluster-wide lock (the TestClient runs the app
    # in its own event loop, so the holder is simulated).
    lock.holder = _AlwaysLocked()
    response = client.post("/api/admin/secrets/kek/rotate", json={"confirm_kek_id": "k2"})
    assert response.status_code == 409
    assert response.json()["data"]["code"] == "KEK_ROTATION_IN_PROGRESS"
    assert client.get("/api/admin/secrets/kek").json()["data"]["running"] is True
    [entry] = [call.args[0] for call in audit.record.await_args_list]
    assert entry.metadata["code"] == "KEK_ROTATION_IN_PROGRESS"


class _AlwaysLocked:
    def locked(self) -> bool:
        return True


# ---------------------------------------------------------------------------
# The audit entry is written however the run ends (cancelled, failed, partial)
# ---------------------------------------------------------------------------


def _log():
    from app.domain.models.audit_log import AuditLog

    return AuditLog(actor_user_id="u-1", action=routes.AUDIT_ACTION, resource_id="k2")


def _body(**fields):
    return routes.KekRotationRequest(confirm_kek_id="k2", **fields)


async def _service_async(count: int, signing=None):
    store = MemorySecretStore()
    await _seed(store, count)
    cipher = KekCipher(kek=NEW, kek_id="k2", previous={"k1": OLD})
    register(store, cipher)
    service = KekRotationService(
        integration_secrets=IntegrationSecretService(
            store_factory=store_factory(store), cipher=cipher
        ),
        signing_keys=signing,
        lock=MemoryLock(),
    )
    return service, store


async def test_cancelled_rotation_is_audited_with_the_committed_counts():
    service, store = await _service_async(6)
    audit = _audit()
    original = store.list_for_rotation
    second_batch = asyncio.Event()
    calls = 0

    async def listing(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            second_batch.set()
            await asyncio.Event().wait()  # hangs until cancelled
        return await original(**kwargs)

    store.list_for_rotation = listing
    task = asyncio.create_task(routes.audited_rotation(service, audit, _log(), _body(batch_size=3)))
    await second_batch.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    [entry] = [call.args[0] for call in audit.record.await_args_list]
    assert entry.metadata["outcome"] == "cancelled"
    assert entry.metadata["integration_secrets_rotated"] == 3
    assert entry.metadata["remaining_by_kek_id"] is None


async def test_failed_rotation_is_audited_with_the_committed_counts():
    service, store = await _service_async(5)
    audit = _audit()
    store.fail_after_updates = 2
    with pytest.raises(RuntimeError, match="connection lost"):
        await routes.audited_rotation(service, audit, _log(), _body(batch_size=2))
    [entry] = [call.args[0] for call in audit.record.await_args_list]
    assert entry.metadata["outcome"] == "failed"
    assert entry.metadata["code"] == "RuntimeError"
    assert entry.metadata["integration_secrets_rotated"] == 2


async def test_signing_key_failure_still_audits_the_secrets_rotated():
    from app.application.services.evidence_signing_keyring import EvidenceSigningKeyError

    class BrokenSigning:
        async def kek_usage(self):
            return {"k1": 1}

        async def reencrypt_under_current_kek(self):
            raise EvidenceSigningKeyError(
                "cannot decrypt evidence signing key [x] with kek id [k1]"
            )

    service, _ = await _service_async(4, signing=BrokenSigning())
    audit = _audit()
    with pytest.raises(AppException) as refused:
        await routes.audited_rotation(service, audit, _log(), _body())
    assert refused.value.data["code"] == "SIGNING_KEY_REENCRYPTION_FAILED"
    [entry] = [call.args[0] for call in audit.record.await_args_list]
    assert entry.metadata["outcome"] == "refused"
    assert entry.metadata["integration_secrets_rotated"] == 4
    assert entry.metadata["signing_keys_reencrypted"] == 0


async def test_partial_rotation_is_audited_with_remaining_and_unreadable():
    service, store = await _service_async(5)
    lost = IntegrationSecretService(
        store_factory=store_factory(store), cipher=KekCipher(kek=OLD, kek_id="lost", previous={})
    )
    register(store, KekCipher(kek=OLD, kek_id="lost", previous={}))
    await lost.store(scope=None, kind="mcp_env", label="env.L", plaintext="v")
    audit = _audit()
    outcome = await routes.audited_rotation(service, audit, _log(), _body(max_rows=2))
    assert not outcome.complete
    [entry] = [call.args[0] for call in audit.record.await_args_list]
    assert entry.metadata["outcome"] == "partial"
    assert entry.metadata["integration_secrets_rotated"] == 2
    # Counted on a run stopped by max_rows too (M4).
    assert entry.metadata["integration_secrets_unreadable"] == 1
    assert entry.metadata["remaining_by_kek_id"] == {"k1": 3, "lost": 1}
