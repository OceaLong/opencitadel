"""KekRotationService: one rotator, confirmation, resume, both KEK-encrypted stores."""

import asyncio
from contextlib import asynccontextmanager

import pytest

from app.application.security.authorization_context import authorization_scope
from app.application.services.integration_secret_service import IntegrationSecretService
from app.application.services.kek_rotation_service import KekRotationService
from app.domain.errors import AppException, ForbiddenError
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import OwnerScope
from app.infrastructure.security.kek_cipher import KekCipher, UnavailableKekCipher
from tests.app.application.services.test_evidence_signing_keyring import (
    MemoryKeyTable,
    _keyring,
)
from tests.app.integration_secret_support import MemorySecretStore, register, store_factory

OLD = "iOlx6peqAM_nipeiHyMeIfjaE4B9BdTIrH_ZAbssLvTuz_6F0WEutY1idTXcKHte"
NEW = "RzGUEP-7MXuzOhaUbwMvShNJ1zLLx_qdmDKrndPqXcEjg-eYQnz3RHyy2b2DEc0k"
PERSONAL = OwnerScope.personal("u1")


class MemoryLock:
    """The cluster-wide advisory lock: one holder; ``held_elsewhere`` is a peek."""

    def __init__(self) -> None:
        self.holder = asyncio.Lock()

    @asynccontextmanager
    async def hold(self):
        if self.holder.locked():
            yield False
            return
        async with self.holder:
            yield True

    async def held_elsewhere(self) -> bool:
        return self.holder.locked()


def _secrets(store: MemorySecretStore, cipher) -> IntegrationSecretService:
    if isinstance(cipher, KekCipher):
        register(store, cipher)
    return IntegrationSecretService(store_factory=store_factory(store), cipher=cipher)


async def _seed(store: MemorySecretStore, count: int) -> None:
    old = _secrets(store, KekCipher(kek=OLD, kek_id="k1", previous={}))
    for index in range(count):
        await old.store(scope=PERSONAL, kind="mcp_env", label=f"env.K{index}", plaintext="v")


def _rotated_cipher() -> KekCipher:
    return KekCipher(kek=NEW, kek_id="k2", previous={"k1": OLD})


async def _rotation_setup(count: int = 5, *, with_keyring: bool = True):
    store = MemorySecretStore()
    await _seed(store, count)
    table = MemoryKeyTable()
    signing = None
    if with_keyring:
        await _keyring(table).ensure_active_key()  # active key under k1
        signing = _keyring(table, kek=NEW, kek_id="k2", previous={"k1": OLD})
    lock = MemoryLock()
    service = KekRotationService(
        integration_secrets=_secrets(store, _rotated_cipher()),
        signing_keys=signing,
        lock=lock,
    )
    return service, store, table, lock


def _code(error: AppException) -> str:
    return error.data["code"]


async def test_status_reports_rows_per_kek_id_then_rotation_completes_both_stores():
    service, store, table, _ = await _rotation_setup()

    usage = await service.usage()
    assert usage.current_kek_id == "k2"
    assert usage.readable_kek_ids == ("k1", "k2")
    assert dict(usage.integration_secrets) == {"k1": 5}
    assert dict(usage.signing_keys) == {"k1": 1}
    assert usage.remaining_by_kek_id == {"k1": 6}
    assert (usage.complete, usage.running) == (False, False)

    outcome = await service.rotate(confirm_kek_id="k2", batch_size=2)
    assert outcome.integration_secrets_rotated == 5
    assert outcome.signing_keys_reencrypted == 1
    assert outcome.complete
    assert outcome.usage.remaining_by_kek_id == {}
    assert all(row.kek_id == "k2" for row in store.rows.values())
    assert [row["kek_id"] for row in table.active_rows()] == ["k2"]

    # Idempotent: a second call finds nothing to do.
    again = await service.rotate(confirm_kek_id="k2")
    assert (again.integration_secrets_rotated, again.signing_keys_reencrypted) == (0, 0)
    assert again.complete


async def test_wrong_confirmation_is_refused_before_anything_is_read():
    service, store, table, _ = await _rotation_setup()
    with pytest.raises(AppException) as refused:
        await service.rotate(confirm_kek_id="k1")
    assert refused.value.status_code == 400
    assert _code(refused.value) == "KEK_ROTATION_CONFIRMATION_MISMATCH"
    assert all(row.kek_id == "k1" for row in store.rows.values())
    assert [row["kek_id"] for row in table.active_rows()] == ["k1"]


async def test_concurrent_invocations_run_one_rotator_the_other_is_refused():
    service, store, _, _ = await _rotation_setup(20)
    started = asyncio.Event()
    release = asyncio.Event()
    original = store.list_for_rotation

    async def slow_listing(**kwargs):
        started.set()
        await release.wait()
        return await original(**kwargs)

    store.list_for_rotation = slow_listing
    first = asyncio.create_task(service.rotate(confirm_kek_id="k2", batch_size=5))
    await started.wait()

    # While the first runs: status says running, a second rotator is refused.
    assert (await service.usage()).running is True
    with pytest.raises(AppException) as refused:
        await service.rotate(confirm_kek_id="k2")
    assert refused.value.status_code == 409
    assert _code(refused.value) == "KEK_ROTATION_IN_PROGRESS"

    release.set()
    outcome = await first
    assert outcome.integration_secrets_rotated == 20
    assert outcome.complete
    assert (await service.usage()).running is False


async def test_partial_failure_resumes_and_max_rows_bounds_one_call():
    service, store, _, lock = await _rotation_setup(7, with_keyring=False)

    store.fail_after_updates = 3
    with pytest.raises(RuntimeError, match="connection lost"):
        await service.rotate(confirm_kek_id="k2", batch_size=3)
    # The committed batch stays rotated and the lock is released.
    assert sum(row.kek_id == "k2" for row in store.rows.values()) == 3
    assert not lock.holder.locked()
    assert (await service.usage()).remaining_by_kek_id == {"k1": 4}

    store.fail_after_updates = None
    partial = await service.rotate(confirm_kek_id="k2", batch_size=3, max_rows=2)
    assert partial.integration_secrets_rotated == 2
    assert not partial.complete
    assert partial.usage.remaining_by_kek_id == {"k1": 2}

    done = await service.rotate(confirm_kek_id="k2", batch_size=3)
    assert done.integration_secrets_rotated == 2
    assert done.complete


async def test_rows_under_an_unconfigured_kek_keep_the_rotation_incomplete():
    store = MemorySecretStore()
    lost = _secrets(store, KekCipher(kek=OLD, kek_id="lost", previous={}))
    await lost.store(scope=PERSONAL, kind="mcp_env", label="env.K", plaintext="v")
    service = KekRotationService(
        integration_secrets=_secrets(store, KekCipher(kek=NEW, kek_id="k2", previous={})),
        signing_keys=None,
        lock=MemoryLock(),
    )
    outcome = await service.rotate(confirm_kek_id="k2")
    assert (outcome.integration_secrets_unreadable, outcome.complete) == (1, False)
    assert outcome.usage.unconfigured_kek_ids == ("lost",)


async def test_rows_locked_by_another_transaction_are_not_reported_done():
    # Task 18 deferred minor: skip_locked rows used to make a run report complete.
    service, store, _, _ = await _rotation_setup(3, with_keyring=False)
    original = store.list_for_rotation

    async def skipping_one(**kwargs):
        rows = await original(**kwargs)
        return rows[1:] if kwargs["after"] is None else rows

    store.list_for_rotation = skipping_one
    outcome = await service.rotate(confirm_kek_id="k2")
    assert outcome.integration_secrets_rotated == 2
    assert not outcome.complete
    assert outcome.usage.remaining_by_kek_id == {"k1": 1}


async def test_no_kek_configured_is_a_typed_refusal():
    service = KekRotationService(
        integration_secrets=IntegrationSecretService(
            store_factory=store_factory(MemorySecretStore()), cipher=UnavailableKekCipher()
        ),
        signing_keys=None,
        lock=MemoryLock(),
    )
    for call in (service.usage(), service.rotate(confirm_kek_id="k2")):
        with pytest.raises(AppException) as refused:
            await call
        assert _code(refused.value) == "KEK_NOT_CONFIGURED"


async def test_relabelled_kek_is_refused_without_material():
    store = MemorySecretStore()
    await _seed(store, 1)
    relabelled = KekCipher(kek=NEW, kek_id="k1", previous={})
    service = KekRotationService(
        integration_secrets=IntegrationSecretService(
            store_factory=store_factory(store), cipher=relabelled
        ),
        signing_keys=None,
        lock=MemoryLock(),
    )
    with pytest.raises(AppException) as refused:
        await service.rotate(confirm_kek_id="k1")
    assert _code(refused.value) == "KEK_KEY_MISMATCH"
    assert NEW not in str(refused.value)
    assert OLD not in str(refused.value)


async def test_signing_key_reencryption_needs_a_system_scope():
    table = MemoryKeyTable()
    await _keyring(table).ensure_active_key()
    keyring = _keyring(table, kek=NEW, kek_id="k2", previous={"k1": OLD})
    with pytest.raises(ForbiddenError):
        await keyring.reencrypt_under_current_kek()
    with authorization_scope(AuthorizationContext.system("test")):
        assert await keyring.reencrypt_under_current_kek() == 1
        assert await keyring.reencrypt_under_current_kek() == 0
    assert await keyring.kek_usage() == {"k2": 1}
