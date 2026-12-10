from app.application.ports.crypto import OutboundNetworkPolicy
from app.application.ports.mcp_ports import McpInputRequestPort, McpNegotiationStore
from app.application.ports.mcp_runner import McpRunnerLauncher
from app.domain.external.connection_pool import (
    A2AConnectionPoolPort,
    MCPConnectionPoolPort,
)
from app.domain.models.integration_runtime import A2ARuntime, MCPRuntime
from app.domain.runtime_policy import ActivityExecutionPolicy
from app.infrastructure.external.tools.a2a_client import A2AClientManager
from app.infrastructure.external.tools.connection_pool import (
    A2AConnectionPool,
    MCPConnectionPool,
)
from app.infrastructure.external.tools.mcp_client import MCPClientManager, MCPCredentialResolver


class InfrastructureMCPConnectionPoolAdapter(MCPConnectionPoolPort):
    def __init__(
        self,
        *,
        outbound_policy: OutboundNetworkPolicy,
        credential_resolver: MCPCredentialResolver | None = None,
        stdio_in_process: bool = False,
        runner_launcher: McpRunnerLauncher | None = None,
    ) -> None:
        self._pool = MCPConnectionPool(
            outbound_policy=outbound_policy,
            credential_resolver=credential_resolver,
            stdio_in_process=stdio_in_process,
            runner_launcher=runner_launcher,
        )

    def try_get_cached(
        self,
        runtime: MCPRuntime,
        *,
        policy: ActivityExecutionPolicy,
    ) -> MCPClientManager | None:
        return self._pool.try_get_cached(runtime, policy=policy)

    async def refresh_in_background(
        self,
        runtime: MCPRuntime,
        *,
        policy: ActivityExecutionPolicy,
    ) -> None:
        await self._pool.refresh_in_background(runtime, policy=policy)

    async def acquire(
        self,
        runtime: MCPRuntime,
        *,
        policy: ActivityExecutionPolicy,
    ) -> MCPClientManager:
        return await self._pool.acquire(runtime, policy=policy)

    def bind_input_requests(self, port: McpInputRequestPort) -> None:
        self._pool.bind_input_requests(port)

    @property
    def input_requests_bound(self) -> bool:
        return self._pool.input_requests_bound

    def bind_negotiation_store(self, store: McpNegotiationStore) -> None:
        self._pool.bind_negotiation_store(store)

    async def report_result(self, manager: MCPClientManager, *, success: bool) -> None:
        await self._pool.report_result(manager, success=success)

    async def release_stale(self) -> None:
        await self._pool.release_stale()


class InfrastructureA2AConnectionPoolAdapter(A2AConnectionPoolPort):
    def __init__(self, *, outbound_policy: OutboundNetworkPolicy) -> None:
        self._pool = A2AConnectionPool(outbound_policy=outbound_policy)

    def try_get_cached(
        self,
        runtime: A2ARuntime,
        *,
        policy: ActivityExecutionPolicy,
    ) -> A2AClientManager | None:
        return self._pool.try_get_cached(runtime, policy=policy)

    async def refresh_in_background(
        self,
        runtime: A2ARuntime,
        *,
        policy: ActivityExecutionPolicy,
    ) -> None:
        await self._pool.refresh_in_background(runtime, policy=policy)

    async def acquire(
        self,
        runtime: A2ARuntime,
        *,
        policy: ActivityExecutionPolicy,
    ) -> A2AClientManager:
        return await self._pool.acquire(runtime, policy=policy)

    async def report_result(self, manager: A2AClientManager, *, success: bool) -> None:
        await self._pool.report_result(manager, success=success)

    async def release_stale(self) -> None:
        await self._pool.release_stale()
