"""Shared MCP/A2A connection pools keyed by enabled-server config fingerprint.

Concurrency contract (P2-9): the pool-wide lock only guards the entry map;
each fingerprint owns its own ``_PoolEntry.lock`` so one slow server handshake
never serializes unrelated fingerprints. Entries whose managers keep failing
transport calls (>= ``_MAX_CONSECUTIVE_FAILURES`` consecutive) are invalidated
so the next acquire rebuilds the connection.
"""

import asyncio
import hashlib
import json
import logging
import time
from datetime import timedelta

from app.application.ports.crypto import OutboundNetworkPolicy
from app.application.ports.mcp_ports import (
    McpInputRequestPort,
    McpNegotiationStore,
    current_mcp_invocation,
)
from app.application.ports.mcp_runner import McpRunnerLauncher
from app.domain.models.integration_runtime import A2ARuntime, MCPRuntime
from app.domain.runtime_policy import ActivityExecutionPolicy
from app.domain.utils.integration_filter import (
    filter_enabled_a2a_runtime,
    filter_enabled_mcp_runtime,
)
from app.infrastructure.external.tools.a2a_client import A2AClientManager
from app.infrastructure.external.tools.mcp_client import MCPClientManager, MCPCredentialResolver
from app.infrastructure.security.outbound_http import DEFAULT_OUTBOUND_NETWORK_POLICY

logger = logging.getLogger(__name__)

_POOL_TTL_SECONDS = 300
_MAX_CONSECUTIVE_FAILURES = 3


def _config_fingerprint(config, policy: ActivityExecutionPolicy) -> str:
    payload = {
        "config": config.model_dump(mode="json"),
        "policy": policy.model_dump(mode="json"),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


class _PoolEntry:
    def __init__(self, fingerprint: str) -> None:
        self.manager = None
        self.fingerprint = fingerprint
        self.last_used = time.monotonic()
        self.failures = 0
        # Per-fingerprint construction lock: connecting one config must not
        # block acquires for other configs.
        self.lock = asyncio.Lock()


class _BaseConnectionPool:
    """Fingerprint-keyed manager pool shared by the MCP and A2A variants."""

    _kind = "integration"

    def __init__(
        self,
        *,
        outbound_policy: OutboundNetworkPolicy = DEFAULT_OUTBOUND_NETWORK_POLICY,
    ) -> None:
        self._outbound_policy = outbound_policy
        self._entries: dict[str, _PoolEntry] = {}
        self._lock = asyncio.Lock()

    def _filter(self, runtime):
        raise NotImplementedError

    def _fingerprint(self, filtered, policy: ActivityExecutionPolicy) -> str:
        return _config_fingerprint(filtered, policy)

    def _create_manager(self, filtered, policy: ActivityExecutionPolicy):
        raise NotImplementedError

    def try_get_cached(self, runtime, *, policy: ActivityExecutionPolicy):
        """Return a warm pool manager without connecting."""
        filtered = self._filter(runtime)
        fingerprint = self._fingerprint(filtered, policy)
        entry = self._entries.get(fingerprint)
        if entry and entry.manager is not None:
            entry.last_used = time.monotonic()
            return entry.manager
        return None

    async def refresh_in_background(self, runtime, *, policy: ActivityExecutionPolicy) -> None:
        """Connect in the background to warm the pool for this config."""
        try:
            await self.acquire(runtime, policy=policy)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning("Background %s pool refresh failed: %s", self._kind, exc)

    async def acquire(self, runtime, *, policy: ActivityExecutionPolicy):
        filtered = self._filter(runtime)
        fingerprint = self._fingerprint(filtered, policy)
        async with self._lock:
            entry = self._entries.get(fingerprint)
            if entry is None:
                entry = _PoolEntry(fingerprint)
                self._entries[fingerprint] = entry
        async with entry.lock:
            if entry.manager is not None:
                entry.last_used = time.monotonic()
                return entry.manager
            manager = self._create_manager(filtered, policy)
            await manager.initialize()
            entry.manager = manager
            entry.failures = 0
            entry.last_used = time.monotonic()
            return manager

    async def report_result(self, manager, *, success: bool) -> None:
        """Track transport health; invalidate after repeated consecutive failures."""
        async with self._lock:
            entry = next(
                (item for item in self._entries.values() if item.manager is manager),
                None,
            )
            if entry is None:
                return
            if success:
                entry.failures = 0
                return
            entry.failures += 1
            if entry.failures < _MAX_CONSECUTIVE_FAILURES:
                return
            self._entries.pop(entry.fingerprint, None)
        logger.warning(
            "%s pool entry invalidated after %s consecutive transport failures",
            self._kind,
            _MAX_CONSECUTIVE_FAILURES,
        )
        try:
            await manager.cleanup()
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning("%s pool invalidation cleanup failed: %s", self._kind, exc)

    async def invalidate_all(self) -> None:
        async with self._lock:
            entries = list(self._entries.values())
            self._entries.clear()
        for entry in entries:
            if entry.manager is None:
                continue
            try:
                await entry.manager.cleanup()
            except (OSError, RuntimeError, ValueError) as exc:
                logger.warning("%s pool invalidation failed: %s", self._kind, exc)

    async def release_stale(self, max_idle_seconds: float = _POOL_TTL_SECONDS) -> None:
        now = time.monotonic()
        stale = [
            fp for fp, entry in self._entries.items() if now - entry.last_used > max_idle_seconds
        ]
        for fp in stale:
            entry = self._entries.pop(fp, None)
            if entry and entry.manager is not None:
                try:
                    await entry.manager.cleanup()
                except (OSError, RuntimeError, ValueError) as exc:
                    logger.warning("%s pool cleanup failed: %s", self._kind, exc)


class MCPConnectionPool(_BaseConnectionPool):
    """Composition-owned MCP manager pool keyed by enabled-server config hash."""

    _kind = "MCP"

    def __init__(
        self,
        *,
        outbound_policy: OutboundNetworkPolicy = DEFAULT_OUTBOUND_NETWORK_POLICY,
        credential_resolver: MCPCredentialResolver | None = None,
        stdio_in_process: bool = False,
        runner_launcher: McpRunnerLauncher | None = None,
    ) -> None:
        super().__init__(outbound_policy=outbound_policy)
        # stdio servers: mcp-runner launcher, or in-process (development only).
        self._stdio_in_process = stdio_in_process
        self._runner_launcher = runner_launcher
        # Fingerprints hash the runtime (references only); credentials are
        # resolved by each manager at connection time.
        self._credential_resolver = credential_resolver
        # Kernel only (P3-10): where server-initiated input requests go.
        self._input_requests: McpInputRequestPort | None = None
        # Kernel only (P3-10): where each session's negotiation is recorded.
        self._negotiation_store: McpNegotiationStore | None = None

    def bind_negotiation_store(self, store: McpNegotiationStore) -> None:
        """Record the negotiation of sessions opened from now on in ``store``."""
        self._negotiation_store = store

    def bind_input_requests(self, port: McpInputRequestPort) -> None:
        """Route elicitation of managers created from now on to ``port``."""
        if self._entries:
            # A manager created before the binding would offer no elicitation
            # while later ones do: bind once, before any connection.
            raise RuntimeError("MCP input requests must be bound before any manager is created")
        self._input_requests = port

    @property
    def input_requests_bound(self) -> bool:
        return self._input_requests is not None

    def _fingerprint(self, filtered, policy: ActivityExecutionPolicy) -> str:
        """With elicitation, sessions are per owner scope (team or user).

        One session serves one call at a time, so a shared global integration
        must not let one tenant's pending request block another tenant's calls.
        Acquires with no bound invocation (catalog listing, previews, patrol)
        share one ``-`` bucket: a request raised there has no invocation to
        bind to and is always declined, so nobody waits on a requester there.
        """
        base = _config_fingerprint(filtered, policy)
        if self._input_requests is None:
            return base
        invocation = current_mcp_invocation()
        scope = invocation.scope_key if invocation is not None else None
        return hashlib.sha256(f"{base}:{scope or '-'}".encode()).hexdigest()

    def _filter(self, runtime: MCPRuntime) -> MCPRuntime:
        return filter_enabled_mcp_runtime(runtime)

    def _create_manager(
        self,
        filtered: MCPRuntime,
        policy: ActivityExecutionPolicy,
    ) -> MCPClientManager:
        return MCPClientManager(
            runtime=filtered,
            connect_timeout=timedelta(seconds=policy.mcp_connect_timeout_seconds),
            tool_timeout=timedelta(seconds=policy.tool_timeout_seconds),
            outbound_policy=self._outbound_policy,
            credential_resolver=self._credential_resolver,
            input_requests=self._input_requests,
            negotiation_store=self._negotiation_store,
            stdio_in_process=self._stdio_in_process,
            runner_launcher=self._runner_launcher,
        )

    async def release_stale(self, max_idle_seconds: float = _POOL_TTL_SECONDS) -> None:
        await super().release_stale(max_idle_seconds)
        if self._runner_launcher is not None:
            # Runners released by the managers just cleaned up, idle long enough.
            try:
                await self._runner_launcher.reap_idle()
            except Exception as exc:  # noqa: BLE001 - runners also exit when idle
                logger.warning("mcp-runner reap failed: %s", type(exc).__name__)


class A2AConnectionPool(_BaseConnectionPool):
    """Composition-owned A2A manager pool keyed by enabled-server config hash."""

    _kind = "A2A"

    def _filter(self, runtime: A2ARuntime) -> A2ARuntime:
        return filter_enabled_a2a_runtime(runtime)

    def _create_manager(
        self,
        filtered: A2ARuntime,
        policy: ActivityExecutionPolicy,
    ) -> A2AClientManager:
        return A2AClientManager(
            runtime=filtered,
            connect_timeout=timedelta(seconds=policy.mcp_connect_timeout_seconds),
            tool_timeout=timedelta(seconds=policy.tool_timeout_seconds),
            outbound_policy=self._outbound_policy,
        )
