"""Domain MCP tool pack backed by an injected connection-pool port."""

from __future__ import annotations

import json
import logging
from typing import Any

from app.domain.execution.preview import (
    PREVIEW_BODY_MAX_BYTES,
    PREVIEW_SUMMARY_MAX_CHARS,
    PreviewBody,
    PreviewUnavailable,
)
from app.domain.external.connection_pool import (
    MCPClientPort,
    MCPConnectionPoolPort,
)
from app.domain.models.integration_runtime import MCPRuntime, MCPServerRuntime
from app.domain.models.secret_ref import looks_like_secret_ref
from app.domain.models.tool_policy import (
    CONSERVATIVE_TOOL_POLICY,
    ToolDescriptor,
    ToolEffect,
    ToolExecutionPolicy,
)
from app.domain.models.tool_result import ToolResult
from app.domain.runtime_policy import ActivityExecutionPolicy
from app.domain.services.tools.base import BaseTool
from app.domain.services.tools.capability_policy import (
    CapabilityDeniedError,
    CapabilityPolicy,
)
from app.domain.services.tools.errors import ToolInvocationError
from app.domain.services.tools.untrusted import fence_untrusted_tool_result
from app.domain.utils.integration_filter import filter_enabled_mcp_runtime

logger = logging.getLogger(__name__)

# Companion naming convention: ``{tool}.x-preview`` on the same server, or the
# name in the tool's ``_meta["x-preview"]``.
PREVIEW_COMPANION_SUFFIX = ".x-preview"
PREVIEW_META_KEY = "x-preview"
# The client's result for a call whose experimental MCP Task is still running
# (``data`` is the journal receipt naming the Task): never a tool result.
MCP_TASK_PENDING = "MCP_TASK_PENDING"


def _declared_read_only(tool: Any) -> bool:
    """The server annotates the companion ``readOnlyHint=true`` and not destructive."""
    annotations = getattr(tool, "annotations", None)
    return (
        annotations is not None
        and annotations.readOnlyHint is True
        and annotations.destructiveHint is not True
    )


def _preview_companions(
    manager: MCPClientPort,
    schemas: list[dict[str, Any]],
    policies: dict[str, ToolExecutionPolicy],
) -> dict[str, str]:
    """Canonical tool name -> canonical name of its server-provided dry-run companion.

    A companion is usable only when the server annotates it read-only AND the
    administrator's effective policy for it is ``read_only``; unannotated,
    destructive or write-classified companions are never a dry run. A client
    that cannot list its servers' raw tools offers no previews.
    """
    source_of = getattr(manager, "get_tool_source", None)
    listed = getattr(manager, "tools", None)
    if source_of is None or not isinstance(listed, dict):
        return {}
    canonical: dict[tuple[str, str], str] = {}
    for schema in schemas:
        name = schema["function"]["name"]
        source = source_of(name)
        if source is not None:
            canonical[tuple(source)] = name
    raw = {(server, tool.name): tool for server, tools in listed.items() for tool in tools}
    companions: dict[str, str] = {}
    for (server, source_name), name in canonical.items():
        tool = raw.get((server, source_name))
        if tool is None or source_name.endswith(PREVIEW_COMPANION_SUFFIX):
            continue
        meta = getattr(tool, "meta", None) or {}
        named = meta.get(PREVIEW_META_KEY) if isinstance(meta, dict) else None
        companion = named if isinstance(named, str) and named else None
        companion = companion or f"{source_name}{PREVIEW_COMPANION_SUFFIX}"
        target = canonical.get((server, companion))
        if (
            target is None
            or companion == source_name
            or not _declared_read_only(raw.get((server, companion)))
            or policies.get(target, CONSERVATIVE_TOOL_POLICY).effect != ToolEffect.READ_ONLY
        ):
            continue
        companions[name] = target
    return companions


def _secret_ref_scopes(server: MCPServerRuntime) -> list[str]:
    scopes = ["url"] if looks_like_secret_ref(server.url) else []
    for prefix, values in (("header", server.headers), ("env", server.env)):
        scopes.extend(
            f"{prefix}:{key}"
            for key, value in sorted((values or {}).items())
            if looks_like_secret_ref(value)
        )
    return scopes[:32]


class MCPTool(BaseTool):
    """Expose configured MCP tools without owning transport details."""

    name: str = "mcp"

    def __init__(self, connection_pool: MCPConnectionPoolPort) -> None:
        super().__init__()
        self._connection_pool = connection_pool
        self._initialized = False
        self._tools: list[dict[str, Any]] = []
        self._tool_policies: dict[str, ToolExecutionPolicy] = {}
        self._manager: MCPClientPort | None = None
        self._uses_pool = False
        self._init_errors: dict[str, str] = {}
        self._preview_companions: dict[str, str] = {}
        # Canonical tool name -> receipt of its still-running MCP Task.
        self._pending_tasks: dict[str, dict[str, str]] = {}

    async def initialize(
        self,
        runtime: MCPRuntime | None = None,
        *,
        policy: ActivityExecutionPolicy,
    ) -> None:
        if self._initialized:
            return
        filtered = filter_enabled_mcp_runtime(runtime) if runtime else MCPRuntime()
        self.recording_runtime = filtered
        try:
            self._manager = await self._connection_pool.acquire(filtered, policy=policy)
            self._uses_pool = True
            self._tools = await self._manager.get_all_tools()
            self._tool_policies = {
                schema["function"]["name"]: self._manager.get_tool_policy(
                    schema["function"]["name"]
                )
                for schema in self._tools
            }
            self._preview_companions = _preview_companions(
                self._manager, self._tools, self._tool_policies
            )
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning("MCP 工具包初始化失败: %s", exc)
            self._init_errors["__init__"] = str(exc)
            self._manager = None
            self._tools = []
            self._tool_policies = {}
            self._preview_companions = {}
            self._uses_pool = False
        self._initialized = True

    def recording_source(self, name):
        source = self._manager.get_tool_source(name) if self._manager else None
        if source is None:
            return None
        matches = [s.id for s in self.recording_runtime.servers.values() if s.name == source[0]]
        return (matches[0], source[1]) if len(matches) == 1 else None

    def credential_scopes(self, name: str) -> tuple[dict[str, str], ...]:
        """Names of the credentials the proxy would inject for ``name`` (approval card).

        One entry per ``secret://`` reference on the tool's server -- ``url``,
        ``header:<name>``, ``env:<name>`` -- with the integration's name. Never
        a value: only fields holding a reference are listed, by field name.
        """
        source = self._manager.get_tool_source(name) if self._manager else None
        if source is None:
            return ()
        server = next(
            (item for item in self.recording_runtime.servers.values() if item.name == source[0]),
            None,
        )
        if server is None:
            return ()
        return tuple(
            {"integration_name": server.name[:128], "scope": scope[:256]}
            for scope in _secret_ref_scopes(server)
        )

    def get_tools(self) -> list[dict[str, Any]]:
        if self._capability_policy is None:
            return self._tools
        return self.schemas_for(self._capability_policy)

    def schemas_for(self, policy: CapabilityPolicy) -> list[dict[str, Any]]:
        return [
            schema
            for schema in self._tools
            if policy.allows_integration(
                self._tool_policies.get(
                    schema["function"]["name"],
                    CONSERVATIVE_TOOL_POLICY,
                ),
                tool_name=schema["function"]["name"],
            )
        ]

    def get_tool_descriptor(self, name: str) -> ToolDescriptor:
        schema = next(
            (item for item in self._tools if item.get("function", {}).get("name") == name),
            None,
        )
        if schema is None:
            raise ToolInvocationError(f"工具[{name}]未找到", kind="not_found")
        policy = self._tool_policies.get(name, CONSERVATIVE_TOOL_POLICY)
        # The server decides whether a dry run exists: a listed companion is
        # ``dry_run``, anything else ``none`` (never an administrator claim).
        preview = "dry_run" if name in self._preview_companions else "none"
        if policy.preview_capability != preview:
            policy = policy.model_copy(update={"preview_capability": preview})
        return ToolDescriptor(
            name=name,
            schema=schema,
            method=self.invoke,
            tool_pack=self.name,
            policy=policy,
        )

    def get_tool_descriptors(self) -> list[ToolDescriptor]:
        return [self.get_tool_descriptor(schema["function"]["name"]) for schema in self.get_tools()]

    @property
    def connection_errors(self) -> dict[str, str]:
        errors = dict(self._init_errors)
        if self._manager is not None:
            errors.update(self._manager.connection_errors)
        return errors

    def has_tool(self, tool_name: str) -> bool:
        return any(tool["function"]["name"] == tool_name for tool in self._tools)

    async def invoke(self, tool_name: str, **kwargs: Any) -> ToolResult:
        descriptor = self.get_tool_descriptor(tool_name)
        if self._capability_policy is not None and not self._capability_policy.allows_integration(
            descriptor.policy,
            tool_name=tool_name,
        ):
            raise CapabilityDeniedError(
                f"当前会话策略禁止工具[{tool_name}]",
                layer="execution",
                tool_name=tool_name,
            )
        if self._manager is None:
            return ToolResult(success=False, message="MCP工具未初始化")
        result = await self._manager.invoke(tool_name, kwargs)
        await self._report_transport_health(result)
        if result.failure_kind == MCP_TASK_PENDING and isinstance(result.data, dict):
            # Not a result yet: the trusted catalog journals the Task receipt
            # (``pending_task``); the model never sees this value.
            self._pending_tasks[tool_name] = {key: str(value) for key, value in result.data.items()}
            return ToolResult(
                success=False, message=MCP_TASK_PENDING, failure_kind=MCP_TASK_PENDING
            )
        # 信任边界（D11）：远端返回内容（含 structuredContent）在进入模型
        # 上下文前统一包裹；巡检等机器通道直接使用底层 manager，不受影响。
        return fence_untrusted_tool_result(result)

    def pending_task(self, tool_name: str, result: ToolResult) -> dict[str, str] | None:
        """The receipt of the MCP Task this call left running (None: a real result)."""
        if getattr(result, "failure_kind", None) != MCP_TASK_PENDING:
            return None
        return self._pending_tasks.pop(tool_name, None)

    async def cancel_task(self, server: str, task_id: str) -> None:
        """Advisory ``tasks/cancel`` for a journaled Task (best effort, never raises)."""
        cancel = getattr(self._manager, "cancel_task", None) if self._manager else None
        if callable(cancel):
            await cancel(server, task_id)

    @property
    def negotiation(self) -> dict[str, Any]:
        """Per server: what its session negotiated (protocol version, capabilities)."""
        value = getattr(self._manager, "negotiation", None) if self._manager else None
        return dict(value) if isinstance(value, dict) else {}

    async def preview(self, tool_name: str, **kwargs: Any) -> PreviewBody:
        """Dry-run a remote tool by calling its server's ``x-preview`` companion.

        Only the companion is called, never the tool itself; its result is the
        typed body. The catalog first evaluates the companion call through the
        read policy (``preview_reads``).
        """
        descriptor = self.get_tool_descriptor(tool_name)
        if self._capability_policy is not None and not self._capability_policy.allows_integration(
            descriptor.policy,
            tool_name=tool_name,
        ):
            raise CapabilityDeniedError(
                f"当前会话策略禁止工具[{tool_name}]",
                layer="execution",
                tool_name=tool_name,
            )
        companion = self._preview_companions.get(tool_name)
        if companion is None or self._manager is None:
            raise PreviewUnavailable("not_previewable")
        # A dry run is never a long-running Task (nor a pending receipt).
        result = await self._manager.invoke(companion, kwargs, allow_task=False)
        await self._report_transport_health(result)
        if not result.success:
            raise PreviewUnavailable("dry_run_failed")
        data = result.data
        if not isinstance(data, (dict, list, str, int, float, bool)) and data is not None:
            raise PreviewUnavailable("dry_run_failed")
        body = {"type": "mcp_dry_run", "tool": tool_name, "preview_tool": companion, "result": data}
        try:
            encoded = json.dumps(body, ensure_ascii=False, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise PreviewUnavailable("dry_run_failed") from error
        if len(encoded.encode()) > PREVIEW_BODY_MAX_BYTES:
            raise PreviewUnavailable("preview_too_large")
        rendered = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
        summary = f"{tool_name} dry run:\n{rendered}"[: PREVIEW_SUMMARY_MAX_CHARS - 64]
        return PreviewBody(kind="dry_run", summary=summary, body=body)

    def preview_reads(self, tool_name: str, arguments: dict[str, Any]) -> tuple[str, dict] | None:
        """The dry run is a call to the companion: the read policy must allow it."""
        companion = self._preview_companions.get(tool_name)
        return None if companion is None else (companion, dict(arguments))

    async def _report_transport_health(self, result: ToolResult) -> None:
        report = getattr(self._connection_pool, "report_result", None)
        if report is None or self._manager is None or not self._uses_pool:
            return
        await report(self._manager, success=result.failure_kind != "transport")

    async def cleanup(self) -> None:
        if not self._uses_pool and self._manager is not None:
            await self._manager.cleanup()
        self._tools = []
        self._tool_policies = {}
        self._preview_companions = {}
        self._manager = None
        self._initialized = False
        self._uses_pool = False


__all__ = ["MCP_TASK_PENDING", "MCPTool"]
