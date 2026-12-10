"""stdio MCP integrations run in an mcp-runner, not in the kernel process (P4-A22).

A local launcher starts the real ``mcp-runner`` (``python -m app.main``) with
the repository's stdio fixture server as its child; the manager connects to
it over streamable HTTP. The kernel (test) process never spawns the MCP
server itself, the integration ``env`` reaches only the runner, elicitation
round-trips through the runner, and without a launcher stdio fails typed
instead of silently running in-process.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import psutil
import pytest

from app.application.ports.mcp_ports import InvocationRef, McpInputAnswer
from app.application.ports.mcp_runner import McpRunnerEndpoint
from app.domain.models.integration_runtime import MCPRuntime, MCPServerRuntime, MCPTransport
from app.infrastructure.external.tools.mcp_client import MCPClientManager
from app.infrastructure.external.tools.mcp_runner_launcher import (
    McpRunnerDeployment,
    build_runner_environment,
)

RUNNER_ROOT = Path(__file__).resolve().parents[6] / "mcp-runner"
FIXTURE = RUNNER_ROOT / "tests" / "stdio_fixture_server.py"
SERVICE_SECRET = "svc-" + "s" * 24

pytestmark = pytest.mark.skipif(not FIXTURE.exists(), reason="mcp-runner sources missing")


def _deployment() -> McpRunnerDeployment:
    return McpRunnerDeployment(
        driver="docker",
        image="opencitadel-mcp-runner",
        name_prefix="opencitadel-mcp-runner",
        network=None,
        docker_runtime=None,
        runtime_class_name=None,
        namespace="default",
        http_proxy="http://egress:3128",
        https_proxy="http://egress:3128",
        no_proxy="localhost",
        memory_limit="512m",
        cpu_limit=0.5,
        pids_limit=256,
        idle_seconds=600,
        ready_timeout_seconds=20,
    )


class LocalRunnerLauncher:
    """Launcher stand-in: the real runner as a local process (no container)."""

    def __init__(self) -> None:
        self.ensured: list[tuple[str, dict[str, str]]] = []
        self.holders: list[str] = []
        self.environments: list[dict[str, str]] = []
        self.released: list[str] = []
        self.processes: list[subprocess.Popen] = []

    async def ensure(self, server: MCPServerRuntime, *, env: Mapping[str, str], holder: str):
        self.ensured.append((server.id, dict(env)))
        self.holders.append(holder)
        token = secrets.token_urlsafe(32)
        environment = build_runner_environment(_deployment(), server, env, token)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        environment.update(
            {
                "PATH": os.environ.get("PATH", ""),
                "HOME": os.environ.get("HOME", "/tmp"),
                "HTTP_PROXY": "",
                "HTTPS_PROXY": "",
                "http_proxy": "",
                "https_proxy": "",
                "MCP_RUNNER_HOST": "127.0.0.1",
                "MCP_RUNNER_PORT": str(port),
                "PYTHONPATH": str(RUNNER_ROOT),
            }
        )
        self.environments.append(environment)
        process = subprocess.Popen(  # noqa: ASYNC220 - starts instantly, test only
            [sys.executable, "-m", "app.main"],
            cwd=RUNNER_ROOT,
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.processes.append(process)
        endpoint = McpRunnerEndpoint(
            runner_id=f"local-{port}", url=f"http://127.0.0.1:{port}/mcp", token=token
        )
        deadline = time.monotonic() + 20
        async with httpx.AsyncClient(trust_env=False) as client:
            while time.monotonic() < deadline:
                try:
                    if (await client.get(f"http://127.0.0.1:{port}/healthz")).status_code == 200:
                        return endpoint
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.1)
        raise AssertionError("runner did not start")

    async def release(self, endpoint: McpRunnerEndpoint) -> None:
        self.released.append(endpoint.runner_id)

    async def reap_idle(self) -> None:
        return None

    async def shutdown(self) -> None:
        for process in self.processes:
            if process.poll() is None:
                process.terminate()
                process.wait(10)


@pytest.fixture
async def launcher():
    local = LocalRunnerLauncher()
    yield local
    await local.shutdown()


def _runtime() -> MCPRuntime:
    server = MCPServerRuntime(
        id="srv-stdio",
        name="fixture",
        transport=MCPTransport.STDIO,
        command=sys.executable,
        args=(str(FIXTURE),),
        env={"SERVICE_SECRET": SERVICE_SECRET},
    )
    return MCPRuntime(servers={server.id: server})


class Answers:
    def __init__(self) -> None:
        self.requests: list[dict] = []

    async def request(self, **request) -> McpInputAnswer:
        self.requests.append(request)
        return McpInputAnswer(action="accept", content={"name": "张三"})


def _manager(**kwargs) -> MCPClientManager:
    return MCPClientManager(
        runtime=_runtime(),
        connect_timeout=timedelta(seconds=10),
        tool_timeout=timedelta(seconds=20),
        **kwargs,
    )


def _fixture_children() -> list[psutil.Process]:
    """Processes running the MCP fixture that are direct children of this process."""
    found = []
    for child in psutil.Process().children(recursive=False):
        try:
            if any(str(FIXTURE) in part for part in child.cmdline()):
                found.append(child)
        except psutil.Error:
            continue
    return found


@pytest.mark.asyncio
async def test_stdio_record_launches_runner_and_connects_over_http(launcher):
    manager = _manager(runner_launcher=launcher)
    await manager.initialize()
    try:
        assert manager.connection_errors == {}
        names = {tool["function"]["name"] for tool in await manager.get_all_tools()}
        assert "mcp_fixture_echo" in names
        result = await manager.invoke("mcp_fixture_echo", {"text": "hi"})
        assert result.success, result.message
        assert "hi" in json.dumps(result.data, ensure_ascii=False)
        # The MCP server is the runner's child, never this (kernel) process's.
        assert _fixture_children() == []
        runner = psutil.Process(launcher.processes[0].pid)
        assert any(
            str(FIXTURE) in " ".join(child.cmdline()) for child in runner.children(recursive=True)
        )
    finally:
        await manager.cleanup()
    assert launcher.released == [f"local-{launcher.environments[0]['MCP_RUNNER_PORT']}"]


@pytest.mark.asyncio
async def test_runner_env_contains_only_that_integration_secrets(launcher):
    manager = _manager(runner_launcher=launcher)
    await manager.initialize()
    try:
        result = await manager.invoke("mcp_fixture_echo", {"text": "x"})
    finally:
        await manager.cleanup()
    (environment,) = launcher.environments
    # Runner env: the integration env + runner settings; nothing from the kernel.
    assert environment["SERVICE_SECRET"] == SERVICE_SECRET
    kernel_only = {"POSTGRES_PASSWORD", "API_KEY_SECRET", "SECRETS_KEK", "SANDBOX_BROKER_TOKEN"}
    assert kernel_only.isdisjoint(environment)
    assert SERVICE_SECRET not in os.environ.values()
    # The secret is in the child's environment; the runner's own settings
    # (token) are not in it (same uid: the child could read /proc/1/environ).
    rendered = json.dumps(result.data, ensure_ascii=False)
    assert SERVICE_SECRET in rendered
    assert "MCP_RUNNER_TOKEN" not in rendered
    assert environment["MCP_RUNNER_TOKEN"] not in rendered


@pytest.mark.asyncio
async def test_elicitation_round_trips_through_runner(launcher):
    answers = Answers()
    manager = _manager(runner_launcher=launcher, input_requests=answers)
    await manager.initialize()
    from datetime import UTC, datetime

    invocation = InvocationRef(
        run_id=uuid4(),
        invocation_id=uuid4(),
        activity_id=uuid4(),
        deadline=datetime.now(UTC) + timedelta(seconds=60),
    )
    try:
        result = await manager.invoke("mcp_fixture_ask", {}, invocation=invocation)
    finally:
        await manager.cleanup()
    assert result.success, result.message
    assert "张三" in json.dumps(result.data, ensure_ascii=False)
    (request,) = answers.requests
    assert request["invocation_id"] == invocation.invocation_id
    assert request["server"] == "fixture"


@pytest.mark.asyncio
async def test_stdio_without_launcher_fails_typed_not_in_process():
    manager = _manager()
    await manager.initialize()
    try:
        assert "MCP_RUNNER_NOT_CONFIGURED" in manager.connection_errors["fixture"]
        assert _fixture_children() == []
    finally:
        await manager.cleanup()


@pytest.mark.asyncio
async def test_dev_mode_in_process_logs_warning(caplog):
    manager = _manager(stdio_in_process=True)
    with caplog.at_level(logging.WARNING):
        await manager.initialize()
    try:
        assert manager.connection_errors == {}
        assert "MCP stdio running in kernel process (development only)" in caplog.text
        result = await manager.invoke("mcp_fixture_echo", {"text": "dev"})
        assert result.success
    finally:
        await manager.cleanup()


class PerInvocationAnswers:
    """Answers each elicitation with the name bound to its invocation."""

    def __init__(self, names: dict) -> None:
        self.names = names
        self.requests: list[dict] = []

    async def request(self, **request) -> McpInputAnswer:
        self.requests.append(request)
        await asyncio.sleep(0.2)  # both calls are in flight at the same time
        return McpInputAnswer(
            action="accept", content={"name": self.names[request["invocation_id"]]}
        )


@pytest.mark.asyncio
async def test_two_managers_on_one_record_get_separate_runners_and_elicitations(launcher):
    from datetime import UTC, datetime

    deadline = datetime.now(UTC) + timedelta(seconds=60)
    first_inv = InvocationRef(
        run_id=uuid4(), invocation_id=uuid4(), activity_id=uuid4(), deadline=deadline
    )
    second_inv = InvocationRef(
        run_id=uuid4(), invocation_id=uuid4(), activity_id=uuid4(), deadline=deadline
    )
    answers = PerInvocationAnswers({first_inv.invocation_id: "甲", second_inv.invocation_id: "乙"})
    first = _manager(runner_launcher=launcher, input_requests=answers)
    second = _manager(runner_launcher=launcher, input_requests=answers)
    await asyncio.gather(first.initialize(), second.initialize())
    try:
        results = await asyncio.gather(
            first.invoke("mcp_fixture_ask", {}, invocation=first_inv),
            second.invoke("mcp_fixture_ask", {}, invocation=second_inv),
        )
        pids = await asyncio.gather(
            first.invoke("mcp_fixture_pid", {}), second.invoke("mcp_fixture_pid", {})
        )
    finally:
        await asyncio.gather(first.cleanup(), second.cleanup())
    # Same record and scope, two managers: two holders, two runners, two children.
    assert len(set(launcher.holders)) == 2
    assert len(launcher.processes) == 2
    first_pid, second_pid = (json.dumps(item.data) for item in pids)
    assert first_pid != second_pid
    # Each elicitation reached its own manager and invocation, answered in kind.
    assert "甲" in json.dumps(results[0].data, ensure_ascii=False)
    assert "乙" in json.dumps(results[1].data, ensure_ascii=False)
    assert {request["invocation_id"] for request in answers.requests} == {
        first_inv.invocation_id,
        second_inv.invocation_id,
    }
