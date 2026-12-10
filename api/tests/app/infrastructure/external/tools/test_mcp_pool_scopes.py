"""Elicitation-capable MCP managers are per owner scope and bound before use (P3-10)."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from app.application.ports.mcp_ports import InvocationRef, mcp_invocation
from app.composition.kernel import bind_mcp_input_requests
from app.domain.models.integration_runtime import MCPRuntime
from app.domain.runtime_policy import ActivityExecutionPolicy
from app.infrastructure.adapters.connection_pool import InfrastructureMCPConnectionPoolAdapter
from app.infrastructure.external.tools.connection_pool import MCPConnectionPool
from app.infrastructure.external.tools.mcp_client import MCPClientManager
from app.infrastructure.security.outbound_http import DEFAULT_OUTBOUND_NETWORK_POLICY

POLICY = ActivityExecutionPolicy()


def _inv(scope: str) -> InvocationRef:
    return InvocationRef(
        run_id=uuid4(),
        invocation_id=uuid4(),
        activity_id=uuid4(),
        deadline=datetime.now(UTC) + timedelta(seconds=30),
        scope_key=scope,
    )


async def _acquire(pool, scope: str | None):
    with mcp_invocation(_inv(scope) if scope else None):
        return await pool.acquire(MCPRuntime(), policy=POLICY)


@pytest.fixture(autouse=True)
def no_connect():
    with patch.object(MCPClientManager, "initialize", new=AsyncMock()):
        yield


@pytest.mark.asyncio
async def test_elicitation_sessions_are_never_shared_across_owner_scopes():
    pool = MCPConnectionPool()
    pool.bind_input_requests(object())
    team_a = await _acquire(pool, "team:a")
    assert await _acquire(pool, "team:a") is team_a
    assert await _acquire(pool, "team:b") is not team_a
    assert await _acquire(pool, "user:u") is not team_a
    assert team_a._input_requests is not None


@pytest.mark.asyncio
async def test_without_elicitation_managers_stay_shared():
    pool = MCPConnectionPool()
    shared = await _acquire(pool, "team:a")
    assert await _acquire(pool, "team:b") is shared
    assert shared._input_requests is None


@pytest.mark.asyncio
async def test_binding_after_a_manager_exists_fails():
    pool = MCPConnectionPool()
    await _acquire(pool, None)
    with pytest.raises(RuntimeError):
        pool.bind_input_requests(object())


@pytest.mark.asyncio
async def test_kernel_binding_fails_startup_when_late_and_disables_when_unsupported(caplog):
    adapter = InfrastructureMCPConnectionPoolAdapter(
        outbound_policy=DEFAULT_OUTBOUND_NETWORK_POLICY
    )
    assert bind_mcp_input_requests(adapter, object()) is True
    assert adapter.input_requests_bound

    late = InfrastructureMCPConnectionPoolAdapter(outbound_policy=DEFAULT_OUTBOUND_NETWORK_POLICY)
    await late.acquire(MCPRuntime(), policy=POLICY)
    with pytest.raises(RuntimeError):
        bind_mcp_input_requests(late, object())

    assert bind_mcp_input_requests(object(), object()) is False
    assert "禁用 MCP elicitation" in caplog.text
