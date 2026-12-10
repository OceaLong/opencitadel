"""runtimeClassName passthrough and RuntimeClass admission diagnostics (P4-A19)."""

import asyncio
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.domain.external.sandbox_fault import SandboxFault
from app.domain.runtime_policy import OperationsPolicy, SandboxOperationsPolicy
from app.domain.runtime_policy.canonical import canonical_policy_payload
from app.infrastructure.external.sandbox.admission import SandboxAdmissionError
from app.infrastructure.external.sandbox.kubernetes_sandbox import KubernetesSandbox
from app.infrastructure.external.sandbox.settings import (
    SandboxDeployment,
    SandboxEffectiveSettings,
    SandboxHostAccess,
)


def _settings(**policy) -> SandboxEffectiveSettings:
    return SandboxEffectiveSettings(
        deployment=SandboxDeployment(
            driver="kubernetes",
            address=None,
            image="sandbox:test",
            name_prefix="opencitadel-sandbox",
            network=None,
            chrome_args="",
            https_proxy=None,
            http_proxy=None,
            no_proxy=None,
            k8s_namespace="sandbox-system",
            k8s_pod_label="app=opencitadel-sandbox",
        ),
        operations_revision_id=uuid4(),
        policy=SandboxOperationsPolicy(admission_settle_seconds=0, **policy),
    )


def _host() -> SandboxHostAccess:
    return SandboxHostAccess(
        environment="production",
        broker_url=None,
        broker_token=None,
        redis_host="redis",
        redis_port=6379,
        redis_db=0,
        redis_password=None,
    )


class _ApiException(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


class _FakeNodeApi:
    """Fake ``NodeV1Api`` holding the cluster's RuntimeClass objects."""

    def __init__(self, existing=(), *, status_on_read: int | None = None) -> None:
        self.existing = set(existing)
        self.status_on_read = status_on_read
        self.reads: list[str] = []

    def read_runtime_class(self, name: str):
        self.reads.append(name)
        if self.status_on_read is not None:
            raise _ApiException(self.status_on_read)
        if name not in self.existing:
            raise _ApiException(404)
        return SimpleNamespace(metadata=SimpleNamespace(name=name), handler="runsc")


@pytest.fixture
def fake_node_api(monkeypatch):
    api = _FakeNodeApi(existing={"kata"})
    monkeypatch.setattr(KubernetesSandbox, "_node_api", classmethod(lambda cls: api))
    return api


@pytest.fixture
def fake_kubernetes_client(monkeypatch):
    class _Client:
        def __getattr__(self, name: str):
            del name
            return lambda **kwargs: SimpleNamespace(**kwargs)

    module = ModuleType("kubernetes")
    module.client = _Client()
    monkeypatch.setitem(sys.modules, "kubernetes", module)


# --- policy validation -------------------------------------------------------


def test_runtime_policy_defaults_keep_the_default_runtime() -> None:
    policy = SandboxOperationsPolicy()
    assert policy.runtime_class_name == ""
    assert policy.runtime_class_user_namespaces is False
    assert policy.chromium_sandbox == "auto"


@pytest.mark.parametrize("name", ["gvisor", "kata", "kata-qemu", "runsc.v1", "a", "a" * 253])
def test_runtime_class_name_accepts_dns1123_subdomains(name) -> None:
    assert SandboxOperationsPolicy(runtime_class_name=name).runtime_class_name == name


@pytest.mark.parametrize(
    "name",
    ["gVisor", "-gvisor", "gvisor-", ".gvisor", "gvisor.", "g_visor", "a..b", "a" * 254, " gv"],
)
def test_runtime_class_name_rejects_non_dns1123_values(name) -> None:
    with pytest.raises(ValidationError):
        SandboxOperationsPolicy(runtime_class_name=name)


def test_chromium_sandbox_mode_is_a_closed_set() -> None:
    with pytest.raises(ValidationError):
        SandboxOperationsPolicy(chromium_sandbox="on")


def test_new_fields_at_default_do_not_change_stored_digests() -> None:
    sandbox = canonical_policy_payload(OperationsPolicy())["sandbox"]
    assert "runtime_class_name" not in sandbox
    assert "runtime_class_user_namespaces" not in sandbox
    assert "chromium_sandbox" not in sandbox
    changed = canonical_policy_payload(
        OperationsPolicy(sandbox=SandboxOperationsPolicy(runtime_class_name="gvisor"))
    )["sandbox"]
    assert changed["runtime_class_name"] == "gvisor"


# --- preflight ---------------------------------------------------------------


def test_missing_runtime_class_fails_admission_with_diagnostic(fake_node_api) -> None:
    with pytest.raises(SandboxAdmissionError) as raised:
        KubernetesSandbox.preflight_runtime_class("gvisor")

    error = raised.value
    assert isinstance(error, SandboxFault)
    assert error.code == "RUNTIME_CLASS_MISSING"
    assert error.subject == "gvisor"
    assert "gvisor" in error.diagnostic
    assert "kubectl get runtimeclass" in error.diagnostic
    assert fake_node_api.reads == ["gvisor"]


def test_existing_runtime_class_passes_preflight(fake_node_api) -> None:
    assert KubernetesSandbox.preflight_runtime_class("kata") is None
    assert fake_node_api.reads == ["kata"]


def test_empty_runtime_class_skips_the_api(fake_node_api) -> None:
    KubernetesSandbox.preflight_runtime_class("")
    assert fake_node_api.reads == []


def test_forbidden_runtime_class_read_is_a_typed_rbac_diagnostic(monkeypatch) -> None:
    api = _FakeNodeApi(status_on_read=403)
    monkeypatch.setattr(KubernetesSandbox, "_node_api", classmethod(lambda cls: api))

    with pytest.raises(SandboxAdmissionError) as raised:
        KubernetesSandbox.preflight_runtime_class("gvisor")

    assert raised.value.code == "RUNTIME_CLASS_UNVERIFIABLE"
    assert "runtimeclasses" in raised.value.diagnostic
    assert "sandbox.runtimeClassName" in raised.value.diagnostic


@pytest.mark.parametrize("status", [429, 500, 503])
def test_other_api_statuses_are_typed_runtime_errors(monkeypatch, status) -> None:
    api = _FakeNodeApi(status_on_read=status)
    monkeypatch.setattr(KubernetesSandbox, "_node_api", classmethod(lambda cls: api))

    with pytest.raises(SandboxAdmissionError) as raised:
        KubernetesSandbox.preflight_runtime_class("gvisor")

    error = raised.value
    # A RuntimeError: the warm pool's error handling never lets it escape.
    assert isinstance(error, RuntimeError)
    assert error.code == "RUNTIME_CLASS_PREFLIGHT_UNAVAILABLE"
    assert f"HTTP {status}" in error.diagnostic
    assert isinstance(error.__cause__, _ApiException)


def test_urllib3_transport_error_is_a_typed_runtime_error(monkeypatch) -> None:
    from urllib3.exceptions import MaxRetryError, NewConnectionError

    class _Api:
        def read_runtime_class(self, name):
            raise MaxRetryError(
                None,
                "/apis/node.k8s.io/v1/runtimeclasses/gvisor",
                NewConnectionError(None, "refused"),
            )

    monkeypatch.setattr(KubernetesSandbox, "_node_api", classmethod(lambda cls: _Api()))

    with pytest.raises(SandboxAdmissionError) as raised:
        KubernetesSandbox.preflight_runtime_class("gvisor")

    assert raised.value.code == "RUNTIME_CLASS_PREFLIGHT_UNAVAILABLE"
    assert "MaxRetryError" in raised.value.diagnostic
    assert "/apis/" not in raised.value.diagnostic


@pytest.mark.asyncio
async def test_transient_preflight_error_backs_off_the_warm_pool(monkeypatch) -> None:
    from app.infrastructure.external.sandbox import sandbox_pool
    from app.infrastructure.external.sandbox.sandbox_pool import SandboxPool

    api = _FakeNodeApi(status_on_read=500)
    monkeypatch.setattr(KubernetesSandbox, "_node_api", classmethod(lambda cls: api))
    settings = _settings(runtime_class_name="gvisor")
    quota = SimpleNamespace(acquire=AsyncMock(return_value=True), release=AsyncMock())

    class _Factory:
        async def current_settings(self, *, require_fresh):
            return settings

        async def create_unpooled(self, settings, *, max_retries=None):
            return await KubernetesSandbox.create_and_warm(settings, _host(), quota)

    stopping = asyncio.Event()
    waits: list[float] = []

    async def record_wait(_stopping, seconds):
        waits.append(seconds)
        if len(waits) == 3:
            stopping.set()

    monkeypatch.setattr(sandbox_pool, "_wait_or_stop", record_wait)
    pool = SandboxPool(factory=_Factory(), activity_store=AsyncMock())

    # The CRITICAL supervisor task keeps running and backs off; it never raises.
    await asyncio.wait_for(pool.run(stopping), timeout=2)

    assert waits == [1.0, 2.0, 4.0]
    quota.acquire.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_runtime_class_rejects_before_quota_or_pod(monkeypatch, fake_node_api):
    quota = SimpleNamespace(acquire=AsyncMock(return_value=True), release=AsyncMock())
    create_pod = MagicMock(return_value="10.0.0.8")
    monkeypatch.setattr(
        KubernetesSandbox, "_create_pod_sync", classmethod(lambda cls, *a: create_pod(*a))
    )

    with pytest.raises(SandboxAdmissionError) as raised:
        await KubernetesSandbox.create_and_warm(
            _settings(runtime_class_name="gvisor"), _host(), quota
        )

    assert raised.value.code == "RUNTIME_CLASS_MISSING"

    quota.acquire.assert_not_awaited()
    quota.release.assert_not_awaited()
    create_pod.assert_not_called()


@pytest.mark.asyncio
async def test_present_runtime_class_proceeds_to_create(monkeypatch, fake_node_api):
    quota = SimpleNamespace(acquire=AsyncMock(return_value=True), release=AsyncMock())
    monkeypatch.setattr(
        KubernetesSandbox, "_create_pod_sync", classmethod(lambda cls, *a: "10.0.0.8")
    )
    monkeypatch.setattr(KubernetesSandbox, "ensure_sandbox", AsyncMock())

    created = await KubernetesSandbox.create_and_warm(
        _settings(runtime_class_name="kata"), _host(), quota
    )

    assert created.id.startswith("opencitadel-sandbox-")
    assert fake_node_api.reads == ["kata"]


# --- pod spec ----------------------------------------------------------------


def _created_pod(monkeypatch, settings):
    api = SimpleNamespace(
        create_namespaced_pod=MagicMock(),
        read_namespaced_pod=MagicMock(
            return_value=SimpleNamespace(status=SimpleNamespace(phase="Running", pod_ip="10.0.0.9"))
        ),
        delete_namespaced_pod=MagicMock(),
    )
    monkeypatch.setattr(KubernetesSandbox, "_api", classmethod(lambda cls: api))
    assert KubernetesSandbox._create_pod_sync(settings, "opencitadel-sandbox-a1b2c3d4") == (
        "10.0.0.9"
    )
    return api.create_namespaced_pod.call_args.kwargs["body"]


def test_pod_spec_carries_runtime_class_name(monkeypatch, fake_kubernetes_client) -> None:
    pod = _created_pod(monkeypatch, _settings(runtime_class_name="gvisor"))
    assert pod.spec.runtime_class_name == "gvisor"


def test_pod_spec_without_runtime_class_uses_default_runtime(
    monkeypatch, fake_kubernetes_client
) -> None:
    pod = _created_pod(monkeypatch, _settings())
    assert pod.spec.runtime_class_name is None
