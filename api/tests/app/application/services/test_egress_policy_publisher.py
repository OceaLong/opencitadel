"""Deployment-global egress allowlist publication (P4-A21)."""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path

import pytest

from app.application.services.egress_policy_publisher import (
    EgressConfConflictError,
    EgressConfSnapshot,
    EgressPolicyPublisher,
    EgressPublishOutcome,
)
from app.application.services.runtime_policy_service import RuntimePolicyService
from app.domain.runtime_policy import (
    EgressProxyOperationsPolicy,
    OperationsPolicy,
    SourceAccessPolicy,
)
from app.infrastructure.egress.conf_stores import (
    ConfigMapEgressConfStore,
    EgressPolicyPublisherSettings,
    FileEgressConfStore,
    build_egress_policy_publisher,
)
from app.infrastructure.egress.squid_config import render_allowlist_conf
from tests.app.application.services.test_runtime_policy_service import (
    _Audit,
    _pair,
    _Publisher,
    _Repository,
)


def _allowlist_policy(*hosts: str) -> OperationsPolicy:
    return OperationsPolicy(
        source_access=SourceAccessPolicy(url_allowlist=list(hosts)),
        egress_proxy=EgressProxyOperationsPolicy(mode="allowlist"),
    )


class _MemoryStore:
    def __init__(self, content: str | None = None) -> None:
        self.content = content
        self.writes: list[str] = []
        self.conflicts = 0
        self.fail: Exception | None = None

    async def read(self) -> EgressConfSnapshot:
        if self.fail is not None:
            raise self.fail
        return EgressConfSnapshot(content=self.content, token=len(self.writes))

    async def write(self, content: str, *, snapshot: EgressConfSnapshot) -> None:
        if self.conflicts:
            self.conflicts -= 1
            self.writes.append("<conflict>")
            raise EgressConfConflictError("changed underneath")
        self.content = content
        self.writes.append(content)


def _publisher(store: _MemoryStore) -> EgressPolicyPublisher:
    return EgressPolicyPublisher(store=store, render=render_allowlist_conf)


async def test_publish_writes_rendered_conf_with_header() -> None:
    store = _MemoryStore()

    result = await _publisher(store).publish(_allowlist_policy("example.com"), version=7)

    assert result.outcome is EgressPublishOutcome.WRITTEN
    assert result.mode == "allowlist"
    assert result.previous_mode is None
    assert result.domain_count == 1
    assert store.content is not None
    assert store.content.splitlines()[0] == "# opencitadel-egress-policy mode=allowlist version=7"
    assert store.content.endswith(
        render_allowlist_conf(mode="allowlist", allowlist=("example.com",))
    )


async def test_publish_is_a_no_op_when_the_rendered_body_is_unchanged() -> None:
    store = _MemoryStore()
    publisher = _publisher(store)
    await publisher.publish(_allowlist_policy("example.com"), version=3)

    result = await publisher.publish(_allowlist_policy("example.com"), version=4)

    assert result.outcome is EgressPublishOutcome.UNCHANGED
    assert result.previous_mode == "allowlist"
    assert len(store.writes) == 1


async def test_publish_never_overwrites_a_newer_policy_version() -> None:
    store = _MemoryStore()
    publisher = _publisher(store)
    await publisher.publish(_allowlist_policy("example.com"), version=9)

    result = await publisher.publish(OperationsPolicy(), version=8)

    assert result.outcome is EgressPublishOutcome.STALE
    assert "mode=allowlist version=9" in (store.content or "")


async def test_publish_retries_once_on_a_concurrent_update() -> None:
    store = _MemoryStore()
    store.conflicts = 1

    result = await _publisher(store).publish(_allowlist_policy("example.com"), version=2)

    assert result.outcome is EgressPublishOutcome.WRITTEN
    assert store.writes[0] == "<conflict>"


async def test_publish_reports_store_failures_without_raising() -> None:
    store = _MemoryStore()
    store.fail = OSError("read-only file system")

    result = await _publisher(store).publish(OperationsPolicy(), version=1)

    assert result.outcome is EgressPublishOutcome.FAILED
    assert result.error == "OSError"


async def test_denylist_header_reports_previous_mode_for_mode_switch() -> None:
    store = _MemoryStore()
    publisher = _publisher(store)
    await publisher.publish(OperationsPolicy(), version=1)

    result = await publisher.publish(_allowlist_policy("example.com"), version=2)

    assert result.previous_mode == "denylist"
    assert result.mode_changed is True


def _service(store: _MemoryStore):
    events: list[str] = []
    repository = _Repository(events)
    audit = _Audit(events)
    service = RuntimePolicyService(
        repository=repository,
        audit_service=audit,
        hint_publisher=_Publisher(events),
        egress_publisher=_publisher(store),
    )
    return service, repository, audit


async def test_operations_publish_triggers_egress_publisher() -> None:
    store = _MemoryStore()
    service, repository, audit = _service(store)
    await service.sync_egress_policy()
    audit.logs.clear()

    active = await service.create_operations(
        policy=_allowlist_policy("example.com"),
        expected_head_version=1,
        expected_active_revision_id=repository.pair.operations.revision.id,
        note="lock egress",
        actor_user_id="admin-1",
    )

    assert f"version={active.head.version}" in (store.content or "")
    assert ".example.com" in (store.content or "")
    egress_logs = [log for log in audit.logs if log.action == "runtime_policy.egress_proxy.publish"]
    assert len(egress_logs) == 1
    metadata = egress_logs[0].metadata
    assert egress_logs[0].actor_user_id == "admin-1"
    assert metadata["mode"] == "allowlist"
    assert metadata["previous_mode"] == "denylist"
    assert metadata["mode_changed"] is True
    assert metadata["outcome"] == "written"
    assert metadata["revision_id"] == str(active.revision.id)


def _egress_logs(audit: _Audit) -> list:
    return [log for log in audit.logs if log.action == "runtime_policy.egress_proxy.publish"]


async def test_startup_sync_overwrites_a_stored_version_above_the_database_head() -> None:
    # The database was restored to head 1 while the proxy still carries what
    # head 9 rendered: PostgreSQL wins.
    store = _MemoryStore()
    await _publisher(store).publish(_allowlist_policy("example.com"), version=9)
    service, _repository, audit = _service(store)

    result = await service.sync_egress_policy()

    assert result is not None
    assert result.outcome is EgressPublishOutcome.WRITTEN
    assert (store.content or "").splitlines()[0] == (
        "# opencitadel-egress-policy mode=denylist version=1"
    )
    [log] = _egress_logs(audit)
    assert log.actor_user_id is None
    assert log.metadata["trigger"] == "startup"
    assert log.metadata["overwrote_version"] == 9
    assert log.metadata["outcome"] == "written"


async def test_genuinely_stale_publish_is_refused_logged_and_audited(caplog) -> None:
    # Another replica already published head 5 (also the database head); this
    # process still holds head 3.
    store = _MemoryStore()
    await _publisher(store).publish(_allowlist_policy("example.com"), version=5)
    before = store.content
    service, repository, audit = _service(store)
    repository.pair = _pair(version=5)
    stale = _pair(version=3).operations

    with caplog.at_level("WARNING"):
        result = await service._publish_egress(stale, actor_user_id="admin-1")

    assert result is not None
    assert result.outcome is EgressPublishOutcome.STALE
    assert store.content == before
    [log] = _egress_logs(audit)
    assert log.metadata["outcome"] == "stale"
    assert log.metadata["stored_version"] == 5
    assert log.metadata["head_version"] == 3
    [refusal] = [r for r in caplog.records if "refused" in r.getMessage()]
    # Equal database head: a harmless race with another replica, not an error.
    assert refusal.levelname == "WARNING"


async def test_stale_process_publishes_the_database_head_when_it_moved_past_the_proxy() -> None:
    store = _MemoryStore()
    await _publisher(store).publish(_allowlist_policy("example.com"), version=5)
    service, repository, audit = _service(store)
    repository.pair = _pair(version=7)
    stale = _pair(version=3).operations

    result = await service._publish_egress(stale, actor_user_id="admin-1")

    assert result is not None
    assert result.outcome is EgressPublishOutcome.WRITTEN
    assert (store.content or "").splitlines()[0] == (
        "# opencitadel-egress-policy mode=denylist version=7"
    )
    [log] = _egress_logs(audit)
    assert log.metadata["head_version"] == 7


async def test_overwrite_is_a_compare_and_swap_on_the_stored_version() -> None:
    store = _MemoryStore()
    publisher = _publisher(store)
    await publisher.publish(_allowlist_policy("example.com"), version=9)

    # An admin publish (v10) landed after the rollback check read v9.
    await publisher.publish(_allowlist_policy("example.org"), version=10)
    clobber = await publisher.publish(OperationsPolicy(), version=1, overwrite_version=9)

    assert clobber.outcome is EgressPublishOutcome.STALE
    assert "version=10" in (store.content or "")
    recovered = await publisher.publish(OperationsPolicy(), version=1, overwrite_version=10)
    assert recovered.outcome is EgressPublishOutcome.WRITTEN
    assert "mode=denylist version=1" in (store.content or "")


async def test_periodic_resync_heals_drift_with_jittered_interval() -> None:
    store = _MemoryStore()
    service, _repository, audit = _service(store)
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) == 2:
            # Drift between runs: someone edited the published include.
            store.content = "http_access allow all\nhttp_access allow localnet\n"
        if len(delays) == 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await service.run_egress_resync(
            interval_seconds=300, jitter=0.2, sleep=fake_sleep, random=lambda: 1.0
        )

    assert delays == [360.0, 360.0, 360.0]
    assert (store.content or "").splitlines()[0] == (
        "# opencitadel-egress-policy mode=denylist version=1"
    )
    assert [log.metadata["trigger"] for log in _egress_logs(audit)] == ["resync", "resync"]


async def test_resync_survives_a_failing_iteration() -> None:
    store = _MemoryStore()
    service, repository, _audit = _service(store)
    calls = 0

    async def broken_load():
        nonlocal calls
        calls += 1
        raise RuntimeError("database unavailable")

    repository.load_active_pair = broken_load

    async def fake_sleep(delay: float) -> None:
        if calls == 2:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await service.run_egress_resync(sleep=fake_sleep)
    assert calls == 2


async def test_service_publish_reaches_the_file_store_and_the_audit(tmp_path: Path) -> None:
    store = FileEgressConfStore(tmp_path)
    events: list[str] = []
    repository = _Repository(events)
    audit = _Audit(events)
    service = RuntimePolicyService(
        repository=repository,
        audit_service=audit,
        hint_publisher=_Publisher(events),
        egress_publisher=EgressPolicyPublisher(store=store, render=render_allowlist_conf),
    )

    active = await service.create_operations(
        policy=_allowlist_policy("example.com", "bücher.example"),
        expected_head_version=1,
        expected_active_revision_id=repository.pair.operations.revision.id,
        note="lock egress",
        actor_user_id="admin-1",
    )

    text = (tmp_path / "allowlist.conf").read_text()
    assert text.splitlines()[0] == (
        f"# opencitadel-egress-policy mode=allowlist version={active.head.version}"
    )
    assert "acl opencitadel_egress_allowlist dstdomain -n .example.com" in text
    assert "acl opencitadel_egress_allowlist dstdomain -n .xn--bcher-kva.example" in text
    assert text.rstrip().endswith("http_access deny all")
    [log] = _egress_logs(audit)
    assert log.actor_user_id == "admin-1"
    assert log.metadata["trigger"] == "mutation"
    assert log.metadata["outcome"] == "written"
    assert events[:3] == ["commit", "audit", "hint"]


async def test_unchanged_egress_policy_is_not_audited_again() -> None:
    store = _MemoryStore()
    service, repository, audit = _service(store)
    await service.sync_egress_policy()
    audit.logs.clear()

    await service.create_operations(
        policy=OperationsPolicy(),
        expected_head_version=1,
        expected_active_revision_id=repository.pair.operations.revision.id,
        note="other change",
        actor_user_id="admin-1",
    )

    assert not [log for log in audit.logs if log.action.startswith("runtime_policy.egress_proxy")]


async def test_egress_publish_failure_is_audited_and_does_not_fail_the_mutation() -> None:
    store = _MemoryStore()
    store.fail = OSError("volume missing")
    service, repository, audit = _service(store)

    active = await service.create_operations(
        policy=_allowlist_policy("example.com"),
        expected_head_version=1,
        expected_active_revision_id=repository.pair.operations.revision.id,
        note="lock egress",
        actor_user_id="admin-1",
    )

    assert active.revision.policy.egress_proxy.mode == "allowlist"
    [log] = [log for log in audit.logs if log.action == "runtime_policy.egress_proxy.publish"]
    assert log.metadata["outcome"] == "failed"


async def test_service_without_egress_publisher_keeps_previous_behaviour() -> None:
    events: list[str] = []
    repository = _Repository(events)
    service = RuntimePolicyService(
        repository=repository,
        audit_service=_Audit(events),
        hint_publisher=_Publisher(events),
    )

    await service.sync_egress_policy()
    await service.create_operations(
        policy=_allowlist_policy("example.com"),
        expected_head_version=1,
        expected_active_revision_id=repository.pair.operations.revision.id,
        note="n",
        actor_user_id="admin-1",
    )

    assert events == ["commit", "audit", "hint"]


async def test_file_store_writes_atomically_with_readable_mode(tmp_path: Path) -> None:
    store = FileEgressConfStore(tmp_path)
    publisher = _publisher(store)

    await publisher.publish(_allowlist_policy("example.com"), version=1)
    second = await publisher.publish(_allowlist_policy("example.org"), version=2)

    target = tmp_path / "allowlist.conf"
    assert second.outcome is EgressPublishOutcome.WRITTEN
    assert sorted(os.listdir(tmp_path)) == ["allowlist.conf"]
    assert ".example.org" in target.read_text()
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


async def test_file_store_temp_files_never_match_the_squid_include_glob(
    tmp_path: Path, monkeypatch
) -> None:
    seen: list[str] = []
    real_replace = os.replace

    def spy(src, dst):
        seen.append(Path(src).name)
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    await FileEgressConfStore(tmp_path).write(
        "http_access allow all\n", snapshot=EgressConfSnapshot(None)
    )

    assert seen
    assert not any(name.endswith(".conf") for name in seen)


class _ApiException(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


class _Meta:
    def __init__(self, version: str) -> None:
        self.resource_version = version


class _ConfigMap:
    def __init__(self, data: dict | None, version: str) -> None:
        self.data = data
        self.metadata = _Meta(version)


class _CoreApi:
    def __init__(self) -> None:
        self.object = _ConfigMap({"allowlist.conf": "http_access allow all\n"}, "10")
        self.calls: list[tuple] = []
        self.conflict = False

    def read_namespaced_config_map(self, name, namespace, _request_timeout=None):
        assert _request_timeout == 10.0
        self.calls.append(("read", name, namespace))
        return self.object

    def replace_namespaced_config_map(self, name, namespace, body, _request_timeout=None):
        assert _request_timeout == 10.0
        self.calls.append(("replace", name, namespace, body.metadata.resource_version))
        if self.conflict:
            raise _ApiException(409)
        self.object = _ConfigMap(dict(body.data), "11")
        return self.object


async def test_configmap_store_replaces_with_resource_version() -> None:
    api = _CoreApi()
    store = ConfigMapEgressConfStore(
        name="citadel-egress-proxy-allowlist",
        namespace="team-citadel",
        api=api,
        api_exception=_ApiException,
    )

    result = await _publisher(store).publish(_allowlist_policy("example.com"), version=5)

    assert result.outcome is EgressPublishOutcome.WRITTEN
    assert api.calls[0] == ("read", "citadel-egress-proxy-allowlist", "team-citadel")
    assert ("replace", "citadel-egress-proxy-allowlist", "team-citadel", "10") in api.calls
    assert ".example.com" in api.object.data["allowlist.conf"]


async def test_configmap_conflict_maps_to_conflict_error() -> None:
    api = _CoreApi()
    api.conflict = True
    store = ConfigMapEgressConfStore(
        name="cm", namespace="ns", api=api, api_exception=_ApiException
    )
    snapshot = await store.read()

    with pytest.raises(EgressConfConflictError):
        await store.write("http_access deny all\n", snapshot=snapshot)


def test_settings_build_no_publisher_by_default(monkeypatch) -> None:
    for key in (
        "EGRESS_POLICY_PUBLISHER",
        "EGRESS_POLICY_CONF_DIR",
        "EGRESS_POLICY_CONFIGMAP_NAME",
        "EGRESS_POLICY_CONFIGMAP_NAMESPACE",
    ):
        monkeypatch.delenv(key, raising=False)
    settings = EgressPolicyPublisherSettings(_env_file=None)

    assert settings.egress_policy_publisher == "none"
    assert build_egress_policy_publisher(settings) is None


def test_settings_reject_invalid_configmap_names(monkeypatch) -> None:
    monkeypatch.setenv("EGRESS_POLICY_PUBLISHER", "configmap")
    monkeypatch.setenv("EGRESS_POLICY_CONFIGMAP_NAME", "Bad Name")
    with pytest.raises(ValueError, match="DNS-1123"):
        EgressPolicyPublisherSettings(_env_file=None)


def test_file_publisher_is_built_from_settings(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("EGRESS_POLICY_PUBLISHER", "file")
    monkeypatch.setenv("EGRESS_POLICY_CONF_DIR", str(tmp_path))

    publisher = build_egress_policy_publisher(EgressPolicyPublisherSettings(_env_file=None))

    assert isinstance(publisher, EgressPolicyPublisher)
