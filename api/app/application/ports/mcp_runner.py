"""Port for running stdio MCP servers outside the kernel process (mcp-runner).

A stdio MCP integration is not spawned inside the execution kernel: the
launcher starts one hardened ``mcp-runner`` container per integration record,
owner scope and kernel MCP manager (Docker through the sandbox broker, or a Kubernetes Pod) that
holds the server process and only the ``env`` it needs, and the kernel talks
to it over streamable HTTP with a per-runner bearer token.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from app.domain.models.integration_runtime import MCPServerRuntime

# Typed launch failures (``McpRunnerError.code``).
MCP_RUNNER_NOT_CONFIGURED = "MCP_RUNNER_NOT_CONFIGURED"
MCP_RUNNER_INVALID_CONFIG = "MCP_RUNNER_INVALID_CONFIG"
MCP_RUNNER_LAUNCH_FAILED = "MCP_RUNNER_LAUNCH_FAILED"
MCP_RUNNER_START_TIMEOUT = "MCP_RUNNER_START_TIMEOUT"
MCP_RUNNER_LIMIT_REACHED = "MCP_RUNNER_LIMIT_REACHED"


class McpRunnerError(RuntimeError):
    """A runner could not be provided; ``code`` is one of the constants above.

    The message never carries the token or any env value.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(frozen=True, slots=True)
class McpRunnerEndpoint:
    """Where one live runner is reached; the token is never shown in ``repr``."""

    runner_id: str
    url: str
    token: str = field(repr=False)

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


class McpRunnerLauncher(Protocol):
    async def ensure(
        self, server: MCPServerRuntime, *, env: Mapping[str, str], holder: str
    ) -> McpRunnerEndpoint:
        """A live runner for this record, owner scope and holder (started or reused).

        ``holder`` identifies the kernel MCP manager (one connection-pool
        entry), so each manager has its own server process. ``env`` is the
        integration's resolved environment (credential proxy ``env_for``); it
        goes into the runner's environment only.
        """
        ...

    async def release(self, endpoint: McpRunnerEndpoint) -> None:
        """The caller no longer uses ``endpoint`` (the runner may be reaped)."""
        ...

    async def reap_idle(self) -> None:
        """Stop runners nobody holds that were idle for the configured time."""
        ...

    async def shutdown(self) -> None:
        """Stop every runner this launcher started."""
        ...


__all__ = [
    "MCP_RUNNER_INVALID_CONFIG",
    "MCP_RUNNER_LAUNCH_FAILED",
    "MCP_RUNNER_LIMIT_REACHED",
    "MCP_RUNNER_NOT_CONFIGURED",
    "MCP_RUNNER_START_TIMEOUT",
    "McpRunnerEndpoint",
    "McpRunnerError",
    "McpRunnerLauncher",
]
