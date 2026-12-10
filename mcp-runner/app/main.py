"""OpenCitadel mcp-runner: one stdio MCP server behind authenticated streamable HTTP.

Configuration comes from the environment the launcher sets on the container:

* ``MCP_RUNNER_COMMAND`` / ``MCP_RUNNER_ARGS`` (JSON array of strings): the
  stdio MCP server to run (exactly one child per runner);
* ``MCP_RUNNER_TOKEN``: the per-runner bearer token (>= 32 characters). It is
  compared in constant time and never logged. It is left out of the child's
  environment, but the child runs under the same uid and could read it from
  the runner process (``/proc``); it guards the endpoint against other callers
  (sandboxes, other workloads), not against the served process itself;
* every other ``MCP_RUNNER_*`` variable tunes the runner (port, idle exit,
  request size); all remaining variables (the integration's ``env`` injected
  by the kernel's credential proxy, ``HTTP(S)_PROXY``, ``HOME`` ...) form the
  child's environment.

The child's stdout/stdin carry MCP; ``/mcp`` relays them over streamable HTTP
(see ``app.bridge``). When the child exits the runner exits with status 1;
SIGTERM stops the HTTP server and then the child; with
``MCP_RUNNER_IDLE_SECONDS`` set the runner exits after that long without any
client connection.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import os
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

import anyio
from anyio.abc import TaskGroup, TaskStatus
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server.streamable_http import MCP_SESSION_ID_HEADER, StreamableHTTPServerTransport

from app.bridge import ChildBridge

logger = logging.getLogger("mcp_runner")

ENV_PREFIX = "MCP_RUNNER_"
MIN_TOKEN_LENGTH = 32
DEFAULT_PORT = 8090
DEFAULT_MAX_REQUEST_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_SESSIONS = 8
MCP_PATH = "/mcp"
HEALTH_PATH = "/healthz"
EXIT_CHILD_ENDED = 1

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]


class RunnerConfigError(ValueError):
    """The runner environment is incomplete or invalid (message names the variable only)."""


def _positive_int(environ: Mapping[str, str], name: str, default: int, *, minimum: int) -> int:
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise RunnerConfigError(f"{name} must be an integer") from None
    if value < minimum:
        raise RunnerConfigError(f"{name} must be >= {minimum}")
    return value


@dataclass(frozen=True, slots=True)
class RunnerConfig:
    command: str
    args: tuple[str, ...]
    token: str = field(repr=False)
    child_env: Mapping[str, str] = field(repr=False)
    host: str = "0.0.0.0"
    port: int = DEFAULT_PORT
    max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES
    max_sessions: int = DEFAULT_MAX_SESSIONS
    idle_seconds: int = 0

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> RunnerConfig:
        command = environ.get("MCP_RUNNER_COMMAND", "").strip()
        if not command:
            raise RunnerConfigError("MCP_RUNNER_COMMAND is required")
        try:
            args = json.loads(environ.get("MCP_RUNNER_ARGS", "") or "[]")
        except json.JSONDecodeError:
            raise RunnerConfigError("MCP_RUNNER_ARGS must be a JSON array of strings") from None
        if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
            raise RunnerConfigError("MCP_RUNNER_ARGS must be a JSON array of strings")
        token = environ.get("MCP_RUNNER_TOKEN", "")
        if len(token) < MIN_TOKEN_LENGTH:
            raise RunnerConfigError(
                f"MCP_RUNNER_TOKEN must contain at least {MIN_TOKEN_LENGTH} characters"
            )
        return cls(
            command=command,
            args=tuple(args),
            token=token,
            child_env={k: v for k, v in environ.items() if not k.startswith(ENV_PREFIX)},
            host=environ.get("MCP_RUNNER_HOST", "").strip() or "0.0.0.0",
            port=_positive_int(environ, "MCP_RUNNER_PORT", DEFAULT_PORT, minimum=1),
            max_request_bytes=_positive_int(
                environ, "MCP_RUNNER_MAX_REQUEST_BYTES", DEFAULT_MAX_REQUEST_BYTES, minimum=1024
            ),
            max_sessions=_positive_int(
                environ, "MCP_RUNNER_MAX_SESSIONS", DEFAULT_MAX_SESSIONS, minimum=1
            ),
            idle_seconds=_positive_int(environ, "MCP_RUNNER_IDLE_SECONDS", 0, minimum=0),
        )


async def _respond(send: Send, status: int, body: dict[str, Any], headers: tuple = ()) -> None:
    payload = json.dumps(body).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode()),
                *headers,
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


class RunnerApp:
    """ASGI app: ``/healthz`` (no auth, no detail) and bearer-gated ``/mcp``."""

    def __init__(
        self,
        config: RunnerConfig,
        *,
        request_exit: Callable[[int], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._expected = f"Bearer {config.token}".encode()
        self._request_exit = request_exit or (lambda _code: None)
        self._clock = clock
        self._task_group: TaskGroup | None = None
        self._bridge: ChildBridge | None = None
        self._transports: dict[str, StreamableHTTPServerTransport] = {}
        self._session_lock = anyio.Lock()
        self._active_requests = 0
        self._last_activity = clock()
        self.child_alive = False
        self.exit_code: int | None = None

    # ---- lifecycle ---------------------------------------------------------

    def _exit(self, code: int) -> None:
        if self.exit_code is None:
            self.exit_code = code
        self._request_exit(code)

    @contextlib.asynccontextmanager
    async def running(self):
        """Start the child and the relay; stop both on exit (graceful shutdown)."""
        parameters = StdioServerParameters(
            command=self.config.command,
            args=list(self.config.args),
            env=dict(self.config.child_env),
        )
        async with stdio_client(parameters) as (child_read, child_write):
            self.child_alive = True
            self._bridge = ChildBridge(child_write)
            async with anyio.create_task_group() as group:
                self._task_group = group
                group.start_soon(self._watch_child, child_read)
                if self.config.idle_seconds:
                    group.start_soon(self._watch_idle)
                try:
                    yield self
                finally:
                    for transport in list(self._transports.values()):
                        with contextlib.suppress(Exception):
                            await transport.terminate()
                    group.cancel_scope.cancel()
            self.child_alive = False

    async def _watch_child(self, child_read) -> None:
        assert self._bridge is not None
        await self._bridge.pump_child(child_read)
        self.child_alive = False
        logger.error("MCP server process ended; runner exits")
        self._exit(EXIT_CHILD_ENDED)

    async def _watch_idle(self) -> None:
        idle = self.config.idle_seconds
        while True:
            await anyio.sleep(min(5.0, max(0.05, idle / 4)))
            if self._active_requests == 0 and self._clock() - self._last_activity >= idle:
                logger.info("no client for %ss; runner exits", idle)
                self._exit(0)
                return

    # ---- ASGI --------------------------------------------------------------

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        if scope["type"] != "http":
            return
        path = scope.get("path", "")
        if path == HEALTH_PATH and scope.get("method") == "GET":
            status = 200 if self.child_alive else 503
            await _respond(send, status, {"ok": self.child_alive})
            return
        if path != MCP_PATH:
            await _respond(send, 404, {"error": "not found"})
            return
        if not self._authorized(scope):
            await _respond(
                send, 401, {"error": "unauthorized"}, ((b"www-authenticate", b"Bearer"),)
            )
            return
        self._active_requests += 1
        self._last_activity = self._clock()
        try:
            await self._handle_mcp(scope, receive, send)
        finally:
            self._active_requests -= 1
            self._last_activity = self._clock()

    async def _lifespan(self, receive: Receive, send: Send) -> None:
        message = await receive()
        if message["type"] != "lifespan.startup":
            return
        try:
            async with self.running():
                await send({"type": "lifespan.startup.complete"})
                while (await receive())["type"] != "lifespan.shutdown":
                    pass
        except Exception as error:  # noqa: BLE001 - startup failure ends the runner
            logger.error("runner failed: %s", type(error).__name__)
            if not self.child_alive and self.exit_code is None:
                await send({"type": "lifespan.startup.failed", "message": type(error).__name__})
                return
        await send({"type": "lifespan.shutdown.complete"})

    def _authorized(self, scope: Scope) -> bool:
        provided = b""
        for name, value in scope.get("headers") or ():
            if name.lower() == b"authorization":
                provided = value
                break
        return hmac.compare_digest(provided, self._expected)

    async def _bounded_body(self, scope: Scope, receive: Receive, send: Send) -> Receive | None:
        """Buffer a POST body up to the limit; ``None`` after answering 413."""
        limit = self.config.max_request_bytes
        for name, value in scope.get("headers") or ():
            if name.lower() == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = limit + 1
                if declared > limit:
                    await _respond(send, 413, {"error": "request too large"})
                    return None
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return None
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > limit:
                await _respond(send, 413, {"error": "request too large"})
                return None
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        delivered = False

        async def replay() -> dict[str, Any]:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        return replay

    async def _handle_mcp(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("method") == "POST":
            bounded = await self._bounded_body(scope, receive, send)
            if bounded is None:
                return
            receive = bounded
        session_id = None
        for name, value in scope.get("headers") or ():
            if name.lower() == MCP_SESSION_ID_HEADER.encode():
                session_id = value.decode("latin-1")
                break
        if session_id is not None:
            transport = self._transports.get(session_id)
            if transport is None:
                await _respond(send, 404, {"error": "session not found"})
                return
            await transport.handle_request(scope, receive, send)
            return
        if scope.get("method") != "POST":
            await _respond(send, 400, {"error": "missing session"})
            return
        transport = await self._open_session(send)
        if transport is not None:
            await transport.handle_request(scope, receive, send)

    async def _open_session(self, send: Send) -> StreamableHTTPServerTransport | None:
        if self._task_group is None or self._bridge is None or not self.child_alive:
            await _respond(send, 503, {"error": "runner not ready"})
            return None
        async with self._session_lock:
            if len(self._transports) >= self.config.max_sessions:
                await _respond(send, 503, {"error": "too many sessions"})
                return None
            transport = StreamableHTTPServerTransport(mcp_session_id=uuid4().hex)
            assert transport.mcp_session_id is not None
            self._transports[transport.mcp_session_id] = transport
            await self._task_group.start(self._run_session, transport)
            return transport

    async def _run_session(
        self,
        transport: StreamableHTTPServerTransport,
        *,
        task_status: TaskStatus[None] = anyio.TASK_STATUS_IGNORED,
    ) -> None:
        session_id = transport.mcp_session_id or ""
        assert self._bridge is not None
        try:
            async with transport.connect() as (read, write):
                task_status.started()
                await self._bridge.serve_session(session_id, read, write)
        except Exception as error:
            logger.warning("client session ended with %s", type(error).__name__, exc_info=True)
        finally:
            self._transports.pop(session_id, None)


def build_server(config: RunnerConfig):
    """The uvicorn server and the app (exposed for tests)."""
    import uvicorn

    server: uvicorn.Server | None = None

    def request_exit(_code: int) -> None:
        if server is not None:
            server.should_exit = True

    app = RunnerApp(config, request_exit=request_exit)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=config.host,
            port=config.port,
            lifespan="on",
            access_log=False,
            log_level="info",
            timeout_graceful_shutdown=10,
        )
    )
    return server, app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        config = RunnerConfig.from_env(os.environ)
    except RunnerConfigError as error:
        logger.error("invalid configuration: %s", error)
        sys.exit(2)
    # Not inherited by the child's environment. The child runs under the same
    # uid, so it could still read it from this process (/proc/1/environ): the
    # token authenticates callers of the endpoint, not the served process.
    for key in [key for key in os.environ if key.startswith(ENV_PREFIX)]:
        os.environ.pop(key, None)
    server, app = build_server(config)
    server.run()
    if app.exit_code is not None:
        sys.exit(app.exit_code)
    if not server.started:
        sys.exit(3)


if __name__ == "__main__":
    main()
