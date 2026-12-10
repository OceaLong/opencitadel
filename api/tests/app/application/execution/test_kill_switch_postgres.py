"""P4-A04 on real PostgreSQL: a kill switch added after approval blocks the send.

The Operations Policy revision is written through the PostgreSQL Runtime
Policy repository and read back through the production ``RuntimePolicyReader``
(the same reader the kernel injects into ``PolicyEvaluationService``).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.application.execution.activities.tool_call import ToolCallActivityHandler
from app.application.services.runtime_policy_reader import RuntimePolicyReader
from app.domain.models.authorization import AuthorizationContext
from app.domain.runtime_policy import KillSwitchPolicy, OperationsPolicy
from app.infrastructure.repositories.postgres_runtime_policy_repository import (
    PostgresRuntimePolicyRepository,
)
from core.config import load_deployment_settings
from tests.app.application.execution.test_kill_switch import governed
from tests.app.application.execution.test_policy_evaluation import (
    _plan,
    _shell_pack,
    _tool_request,
)
from tests.app.execution_test_support import authenticated_session_factory
from tests.app.infrastructure.repositories.test_postgres_runtime_policy_repository import (
    _seed_policy_head,
)

pytestmark = pytest.mark.usefixtures("postgres_integration")


class _Clock:
    """Wall clock plus the monotonic clock the reader measures freshness with."""

    def __init__(self) -> None:
        self.now = datetime.now(UTC)
        self.elapsed = 0.0

    def __call__(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.elapsed

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)
        self.elapsed += seconds


@pytest.fixture
async def policy_store():
    _seed_policy_head()
    settings = load_deployment_settings()
    engine = create_async_engine(settings.sqlalchemy_database_uri)
    try:
        repository = PostgresRuntimePolicyRepository(
            session_factory=authenticated_session_factory(
                engine, signing_secret=settings.session_secret
            ),
            authorization=AuthorizationContext.system("kill-switch-test"),
        )
        clock = _Clock()
        reader = RuntimePolicyReader(
            repository=repository,
            refresh_interval_seconds=5.0,
            max_staleness_seconds=30.0,
            clock=clock,
            monotonic=clock.monotonic,
        )
        await reader.initialize()
        yield repository, reader, clock
    finally:
        await engine.dispose()


class _Journal:
    """Effect journal stand-in with ``EffectOperationService`` ordering.

    A non-native-safe call is dispatched through the journal: nothing is
    recovered, the send-permission ``preflight`` runs in its own unit of work,
    and only then is the connector called.
    """

    def __init__(self, uow_factory) -> None:
        self._uow_factory = uow_factory

    async def recover(self, spec, context):
        return None

    async def invoke(self, spec, context, send, *, preflight=None):
        async with self._uow_factory() as uow:
            await preflight(uow)
        return SimpleNamespace(state="applied", result=await send())


async def send(setup, payload):
    handler = ToolCallActivityHandler(
        objects=setup.objects,
        tools=setup.catalog,
        effects=_Journal(setup.catalog._uow_factory),
    )
    return await handler.execute(_tool_request(setup, payload), setup.context)


async def _activate(repository, policy: OperationsPolicy) -> None:
    active = (await repository.load_active_pair()).operations
    await repository.create_and_activate_operations(
        policy=policy,
        expected_head_version=active.head.version,
        expected_active_revision_id=active.revision.id,
        actor="ops-admin",
        note="kill switch test",
    )


async def _approved_call(reader, clock, integration: str):
    """A T1 MCP call frozen before the switch, approved, not yet claimed by tool.call."""
    pack = _shell_pack()
    setup = await governed(
        pack, {"path_prefix": "ls"}, operations=reader, integration=integration, clock=clock
    )
    decision = setup.call["policy_decision"]
    assert (decision["outcome"], decision["tier"]) == ("require_approval", "T1")
    call, gate, payload = _plan(setup)
    assert gate.request is not None
    assert gate.request.command_type == "RequestApproval"
    # Approval binds this subject; the approved tool.call carries the same payload.
    assert payload["subject"]["invocation_id"] == str(call.subject.invocation_id)
    return pack, setup, payload


async def test_kill_switch_after_approval_blocks_send(policy_store):  # P4-A04
    repository, reader, clock = policy_store
    integration = f"mcp-int-{uuid4().hex}"
    pack, setup, payload = await _approved_call(reader, clock, integration)

    # Approved, not yet sent: the admin adds the integration to the kill switch
    # and the policy-change hint reaches this process.
    await _activate(
        repository, OperationsPolicy(kill_switch=KillSwitchPolicy(integration_ids=[integration]))
    )
    await reader.handle_hint()

    outcome = await send(setup, payload)
    try:
        assert pack.sends == []  # the fake connector was never called
        assert outcome.status == "succeeded"
        assert outcome.failure_code is None  # not POLICY_DRIFT
        assert outcome.public_data["status"] == "failed"
        assert '"failure_kind": "policy_denied"' in outcome.public_data["content"]
        assert '"message": "KILL_SWITCH"' in outcome.public_data["content"]
    finally:
        await _activate(repository, OperationsPolicy())


async def test_kill_switch_without_hint_applies_within_the_refresh_interval(policy_store):
    repository, reader, clock = policy_store
    integration = f"mcp-int-{uuid4().hex}"
    pack, setup, payload = await _approved_call(reader, clock, integration)

    await _activate(
        repository, OperationsPolicy(kill_switch=KillSwitchPolicy(integration_ids=[integration]))
    )
    # The hint is lost: the next periodic refresh (<= refresh interval) picks it up.
    clock.advance(6)
    try:
        outcome = await send(setup, payload)
        assert pack.sends == []
        assert '"message": "KILL_SWITCH"' in outcome.public_data["content"]
    finally:
        await _activate(repository, OperationsPolicy())


async def test_stale_operations_policy_blocks_send(policy_store):
    repository, reader, clock = policy_store
    pack, setup, payload = await _approved_call(reader, clock, f"mcp-int-{uuid4().hex}")
    # PostgreSQL becomes unreachable for longer than the staleness bound.
    repository.load_active_pair = _unreachable
    clock.advance(31)
    outcome = await send(setup, payload)
    assert pack.sends == []
    assert '"message": "POLICY_UNAVAILABLE"' in outcome.public_data["content"]


async def _unreachable():
    raise OSError("postgres unreachable")


async def test_approved_call_sends_when_no_switch_entry_matches(policy_store):
    # Control for the physical send count above: same path, unrelated entry.
    repository, reader, clock = policy_store
    integration = f"mcp-int-{uuid4().hex}"
    pack, setup, payload = await _approved_call(reader, clock, integration)
    await _activate(
        repository, OperationsPolicy(kill_switch=KillSwitchPolicy(integration_ids=["other"]))
    )
    await reader.handle_hint()
    try:
        outcome = await send(setup, payload)
        assert outcome.status == "succeeded"
        assert pack.sends == [{"path_prefix": "ls"}]
    finally:
        await _activate(repository, OperationsPolicy())
