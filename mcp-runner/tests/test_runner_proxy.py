"""The runner process end to end: a real stdio MCP child behind streamable HTTP.

Each test starts ``python -m app.main`` with a local stdio fixture server as
its child and talks to it with the MCP SDK's streamable HTTP client, the same
client the kernel uses.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import warnings
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client

from app.main import RunnerConfig, RunnerConfigError

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).with_name("stdio_fixture_server.py")
TOKEN = "t" * 40


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Runner:
    def __init__(self, process: subprocess.Popen, port: int) -> None:
        self.process = process
        self.port = port
        self.url = f"http://127.0.0.1:{port}/mcp"

    def wait(self, timeout: float = 15) -> int:
        return self.process.wait(timeout=timeout)


def _start(**extra: str) -> Runner:
    port = _free_port()
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", "/tmp"),
        "MCP_RUNNER_COMMAND": sys.executable,
        "MCP_RUNNER_ARGS": json.dumps([str(FIXTURE)]),
        "MCP_RUNNER_TOKEN": TOKEN,
        "MCP_RUNNER_HOST": "127.0.0.1",
        "MCP_RUNNER_PORT": str(port),
        "SERVICE_SECRET": "svc-value-123",
        "PYTHONPATH": str(ROOT),
        **extra,
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "app.main"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    runner = Runner(process, port)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if process.poll() is not None:
            out = process.stdout.read().decode() if process.stdout else ""
            raise AssertionError(f"runner exited early ({process.returncode}): {out}")
        try:
            if httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=1).status_code == 200:
                return runner
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    process.kill()
    raise AssertionError("runner did not become healthy")


@pytest.fixture
def runner():
    started = _start()
    yield started
    if started.process.poll() is None:
        started.process.terminate()
        try:
            started.wait(10)
        except subprocess.TimeoutExpired:
            started.process.kill()
    if started.process.stdout:
        started.process.stdout.close()


@asynccontextmanager
async def _session(runner: Runner, *, token: str = TOKEN, elicitation=None):
    async with (
        httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(30, read=300),
            trust_env=False,
        ) as http_client,
        streamable_http_client(runner.url, http_client=http_client) as (read, write, _),
        ClientSession(read, write, elicitation_callback=elicitation) as session,
    ):
        await session.initialize()
        yield session


def _post_initialize(runner: Runner, headers: dict[str, str]) -> httpx.Response:
    return httpx.post(
        runner.url,
        headers={
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            **headers,
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "1"},
            },
        },
        timeout=5,
    )


def test_runner_rejects_missing_bearer(runner):
    assert _post_initialize(runner, {}).status_code == 401
    assert _post_initialize(runner, {"Authorization": "Bearer " + "x" * 40}).status_code == 401
    assert _post_initialize(runner, {"Authorization": TOKEN}).status_code == 401
    # The health probe needs no token and reveals nothing beyond liveness.
    health = httpx.get(f"http://127.0.0.1:{runner.port}/healthz", timeout=2)
    assert health.json() == {"ok": True}


def test_runner_rejects_oversized_request(runner):
    response = httpx.post(
        runner.url,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        content=b"{" + b" " * (5 * 1024 * 1024) + b"}",
        timeout=10,
    )
    assert response.status_code == 413


def test_config_requires_strong_token_and_json_args():
    base = {"MCP_RUNNER_COMMAND": "x", "MCP_RUNNER_TOKEN": TOKEN}
    assert RunnerConfig.from_env(base).args == ()
    with pytest.raises(RunnerConfigError, match="MCP_RUNNER_TOKEN"):
        RunnerConfig.from_env({**base, "MCP_RUNNER_TOKEN": "short"})
    with pytest.raises(RunnerConfigError, match="MCP_RUNNER_ARGS"):
        RunnerConfig.from_env({**base, "MCP_RUNNER_ARGS": "a b"})
    config = RunnerConfig.from_env({**base, "API_KEY": "v"})
    assert TOKEN not in repr(config)
    assert "MCP_RUNNER_TOKEN" not in config.child_env
    assert config.child_env == {"API_KEY": "v"}


async def test_tools_and_meta_round_trip_and_child_env_has_no_runner_token(runner):
    async with _session(runner) as session:
        names = [tool.name for tool in (await session.list_tools()).tools]
        assert names == ["echo", "pid", "ask", "crash", "long"]
        traceparent = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
        result = await session.call_tool("echo", {"text": "hi"}, meta={"traceparent": traceparent})
    data = result.structuredContent
    assert data["text"] == "hi"
    assert data["meta"]["traceparent"] == traceparent
    # The integration env reaches the child's environment; runner settings
    # (token) are not in it (the same-uid child could still read /proc/1/environ).
    assert data["service_secret"] == "svc-value-123"
    assert not [key for key in data["env"] if key.startswith("MCP_RUNNER_")]


async def test_elicitation_round_trips_through_runner(runner):
    seen: list[str] = []

    async def answer(_context, params):
        seen.append(params.message)
        return types.ElicitResult(action="accept", content={"name": "张三"})

    async with _session(runner, elicitation=answer) as session:
        result = await session.call_tool("ask", {})
    assert seen == ["收件人？"]
    assert result.structuredContent == {"action": "accept", "content": {"name": "张三"}}


async def test_elicitation_refused_when_client_offers_none(runner):
    async with _session(runner) as session:
        result = await session.call_tool("ask", {})
    # The child's elicit got an error from the runner instead of a guessed answer.
    assert result.isError


async def test_experimental_tasks_round_trip(runner):
    async with _session(runner) as session:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            features = session.experimental
            created = await features.call_tool_as_task("long", {"text": "r"}, ttl=60000)
            task_id = created.task.taskId
            status = await features.get_task(task_id)
        payload = await session.send_request(
            types.ClientRequest(
                types.GetTaskPayloadRequest(
                    params=types.GetTaskPayloadRequestParams(taskId=task_id)
                )
            ),
            types.CallToolResult,
        )
    assert status.status == "completed"
    assert payload.structuredContent == {"task": task_id, "text": "r"}


async def test_sessions_share_one_child_and_task_survives_reconnect(runner):
    async with _session(runner) as first:
        pid = (await first.call_tool("pid", {})).structuredContent["pid"]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            task_id = (
                await first.experimental.call_tool_as_task("long", {"text": "x"})
            ).task.taskId
    async with _session(runner) as second:
        assert (await second.call_tool("pid", {})).structuredContent["pid"] == pid
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            assert (await second.experimental.get_task(task_id)).status == "completed"


async def test_child_exit_stops_runner(runner):
    async with _session(runner) as session:
        pid = (await session.call_tool("pid", {})).structuredContent["pid"]
        with pytest.raises(Exception):  # noqa: B017, PT011 - the transport just drops
            await session.call_tool("crash", {}, read_timeout_seconds=timedelta(seconds=5))
    assert runner.wait(15) == 1
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_sigterm_stops_runner_and_child(runner):
    import anyio

    async def child_pid() -> int:
        async with _session(runner) as session:
            return (await session.call_tool("pid", {})).structuredContent["pid"]

    pid = anyio.run(child_pid)
    runner.process.send_signal(signal.SIGTERM)
    # uvicorn finishes its graceful shutdown, then re-raises the signal.
    assert runner.wait(20) in {0, -signal.SIGTERM}
    output = runner.process.stdout.read().decode() if runner.process.stdout else ""
    assert "Application shutdown complete" in output
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_idle_runner_exits():
    started = _start(MCP_RUNNER_IDLE_SECONDS="1")
    try:
        assert started.wait(15) == 0
    finally:
        if started.process.poll() is None:
            started.process.kill()
        if started.process.stdout:
            started.process.stdout.close()
