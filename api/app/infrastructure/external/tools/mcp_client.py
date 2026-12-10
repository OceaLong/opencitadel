# MCP SDK is loaded lazily because it is execution-kernel-only.
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.application.ports.crypto import OutboundNetworkPolicy
from app.application.ports.mcp_ports import (
    MAX_INPUT_REQUESTS_PER_INVOCATION,
    MCP_ELICITATION_TIMEOUT,
    MCP_INPUT_NOT_ALLOWED,
    InvocationRef,
    McpElicitationTimeout,
    McpInputNotAllowed,
    McpInputRequestPort,
    McpNegotiation,
    McpNegotiationStore,
    McpTaskPort,
    McpTaskRef,
    current_mcp_invocation,
    current_mcp_task_journal,
    sanitize_message,
    sanitize_requested_schema,
    valid_task_id,
    validate_answer,
)
from app.application.ports.mcp_runner import (
    MCP_RUNNER_NOT_CONFIGURED,
    McpRunnerEndpoint,
    McpRunnerError,
    McpRunnerLauncher,
)
from app.application.ports.trace_context import current_traceparent_value
from app.application.services.credential_proxy import record_credential_leak_blocked
from app.domain.errors import NotFoundError
from app.domain.models.integration_runtime import (
    MCPRuntime,
    MCPServerRuntime,
    MCPTransport,
)
from app.domain.models.secret_ref import looks_like_secret_ref
from app.domain.models.tool_policy import (
    CONSERVATIVE_TOOL_POLICY,
    ToolExecutionPolicy,
)
from app.domain.models.tool_result import ToolResult
from app.domain.services.tools.credential_patterns import (
    CredentialLeakBlocked,
    credential_kinds,
    redact_text,
    scan_for_credentials,
)
from app.domain.services.tools.injection_heuristics import sanitize_schema_descriptions
from app.domain.services.tools.mcp import MCP_TASK_PENDING
from app.domain.services.tools.secret_scanner import scan_and_redact
from app.domain.services.tools.untrusted import json_depth, truncate_and_wrap
from app.domain.utils.mcp_url import validate_mcp_http_url
from app.infrastructure.security.outbound_http import (
    DEFAULT_OUTBOUND_NETWORK_POLICY,
    create_ssrf_safe_mcp_client,
)

if TYPE_CHECKING:
    from mcp import ClientSession, Tool

"""Transport lifecycle for an already-validated MCP Integration runtime.

The manager owns sessions and tool-schema caches for one immutable snapshot.
Stable IDs select resources while display names remain the agent tool namespace.
"""

logger = logging.getLogger(__name__)

_MAX_TOOL_NAME_LEN = 64
_INVALID_TOOL_NAME_CHARS = re.compile(r"[^a-zA-Z0-9_-]")
# 信任边界（D11）：远端工具 description 截断上限与 inputSchema 结构上限。
_MAX_TOOL_DESCRIPTION_CHARS = 512
_MAX_INPUT_SCHEMA_DEPTH = 8
_MAX_INPUT_SCHEMA_BYTES = 16 * 1024
# A store/transport fault while waiting for an answer (never an auto-answer).
MCP_INPUT_UNAVAILABLE = "MCP_INPUT_UNAVAILABLE"
# Not sent: the session stayed busy with an earlier call until this call's deadline.
MCP_SESSION_BUSY = "MCP_SESSION_BUSY"
# The elicitation must settle before the call's own read timeout and the
# Activity deadline, so the server still gets an answer and the result lands.
_ELICITATION_MARGIN = timedelta(seconds=5)
# inputSchema: local ``$ref`` chains at most this deep (cycles refused), and at
# most this many ``anyOf``/``oneOf``/``allOf`` combinators in one schema.
_MAX_INPUT_SCHEMA_REF_DEPTH = 4
_MAX_INPUT_SCHEMA_COMBINATORS = 8
_COMBINATORS = ("anyOf", "oneOf", "allOf")
# Experimental MCP Tasks (spec §12): poll every 2 s within the lease for at
# most 30 s, then hand the worker slot back (the journal keeps the Task id).
MCP_TASK_POLL_SECONDS = 2.0
MCP_TASK_POLL_BUDGET_SECONDS = 30.0
# Not a tool result: the Task is still running; the journal receipt names it
# (``MCP_TASK_PENDING``, shared with the domain MCP pack).
# The Task did not finish before the Activity deadline (it was cancelled).
MCP_TASK_TIMEOUT = "MCP_TASK_TIMEOUT"
# The server answered ``tools/call`` with an unusable Task (sent; never re-sent).
MCP_TASK_INVALID = "MCP_TASK_INVALID"
# The started Task could not be journaled (cancelled; sent, never re-sent).
MCP_TASK_UNJOURNALED = "MCP_TASK_UNJOURNALED"
# A resumed Task names a server this catalog no longer reaches the same way.
MCP_TASK_LOST = "MCP_TASK_LOST"
_TASK_STATES = frozenset({"working", "input_required", "completed", "failed", "cancelled"})
_TASK_READY = frozenset({"input_required", "completed", "failed", "cancelled"})
_TASK_CANCEL_SECONDS = 5.0
# Outbound ``_meta``: only W3C trace context (P5 OTel) ever leaves the kernel.
_OUTBOUND_META_KEYS = frozenset({"traceparent", "tracestate"})
_TRACEPARENT = re.compile(r"^[0-9a-f]{2}-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}$")
_TRACESTATE = re.compile(r"^[\x20-\x7e]{1,512}$")
# Capability names a negotiation record keeps (server-controlled; no values).
_CAPABILITY_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")


@dataclass(eq=False, slots=True)
class _InFlightCall:
    """One ``tools/call`` awaiting its result on a server session."""

    invocation: InvocationRef | None
    elicitation_deadline: datetime
    requests: int = 0
    failure: str | None = None
    # The requester wait of a request raised during this call (cancelled with it).
    pending: asyncio.Task | None = None


@dataclass(frozen=True, slots=True)
class MCPConnectionValues:
    """What one connection is opened with (resolved at connect, never stored)."""

    url: str | None
    headers: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)

    def __repr__(self) -> str:
        return f"MCPConnectionValues(headers={sorted(self.headers)}, env={sorted(self.env)})"


# Connection-time credential resolution (the kernel CredentialProxy): takes the
# runtime server (``secret://`` references) and returns the values to connect
# with. The result is handed to the transport only; it is never written back
# to the runtime snapshot, cached, logged or reported.
MCPCredentialResolver = Callable[[MCPServerRuntime], Awaitable[Any]]


async def _passthrough_credentials(server: MCPServerRuntime) -> MCPConnectionValues:
    """No proxy configured: a reference is never sent as if it were a credential."""
    values = [server.url or "", *(server.headers or {}).values(), *(server.env or {}).values()]
    if any(looks_like_secret_ref(value) for value in values):
        raise RuntimeError("MCP 服务凭据引用需要凭据代理解析，未配置凭据代理")
    return MCPConnectionValues(
        url=server.url, headers=dict(server.headers or {}), env=dict(server.env or {})
    )


def _runner_http_client(headers: dict[str, str]):
    import httpx

    return httpx.AsyncClient(
        headers=headers,
        timeout=httpx.Timeout(30, read=300),
        follow_redirects=False,
        trust_env=False,
    )


def _redacted_error(error: BaseException, secrets: tuple[str, ...] = ()) -> str:
    """An error text safe to log/report: resolved credential values and patterns removed."""
    message = str(error)
    for secret in secrets:
        if secret and len(secret) >= 4:
            message = message.replace(secret, "[REDACTED]")
    return redact_text(message)[0]


def _sanitize_segment(segment: str) -> str:
    return _INVALID_TOOL_NAME_CHARS.sub("_", segment)


def _input_schema_within_limits(input_schema: Any) -> bool:
    try:
        serialized = json.dumps(input_schema, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return False
    if len(serialized.encode("utf-8")) > _MAX_INPUT_SCHEMA_BYTES:
        return False
    if json_depth(input_schema) > _MAX_INPUT_SCHEMA_DEPTH:
        return False
    if _combinator_count(input_schema) > _MAX_INPUT_SCHEMA_COMBINATORS:
        return False
    return _refs_within_limits(input_schema, input_schema, ())


def _combinator_count(node: Any) -> int:
    if isinstance(node, dict):
        own = sum(1 for key in _COMBINATORS if key in node)
        return own + sum(_combinator_count(value) for value in node.values())
    if isinstance(node, list):
        return sum(_combinator_count(item) for item in node)
    return 0


def _resolve_local_ref(root: Any, ref: str) -> Any:
    """A ``#/...`` JSON pointer inside the schema itself; anything else is refused."""
    if ref == "#":
        return root
    if not ref.startswith("#/"):
        raise LookupError(ref)
    node = root
    for raw in ref[2:].split("/"):
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            raise LookupError(ref)
    return node


def _refs_within_limits(root: Any, node: Any, chain: tuple[str, ...]) -> bool:
    """Every ``$ref`` is local, acyclic and at most ``_MAX_INPUT_SCHEMA_REF_DEPTH`` deep."""
    if isinstance(node, list):
        return all(_refs_within_limits(root, item, chain) for item in node)
    if not isinstance(node, dict):
        return True
    ref = node.get("$ref")
    if ref is not None:
        if not isinstance(ref, str) or ref in chain or len(chain) >= _MAX_INPUT_SCHEMA_REF_DEPTH:
            return False
        try:
            target = _resolve_local_ref(root, ref)
        except LookupError:
            return False
        if not _refs_within_limits(root, target, (*chain, ref)):
            return False
    return all(
        _refs_within_limits(root, value, chain) for key, value in node.items() if key != "$ref"
    )


def _outbound_meta(trace: dict | None) -> dict[str, str] | None:
    """The ``_meta`` a request may carry: well-formed W3C trace context only.

    Any other key, a malformed value or a credential-looking value is dropped
    (and logged by key only); nothing else the kernel knows ever leaves.
    """
    if not trace:
        return None
    meta: dict[str, str] = {}
    for key, value in trace.items():
        if key not in _OUTBOUND_META_KEYS or not isinstance(value, str):
            logger.warning("MCP _meta 键[%s]不在白名单内，已丢弃", str(key)[:64])
            continue
        pattern = _TRACEPARENT if key == "traceparent" else _TRACESTATE
        if not pattern.fullmatch(value) or scan_and_redact(value).hits:
            logger.warning("MCP _meta 键[%s]的值不合规，已丢弃", key)
            continue
        meta[key] = value
    return meta or None


def _strip_meta(value: Any) -> Any:
    """``value`` with every ``_meta`` / ``meta`` key removed, at any depth."""
    if isinstance(value, dict):
        return {
            key: _strip_meta(item) for key, item in value.items() if key not in {"_meta", "meta"}
        }
    if isinstance(value, list):
        return [_strip_meta(item) for item in value]
    return value


def _render_block(item: Any) -> str:
    """Model-visible text of one result content block; server ``_meta`` never included.

    Text blocks are their text; an embedded text resource is its text; any
    other block (image, audio, blob resource, link) is its JSON with every
    ``_meta`` removed recursively.
    """
    text = getattr(item, "text", None)
    if isinstance(text, str):
        return text
    resource = getattr(item, "resource", None)
    resource_text = getattr(resource, "text", None)
    if isinstance(resource_text, str):
        return resource_text
    try:
        dumped = item.model_dump(mode="json", exclude_none=True, by_alias=True)
    except AttributeError:
        return str(item)
    return json.dumps(_strip_meta(dumped), ensure_ascii=False, sort_keys=True)


def _bounded_capabilities(capabilities: Any) -> dict:
    """The negotiation record's capability summary: structure only, no server JSON.

    Which top-level capabilities the server declared (bounded names), whether
    its tool list announces changes, and the Tasks subtree as booleans. Free
    server values (``experimental``, extra fields) are never stored.
    """
    try:
        value = capabilities.model_dump(mode="json", exclude_none=True, by_alias=True)
    except AttributeError:
        value = dict(capabilities or {})
    tasks = getattr(capabilities, "tasks", None)
    tools = getattr(capabilities, "tools", None)
    declared = sorted(str(key)[:64] for key in value if _CAPABILITY_KEY.fullmatch(str(key)))
    summary: dict = {"declared": declared[:32]}
    if tools is not None:
        summary["tools_list_changed"] = getattr(tools, "listChanged", None) is True
    if tasks is not None:
        summary["tasks"] = {
            "list": getattr(tasks, "list", None) is not None,
            "cancel": getattr(tasks, "cancel", None) is not None,
            "tools_call": _tasks_capable(capabilities),
        }
    return summary


def _tools_digest(tools: list[Any]) -> str:
    """Order-insensitive digest of a server's listed tools (negotiation record)."""
    entries = []
    for tool in tools:
        try:
            entries.append(tool.model_dump(mode="json", exclude_none=True, by_alias=True))
        except AttributeError:
            entries.append({"name": getattr(tool, "name", str(tool))})
    entries.sort(key=lambda entry: json.dumps(entry, sort_keys=True, default=str))
    encoded = json.dumps(entries, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _tasks_capable(capabilities: Any) -> bool:
    """The server declared ``capabilities.tasks.requests.tools.call``."""
    tasks = getattr(capabilities, "tasks", None)
    requests = getattr(tasks, "requests", None)
    tools = getattr(requests, "tools", None)
    return getattr(tools, "call", None) is not None


class _SessionBusy(Exception):
    """The session stayed busy with earlier calls until this call's deadline."""


class SdkMcpTasks:
    """``McpTaskPort`` over the 2025-11-25 SDK's experimental Tasks client."""

    @staticmethod
    def _features(session: Any) -> Any:
        # The SDK marks its experimental Tasks API deprecated (removed in 2.0);
        # it is used deliberately here, behind ``McpTaskPort``.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            return session.experimental

    async def start(
        self, session: Any, name: str, arguments: dict, *, ttl_ms: int, meta: dict | None
    ) -> str:
        created = await self._features(session).call_tool_as_task(
            name, arguments, ttl=ttl_ms, meta=meta
        )
        return created.task.taskId

    async def status(self, session: Any, task_id: str) -> str:
        return (await self._features(session).get_task(task_id)).status

    async def result(
        self, session: Any, task_id: str, *, read_timeout: timedelta | None = None
    ) -> Any:
        from mcp import types

        return await session.send_request(
            types.ClientRequest(
                types.GetTaskPayloadRequest(
                    params=types.GetTaskPayloadRequestParams(taskId=task_id)
                )
            ),
            types.CallToolResult,
            request_read_timeout_seconds=read_timeout,
        )

    async def cancel(self, session: Any, task_id: str) -> None:
        await self._features(session).cancel_task(task_id)


def build_mcp_tool_name(server_name: str, tool_name: str) -> str:
    """生成符合 OpenAI 函数名约束的 MCP 工具名，并保证唯一性。"""
    if server_name.startswith("mcp_"):
        prefix = _sanitize_segment(server_name)
    else:
        prefix = f"mcp_{_sanitize_segment(server_name)}"
    sanitized_tool = _sanitize_segment(tool_name)
    candidate = f"{prefix}_{sanitized_tool}"
    if len(candidate) <= _MAX_TOOL_NAME_LEN:
        return candidate

    server_hash = hashlib.sha256(server_name.encode("utf-8")).hexdigest()[:8]
    compact_prefix = f"mcp_{server_hash}"
    max_tool_len = _MAX_TOOL_NAME_LEN - len(compact_prefix) - 1
    truncated_tool = sanitized_tool[: max(1, max_tool_len)]
    return f"{compact_prefix}_{truncated_tool}"


class MCPClientManager:
    """MCP客户端管理器"""

    def __init__(
        self,
        runtime: MCPRuntime | None = None,
        *,
        connect_timeout: timedelta,
        tool_timeout: timedelta,
        outbound_policy: OutboundNetworkPolicy = DEFAULT_OUTBOUND_NETWORK_POLICY,
        credential_resolver: MCPCredentialResolver | None = None,
        input_requests: McpInputRequestPort | None = None,
        tasks: McpTaskPort | None = None,
        negotiation_store: McpNegotiationStore | None = None,
        stdio_in_process: bool = False,
        runner_launcher: McpRunnerLauncher | None = None,
    ) -> None:
        """构造函数，完成MCP客户端管理器的初步初始化"""
        # stdio servers run in an mcp-runner container reached over streamable
        # HTTP; ``stdio_in_process`` (MCP_STDIO_IN_PROCESS) spawns them in this
        # process instead (development only).
        self._stdio_in_process = stdio_in_process
        self._runner_launcher = runner_launcher
        # Per server: the runner this manager holds (released at cleanup). The
        # runners are this manager's own (holder id), never shared with others.
        self._runner_leases: dict[str, McpRunnerEndpoint] = {}
        self._runner_holder = uuid4().hex
        # Server-initiated input (elicitation) goes to the requester through
        # this port only; without it the client offers no elicitation at all.
        self._input_requests = input_requests
        # Experimental MCP Tasks (spec §12): the SDK client unless replaced.
        self._tasks: McpTaskPort = tasks or SdkMcpTasks()
        # Task polling clock (seconds) and sleep; replaceable in tests.
        self._task_clock: Callable[[], float] = time.monotonic
        self._task_sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
        # Per server: what its session negotiated at initialize (P3-10).
        self.negotiation: dict[str, McpNegotiation] = {}
        self._server_capabilities: dict[str, Any] = {}
        self._negotiation_store = negotiation_store
        # Servers whose ``notifications/tools/list_changed`` arrived since the
        # last listing: re-listed before the next ``get_all_tools``.
        self._tools_stale: set[str] = set()
        # Per server: calls currently awaiting their result on that session.
        self._in_flight: dict[str, list[_InFlightCall]] = {}
        # Per server: serializes calls on sessions offered elicitation.
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._runtime = runtime or MCPRuntime()
        # headers/env/url 在连接时经凭据代理解析，明文只交给传输层，不落 runtime。
        self._credential_resolver = credential_resolver or _passthrough_credentials
        if connect_timeout.total_seconds() <= 0 or tool_timeout.total_seconds() <= 0:
            raise ValueError("MCP timeouts must be positive")
        self._connect_timeout = connect_timeout
        self._tool_timeout = tool_timeout
        self._outbound_policy = outbound_policy
        self._exit_stack: AsyncExitStack | None = None
        self._clients: dict[str, ClientSession] = {}
        self._tools: dict[str, list[Tool]] = {}
        self._canonical_to_source: dict[str, tuple[str, str]] = {}
        self._connection_errors: dict[str, str] = {}
        # In-memory only: resolved credential values per server, used solely to
        # scrub transport error texts before they are logged or returned.
        self._redaction_values: dict[str, tuple[str, ...]] = {}
        self._initialized: bool = False
        self._owner_task: asyncio.Task | None = None
        self._ready_event: asyncio.Event | None = None
        self._shutdown_event: asyncio.Event | None = None
        self._closed_event: asyncio.Event | None = None

    @property
    def tools(self) -> dict[str, list[Tool]]:
        """只读属性，返回缓存的MCP工具参数声明，键就是服务名字，值就是服务对应的工具声明"""
        return self._tools

    @property
    def connection_errors(self) -> dict[str, str]:
        """只读属性，返回连接失败的 MCP 服务及错误信息"""
        return dict(self._connection_errors)

    def _connect_read_timeout(self) -> timedelta:
        return self._connect_timeout

    def _tool_call_read_timeout(self) -> timedelta:
        return self._tool_timeout

    def _validate_http_target(self, url: str, *, context: str) -> None:
        validate_mcp_http_url(
            url,
            context=context,
            allowed_ports=self._outbound_policy.allowed_ports,
            allow_private_hosts=self._outbound_policy.allow_private_hosts,
        )

    async def initialize(self) -> None:
        """初始化函数，用于连接所有配置的MCP服务器（软失败，不向外抛异常）"""
        if self._initialized and self._owner_task and not self._owner_task.done():
            return
        if self._owner_task and not self._owner_task.done():
            await self._ready_event.wait()
            return

        self._ready_event = asyncio.Event()
        self._shutdown_event = asyncio.Event()
        self._closed_event = asyncio.Event()
        self._owner_task = asyncio.create_task(self._owner_lifecycle())
        await self._ready_event.wait()

    async def _owner_lifecycle(self) -> None:
        """在专用 owner task 中进入/退出 MCP 客户端上下文，避免跨任务 cancel scope 错误。"""
        self._exit_stack = AsyncExitStack()
        try:
            enabled_count = len(
                [server for server in self._runtime.servers.values() if server.enabled]
            )
            logger.info("从运行时配置加载了 %s 个 MCP 服务器", enabled_count)
            await self._connect_mcp_servers()
            self._initialized = True
            logger.info("MCP客户端管理器加载成功")
        except Exception as exc:  # noqa: BLE001 - any loader failure is reported, scrubbed
            message = _redacted_error(exc, self._all_redaction_values())
            logger.error("MCP客户端管理器加载失败: %s", message)
            self._connection_errors["__init__"] = message
            self._initialized = True
        finally:
            self._ready_event.set()

        await self._shutdown_event.wait()

        try:
            if self._exit_stack is not None:
                await self._exit_stack.aclose()
            logger.info("清除MCP客户端管理器成功")
        except Exception as exc:  # noqa: BLE001 - transport teardown errors are scrubbed
            logger.error(
                "清理MCP客户端管理器失败: %s", _redacted_error(exc, self._all_redaction_values())
            )
        finally:
            self._clients.clear()
            self._tools.clear()
            self._tools_stale.clear()
            self.negotiation.clear()
            self._server_capabilities.clear()
            self._canonical_to_source.clear()
            self._connection_errors.clear()
            self._redaction_values.clear()
            await self._release_runners()
            self._exit_stack = None
            self._initialized = False
            self._closed_event.set()

    async def _connect_mcp_servers(self) -> None:
        """根据配置连接所有已启用的 MCP 服务"""
        enabled_servers = [server for server in self._runtime.servers.values() if server.enabled]
        await asyncio.gather(
            *[self._connect_mcp_server_safely(server.name, server) for server in enabled_servers]
        )

    async def _connect_mcp_server_safely(
        self, server_name: str, server_config: MCPServerRuntime
    ) -> None:
        try:
            await self._connect_mcp_server(server_name, server_config)
        except Exception as e:  # noqa: BLE001 - one server's failure never fails the others
            error_msg = _redacted_error(e, self._redaction_values.get(server_name, ()))
            logger.error("连接MCP服务器[%s]出错: %s", server_name, error_msg)
            self._connection_errors[server_name] = error_msg
            return

    async def _connect_mcp_server(
        self,
        server_name: str,
        server_config: MCPServerRuntime,
    ) -> None:
        """根据传递的服务名字+服务配置连接到单个MCP服务"""
        # 1.连接时解析凭据（secret:// 引用 → 明文），只在本次连接中使用
        values = await self._credential_resolver(server_config)
        secrets = (
            *(values.headers or {}).values(),
            *(values.env or {}).values(),
            *((values.url,) if values.url and values.url != server_config.url else ()),
        )
        self._redaction_values[server_name] = secrets
        try:
            # 2.获取mcp服务的传输协议
            transport = server_config.transport

            # 3.根据不同的传输协议调用不同的方法连接MCP服务器
            if transport == MCPTransport.STDIO:
                await self._connect_stdio_server(server_name, server_config, values)
            elif transport == MCPTransport.SSE:
                await self._connect_sse_server(server_name, values)
            elif transport == MCPTransport.STREAMABLE_HTTP:
                await self._connect_streamable_http_server(server_name, values)
            else:
                raise ValueError(f"MCP服务[{server_name}]使用了不支持的传输协议: {transport}")
        except Exception as e:  # noqa: BLE001 - httpx/McpError/ExceptionGroup texts carry URLs
            # 4.错误文本去除凭据后再记录/上抛（异常链不带原始异常）
            message = _redacted_error(e, secrets)
            logger.error("连接MCP服务器[%s]出错: %s", server_name, message)
            raise RuntimeError(message) from None

    async def _release_runners(self) -> None:
        leases = list(self._runner_leases.values())
        self._runner_leases.clear()
        if self._runner_launcher is None:
            return
        for endpoint in leases:
            try:
                await self._runner_launcher.release(endpoint)
            except Exception as exc:  # noqa: BLE001 - runners also exit when idle
                logger.warning("释放 mcp-runner 失败: %s", type(exc).__name__)

    async def _connect_stdio_server(
        self,
        server_name: str,
        server_config: MCPServerRuntime,
        values: MCPConnectionValues,
    ) -> None:
        """stdio 服务：默认经 mcp-runner 容器（streamable HTTP），开发模式才在本进程内启动。"""
        if self._stdio_in_process:
            logger.warning("MCP stdio running in kernel process (development only)")
            await self._connect_stdio_in_process(server_name, server_config, values)
            return
        if self._runner_launcher is None:
            raise McpRunnerError(
                MCP_RUNNER_NOT_CONFIGURED,
                "stdio MCP servers need an mcp-runner (set MCP_RUNNER_IMAGE) or "
                "MCP_STDIO_IN_PROCESS=true for development",
            )
        if not server_config.command:
            raise ValueError("连接stdio-mcp服务器需要配置command命令")
        # The resolved env (credential proxy env_for) goes into the runner only.
        endpoint = await self._runner_launcher.ensure(
            server_config, env=dict(values.env or {}), holder=self._runner_holder
        )
        self._runner_leases[server_name] = endpoint
        self._redaction_values[server_name] = (
            *self._redaction_values.get(server_name, ()),
            endpoint.token,
        )
        await self._connect_runner(server_name, endpoint)

    async def _connect_runner(self, server_name: str, endpoint: McpRunnerEndpoint) -> None:
        """Connect to a launcher-provided runner (internal address, bearer token)."""
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        # The runner sits on the internal runner network: direct, no proxy
        # from the environment, no redirects.
        http_client = await self._exit_stack.enter_async_context(
            _runner_http_client(headers=endpoint.headers)
        )
        transport = await self._exit_stack.enter_async_context(
            streamable_http_client(endpoint.url, http_client=http_client),
        )
        read_stream, write_stream = transport[0], transport[1]
        session: ClientSession = await self._exit_stack.enter_async_context(
            ClientSession(
                read_stream,
                write_stream,
                read_timeout_seconds=self._connect_read_timeout(),
                elicitation_callback=self.elicitation_callback(server_name),
                message_handler=self.message_handler(server_name),
            ),
        )
        await self._register_session(server_name, session, await session.initialize())
        logger.info("连接stdio-mcp服务器(mcp-runner)成功: %s", server_name)

    async def _connect_stdio_in_process(
        self,
        server_name: str,
        server_config: MCPServerRuntime,
        values: MCPConnectionValues,
    ) -> None:
        """根据服务名字+配置在本进程内连接stdio服务（仅开发模式）"""
        # 延迟导入:mcp 是 worker 专用重库,api 进程不装
        from mcp import ClientSession, StdioServerParameters, stdio_client

        # 1.从配置中提取相关命令信息
        command = server_config.command
        args = server_config.args
        env = values.env or {}

        # 2.检查command是否存在
        if not command:
            raise ValueError("连接stdio-mcp服务器需要配置command命令")

        # 3.构建stdio连接参数
        # Only forward a minimal, non-secret base environment plus the
        # operator-configured env. Never leak the kernel's full os.environ
        # (DB passwords, API_KEY_SECRET, signing keys, storage credentials) to a
        # stdio MCP subprocess.
        safe_env = {
            key: os.environ[key]
            for key in (
                "PATH",
                "HOME",
                "LANG",
                "LC_ALL",
                "LC_CTYPE",
                "TZ",
                "TMPDIR",
                "TEMP",
                "TMP",
            )
            if key in os.environ
        }
        safe_env.update(env)
        server_parameters = StdioServerParameters(
            command=command,
            args=args,
            env=safe_env,
        )

        try:
            # 4.使用异步上下文管理器创建传输协议
            stdio_transport = await self._exit_stack.enter_async_context(
                stdio_client(server_parameters),
            )
            read_stream, write_stream = stdio_transport

            # 5.根据读取与写入流构建会话
            session: ClientSession = await self._exit_stack.enter_async_context(
                ClientSession(
                    read_stream,
                    write_stream,
                    read_timeout_seconds=self._connect_read_timeout(),
                    elicitation_callback=self.elicitation_callback(server_name),
                    message_handler=self.message_handler(server_name),
                ),
            )

            # 6.初始化MCP服务会话，记录协商结果并缓存会话与工具列表
            await self._register_session(server_name, session, await session.initialize())
            logger.info("连接stdio-mcp服务器成功: %s", server_name)
        except (OSError, RuntimeError, ValueError) as e:
            # 记录错误日志并直接抛出异常
            logger.error("连接stdio-mcp服务器失败: %s", _redacted_error(e, tuple(env.values())))
            raise

    async def _connect_sse_server(
        self,
        server_name: str,
        values: MCPConnectionValues,
    ) -> None:
        """根据服务名字+配置连接sse服务"""
        # 延迟导入:mcp 是 worker 专用重库,api 进程不装
        from mcp import ClientSession
        from mcp.client.sse import sse_client

        url = values.url
        if not url:
            raise ValueError("连接sse-mcp服务器需要配置url")
        self._validate_http_target(url, context=f"MCP 服务[{server_name}] URL")

        try:
            sse_transport = await self._exit_stack.enter_async_context(
                sse_client(
                    url=url,
                    headers=values.headers or None,
                    httpx_client_factory=partial(
                        create_ssrf_safe_mcp_client,
                        outbound_policy=self._outbound_policy,
                    ),
                ),
            )
            read_stream, write_stream = sse_transport

            # 3.创建客户端会话
            session: ClientSession = await self._exit_stack.enter_async_context(
                ClientSession(
                    read_stream,
                    write_stream,
                    read_timeout_seconds=self._connect_read_timeout(),
                    elicitation_callback=self.elicitation_callback(server_name),
                    message_handler=self.message_handler(server_name),
                ),
            )

            # 4.初始化MCP服务会话，记录协商结果并缓存会话与工具列表
            await self._register_session(server_name, session, await session.initialize())
            logger.info("连接sse-mcp服务器成功: %s", server_name)
        except (OSError, RuntimeError, ValueError) as e:
            # 7.记录错误日志并直接抛出异常
            logger.error(
                "连接sse-mcp服务器失败: %s", _redacted_error(e, (url, *values.headers.values()))
            )
            raise

    async def _connect_streamable_http_server(
        self,
        server_name: str,
        values: MCPConnectionValues,
    ) -> None:
        """根据服务名字+配置连接streamable-http服务"""
        # 延迟导入:mcp 是 worker 专用重库,api 进程不装
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        url = values.url
        if not url:
            raise ValueError("连接streamable-http-mcp服务器需要配置url")
        self._validate_http_target(url, context=f"MCP 服务[{server_name}] URL")

        try:
            streamable_http_transport = await self._exit_stack.enter_async_context(
                streamablehttp_client(
                    url=url,
                    headers=values.headers or None,
                    httpx_client_factory=partial(
                        create_ssrf_safe_mcp_client,
                        outbound_policy=self._outbound_policy,
                    ),
                ),
            )

            # 3.streamable-http模型需要解包获取输入与输出流
            if len(streamable_http_transport) == 3:
                read_stream, write_stream, _ = streamable_http_transport
            else:
                read_stream, write_stream = streamable_http_transport

            # 4.创建客户端会话
            session: ClientSession = await self._exit_stack.enter_async_context(
                ClientSession(
                    read_stream,
                    write_stream,
                    read_timeout_seconds=self._connect_read_timeout(),
                    elicitation_callback=self.elicitation_callback(server_name),
                    message_handler=self.message_handler(server_name),
                ),
            )

            # 5.初始化MCP服务会话，记录协商结果并缓存会话与工具列表
            await self._register_session(server_name, session, await session.initialize())
            logger.info("连接streamable-http-mcp服务器成功: %s", server_name)
        except (OSError, RuntimeError, ValueError) as e:
            # 7.记录错误日志并直接抛出异常
            logger.error(
                "连接streamable-http-mcp服务器失败: %s",
                _redacted_error(e, (url, *values.headers.values())),
            )
            raise

    def _server_identity(self, server_name: str) -> MCPServerRuntime | None:
        return next(
            (item for item in self._runtime.servers.values() if item.name == server_name), None
        )

    async def _register_session(
        self, server_name: str, session: ClientSession, initialized: Any
    ) -> None:
        """A connected, initialized session: its negotiation, the session, its tools."""
        capabilities = getattr(initialized, "capabilities", None)
        self._server_capabilities[server_name] = capabilities
        negotiation = McpNegotiation(
            protocol_version=str(getattr(initialized, "protocolVersion", "") or ""),
            capabilities=_bounded_capabilities(capabilities),
            negotiated_at=datetime.now(UTC),
        )
        self.negotiation[server_name] = negotiation
        server = self._server_identity(server_name)
        if self._negotiation_store is not None and server is not None:
            scope = server.credential_scope
            try:
                await self._negotiation_store.upsert(
                    server.id,
                    negotiation,
                    owner_user_id=(scope.user_id if scope and not scope.team_id else None),
                    team_id=scope.team_id if scope else None,
                )
            except Exception as error:  # noqa: BLE001 - a record fault never fails the connection
                logger.warning(
                    "记录MCP服务器[%s]协商结果失败: %s", server_name, type(error).__name__
                )
        self._clients[server_name] = session
        await self._cache_mcp_server_tools(server_name, session)

    async def _record_tools(self, server_name: str, tools: list[Any], *, list_changed: bool):
        server = self._server_identity(server_name)
        if self._negotiation_store is None or server is None:
            return
        try:
            await self._negotiation_store.record_tools(
                server.id, tools_digest=_tools_digest(tools), list_changed=list_changed
            )
        except Exception as error:  # noqa: BLE001 - a record fault never fails a listing
            logger.warning("记录MCP服务器[%s]工具列表失败: %s", server_name, type(error).__name__)

    async def _cache_mcp_server_tools(self, server_name: str, session: ClientSession) -> None:
        """根据传递的服务名字+会话缓存mcp服务工具列表"""
        try:
            tools_response = await session.list_tools()
            tools = tools_response.tools if tools_response else []
            self._tools[server_name] = tools
            logger.info("MCP服务器[%s]提供了%s个工具", server_name, len(tools))
        except Exception as e:  # noqa: BLE001 - list-tools failure degrades to no tools
            # 记录日志并将缓存设置为空（错误文本去除凭据）
            error_msg = _redacted_error(e, self._redaction_values.get(server_name, ()))
            logger.error("获取MCP服务器[%s]工具列表失败: %s", server_name, error_msg)
            self._connection_errors[server_name] = error_msg
            self._tools[server_name] = []
            return
        await self._record_tools(server_name, tools, list_changed=False)

    def message_handler(self, server_name: str):
        """The session's incoming-message hook (notifications), bound to one server."""
        return partial(self._on_message, server_name)

    async def _on_message(self, server_name: str, message: Any) -> None:
        """``notifications/tools/list_changed`` marks the server's listing stale.

        Never re-lists here (this runs inside the session's receive loop): the
        next ``get_all_tools`` re-lists it. A round's calls are bound to the
        contracts frozen when it was planned, so a change reaches the model in
        a later round's catalog; a send whose own tool changed is refused as
        contract drift (never sent), other tools' changes do not affect it.
        """
        from mcp.types import ServerNotification, ToolListChangedNotification

        if isinstance(message, ServerNotification) and isinstance(
            message.root, ToolListChangedNotification
        ):
            self._tools_stale.add(server_name)
            logger.info("MCP服务器[%s]工具列表已变更，下次装配时重新获取", server_name)

    async def _relist_stale(self) -> None:
        for server_name in sorted(self._tools_stale):
            self._tools_stale.discard(server_name)
            session = self._clients.get(server_name)
            if session is None:
                continue
            try:
                tools = (await session.list_tools()).tools
            except Exception as e:  # noqa: BLE001 - keep the previous listing, retry later
                logger.warning(
                    "重新获取MCP服务器[%s]工具列表失败: %s",
                    server_name,
                    _redacted_error(e, self._redaction_values.get(server_name, ())),
                )
                self._tools_stale.add(server_name)
                continue
            self._tools[server_name] = tools
            await self._record_tools(server_name, tools, list_changed=True)

    async def get_all_tools(self) -> list[dict[str, Any]]:
        """获取所有MCP工具列表，返回LLM可以使用的工具参数声明列表并处理MCP的名字

        Deterministic: servers and tools are walked in name order (so name
        collisions resolve the same way) and the result is sorted by canonical
        name, whatever order the servers listed them in.
        """
        await self._relist_stale()
        all_tools: list[dict[str, Any]] = []
        self._canonical_to_source.clear()

        for server_name in sorted(self._tools):
            for tool in sorted(self._tools[server_name], key=lambda item: item.name):
                # 信任边界（D11）：inputSchema 超深/超大的远端工具直接拒绝，
                # 避免把不可信的巨型 schema 注入模型上下文。
                if not _input_schema_within_limits(tool.inputSchema):
                    logger.warning(
                        "MCP服务器[%s]的工具[%s] inputSchema 超出限制（深度≤%s、序列化≤%s字节），已拒绝",
                        server_name,
                        tool.name,
                        _MAX_INPUT_SCHEMA_DEPTH,
                        _MAX_INPUT_SCHEMA_BYTES,
                    )
                    continue
                tool_name = build_mcp_tool_name(server_name, tool.name)
                if tool_name in self._canonical_to_source:
                    suffix = hashlib.sha256(f"{server_name}:{tool.name}".encode()).hexdigest()[:6]
                    base = tool_name[: max(1, _MAX_TOOL_NAME_LEN - len(suffix) - 1)]
                    tool_name = f"{base}_{suffix}"
                self._canonical_to_source[tool_name] = (server_name, tool.name)

                description = truncate_and_wrap(
                    str(tool.description or tool.name),
                    max_chars=_MAX_TOOL_DESCRIPTION_CHARS,
                )
                tool_schema = {
                    "type": "function",
                    "function": {
                        "name": tool_name,
                        "description": f"[{server_name}] {description}",
                        # 嵌套 description/title 同样是远端可控文本（P4-07）：
                        # 脱敏、截断，含注入信号者加横幅；无需处理的 schema 原样保留。
                        "parameters": sanitize_schema_descriptions(tool.inputSchema),
                    },
                }
                all_tools.append(tool_schema)

        return sorted(all_tools, key=lambda schema: schema["function"]["name"])

    def _resolve_tool_source(self, tool_name: str) -> tuple[str | None, str | None]:
        mapped = self._canonical_to_source.get(tool_name)
        if mapped:
            return mapped

        for server in self._runtime.servers.values():
            server_name = server.name
            expected_prefix = (
                server_name if server_name.startswith("mcp_") else f"mcp_{server_name}"
            )
            if tool_name.startswith(f"{expected_prefix}_"):
                return server_name, tool_name[len(expected_prefix) + 1 :]
        return None, None

    def get_tool_source(self, tool_name: str) -> tuple[str, str] | None:
        return self._canonical_to_source.get(tool_name)

    def get_tool_policy(self, tool_name: str) -> ToolExecutionPolicy:
        """Resolve administrator-owned metadata for one canonical MCP function."""
        server_name, source_name = self._resolve_tool_source(tool_name)
        if not server_name or not source_name:
            return CONSERVATIVE_TOOL_POLICY
        server = next(
            (item for item in self._runtime.servers.values() if item.name == server_name),
            None,
        )
        if server is None:
            return CONSERVATIVE_TOOL_POLICY
        return server.tool_policies.get(source_name, CONSERVATIVE_TOOL_POLICY)

    def _all_redaction_values(self) -> tuple[str, ...]:
        return tuple(value for values in self._redaction_values.values() for value in values)

    def elicitation_callback(self, server_name: str):
        """The session's ``elicitation/create`` handler, bound to one server identity.

        None (the SDK default: no elicitation capability is advertised) when
        no input-request port is configured.

        Form mode only in effect: SDK 1.28.1 ``ClientSession.initialize``
        advertises both ``form`` and ``url`` whenever a callback is set and
        offers no switch, so URL-mode requests are always declined here
        (``MCP_INPUT_NOT_ALLOWED``) instead of being left out of the capability.
        """
        if self._input_requests is None:
            return None
        return partial(self._on_elicitation, server_name)

    def _lock_wait_seconds(self, invocation: InvocationRef | None) -> float:
        """How long a call may queue for its session: until its own deadline."""
        wait = self._tool_timeout.total_seconds()
        if invocation is not None:
            wait = min(wait, (invocation.deadline - datetime.now(UTC)).total_seconds())
        return max(0.0, wait)

    def _elicitation_deadline(self, invocation: InvocationRef | None) -> datetime:
        now = datetime.now(UTC)
        margin = min(_ELICITATION_MARGIN, self._tool_timeout / 10)
        deadline = now + self._tool_timeout
        if invocation is not None:
            deadline = min(deadline, invocation.deadline)
        return deadline - margin

    async def _on_elicitation(self, server_name: str, context: Any, params: Any) -> Any:
        """Route one server request to the requester; never answer it here.

        It is bound to the single call in flight on this server session (its
        Run, invocation and Activity). Unbindable, over-cap or disallowed
        requests are declined and fail that call (``MCP_INPUT_NOT_ALLOWED``);
        no answer before the deadline is ``cancel`` to the server and
        ``MCP_ELICITATION_TIMEOUT`` for the call. Never raises: the SDK runs
        this inside the session's receive loop.

        Known limits: the SDK awaits this callback inside the session's
        receive loop, so the session does nothing else until the requester
        answers or the deadline passes. Calls on an elicitation session are
        serialized and the session is per owner scope, so only that scope's
        later calls to the same server queue (``MCP_SESSION_BUSY`` at their
        deadline, never sent). For a journaled write tool, a refused or expired
        request fails the call after it was sent, so its effect becomes
        ``EXTERNAL_OUTCOME_UNKNOWN`` (verified, never re-sent).
        """
        from mcp.types import ElicitResult

        decline = ElicitResult(action="decline")
        calls = self._in_flight.get(server_name, [])
        if len(calls) != 1 or calls[0].invocation is None or self._input_requests is None:
            # No call, an unbound call, or several calls the request could
            # belong to: fail every candidate closed.
            for call in calls:
                call.failure = call.failure or MCP_INPUT_NOT_ALLOWED
            logger.warning("MCP服务器[%s]的输入请求无法绑定到唯一调用，已拒绝", server_name)
            return decline
        call = calls[0]
        invocation = call.invocation
        call.requests += 1
        try:
            if getattr(params, "mode", "form") != "form":
                # URL mode sends the user out of band (credentials, payments).
                raise McpInputNotAllowed("url_mode")
            if call.requests > MAX_INPUT_REQUESTS_PER_INVOCATION:
                raise McpInputNotAllowed("too_many_requests")
            schema = sanitize_requested_schema(params.requestedSchema)
            message = sanitize_message(params.message)
        except McpInputNotAllowed as refused:
            # The matched screening term (never the value) helps tune the screen.
            logger.warning(
                "MCP服务器[%s]的输入请求不被允许: %s term=%s",
                server_name,
                refused.reason,
                refused.term,
            )
            call.failure = call.failure or MCP_INPUT_NOT_ALLOWED
            return decline
        # The wait runs as its own task so the call's cancellation (Run
        # cancelled, lease lost) cancels it and the store expires the row.
        call.pending = asyncio.ensure_future(
            self._input_requests.request(
                run_id=invocation.run_id,
                invocation_id=invocation.invocation_id,
                activity_id=invocation.activity_id,
                server=server_name,
                kind="elicitation",
                message=message,
                requested_schema=schema,
                deadline=call.elicitation_deadline,
            )
        )
        try:
            answer = await asyncio.shield(call.pending)
        except asyncio.CancelledError:
            if not call.pending.cancelled():
                # The session itself is closing: stop waiting for the requester.
                call.pending.cancel()
                raise
            call.failure = call.failure or MCP_ELICITATION_TIMEOUT
            return ElicitResult(action="cancel")
        except McpElicitationTimeout:
            call.failure = call.failure or MCP_ELICITATION_TIMEOUT
            return ElicitResult(action="cancel")
        except McpInputNotAllowed as refused:
            # The store's own per-invocation cap (it survives a new manager).
            logger.warning("MCP服务器[%s]的输入请求被拒绝: %s", server_name, refused.reason)
            call.failure = call.failure or MCP_INPUT_NOT_ALLOWED
            return decline
        except Exception as error:  # noqa: BLE001 - a store fault is never an answer
            logger.error("MCP服务器[%s]的输入请求等待失败: %s", server_name, type(error).__name__)
            call.failure = call.failure or MCP_INPUT_UNAVAILABLE
            return ElicitResult(action="cancel")
        try:
            answer = validate_answer(schema, answer)
        except McpInputNotAllowed as refused:
            logger.warning("MCP服务器[%s]的输入应答不合规: %s", server_name, refused.reason)
            call.failure = call.failure or MCP_INPUT_NOT_ALLOWED
            return decline
        return ElicitResult(action=answer.action, content=answer.content)

    @asynccontextmanager
    async def _session_turn(
        self,
        server_name: str,
        call: _InFlightCall,
        invocation: InvocationRef | None,
        *,
        max_wait: float | None = None,
    ) -> AsyncIterator[None]:
        """One request on the server session, attributed to ``call``.

        A session offered elicitation runs one request at a time, so a server
        request is attributed to exactly the call in flight; the lock is held
        only for this request (never between Task polls).
        """
        lock = (
            self._session_locks.setdefault(server_name, asyncio.Lock())
            if self._input_requests is not None
            else None
        )
        if lock is not None:
            try:
                wait = self._lock_wait_seconds(invocation)
                await asyncio.wait_for(
                    lock.acquire(), wait if max_wait is None else min(wait, max_wait)
                )
            except TimeoutError:
                raise _SessionBusy() from None
            call.elicitation_deadline = self._elicitation_deadline(invocation)
        in_flight = self._in_flight.setdefault(server_name, [])
        in_flight.append(call)
        try:
            yield
        finally:
            in_flight.remove(call)
            if call.pending is not None and not call.pending.done():
                call.pending.cancel()
            if lock is not None:
                lock.release()

    def _task_mode(self, server_name: str, tool_name: str) -> str | None:
        """The tool's ``execution.taskSupport`` when the server can run Tasks."""
        if not _tasks_capable(self._server_capabilities.get(server_name)):
            return None
        tool = next(
            (item for item in self._tools.get(server_name, []) if item.name == tool_name), None
        )
        support = getattr(getattr(tool, "execution", None), "taskSupport", None)
        return support if support in {"optional", "required"} else None

    def _call_result(self, result: Any, call: _InFlightCall) -> ToolResult:
        if call.failure is not None:
            # The server's own result after a refused/expired input request
            # is not the tool's answer; the call is never re-sent.
            return ToolResult(success=False, message=call.failure, failure_kind=call.failure)
        # Preserve the MCP result contract: structuredContent is the canonical
        # machine-readable channel and content is display text. A server's
        # ``_meta`` (result or block) never reaches the model.
        if result:
            rendered = "\n".join(_render_block(item) for item in result.content or [])

            if result.isError:
                return ToolResult(
                    success=False,
                    message=rendered or "MCP工具执行失败",
                )
            if result.structuredContent is not None:
                return ToolResult(success=True, data=result.structuredContent)
            return ToolResult(success=True, data=rendered or "工具执行成功")
        return ToolResult(success=True, data="工具执行成功")

    def _task_deadline(self, invocation: InvocationRef | None) -> float:
        """The task clock reading by which a Task must be finished (or cancelled)."""
        seconds = self._tool_timeout.total_seconds()
        if invocation is not None:
            seconds = (invocation.deadline - datetime.now(UTC)).total_seconds()
        margin = min(_ELICITATION_MARGIN, self._tool_timeout / 10).total_seconds()
        return self._task_clock() + max(0.0, seconds - margin)

    @staticmethod
    async def _run_ended(invocation: InvocationRef) -> bool:
        """The invocation's Run is cancelled/terminal (False when unknown: keep the Task)."""
        if invocation.run_ended is None:
            return False
        try:
            return bool(
                await asyncio.wait_for(asyncio.shield(invocation.run_ended()), _TASK_CANCEL_SECONDS)
            )
        except Exception as error:  # noqa: BLE001 - unknown: leave the Task running
            logger.warning("读取Run状态失败，保留MCP任务: %s", type(error).__name__)
            return False

    async def cancel_task(self, server: str, task_id: str) -> None:
        """Advisory ``tasks/cancel`` of a journaled Task on this manager's session."""
        session = self._clients.get(server)
        if session is not None and valid_task_id(task_id):
            await self._cancel_task(session, McpTaskRef(server=server, task_id=task_id))

    async def _cancel_task(self, session: Any, ref: McpTaskRef) -> None:
        """Best effort ``tasks/cancel``; a failure is logged, never raised."""
        try:
            await asyncio.wait_for(
                asyncio.shield(self._tasks.cancel(session, ref.task_id)), _TASK_CANCEL_SECONDS
            )
        except Exception as error:  # noqa: BLE001 - cancellation is advisory
            logger.warning("取消MCP服务器[%s]任务失败: %s", ref.server, type(error).__name__)

    async def _await_task(
        self,
        session: Any,
        ref: McpTaskRef,
        *,
        call: _InFlightCall,
        invocation: InvocationRef | None,
    ) -> ToolResult:
        """Poll one Task until it settles, its budget ends (pending) or its deadline.

        Deferrable calls (bound to a tool.call invocation) poll for at most
        ``MCP_TASK_POLL_BUDGET_SECONDS`` and then return ``MCP_TASK_PENDING``
        so the Activity defers with the Task id in its journal receipt. The
        session lock is taken per request, never held between polls. A Task
        still running at the Activity deadline, or whose wait is cancelled
        because its Run ended, is cancelled at the server; a lease loss or
        worker shutdown only stops polling (the next claim resumes it).
        """
        deadline = self._task_deadline(invocation)
        budget_end = (
            min(deadline, self._task_clock() + MCP_TASK_POLL_BUDGET_SECONDS)
            if invocation is not None
            else deadline
        )
        pending = ToolResult(
            success=False,
            message=MCP_TASK_PENDING,
            failure_kind=MCP_TASK_PENDING,
            data=ref.receipt(),
        )
        try:
            while True:
                try:
                    async with self._session_turn(
                        ref.server, call, invocation, max_wait=MCP_TASK_POLL_BUDGET_SECONDS
                    ):
                        status = await self._tasks.status(session, ref.task_id)
                    if status not in _TASK_STATES:
                        raise ValueError("unknown task status")
                    if status in _TASK_READY:
                        remaining = deadline - self._task_clock()
                        if remaining <= 0:
                            await self._cancel_task(session, ref)
                            return ToolResult(
                                success=False,
                                message=MCP_TASK_TIMEOUT,
                                failure_kind=MCP_TASK_TIMEOUT,
                            )
                        # ``tasks/result`` blocks server-side until the Task is
                        # terminal. For ``input_required`` the server raises its
                        # elicitation through this request, so the call stays
                        # registered in flight and the session lock is HELD
                        # while the requester answers (the Task 27 contract:
                        # one bound call per elicitation session). The worker
                        # slot is held too. Both are bounded by the Activity
                        # deadline (read timeout clamped to it); other calls to
                        # this server queue and fail MCP_SESSION_BUSY unsent.
                        async with self._session_turn(
                            ref.server, call, invocation, max_wait=MCP_TASK_POLL_BUDGET_SECONDS
                        ):
                            result = await self._tasks.result(
                                session,
                                ref.task_id,
                                read_timeout=timedelta(seconds=remaining),
                            )
                        return self._call_result(result, call)
                except _SessionBusy:
                    # Sent already: a busy session only delays polling (never
                    # "not sent"); without a journal it ends like a deadline.
                    if invocation is not None:
                        return pending
                    await self._cancel_task(session, ref)
                    return ToolResult(
                        success=False, message=MCP_TASK_TIMEOUT, failure_kind=MCP_TASK_TIMEOUT
                    )
                now = self._task_clock()
                if now + MCP_TASK_POLL_SECONDS > deadline:
                    await self._cancel_task(session, ref)
                    return ToolResult(
                        success=False, message=MCP_TASK_TIMEOUT, failure_kind=MCP_TASK_TIMEOUT
                    )
                if now + MCP_TASK_POLL_SECONDS > budget_end:
                    return pending
                await self._task_sleep(MCP_TASK_POLL_SECONDS)
        except asyncio.CancelledError:
            # Only a Run that really ended cancels the server Task. A lease
            # loss or worker shutdown just stops polling: the journal's pending
            # receipt lets the next claim resume. A wait with no invocation has
            # no journal (nothing could ever resume it) and is cancelled.
            if invocation is None or await self._run_ended(invocation):
                await self._cancel_task(session, ref)
            raise

    async def invoke(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        trace: dict | None = None,
        invocation: InvocationRef | None = None,
        allow_task: bool = True,
    ) -> ToolResult:
        """根据传递的工具名字+参数调用MCP工具

        ``invocation`` (default: the tool.call Activity's bound invocation)
        binds server-initiated input requests to this call; its
        ``resume_task`` continues a journaled Task instead of calling again.
        ``trace`` replaces the default ``_meta`` (the active traceparent);
        only allowlisted W3C trace keys are ever sent.

        A tool the server runs as an experimental Task (server declares
        ``tasks.requests.tools.call`` and the tool ``taskSupport`` optional /
        required) is started with ``call_tool_as_task`` and polled; a bound
        invocation gets ``MCP_TASK_PENDING`` (``data`` = the receipt) when the
        Task outlives the polling budget. ``allow_task=False`` (dry-run
        companions, previews) always calls directly: a preview never becomes a
        long-running Task nor a journaled pending receipt.
        """
        # P4-06 公共闸口：所有 MCP 物理发送（Agent 工具、修复执行器、通知、巡检、评测环境）
        # 都经过这里；参数含凭据样式内容即拒绝，不发送。
        leaks = credential_kinds(scan_for_credentials(arguments))
        if leaks:
            record_credential_leak_blocked("mcp_send", leaks)
            logger.warning("MCP工具[%s]参数含凭据样式内容 %s，已拒绝发送", tool_name, list(leaks))
            raise CredentialLeakBlocked(leaks)
        invocation = invocation or current_mcp_invocation()
        call = _InFlightCall(
            invocation=invocation, elicitation_deadline=self._elicitation_deadline(invocation)
        )
        try:
            original_server_name, original_tool_name = self._resolve_tool_source(tool_name)

            if not original_server_name or not original_tool_name:
                raise NotFoundError(f"服务器解析MCP工具不存在: {tool_name}")

            # 7.获取该工具所属的会话
            session = self._clients.get(original_server_name)
            resume = invocation.resume_task if invocation is not None else None
            if resume is not None and resume.server != original_server_name:
                # Never start the tool again for a Task the journal holds.
                return ToolResult(success=False, message=MCP_TASK_LOST, failure_kind=MCP_TASK_LOST)
            if not session:
                return ToolResult(success=False, message=f"MCP服务器[{original_server_name}]未连接")

            # 8._meta.traceparent 让 MCP 服务端的 span 挂到 execute_tool 下
            if trace is None:
                tp = current_traceparent_value()
                trace = {"traceparent": tp} if tp else None
            meta = _outbound_meta(trace)
            try:
                if resume is not None:
                    return await self._await_task(session, resume, call=call, invocation=invocation)
                mode = (
                    self._task_mode(original_server_name, original_tool_name)
                    if allow_task
                    else None
                )
                if mode == "required" or (mode == "optional" and invocation is not None):
                    async with self._session_turn(original_server_name, call, invocation):
                        task_id = await self._tasks.start(
                            session,
                            original_tool_name,
                            arguments,
                            ttl_ms=int(
                                max(1.0, self._task_deadline(invocation) - self._task_clock())
                                * 1000
                            ),
                            meta=meta,
                        )
                    if call.failure is not None:
                        return self._call_result(None, call)
                    if not valid_task_id(task_id):
                        # Sent, but no Task we could ever follow: never re-sent.
                        return ToolResult(
                            success=False, message=MCP_TASK_INVALID, failure_kind=MCP_TASK_INVALID
                        )
                    ref = McpTaskRef(server=original_server_name, task_id=task_id)
                    journal = current_mcp_task_journal()
                    if journal is not None:
                        # Durable before the first poll: a claim lost while
                        # polling is resumed by the next claim, never unknown.
                        try:
                            await journal(ref)
                        except Exception as error:  # noqa: BLE001 - unjournaled: stop it
                            # Nobody could ever resume this Task: cancel it
                            # (advisory) and fail as the server's fault-free,
                            # non-transport outcome (no pool health penalty).
                            logger.warning(
                                "MCP任务回执记录失败，已请求取消: %s", type(error).__name__
                            )
                            await self._cancel_task(session, ref)
                            return ToolResult(
                                success=False,
                                message=MCP_TASK_UNJOURNALED,
                                failure_kind=MCP_TASK_UNJOURNALED,
                            )
                    return await self._await_task(session, ref, call=call, invocation=invocation)
                async with self._session_turn(original_server_name, call, invocation):
                    result = await session.call_tool(
                        original_tool_name,
                        arguments,
                        read_timeout_seconds=self._tool_call_read_timeout(),
                        meta=meta,
                    )
            except _SessionBusy:
                # Never sent: the earlier call kept the session to the end.
                return ToolResult(
                    success=False, message=MCP_SESSION_BUSY, failure_kind=MCP_SESSION_BUSY
                )
            return self._call_result(result, call)
        except Exception as e:  # noqa: BLE001 - every transport error text is scrubbed
            if call.failure is not None:
                return ToolResult(success=False, message=call.failure, failure_kind=call.failure)
            # 记录错误日志并返回失败的工具结果；failure_kind=transport 供连接池
            # 统计连续失败并在超阈值时强制重建条目（P2-9）。
            server_name, _ = self._resolve_tool_source(tool_name)
            message = _redacted_error(e, self._redaction_values.get(server_name or "", ()))
            logger.error("调用MCP工具[%s]失败: %s", tool_name, message)
            return ToolResult(
                success=False,
                message=f"调用MCP工具[{tool_name}]失败: {message}",
                failure_kind="transport",
            )

    async def cleanup(self) -> None:
        """关闭 MCP 连接；在 owner task 内完成 AsyncExitStack 退出。"""
        if self._owner_task is None or self._closed_event is None:
            return
        if self._closed_event.is_set():
            return

        self._shutdown_event.set()
        await self._closed_event.wait()
        if not self._owner_task.done():
            try:
                await self._owner_task
            except (OSError, RuntimeError, ValueError) as exc:
                logger.warning("等待 MCP owner task 结束失败: %s", exc)
        self._owner_task = None
        self._ready_event = None
        self._shutdown_event = None
        self._closed_event = None


__all__ = [
    "MCP_INPUT_UNAVAILABLE",
    "MCP_SESSION_BUSY",
    "MCP_TASK_INVALID",
    "MCP_TASK_LOST",
    "MCP_TASK_PENDING",
    "MCP_TASK_POLL_BUDGET_SECONDS",
    "MCP_TASK_POLL_SECONDS",
    "MCP_TASK_TIMEOUT",
    "MCP_TASK_UNJOURNALED",
    "MCPClientManager",
    "MCPConnectionValues",
    "MCPCredentialResolver",
    "SdkMcpTasks",
    "build_mcp_tool_name",
]
