"""沙箱驱动暴露给 api 的 VNC/CDP 地址必须指向沙箱 :8080 上受 token 保护的反代。

此前驱动返回 ws://<ip>:5901 与 http://<ip>:9222（websockify/socat 直连，不校验任何
鉴权头），导致 vnc_headers 形同虚设、沙箱网络内任何容器都能接管浏览器。
"""

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.domain.runtime_policy import SandboxOperationsPolicy
from app.infrastructure.external.sandbox.docker_sandbox import DockerSandbox
from app.infrastructure.external.sandbox.kubernetes_sandbox import KubernetesSandbox
from app.infrastructure.external.sandbox.settings import (
    SandboxDeployment,
    SandboxEffectiveSettings,
    SandboxHostAccess,
)


def _settings(driver: str) -> SandboxEffectiveSettings:
    return SandboxEffectiveSettings(
        deployment=SandboxDeployment(
            driver=driver,
            address=None,
            image="sandbox:test",
            name_prefix="opencitadel-sandbox",
            network="isolated",
            chrome_args="",
            https_proxy=None,
            http_proxy=None,
            no_proxy=None,
            k8s_namespace="default",
            k8s_pod_label="app=opencitadel-sandbox",
        ),
        operations_revision_id=uuid4(),
        policy=SandboxOperationsPolicy(admission_settle_seconds=0),
    )


def _host() -> SandboxHostAccess:
    return SandboxHostAccess(
        environment="production",
        broker_url="http://sandbox-broker:8090",
        broker_token="b" * 32,
        redis_host="redis",
        redis_port=6379,
        redis_db=0,
        redis_password=None,
    )


def _quota() -> SimpleNamespace:
    return SimpleNamespace(acquire=AsyncMock(return_value=True), release=AsyncMock())


@pytest.fixture(params=["docker", "kubernetes"])
def sandbox(request):
    if request.param == "docker":
        return DockerSandbox(
            settings=_settings("docker"),
            host=_host(),
            quota=_quota(),
            ip="172.18.0.5",
            container_name="opencitadel-sandbox-abc",
            access_token="tok-123",
        )
    return KubernetesSandbox(
        settings=_settings("kubernetes"),
        host=_host(),
        quota=_quota(),
        ip="172.18.0.5",
        pod_name="opencitadel-sandbox-abc",
        access_token="tok-123",
    )


def test_vnc_url_targets_authenticated_proxy_on_8080(sandbox) -> None:
    assert sandbox.vnc_url == "ws://172.18.0.5:8080/vnc"


def test_cdp_url_targets_authenticated_proxy_on_8080(sandbox) -> None:
    assert sandbox.cdp_url == "http://172.18.0.5:8080/cdp"


def test_vnc_headers_carry_bearer_token(sandbox) -> None:
    assert sandbox.vnc_headers == {"Authorization": "Bearer tok-123"}


@pytest.mark.asyncio
async def test_browser_connects_through_proxy_with_bearer_header(sandbox) -> None:
    browser = await sandbox.get_browser()
    assert browser.cdp_url == "http://172.18.0.5:8080/cdp"
    assert browser.cdp_headers == {"Authorization": "Bearer tok-123"}


def test_kubernetes_pod_exposes_only_8080(monkeypatch) -> None:
    """Pod 容器端口只声明 8080：5901/9222 已不再监听容器网络。"""
    created: list = []

    class _Client:
        def __getattr__(self, name: str):
            del name
            return lambda **kwargs: SimpleNamespace(**kwargs)

    kubernetes = ModuleType("kubernetes")
    kubernetes.client = _Client()
    monkeypatch.setitem(sys.modules, "kubernetes", kubernetes)

    class _FakeCoreV1Api:
        def create_namespaced_pod(self, namespace, body):
            created.append(body)

        def read_namespaced_pod(self, name, namespace):
            return SimpleNamespace(status=SimpleNamespace(phase="Running", pod_ip="10.0.0.8"))

    monkeypatch.setattr(KubernetesSandbox, "_api", classmethod(lambda cls: _FakeCoreV1Api()))
    ip = KubernetesSandbox._create_pod_sync(
        _settings("kubernetes"), "opencitadel-sandbox-abc", "tok"
    )
    assert ip == "10.0.0.8"

    assert len(created) == 1
    ports = [p.container_port for p in created[0].spec.containers[0].ports]
    assert ports == [8080]
