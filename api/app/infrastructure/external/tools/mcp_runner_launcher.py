"""mcp-runner launcher: stdio MCP servers in hardened containers, not in the kernel.

One runner per integration record, owner scope and kernel MCP manager (the
``holder``: one connection-pool entry), so every manager has its own server
process. At most ``max_runners`` per kernel process. Docker runners are created
by the sandbox broker (the only service with the Docker socket) with the same
hardening as sandboxes; Kubernetes runners are Pods with the sandbox Pod's
securityContext (plus ``runtimeClassName`` when configured) whose environment
comes from a per-runner Secret owned by the Pod. The integration's resolved
``env`` (credential proxy ``env_for``) and the per-runner bearer token exist
only in that container's environment and in this process's memory: never in a
label, an annotation, a log line or an error message.

Lifecycle: ``ensure`` reuses the holder's live runner while the record is
unchanged; a changed configuration retires the old runner (stopped as soon as
no session holds it); ``release`` stops the runner when its holder lets go; a
failed or cancelled start deletes the half-started runner. ``reap_idle`` also
deletes Kubernetes runner Pods this process does not track that ended or
missed their start deadline. Runners exit on their own after ``idle_seconds``
without a client, which bounds what a kernel crash leaves behind, and the one
Docker race: a cancelled broker create whose delete reaches the broker before
the container exists leaves a runner nobody connects to, which then exits idle
(``--rm`` removes it).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any, Literal, Protocol, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.application.ports.mcp_runner import (
    MCP_RUNNER_INVALID_CONFIG,
    MCP_RUNNER_LAUNCH_FAILED,
    MCP_RUNNER_LIMIT_REACHED,
    MCP_RUNNER_START_TIMEOUT,
    McpRunnerEndpoint,
    McpRunnerError,
)
from app.domain.models.integration_runtime import MCPServerRuntime
from app.infrastructure.external.sandbox.driver_resolve import resolve_sandbox_driver
from core.config import DeploymentSettings

logger = logging.getLogger(__name__)

RUNNER_PORT = 8090
RUNNER_UID = 10001
RUNNER_HOME = "/home/runner"
RUNNER_LABEL = "opencitadel.io/mcp-runner"
START_DEADLINE_ANNOTATION = "opencitadel.io/mcp-runner-start-deadline"
_RUNNER_ENV_PREFIX = "MCP_RUNNER_"
# Set by the deployment, never by an integration's env.
_PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_MAX_ENV_VALUE = 32 * 1024
_MAX_ARGS = 64
_PREFIX = re.compile(r"^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$")


def runner_name_pattern(prefix: str) -> re.Pattern[str]:
    return re.compile(rf"^{re.escape(prefix)}-[a-f0-9]{{16}}$")


@dataclass(frozen=True, slots=True)
class McpRunnerDeployment:
    """Restart-bound runner topology (no secret)."""

    driver: Literal["docker", "kubernetes"]
    image: str
    name_prefix: str
    network: str | None
    docker_runtime: str | None
    runtime_class_name: str | None
    namespace: str
    http_proxy: str | None
    https_proxy: str | None
    no_proxy: str | None
    memory_limit: str
    cpu_limit: float
    pids_limit: int
    idle_seconds: int
    ready_timeout_seconds: float
    labels: Mapping[str, str] = field(default_factory=dict)
    # HTTP sessions one runner accepts (MCP_RUNNER_MAX_SESSIONS).
    max_sessions: int = 4
    # Kubernetes backstop: a runner Pod never lives longer (activeDeadlineSeconds).
    max_lifetime_seconds: int = 86_400
    # Runners one kernel process may hold at once (MCP_RUNNER_LIMIT_REACHED above).
    max_runners: int = 32

    def __post_init__(self) -> None:
        if not _PREFIX.fullmatch(self.name_prefix):
            raise ValueError("MCP_RUNNER_NAME_PREFIX must be a lowercase DNS label prefix")
        object.__setattr__(self, "labels", MappingProxyType(dict(self.labels)))

    @classmethod
    def from_settings(cls, settings: DeploymentSettings) -> Self | None:
        """``None`` when no runner image is configured (no launcher)."""
        image = settings.mcp_runner_image.strip()
        if not image:
            return None
        return cls(
            driver=resolve_sandbox_driver(settings.sandbox_driver),
            image=image,
            name_prefix=settings.mcp_runner_name_prefix.strip(),
            network=(settings.mcp_runner_network or settings.sandbox_network).strip() or None,
            # Unset runner runtimes follow the sandbox ones (same isolation by default).
            docker_runtime=(settings.mcp_runner_runtime or settings.sandbox_runtime).strip()
            or None,
            runtime_class_name=(
                settings.mcp_runner_runtime_class_name or settings.sandbox_runtime_class_name
            ).strip()
            or None,
            namespace=settings.sandbox_k8s_namespace.strip(),
            http_proxy=settings.sandbox_http_proxy.strip() or None,
            https_proxy=settings.sandbox_https_proxy.strip() or None,
            no_proxy=settings.sandbox_no_proxy.strip() or None,
            memory_limit=settings.mcp_runner_memory_limit,
            cpu_limit=settings.mcp_runner_cpu_limit,
            pids_limit=settings.mcp_runner_pids_limit,
            idle_seconds=settings.mcp_runner_idle_seconds,
            ready_timeout_seconds=settings.mcp_runner_ready_timeout_seconds,
            labels=dict(settings.sandbox_labels),
            max_sessions=settings.mcp_runner_max_sessions,
            max_lifetime_seconds=settings.mcp_runner_max_lifetime_seconds,
            max_runners=settings.mcp_runner_max_runners,
        )


class CreateMcpRunnerRequest(BaseModel):
    """Broker request; ``environment`` carries secrets and is never logged."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=128)
    environment: dict[str, str] = Field(repr=False)

    def __repr__(self) -> str:
        return f"CreateMcpRunnerRequest(id={self.id!r}, environment={sorted(self.environment)})"


def build_runner_environment(
    deployment: McpRunnerDeployment,
    server: MCPServerRuntime,
    env: Mapping[str, str],
    token: str,
) -> dict[str, str]:
    """The runner container's environment: the server's env + runner settings."""
    if not server.command:
        raise McpRunnerError(MCP_RUNNER_INVALID_CONFIG, "stdio MCP server has no command")
    args = list(server.args or ())
    if len(args) > _MAX_ARGS:
        raise McpRunnerError(MCP_RUNNER_INVALID_CONFIG, "stdio MCP server has too many args")
    environment: dict[str, str] = {}
    for key, value in env.items():
        if not _ENV_KEY.fullmatch(key) or len(value) > _MAX_ENV_VALUE or "\x00" in value:
            raise McpRunnerError(MCP_RUNNER_INVALID_CONFIG, "stdio MCP env has an invalid entry")
        if key.startswith(_RUNNER_ENV_PREFIX) or key in _PROXY_KEYS:
            raise McpRunnerError(
                MCP_RUNNER_INVALID_CONFIG, f"stdio MCP env must not set {key} (runner-managed)"
            )
        environment[key] = value
    # Outbound traffic of the server goes through the egress proxy, like sandboxes.
    proxies = {
        "http_proxy": deployment.http_proxy or "",
        "https_proxy": deployment.https_proxy or "",
        "no_proxy": deployment.no_proxy or "",
    }
    for key in _PROXY_KEYS:
        environment[key] = proxies[key.lower()]
    environment["HOME"] = RUNNER_HOME
    environment["MCP_RUNNER_COMMAND"] = server.command
    environment["MCP_RUNNER_ARGS"] = json.dumps(args)
    environment["MCP_RUNNER_TOKEN"] = token
    environment["MCP_RUNNER_PORT"] = str(RUNNER_PORT)
    environment["MCP_RUNNER_IDLE_SECONDS"] = str(deployment.idle_seconds)
    environment["MCP_RUNNER_MAX_SESSIONS"] = str(deployment.max_sessions)
    return environment


def _runner_labels(deployment: McpRunnerDeployment) -> dict[str, str]:
    return {**deployment.labels, RUNNER_LABEL: "true", "opencitadel.io/ephemeral": "true"}


def build_docker_runner_config(
    deployment: McpRunnerDeployment, name: str, environment: Mapping[str, str]
) -> dict[str, Any]:
    """``docker run`` keyword arguments with the sandbox container hardening."""
    config: dict[str, Any] = {
        "image": deployment.image,
        "name": name,
        "detach": True,
        "remove": True,
        # tini as PID 1 reaps any process the MCP server leaves behind.
        "init": True,
        "user": f"{RUNNER_UID}:{RUNNER_UID}",
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "tmpfs": {
            "/tmp": "rw,nosuid,nodev,noexec,size=64m,mode=1777",
            RUNNER_HOME: (f"rw,nosuid,nodev,size=128m,uid={RUNNER_UID},gid={RUNNER_UID},mode=0700"),
        },
        "environment": dict(environment),
        "labels": _runner_labels(deployment),
        "mem_limit": deployment.memory_limit,
        "memswap_limit": deployment.memory_limit,
        "nano_cpus": int(deployment.cpu_limit * 1_000_000_000),
        "pids_limit": deployment.pids_limit,
    }
    if deployment.network:
        config["network"] = deployment.network
    if deployment.docker_runtime:
        config["runtime"] = deployment.docker_runtime
    return config


def _k8s_quantity(limit: str) -> str:
    value = limit.strip()
    unit = value[-1].lower()
    return f"{int(value[:-1])}{ {'k': 'Ki', 'm': 'Mi', 'g': 'Gi'}[unit] }"


def build_kubernetes_runner_objects(
    deployment: McpRunnerDeployment,
    name: str,
    environment: Mapping[str, str],
    *,
    now: datetime | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """(Pod, Secret) manifests. The env lives only in the Secret (``envFrom``).

    The Pod/container securityContext matches ``KubernetesSandbox``'s Pod
    (non-root, read-only root, no privilege escalation, all capabilities
    dropped, RuntimeDefault seccomp), with the runner's uid.
    """
    mem = _k8s_quantity(deployment.memory_limit)
    cpu = str(deployment.cpu_limit)
    labels = {
        **_runner_labels(deployment),
        "app.kubernetes.io/component": "mcp-runner",
    }
    seccomp = {"type": "RuntimeDefault"}
    spec: dict[str, Any] = {
        "restartPolicy": "Never",
        # Backstop for a runner nobody reaps (it also exits by itself when idle).
        "activeDeadlineSeconds": deployment.max_lifetime_seconds,
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        # The pause container is PID 1 and reaps anything the server leaves.
        "shareProcessNamespace": True,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": RUNNER_UID,
            "runAsGroup": RUNNER_UID,
            "fsGroup": RUNNER_UID,
            "seccompProfile": seccomp,
        },
        "containers": [
            {
                "name": "mcp-runner",
                "image": deployment.image,
                "ports": [{"containerPort": RUNNER_PORT}],
                "envFrom": [{"secretRef": {"name": name}}],
                "resources": {
                    "requests": {"memory": mem, "cpu": cpu},
                    "limits": {"memory": mem, "cpu": cpu},
                },
                "securityContext": {
                    "allowPrivilegeEscalation": False,
                    "privileged": False,
                    "readOnlyRootFilesystem": True,
                    "runAsNonRoot": True,
                    "runAsUser": RUNNER_UID,
                    "runAsGroup": RUNNER_UID,
                    "capabilities": {"drop": ["ALL"]},
                    "seccompProfile": seccomp,
                },
                "readinessProbe": {
                    "httpGet": {"path": "/healthz", "port": RUNNER_PORT},
                    "periodSeconds": 2,
                },
                "volumeMounts": [
                    {"name": "tmp", "mountPath": "/tmp"},
                    {"name": "home", "mountPath": RUNNER_HOME},
                ],
            }
        ],
        "volumes": [
            {"name": "tmp", "emptyDir": {"medium": "Memory", "sizeLimit": "64Mi"}},
            {"name": "home", "emptyDir": {"medium": "Memory", "sizeLimit": "128Mi"}},
        ],
    }
    if deployment.runtime_class_name:
        spec["runtimeClassName"] = deployment.runtime_class_name
    # When an unready Pod counts as abandoned, for any kernel replica's reaper.
    start_deadline = (now or datetime.now(UTC)) + timedelta(
        seconds=deployment.ready_timeout_seconds
    )
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": deployment.namespace,
            "labels": labels,
            "annotations": {START_DEADLINE_ANNOTATION: start_deadline.isoformat()},
        },
        "spec": spec,
    }
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "Opaque",
        "metadata": {"name": name, "namespace": deployment.namespace, "labels": labels},
        "stringData": dict(environment),
    }
    return pod, secret


class McpRunnerDriver(Protocol):
    """Optional: ``reap_orphans(tracked) -> list[str]`` removes leftovers (Kubernetes)."""

    async def create(self, name: str, environment: Mapping[str, str]) -> str:
        """Start the runner; returns its address (IP or DNS name)."""
        ...

    async def alive(self, name: str) -> bool: ...

    async def delete(self, name: str) -> None: ...


class BrokerRunnerDriver:
    """Docker runners through the sandbox broker's ``/v1/mcp-runners`` API."""

    def __init__(self, broker_url: str, broker_token: str, *, timeout: float = 60) -> None:
        self._url = broker_url.rstrip("/")
        self._token = broker_token
        self._timeout = timeout

    async def _call(self, method: str, path: str, **kwargs) -> dict:
        try:
            async with httpx.AsyncClient(
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=self._timeout,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                response = await client.request(method, f"{self._url}{path}", **kwargs)
        except httpx.RequestError as error:
            raise McpRunnerError(
                MCP_RUNNER_LAUNCH_FAILED, f"sandbox broker unavailable ({type(error).__name__})"
            ) from None
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = None
            # Only the broker's own string details: a validation error list
            # would echo the request (the runner environment).
            if not isinstance(detail, str) or not detail:
                detail = "rejected"
            raise McpRunnerError(
                MCP_RUNNER_LAUNCH_FAILED,
                f"sandbox broker {method} {path.split('/')[2]} HTTP {response.status_code}: "
                + " ".join(detail.split())[:200],
            )
        return response.json()

    async def create(self, name: str, environment: Mapping[str, str]) -> str:
        body = CreateMcpRunnerRequest(id=name, environment=dict(environment))
        payload = await self._call("POST", "/v1/mcp-runners", json=body.model_dump())
        address = str(payload.get("ip") or "")
        if not address:
            raise McpRunnerError(MCP_RUNNER_LAUNCH_FAILED, "runner has no network address")
        return address

    async def alive(self, name: str) -> bool:
        try:
            payload = await self._call("GET", f"/v1/mcp-runners/{name}")
        except McpRunnerError:
            return False
        return payload.get("status") == "running"

    async def delete(self, name: str) -> None:
        await self._call("DELETE", f"/v1/mcp-runners/{name}")


class KubernetesRunnerDriver:
    """Kubernetes runners: one Pod plus its env Secret (garbage-collected with it)."""

    def __init__(
        self,
        deployment: McpRunnerDeployment,
        *,
        api_factory: Callable[[], Any] | None = None,
        poll_seconds: float = 2.0,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._deployment = deployment
        self._api_factory = api_factory or self._default_api
        self._poll_seconds = poll_seconds
        self._clock = clock

    @staticmethod
    def _default_api():
        from kubernetes import client, config

        try:
            config.load_incluster_config()
        except (OSError, RuntimeError, ValueError, config.ConfigException):
            config.load_kube_config()
        return client.CoreV1Api()

    def _create_sync(
        self, name: str, environment: Mapping[str, str], abandoned: threading.Event
    ) -> str:
        api = self._api_factory()
        namespace = self._deployment.namespace
        pod, secret = build_kubernetes_runner_objects(self._deployment, name, environment)
        created = api.create_namespaced_pod(namespace=namespace, body=pod)
        try:
            uid = getattr(getattr(created, "metadata", None), "uid", None)
            if uid:
                secret["metadata"]["ownerReferences"] = [
                    {"apiVersion": "v1", "kind": "Pod", "name": name, "uid": uid}
                ]
            api.create_namespaced_secret(namespace=namespace, body=secret)
            deadline = time.monotonic() + self._deployment.ready_timeout_seconds
            while time.monotonic() < deadline:
                if abandoned.is_set():
                    # The caller was cancelled: this thread cleans up after it.
                    raise McpRunnerError(MCP_RUNNER_LAUNCH_FAILED, "runner start abandoned")
                current = api.read_namespaced_pod(name, namespace)
                status = getattr(current, "status", None)
                phase = getattr(status, "phase", None)
                if phase in {"Failed", "Succeeded"}:
                    raise McpRunnerError(MCP_RUNNER_LAUNCH_FAILED, f"runner Pod ended ({phase})")
                if phase == "Running" and getattr(status, "pod_ip", None):
                    if abandoned.is_set():
                        raise McpRunnerError(MCP_RUNNER_LAUNCH_FAILED, "runner start abandoned")
                    return status.pod_ip
                time.sleep(self._poll_seconds)
            raise McpRunnerError(MCP_RUNNER_START_TIMEOUT, "runner Pod did not start in time")
        except BaseException:
            with contextlib.suppress(Exception):
                self._delete_sync(name)
            raise

    def _delete_sync(self, name: str) -> None:
        # The Pod only: its Secret is owned by it and garbage-collected with
        # it (the kernel's Role may create Secrets but not read or delete them).
        try:
            self._api_factory().delete_namespaced_pod(
                name, self._deployment.namespace, grace_period_seconds=5
            )
        except Exception as error:
            if getattr(error, "status", None) != 404:
                raise

    def _alive_sync(self, name: str) -> bool:
        try:
            pod = self._api_factory().read_namespaced_pod(name, self._deployment.namespace)
        except Exception:  # noqa: BLE001 - unknown means not reusable
            return False
        return getattr(getattr(pod, "status", None), "phase", None) == "Running"

    def _start_deadline(self, metadata: Any) -> datetime | None:
        raw = (getattr(metadata, "annotations", None) or {}).get(START_DEADLINE_ANNOTATION)
        try:
            deadline = datetime.fromisoformat(raw) if raw else None
        except (TypeError, ValueError):
            deadline = None
        if deadline is not None and deadline.tzinfo is not None:
            return deadline
        # Missing or malformed: creation time plus a generous bound.
        created = getattr(metadata, "creation_timestamp", None)
        if created is None:
            return None
        return created + timedelta(seconds=max(120.0, 2 * self._deployment.ready_timeout_seconds))

    def _reap_sync(self, tracked: frozenset[str]) -> list[str]:
        """Delete this deployment's runner Pods that no one runs any more.

        Only Pods with the runner and deployment labels and a generated runner
        name are considered, and never one this process tracks: Succeeded/
        Failed always; Pending past the start deadline stamped on the Pod by
        whichever replica created it. Running Pods may belong to another
        kernel replica and are left alone (they exit when idle).
        """
        api = self._api_factory()
        selector = ",".join(
            [
                f"{RUNNER_LABEL}=true",
                "app.kubernetes.io/component=mcp-runner",
                *(f"{key}={value}" for key, value in self._deployment.labels.items()),
            ]
        )
        pods = api.list_namespaced_pod(self._deployment.namespace, label_selector=selector)
        names = runner_name_pattern(self._deployment.name_prefix)
        now = self._clock()
        removed: list[str] = []
        for pod in getattr(pods, "items", None) or ():
            metadata = getattr(pod, "metadata", None)
            name = getattr(metadata, "name", None)
            if not name or name in tracked or not names.fullmatch(name):
                continue
            phase = getattr(getattr(pod, "status", None), "phase", None)
            deadline = self._start_deadline(metadata) if phase == "Pending" else None
            if phase in {"Succeeded", "Failed"} or (deadline is not None and now > deadline):
                self._delete_sync(name)
                removed.append(name)
        return removed

    async def create(self, name: str, environment: Mapping[str, str]) -> str:
        abandoned = threading.Event()
        try:
            return await asyncio.to_thread(self._create_sync, name, environment, abandoned)
        except McpRunnerError:
            raise
        except Exception as error:  # noqa: BLE001 - any client fault becomes a typed error
            # Kubernetes API error bodies may echo the request: status only.
            detail = getattr(error, "status", None) or type(error).__name__
            raise McpRunnerError(
                MCP_RUNNER_LAUNCH_FAILED, f"Kubernetes rejected the runner ({detail})"
            ) from None
        except BaseException:
            # Cancelled while the thread still runs: it stops and deletes the Pod.
            abandoned.set()
            raise

    async def alive(self, name: str) -> bool:
        return await asyncio.to_thread(self._alive_sync, name)

    async def delete(self, name: str) -> None:
        await asyncio.to_thread(self._delete_sync, name)

    async def reap_orphans(self, tracked: frozenset[str]) -> list[str]:
        return await asyncio.to_thread(self._reap_sync, tracked)


@dataclass(eq=False)
class _Runner:
    key: tuple[str, str, str]
    endpoint: McpRunnerEndpoint
    digest: str
    holders: int = 0
    last_used: float = 0.0
    retired: bool = False


ReadyProbe = Callable[[McpRunnerEndpoint], Any]


async def _http_ready(endpoint: McpRunnerEndpoint) -> bool:
    url = endpoint.url.rsplit("/", 1)[0] + "/healthz"
    try:
        async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
            return (await client.get(url)).status_code == 200
    except httpx.HTTPError:
        return False


class McpRunnerPool:
    """``McpRunnerLauncher``: one runner per (record, owner scope, holder).

    The holder is the kernel MCP manager (one connection-pool entry: owner
    scope + enabled-server configuration hash), so every manager has its own
    child process exactly as with in-process stdio, and an elicitation from the
    child can only belong to that manager's single in-flight call. The cost is
    one runner container per manager rather than per record.
    """

    def __init__(
        self,
        deployment: McpRunnerDeployment,
        driver: McpRunnerDriver,
        *,
        ready: ReadyProbe = _http_ready,
        clock: Callable[[], float] = time.monotonic,
        poll_seconds: float = 0.5,
    ) -> None:
        self._deployment = deployment
        self._driver = driver
        self._ready = ready
        self._clock = clock
        self._poll_seconds = poll_seconds
        # Configuration digests are keyed per process: nothing derivable leaves memory.
        self._digest_key = secrets.token_bytes(32)
        self._current: dict[tuple[str, str, str], _Runner] = {}
        self._by_id: dict[str, _Runner] = {}
        self._locks: dict[tuple[str, str, str], asyncio.Lock] = {}
        self._lock_users: dict[tuple[str, str, str], int] = {}

    @staticmethod
    def _key(server: MCPServerRuntime, holder: str) -> tuple[str, str, str]:
        scope = server.credential_scope
        if scope is None:
            owner = "global"
        else:
            owner = f"team:{scope.team_id}" if scope.team_id else f"user:{scope.user_id}"
        return server.id, owner, holder

    def _digest(self, server: MCPServerRuntime, env: Mapping[str, str]) -> str:
        material = json.dumps(
            [server.command, list(server.args or ()), sorted(env.items())], ensure_ascii=False
        ).encode()
        return hmac.new(self._digest_key, material, hashlib.sha256).hexdigest()

    @contextlib.asynccontextmanager
    async def _locked(self, key: tuple[str, str, str]):
        lock = self._locks.setdefault(key, asyncio.Lock())
        self._lock_users[key] = self._lock_users.get(key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            users = self._lock_users[key] - 1
            if users:
                self._lock_users[key] = users
            else:
                # Nobody waits on it: drop it unless a runner still lives there.
                del self._lock_users[key]
                if key not in self._current:
                    self._locks.pop(key, None)

    async def ensure(
        self, server: MCPServerRuntime, *, env: Mapping[str, str], holder: str
    ) -> McpRunnerEndpoint:
        key = self._key(server, holder)
        digest = self._digest(server, env)
        async with self._locked(key):
            current = self._current.get(key)
            if (
                current is not None
                and current.digest == digest
                and await self._driver.alive(current.endpoint.runner_id)
            ):
                current.holders += 1
                current.last_used = self._clock()
                return current.endpoint
            if current is not None:
                # Record changed (or the runner died): never reused again.
                await self._retire(current)
            if len(self._by_id) >= self._deployment.max_runners:
                raise McpRunnerError(
                    MCP_RUNNER_LIMIT_REACHED,
                    f"this kernel already runs {self._deployment.max_runners} mcp-runners "
                    "(MCP_RUNNER_MAX_RUNNERS)",
                )
            runner = await self._start(server, env, digest, key)
            runner.holders = 1
            self._current[key] = runner
            self._by_id[runner.endpoint.runner_id] = runner
            return runner.endpoint

    async def _start(
        self,
        server: MCPServerRuntime,
        env: Mapping[str, str],
        digest: str,
        key: tuple[str, str, str],
    ) -> _Runner:
        name = f"{self._deployment.name_prefix}-{secrets.token_hex(8)}"
        token = secrets.token_urlsafe(32)
        environment = build_runner_environment(self._deployment, server, env, token)
        try:
            address = await self._driver.create(name, environment)
            endpoint = McpRunnerEndpoint(
                runner_id=name, url=f"http://{address}:{RUNNER_PORT}/mcp", token=token
            )
            deadline = self._clock() + self._deployment.ready_timeout_seconds
            while not await self._ready(endpoint):
                if self._clock() >= deadline:
                    raise McpRunnerError(
                        MCP_RUNNER_START_TIMEOUT,
                        "runner did not become ready (check the MCP command and image)",
                    )
                await asyncio.sleep(self._poll_seconds)
        except BaseException as error:
            # Never leave a half-started runner behind, cancellation included.
            # Shielded: a second cancellation cannot interrupt the delete.
            await asyncio.shield(self._stop(name))
            if isinstance(error, McpRunnerError) or not isinstance(error, Exception):
                raise
            raise McpRunnerError(
                MCP_RUNNER_LAUNCH_FAILED, f"runner start failed ({type(error).__name__})"
            ) from None
        logger.info("mcp-runner %s started for MCP integration %s", name, server.id)
        return _Runner(key=key, endpoint=endpoint, digest=digest, last_used=self._clock())

    async def _retire(self, runner: _Runner) -> None:
        """Caller holds the runner key's lock."""
        runner.retired = True
        if self._current.get(runner.key) is runner:
            del self._current[runner.key]
        if runner.holders <= 0:
            await self._discard(runner)

    async def _discard(self, runner: _Runner) -> None:
        self._by_id.pop(runner.endpoint.runner_id, None)
        await self._stop(runner.endpoint.runner_id)

    async def _stop(self, name: str) -> None:
        try:
            await self._driver.delete(name)
        except Exception as error:  # noqa: BLE001 - the runner also exits when idle
            logger.warning("mcp-runner %s stop failed: %s", name, type(error).__name__)

    async def release(self, endpoint: McpRunnerEndpoint) -> None:
        runner = self._by_id.get(endpoint.runner_id)
        if runner is None:
            return
        async with self._locked(runner.key):
            runner.holders = max(0, runner.holders - 1)
            runner.last_used = self._clock()
            if runner.holders == 0:
                # Its holder (manager) is gone: nobody can reuse this runner.
                await self._retire(runner)

    async def reap_idle(self) -> None:
        now = self._clock()
        for runner in list(self._by_id.values()):
            async with self._locked(runner.key):
                if (
                    runner.endpoint.runner_id in self._by_id
                    and runner.holders == 0
                    and now - runner.last_used >= self._deployment.idle_seconds
                ):
                    await self._retire(runner)
        reap_orphans = getattr(self._driver, "reap_orphans", None)
        if reap_orphans is not None:
            try:
                removed = await reap_orphans(frozenset(self._by_id))
            except Exception as error:  # noqa: BLE001 - retried on the next pass
                logger.warning("mcp-runner orphan reap failed: %s", type(error).__name__)
            else:
                for name in removed:
                    logger.info("mcp-runner %s reaped (not running, not tracked)", name)

    async def shutdown(self) -> None:
        for runner in list(self._by_id.values()):
            async with self._locked(runner.key):
                runner.holders = 0
                await self._retire(runner)

    @property
    def runner_ids(self) -> frozenset[str]:
        return frozenset(self._by_id)


def build_mcp_runner_launcher(settings: DeploymentSettings) -> McpRunnerPool | None:
    """The configured launcher, or ``None`` (stdio then fails MCP_RUNNER_NOT_CONFIGURED)."""
    deployment = McpRunnerDeployment.from_settings(settings)
    if deployment is None:
        return None
    if deployment.driver == "kubernetes":
        return McpRunnerPool(deployment, KubernetesRunnerDriver(deployment))
    broker_url = settings.sandbox_broker_url.strip()
    if not broker_url:
        # Docker runners only through the broker (no Docker socket in the kernel).
        return None
    return McpRunnerPool(deployment, BrokerRunnerDriver(broker_url, settings.sandbox_broker_token))


__all__ = [
    "RUNNER_LABEL",
    "RUNNER_PORT",
    "BrokerRunnerDriver",
    "CreateMcpRunnerRequest",
    "KubernetesRunnerDriver",
    "McpRunnerDeployment",
    "McpRunnerPool",
    "build_docker_runner_config",
    "build_kubernetes_runner_objects",
    "build_mcp_runner_launcher",
    "build_runner_environment",
    "runner_name_pattern",
]
