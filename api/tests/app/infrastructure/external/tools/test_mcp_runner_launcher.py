"""mcp-runner launcher: hardening parity with sandboxes, lifecycle, typed failures."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
from docker.errors import NotFound
from fastapi.testclient import TestClient

from app.application.ports.mcp_runner import (
    MCP_RUNNER_INVALID_CONFIG,
    MCP_RUNNER_LAUNCH_FAILED,
    MCP_RUNNER_LIMIT_REACHED,
    MCP_RUNNER_START_TIMEOUT,
    McpRunnerEndpoint,
    McpRunnerError,
)
from app.domain.models.integration_runtime import MCPServerRuntime, MCPTransport
from app.domain.models.scope import OwnerScope
from app.domain.runtime_policy import SandboxOperationsPolicy
from app.infrastructure.external.sandbox.broker import create_broker_app
from app.infrastructure.external.sandbox.kubernetes_sandbox import KubernetesSandbox
from app.infrastructure.external.sandbox.sandbox_container_policy import (
    SandboxContainerPolicy,
    build_docker_sandbox_config,
)
from app.infrastructure.external.sandbox.settings import (
    SandboxDeployment,
    SandboxEffectiveSettings,
)
from app.infrastructure.external.tools.mcp_runner_launcher import (
    RUNNER_LABEL,
    START_DEADLINE_ANNOTATION,
    BrokerRunnerDriver,
    KubernetesRunnerDriver,
    McpRunnerDeployment,
    McpRunnerPool,
    build_docker_runner_config,
    build_kubernetes_runner_objects,
    build_mcp_runner_launcher,
    build_runner_environment,
)
from core.config import DeploymentSettings

SECRET = "ghp_" + "x" * 36


def _deployment(**overrides) -> McpRunnerDeployment:
    values = {
        "driver": "docker",
        "image": "opencitadel-mcp-runner:test",
        "name_prefix": "opencitadel-mcp-runner",
        "network": "runner-net",
        "docker_runtime": None,
        "runtime_class_name": None,
        "namespace": "sandboxes",
        "http_proxy": "http://egress:3128",
        "https_proxy": "http://egress:3128",
        "no_proxy": "localhost",
        "memory_limit": "512m",
        "cpu_limit": 0.5,
        "pids_limit": 256,
        "idle_seconds": 600,
        "ready_timeout_seconds": 5,
    }
    values.update(overrides)
    return McpRunnerDeployment(**values)


def _server(*, env=None, scope=None, command="npx", server_id="srv-1") -> MCPServerRuntime:
    return MCPServerRuntime(
        id=server_id,
        name="github",
        transport=MCPTransport.STDIO,
        command=command,
        args=("-y", "@modelcontextprotocol/server-github"),
        env=env,
        credential_scope=scope,
    )


# ---- container specs -------------------------------------------------------


def test_docker_runner_has_sandbox_hardening():
    environment = build_runner_environment(
        _deployment(), _server(), {"GITHUB_TOKEN": SECRET}, "t" * 43
    )
    runner = build_docker_runner_config(_deployment(), "opencitadel-mcp-runner-0", environment)
    sandbox = build_docker_sandbox_config(
        SandboxDeployment(
            driver="docker",
            address=None,
            image="sandbox",
            name_prefix="opencitadel-sandbox",
            network="runner-net",
            chrome_args="",
            https_proxy=None,
            http_proxy=None,
            no_proxy=None,
            k8s_namespace="default",
            k8s_pod_label="app=x",
        ),
        SandboxContainerPolicy(ttl_minutes=10, memory_limit="1g", cpu_limit=1, pids_limit=256),
        "opencitadel-sandbox-0",
        operations_revision_id=uuid4(),
    )
    for key in ("read_only", "cap_drop", "security_opt", "init", "remove", "network"):
        assert runner[key] == sandbox[key], key
    assert runner["user"] == "10001:10001"
    assert all("nosuid" in options for options in runner["tmpfs"].values())
    assert runner["mem_limit"] == runner["memswap_limit"] == "512m"
    assert runner["pids_limit"] == 256
    assert runner["labels"][RUNNER_LABEL] == "true"
    # The secret is in the container env only, never in a label.
    assert runner["environment"]["GITHUB_TOKEN"] == SECRET
    assert SECRET not in str(runner["labels"])
    # Egress goes through the proxy, like sandboxes.
    assert runner["environment"]["HTTPS_PROXY"] == "http://egress:3128"
    assert runner["environment"]["https_proxy"] == "http://egress:3128"


def test_docker_runner_runtime_passthrough():
    config = build_docker_runner_config(_deployment(docker_runtime="runsc"), "n", {})
    assert config["runtime"] == "runsc"
    assert "runtime" not in build_docker_runner_config(_deployment(), "n", {})


def _sandbox_pod_spec() -> dict:
    k8s = pytest.importorskip("kubernetes.client")
    api = MagicMock()
    api.read_namespaced_pod.return_value = SimpleNamespace(
        status=SimpleNamespace(phase="Running", pod_ip="10.0.0.9")
    )
    deployment = SandboxDeployment(
        driver="kubernetes",
        address=None,
        image="sandbox",
        name_prefix="opencitadel-sandbox",
        network=None,
        chrome_args="",
        https_proxy=None,
        http_proxy=None,
        no_proxy=None,
        k8s_namespace="sandboxes",
        k8s_pod_label="app=opencitadel-sandbox",
    )
    settings = SandboxEffectiveSettings(
        deployment=deployment,
        operations_revision_id=uuid4(),
        policy=SandboxOperationsPolicy(runtime_class_name="gvisor"),
    )
    original = KubernetesSandbox._api
    KubernetesSandbox._api = classmethod(lambda cls: api)
    try:
        KubernetesSandbox._create_pod_sync(settings, "opencitadel-sandbox-1")
    finally:
        KubernetesSandbox._api = original
    pod = api.create_namespaced_pod.call_args.kwargs["body"]
    return k8s.ApiClient().sanitize_for_serialization(pod)["spec"]


def test_kubernetes_runner_pod_matches_sandbox_security_context():
    deployment = _deployment(driver="kubernetes", runtime_class_name="gvisor")
    environment = build_runner_environment(deployment, _server(), {"GITHUB_TOKEN": SECRET}, "t")
    pod, secret = build_kubernetes_runner_objects(
        deployment, "opencitadel-mcp-runner-1", environment
    )
    sandbox = _sandbox_pod_spec()
    spec = pod["spec"]
    container = spec["containers"][0]
    sandbox_container = sandbox["containers"][0]
    for key in ("runAsNonRoot", "seccompProfile"):
        assert spec["securityContext"][key] == sandbox["securityContext"][key]
    for key in (
        "allowPrivilegeEscalation",
        "privileged",
        "readOnlyRootFilesystem",
        "runAsNonRoot",
        "capabilities",
        "seccompProfile",
    ):
        assert container["securityContext"][key] == sandbox_container["securityContext"][key], key
    for key in ("automountServiceAccountToken", "enableServiceLinks", "restartPolicy"):
        assert spec[key] == sandbox[key]
    assert spec["runtimeClassName"] == "gvisor" == sandbox["runtimeClassName"]
    assert spec["shareProcessNamespace"] is True
    assert pod["metadata"]["namespace"] == "sandboxes"
    # Credentials only in the Secret, referenced by envFrom; the Pod has no env values.
    assert container["envFrom"] == [{"secretRef": {"name": "opencitadel-mcp-runner-1"}}]
    assert "env" not in container
    assert SECRET not in str(pod)
    assert secret["stringData"]["GITHUB_TOKEN"] == SECRET
    no_class = build_kubernetes_runner_objects(_deployment(driver="kubernetes"), "n", {})[0]
    assert "runtimeClassName" not in no_class["spec"]


def test_kubernetes_driver_creates_pod_then_owned_secret_and_cleans_up_on_failure():
    api = MagicMock()
    api.create_namespaced_pod.return_value = SimpleNamespace(metadata=SimpleNamespace(uid="u-1"))
    api.read_namespaced_pod.return_value = SimpleNamespace(
        status=SimpleNamespace(phase="Running", pod_ip="10.1.2.3")
    )
    driver = KubernetesRunnerDriver(_deployment(driver="kubernetes"), api_factory=lambda: api)
    assert (
        driver._create_sync("opencitadel-mcp-runner-1", {"K": "v"}, threading.Event()) == "10.1.2.3"
    )
    secret = api.create_namespaced_secret.call_args.kwargs["body"]
    assert secret["metadata"]["ownerReferences"][0]["uid"] == "u-1"

    api.reset_mock()
    api.read_namespaced_pod.return_value = SimpleNamespace(
        status=SimpleNamespace(phase="Failed", pod_ip=None)
    )
    with pytest.raises(McpRunnerError) as caught:
        driver._create_sync("opencitadel-mcp-runner-2", {"K": "v"}, threading.Event())
    assert caught.value.code == MCP_RUNNER_LAUNCH_FAILED
    api.delete_namespaced_pod.assert_called_once()
    # The Secret goes with its owner Pod (the kernel cannot delete Secrets).
    api.delete_namespaced_secret.assert_not_called()


@pytest.mark.asyncio
async def test_kubernetes_api_errors_are_typed_without_body():
    class ApiError(Exception):
        status = 403

        def __str__(self) -> str:
            return f"forbidden: {SECRET}"

    api = MagicMock()
    api.create_namespaced_pod.side_effect = ApiError()
    driver = KubernetesRunnerDriver(_deployment(driver="kubernetes"), api_factory=lambda: api)
    with pytest.raises(McpRunnerError) as caught:
        await driver.create("opencitadel-mcp-runner-3", {"K": SECRET})
    assert caught.value.code == MCP_RUNNER_LAUNCH_FAILED
    assert SECRET not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.parametrize(
    "env",
    [
        {"MCP_RUNNER_TOKEN": "x"},
        {"HTTPS_PROXY": "http://elsewhere"},
        {"bad key": "x"},
        {"K": "a\x00b"},
    ],
)
def test_runner_env_rejects_runner_managed_or_invalid_keys(env):
    with pytest.raises(McpRunnerError) as caught:
        build_runner_environment(_deployment(), _server(), env, "t")
    assert caught.value.code == MCP_RUNNER_INVALID_CONFIG
    assert "elsewhere" not in str(caught.value)


def test_runner_environment_carries_command_args_and_token():
    environment = build_runner_environment(_deployment(), _server(), {"A": "1"}, "tok")
    assert environment["MCP_RUNNER_COMMAND"] == "npx"
    assert environment["MCP_RUNNER_ARGS"] == '["-y", "@modelcontextprotocol/server-github"]'
    assert environment["MCP_RUNNER_TOKEN"] == "tok"
    assert environment["MCP_RUNNER_IDLE_SECONDS"] == "600"
    assert environment["HOME"] == "/home/runner"


def test_endpoint_repr_hides_token():
    endpoint = McpRunnerEndpoint(runner_id="r", url="http://10.0.0.1:8090/mcp", token=SECRET)
    assert SECRET not in repr(endpoint)
    assert endpoint.headers == {"Authorization": f"Bearer {SECRET}"}


# ---- lifecycle -------------------------------------------------------------


class FakeDriver:
    def __init__(self) -> None:
        self.created: list[tuple[str, dict]] = []
        self.deleted: list[str] = []
        self.dead: set[str] = set()
        self.fail: Exception | None = None

    async def create(self, name, environment):
        if self.fail is not None:
            raise self.fail
        self.created.append((name, dict(environment)))
        return f"10.0.0.{len(self.created)}"

    async def alive(self, name):
        return name not in self.dead and name not in self.deleted

    async def delete(self, name):
        self.deleted.append(name)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def _ready(_endpoint) -> bool:
    return True


def _pool(driver, clock=None, ready=_ready, **deployment) -> McpRunnerPool:
    return McpRunnerPool(
        _deployment(**deployment), driver, ready=ready, clock=clock or Clock(), poll_seconds=0
    )


@pytest.mark.asyncio
async def test_ensure_keys_runner_per_record_scope_and_holder():
    driver = FakeDriver()
    pool = _pool(driver)
    first = await pool.ensure(_server(), env={"K": "v"}, holder="m1")
    again = await pool.ensure(_server(), env={"K": "v"}, holder="m1")
    assert again == first
    assert len(driver.created) == 1
    assert first.url == "http://10.0.0.1:8090/mcp"
    assert len(first.token) >= 32
    # Another manager on the same record and scope gets its own runner (child).
    other = await pool.ensure(_server(), env={"K": "v"}, holder="m2")
    team = await pool.ensure(
        _server(scope=OwnerScope.team("u1", "t1")), env={"K": "v"}, holder="m1"
    )
    user = await pool.ensure(_server(scope=OwnerScope.personal("u1")), env={"K": "v"}, holder="m1")
    assert len({first.runner_id, other.runner_id, team.runner_id, user.runner_id}) == 4
    # The secret and the token go to the driver (container env) only.
    name, environment = driver.created[0]
    assert environment["K"] == "v"
    assert environment["MCP_RUNNER_TOKEN"] == first.token
    assert environment["MCP_RUNNER_MAX_SESSIONS"] == "4"
    assert name.startswith("opencitadel-mcp-runner-")
    assert "v" not in name


@pytest.mark.asyncio
async def test_changed_record_retires_old_runner_once_released_and_locks_are_pruned():
    driver = FakeDriver()
    pool = _pool(driver)
    old = await pool.ensure(_server(), env={"K": "v1"}, holder="m1")
    new = await pool.ensure(_server(), env={"K": "v2"}, holder="m1")
    assert new.runner_id != old.runner_id
    assert driver.deleted == []  # still held by the old session
    await pool.release(old)
    assert driver.deleted == [old.runner_id]
    await pool.release(new)
    # The holder released its last runner: stopped at once, nothing kept per key.
    assert driver.deleted == [old.runner_id, new.runner_id]
    assert pool.runner_ids == frozenset()
    assert pool._locks == {}
    assert pool._lock_users == {}


@pytest.mark.asyncio
async def test_dead_runner_replaced_and_reap_only_touches_unheld_idle():
    driver = FakeDriver()
    clock = Clock()
    pool = _pool(driver, clock)
    second = await pool.ensure(_server(), env={}, holder="m1")
    driver.dead.add(second.runner_id)
    third = await pool.ensure(_server(), env={}, holder="m1")
    assert third.runner_id != second.runner_id
    clock.now += 10_000
    await pool.reap_idle()
    # Held runners are never reaped.
    assert third.runner_id not in driver.deleted
    await pool.shutdown()
    assert third.runner_id in driver.deleted
    assert pool.runner_ids == frozenset()


@pytest.mark.asyncio
async def test_launch_failures_are_typed_and_never_carry_secrets():
    driver = FakeDriver()
    driver.fail = OSError(f"boom {SECRET}")
    pool = _pool(driver)
    with pytest.raises(McpRunnerError) as caught:
        await pool.ensure(_server(), env={"K": SECRET}, holder="m1")
    assert caught.value.code == MCP_RUNNER_LAUNCH_FAILED
    assert SECRET not in str(caught.value)
    # Whatever the driver may have half-created is deleted.
    assert len(driver.deleted) == 1

    driver.fail = None
    clock = Clock()

    async def never_ready(_endpoint):
        clock.now += 3
        return False

    pool = _pool(driver, clock, ready=never_ready)
    with pytest.raises(McpRunnerError) as caught:
        await pool.ensure(_server(), env={"K": SECRET}, holder="m1")
    assert caught.value.code == MCP_RUNNER_START_TIMEOUT
    assert driver.deleted[-1] == driver.created[-1][0]


@pytest.mark.asyncio
async def test_cancelled_start_deletes_half_started_runner():
    import asyncio

    class SlowDriver(FakeDriver):
        def __init__(self) -> None:
            super().__init__()
            self.creating = asyncio.Event()

        async def create(self, name, environment):
            self.created.append((name, dict(environment)))
            self.creating.set()
            await asyncio.sleep(3600)

    driver = SlowDriver()
    pool = _pool(driver)
    task = asyncio.create_task(pool.ensure(_server(), env={}, holder="m1"))
    await driver.creating.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert driver.deleted == [driver.created[0][0]]

    started = asyncio.Event()

    async def waiting(_endpoint):
        started.set()
        return False

    driver = FakeDriver()
    pool = _pool(driver, ready=waiting)
    task = asyncio.create_task(pool.ensure(_server(), env={}, holder="m1"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert driver.deleted == [driver.created[0][0]]
    assert pool.runner_ids == frozenset()


@pytest.mark.asyncio
async def test_kubernetes_cancelled_create_thread_deletes_pod():
    import asyncio

    reading = threading.Event()
    api = MagicMock()
    api.create_namespaced_pod.return_value = SimpleNamespace(metadata=SimpleNamespace(uid="u"))

    def pending(*_args):
        reading.set()
        return SimpleNamespace(status=SimpleNamespace(phase="Pending", pod_ip=None))

    api.read_namespaced_pod.side_effect = pending
    driver = KubernetesRunnerDriver(
        _deployment(driver="kubernetes", ready_timeout_seconds=30),
        api_factory=lambda: api,
        poll_seconds=0.01,
    )
    task = asyncio.create_task(driver.create("opencitadel-mcp-runner-9", {"K": "v"}))
    await asyncio.to_thread(reading.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The thread outlives the cancelled await, sees it and removes the Pod.
    for _ in range(200):
        if api.delete_namespaced_pod.called:
            break
        await asyncio.sleep(0.01)
    api.delete_namespaced_pod.assert_called_once()
    assert api.delete_namespaced_pod.call_args.args[0] == "opencitadel-mcp-runner-9"


def _pod(name, phase, age_seconds, now, *, deadline_in=None):
    annotations = (
        {START_DEADLINE_ANNOTATION: (now + timedelta(seconds=deadline_in)).isoformat()}
        if deadline_in is not None
        else None
    )
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name,
            creation_timestamp=now - timedelta(seconds=age_seconds),
            annotations=annotations,
        ),
        status=SimpleNamespace(phase=phase),
    )


@pytest.mark.asyncio
async def test_kubernetes_reaps_untracked_finished_or_stuck_runner_pods():
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    prefix = "opencitadel-mcp-runner"

    def name(tag: str) -> str:
        return f"{prefix}-{tag * 16}"

    api = MagicMock()
    api.list_namespaced_pod.return_value = SimpleNamespace(
        items=[
            _pod(name("a"), "Succeeded", 30, now),
            _pod(name("b"), "Failed", 30, now),
            # Pending past the deadline its creator stamped on it.
            _pod(name("c"), "Pending", 30, now, deadline_in=-1),
            # Old but its (longer) stamped deadline is still ahead: a slow start elsewhere.
            _pod(name("d"), "Pending", 3600, now, deadline_in=60),
            # No annotation: creation + max(120 s, 2 x ready timeout).
            _pod(name("e"), "Pending", 3600, now),
            _pod(name("f"), "Pending", 10, now),
            _pod(name("0"), "Running", 3600, now),
            _pod(name("1"), "Succeeded", 30, now),
            # Not a generated runner name: never touched.
            _pod("someone-elses-pod", "Failed", 30, now),
        ]
    )
    deployment = _deployment(driver="kubernetes", labels={"team": "citadel"})
    driver = KubernetesRunnerDriver(deployment, api_factory=lambda: api, clock=lambda: now)
    pool = McpRunnerPool(deployment, driver, ready=_ready)
    # Tracked (held) by this process: never reaped by the orphan pass.
    from app.infrastructure.external.tools.mcp_runner_launcher import _Runner

    pool._by_id[name("1")] = _Runner(
        key=("srv", "global", "m1"),
        endpoint=McpRunnerEndpoint(runner_id=name("1"), url="http://x:8090/mcp", token="t"),
        digest="d",
        holders=1,
    )
    await pool.reap_idle()
    selector = api.list_namespaced_pod.call_args.kwargs["label_selector"].split(",")
    assert "opencitadel.io/mcp-runner=true" in selector
    assert "team=citadel" in selector
    deleted = [call.args[0] for call in api.delete_namespaced_pod.call_args_list]
    assert deleted == [name("a"), name("b"), name("c"), name("e")]
    api.delete_namespaced_secret.assert_not_called()  # garbage-collected with the Pod


def test_kubernetes_runner_pod_carries_start_deadline():
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    pod, _secret = build_kubernetes_runner_objects(
        _deployment(driver="kubernetes", ready_timeout_seconds=45), "n", {}, now=now
    )
    stamped = pod["metadata"]["annotations"][START_DEADLINE_ANNOTATION]
    assert datetime.fromisoformat(stamped) == now + timedelta(seconds=45)


@pytest.mark.asyncio
async def test_runner_limit_per_process_is_typed():
    driver = FakeDriver()
    pool = _pool(driver, max_runners=2)
    first = await pool.ensure(_server(), env={}, holder="m1")
    await pool.ensure(_server(), env={}, holder="m2")
    with pytest.raises(McpRunnerError) as caught:
        await pool.ensure(_server(), env={}, holder="m3")
    assert caught.value.code == MCP_RUNNER_LIMIT_REACHED
    assert len(driver.created) == 2
    await pool.release(first)
    await pool.ensure(_server(), env={}, holder="m3")
    assert len(driver.created) == 3


def test_kubernetes_runner_pod_has_lifetime_backstop():
    pod, _secret = build_kubernetes_runner_objects(_deployment(driver="kubernetes"), "n", {})
    assert pod["spec"]["activeDeadlineSeconds"] == 86_400


def test_runner_runtimes_fall_back_to_sandbox_values():
    settings = _broker_settings(
        sandbox_runtime="runsc", sandbox_runtime_class_name="gvisor", mcp_runner_max_sessions=2
    )
    deployment = McpRunnerDeployment.from_settings(settings)
    assert deployment.docker_runtime == "runsc"
    assert deployment.runtime_class_name == "gvisor"
    assert deployment.max_sessions == 2
    assert deployment.max_runners == 32
    own = McpRunnerDeployment.from_settings(
        _broker_settings(
            sandbox_runtime="runsc",
            mcp_runner_runtime="sysbox-runc",
            sandbox_runtime_class_name="gvisor",
            mcp_runner_runtime_class_name="kata",
        )
    )
    assert own.docker_runtime == "sysbox-runc"
    assert own.runtime_class_name == "kata"


def test_only_the_execution_kernel_gets_a_launcher():
    from app.composition.shared import _mcp_runner_launcher
    from app.runtime_role import ProcessRole

    built = []

    def build(settings):
        built.append(settings)
        return "launcher"

    settings = object()
    for role in ProcessRole:
        resources = SimpleNamespace(role=role, settings=settings)
        expected = "launcher" if role is ProcessRole.EXECUTION_KERNEL else None
        assert _mcp_runner_launcher(resources, build) == expected
    assert built == [settings]


# ---- broker ----------------------------------------------------------------


def _broker_settings(**overrides) -> DeploymentSettings:
    values = {
        "sandbox_broker_token": "b" * 32,
        "sandbox_driver": "docker",
        "sandbox_image": "sandbox:test",
        "sandbox_name_prefix": "opencitadel-sandbox",
        "sandbox_network": "sandbox-net",
        "mcp_runner_image": "opencitadel-mcp-runner:test",
        "mcp_runner_network": "runner-net",
    }
    values.update(overrides)
    return DeploymentSettings(**values)


class FakeContainers:
    def __init__(self) -> None:
        self.runs: list[dict] = []
        self.removed = False

    def get(self, name):
        raise NotFound("missing")

    def run(self, **kwargs):
        self.runs.append(kwargs)
        containers = self

        class Container:
            status = "running"
            attrs = {  # noqa: RUF012 - fake docker attrs
                "NetworkSettings": {"Networks": {"runner-net": {"IPAddress": "172.30.0.5"}}}
            }

            def reload(self):
                return None

            def remove(self, force=False):
                containers.removed = force

        return Container()


def test_broker_creates_hardened_runner_and_requires_token():
    containers = FakeContainers()
    app = create_broker_app(
        _broker_settings(), docker_factory=lambda: SimpleNamespace(containers=containers)
    )
    client = TestClient(app)
    body = {"id": "opencitadel-mcp-runner-0123456789abcdef", "environment": {"K": SECRET}}
    assert client.post("/v1/mcp-runners", json=body).status_code == 401
    response = client.post(
        "/v1/mcp-runners", json=body, headers={"Authorization": "Bearer " + "b" * 32}
    )
    assert response.status_code == 200
    assert response.json() == {
        "id": "opencitadel-mcp-runner-0123456789abcdef",
        "status": "running",
        "ip": "172.30.0.5",
    }
    assert SECRET not in response.text
    (run,) = containers.runs
    assert run["read_only"] is True
    assert run["cap_drop"] == ["ALL"]
    assert run["network"] == "runner-net"
    assert run["environment"]["K"] == SECRET
    bad = client.post(
        "/v1/mcp-runners",
        json={"id": "opencitadel-sandbox-0123abcd", "environment": {}},
        headers={"Authorization": "Bearer " + "b" * 32},
    )
    assert bad.status_code == 400


def test_broker_without_runner_image_has_no_runner_api():
    app = create_broker_app(
        _broker_settings(mcp_runner_image=""),
        docker_factory=lambda: SimpleNamespace(containers=FakeContainers()),
    )
    response = TestClient(app).post(
        "/v1/mcp-runners",
        json={"id": "opencitadel-mcp-runner-0123456789abcdef", "environment": {}},
        headers={"Authorization": "Bearer " + "b" * 32},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_broker_driver_never_echoes_validation_details(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422, json={"detail": [{"input": {"K": SECRET}, "msg": "bad"}]}, request=request
        )

    original = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", patched)
    driver = BrokerRunnerDriver("http://broker:8090", "b" * 32)
    with pytest.raises(McpRunnerError) as caught:
        await driver.create("opencitadel-mcp-runner-0123456789abcdef", {"K": SECRET})
    assert caught.value.code == MCP_RUNNER_LAUNCH_FAILED
    assert SECRET not in str(caught.value)


def test_launcher_built_only_when_configured():
    assert build_mcp_runner_launcher(_broker_settings(mcp_runner_image="")) is None
    assert build_mcp_runner_launcher(_broker_settings(sandbox_broker_url="")) is None
    built = build_mcp_runner_launcher(_broker_settings(sandbox_broker_url="http://broker:8090"))
    assert isinstance(built, McpRunnerPool)
    k8s_pool = build_mcp_runner_launcher(
        _broker_settings(sandbox_driver="kubernetes", mcp_runner_runtime_class_name="gvisor")
    )
    assert isinstance(k8s_pool, McpRunnerPool)
    assert k8s_pool._deployment.runtime_class_name == "gvisor"
    assert DeploymentSettings().mcp_stdio_in_process is False
