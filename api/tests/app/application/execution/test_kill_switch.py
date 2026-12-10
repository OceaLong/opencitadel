"""Phase-4 Task 7: Operations Policy ``kill_switch`` is a live, deny-only switch.

It is read at freeze time (``model.call``) and again at send time (the
``tool.call`` preflight), so a switch turned on after a call was frozen or
approved still stops the send. An unreadable or stale Operations Policy fails
closed (``POLICY_UNAVAILABLE``).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.application.evaluation.contract_capture import ContractCapture
from app.application.execution.activities.model_call import _normalize_tool_calls
from app.application.execution.activities.remediation import RemediationActivityHandler
from app.application.execution.activities.tool_call import ToolCallActivityHandler
from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.agent_tool_catalog import AgentToolCatalog, _BuiltCatalog
from app.application.execution.invocation_contracts import freeze_calls
from app.application.execution.policy_evaluation import PolicyEvaluationService
from app.domain.execution.activity import ActivityContext, ActivityRequest
from app.domain.execution.tool_contract import (
    RecordedContract,
    ToolContractChanged,
    execution_contract,
)
from app.domain.models.scope import OwnerScope
from app.domain.runtime_policy import (
    ExecutionPolicy,
    GovernanceExecutionPolicy,
    KillSwitchPolicy,
    OperationsPolicy,
    PatrolOperationsPolicy,
    PatrolRemediationMode,
    RuntimePolicyStaleError,
    RuntimePolicyUnavailableError,
    cedar_revision_digest,
)
from app.domain.services.policy.model import RiskTier
from tests.app.application.execution.test_policy_evaluation import (
    KB_POLICY,
    WORKSPACE_TEXT,
    _contract,
    _kb_pack,
    _plan,
    _remediation,
    _Revisions,
    _shell_pack,
    _Storage,
    _tool_request,
)
from tests.app.execution_test_support import run_execution_context_for
from tests.runtime_policy_support import MutablePolicyReader

INTEGRATION = "mcp-int-1"


def _switch(**entries) -> OperationsPolicy:
    return OperationsPolicy(kill_switch=KillSwitchPolicy(**entries))


class IntegrationCapture:
    """Binds every captured contract to one integration, as MCP capture does."""

    def __init__(self, uow_factory, integration_id: str) -> None:
        self._real = ContractCapture(uow_factory)
        self._integration = integration_id

    async def describe(self, context, built, names=None):
        contracts = await self._real.describe(
            context, built, **({"names": names} if names is not None else {})
        )
        return tuple(
            execution_contract(
                RecordedContract.model_validate(
                    {
                        **contract.model_dump(),
                        "connector_id": self._integration,
                        "connector_bindings": {self._integration: "binding-1"},
                    }
                )
            )
            for contract in contracts
        )

    async def capture(self, context, built, *, contracts) -> None:
        return None


def context_for(cedar_digest: str | None = None) -> ActivityContext:
    policy = ExecutionPolicy(
        governance=GovernanceExecutionPolicy(cedar_revision_digest=cedar_digest)
    )
    return ActivityContext(
        worker_id="worker",
        claim_generation=1,
        idempotency_key="claim",
        owner_user_id="user-1",
        team_id=None,
        run=run_execution_context_for("agent", policy=policy),
    )


async def governed(
    pack,
    arguments,
    *,
    operations,
    integration: str | None = INTEGRATION,
    revisions: _Revisions | None = None,
    cedar_digest: str | None = None,
    clock=None,
):
    """A running Run whose model.call froze one call (first evaluation)."""
    context = context_for(cedar_digest)
    authority = {
        "scope": context.run.owner_scope.model_dump(mode="json"),
        "authorization_epoch": "a" * 64,
    }
    uow = SimpleNamespace(
        execution_usage=SimpleNamespace(
            invocation_authority=AsyncMock(return_value=authority), authorize_tool=AsyncMock()
        ),
        # The integration binding is unchanged since the call was frozen.
        evaluation_recording=SimpleNamespace(connector_binding=AsyncMock(return_value="binding-1")),
        commit=AsyncMock(),
    )

    @asynccontextmanager
    async def factory():
        yield uow

    catalog = object.__new__(AgentToolCatalog)
    catalog._uow_factory = factory
    catalog._contract_capture = (
        IntegrationCapture(factory, integration) if integration is not None else None
    )
    catalog._replay = None
    catalog._isolated = None
    catalog._policy_evaluation = PolicyEvaluationService(
        cedar_revisions=revisions or _Revisions(), operations=operations, clock=clock
    )
    catalog._build = AsyncMock(return_value=_BuiltCatalog(packs=[pack], fingerprint="fp"))
    snapshot = await catalog.definitions({}, context)
    objects = ActivityObjectStore(_Storage())
    ref, body_digest = await objects.put_input(
        context.run.run_id, {"mode": "agent", "session_id": "session"}
    )
    model_request = ActivityRequest(
        activity_id=UUID(int=101),
        activity_type="model.call",
        aggregate_type="run",
        aggregate_id=str(context.run.run_id),
        generation=0,
        timeout_at=datetime.now(UTC) + timedelta(minutes=1),
        input_ref=ref,
        input_digest=body_digest,
    )

    async def freeze(call_id: str = "call-1"):
        calls = _normalize_tool_calls(
            [{"id": call_id, "function": {"name": snapshot.tool_names[0], "arguments": arguments}}],
            snapshot.definitions,
        )
        await freeze_calls(objects, model_request, snapshot, calls)
        return calls[0]

    call = await freeze()
    return SimpleNamespace(
        context=context,
        catalog=catalog,
        objects=objects,
        model=model_request,
        call=call,
        freeze=freeze,
    )


async def send(setup, payload):
    return await ToolCallActivityHandler(objects=setup.objects, tools=setup.catalog).execute(
        _tool_request(setup, payload), setup.context
    )


def _verdict(call) -> tuple:
    decision = call["policy_decision"]
    return decision["outcome"], decision["tier"], decision["reason"]


@pytest.mark.asyncio
async def test_kill_switch_integration_denies_running_run_immediately():
    operations = MutablePolicyReader()
    pack = _kb_pack()
    setup = await governed(pack, {"query": "q"}, operations=operations)
    assert _verdict(setup.call) == ("allow", "T0", None)
    _, _, frozen_payload = _plan(setup)

    # The switch is turned on while the Run is running.
    operations.set_operations(_switch(integration_ids=[INTEGRATION]))

    # A call frozen before the switch: send time denies, nothing is sent, and
    # it is a model-visible denial, not POLICY_DRIFT.
    outcome = await send(setup, frozen_payload)
    assert outcome.status == "succeeded"
    assert outcome.failure_code is None
    assert outcome.public_data["status"] == "failed"
    assert '"failure_kind": "policy_denied"' in outcome.public_data["content"]
    assert "KILL_SWITCH" in outcome.public_data["content"]
    assert pack.sends == []

    # The next model.call in the same Run freezes T3 / KILL_SWITCH: no approval.
    setup.call = await setup.freeze("call-2")
    assert _verdict(setup.call) == ("deny", "T3", "KILL_SWITCH")
    call, gate, payload = _plan(setup)
    assert call.requires_approval is False
    assert gate.request is None
    outcome = await send(setup, payload)
    assert "KILL_SWITCH" in outcome.public_data["content"]
    assert pack.sends == []
    # Every kill-switch read demanded a fresh Operations Policy.
    assert operations.operations_calls
    assert all(fresh is True for fresh, _ in operations.operations_calls)


@pytest.mark.asyncio
async def test_kill_switch_can_only_deny_never_allow():
    # A workspace forbid stays a policy denial; unrelated switch entries do not allow.
    unrelated = MutablePolicyReader(
        operations=_switch(
            tool_names=["other_tool"], integration_ids=["other-int"], run_ids=[uuid4()]
        )
    )
    revisions = _Revisions(WORKSPACE_TEXT)
    pack = _shell_pack()
    setup = await governed(
        pack,
        {"path_prefix": "rm -rf /"},
        operations=unrelated,
        revisions=revisions,
        cedar_digest=cedar_revision_digest(WORKSPACE_TEXT),
    )
    assert _verdict(setup.call) == ("deny", "T3", "POLICY_DENIED")
    _, _, payload = _plan(setup)
    outcome = await send(setup, payload)
    assert "POLICY_DENIED" in outcome.public_data["content"]
    assert pack.sends == []

    # A T1 call keeps its approval; the switch never lowers a tier.
    setup = await governed(_shell_pack(), {"path_prefix": "ls"}, operations=unrelated)
    assert _verdict(setup.call) == ("require_approval", "T1", None)
    call, gate, _ = _plan(setup)
    assert call.requires_approval is True
    assert gate.request is not None

    # A hit only raises the verdict to T3.
    hit = MutablePolicyReader(operations=_switch(tool_names=["shell_execute"]))
    setup = await governed(_shell_pack(), {"path_prefix": "ls"}, operations=hit)
    assert _verdict(setup.call) == ("deny", "T3", "KILL_SWITCH")

    # The switch has no allow vocabulary at all.
    with pytest.raises(ValueError, match="allow_tool_names"):
        KillSwitchPolicy.model_validate({"allow_tool_names": ["shell_execute"]})


@pytest.mark.asyncio
async def test_kill_switch_matching_is_exact_on_tool_integration_and_run():
    context = context_for()
    run_id = context.run.run_id
    contract = _contract("kb_search", KB_POLICY)
    a2a = execution_contract(
        RecordedContract.model_validate(
            {
                **_contract("ask_agent", KB_POLICY, pack="a2a").model_dump(),
                "connector_id": "a2a-set:abc",
                "connector_bindings": {"agent-7": "b"},
            }
        )
    )

    async def reason(policy: OperationsPolicy, contract=contract):
        service = PolicyEvaluationService(
            cedar_revisions=_Revisions(), operations=MutablePolicyReader(operations=policy)
        )
        decision = await service.evaluate_tool(
            subject=None, contract=contract, arguments={"query": "q"}, context=context
        )
        return decision.reason

    # Entries are trimmed; names are otherwise exact (no case folding, no prefix).
    assert _switch(tool_names=[" kb_search ", "kb_search"]).kill_switch.tool_names == ("kb_search",)
    assert await reason(_switch(tool_names=[" kb_search "])) == "KILL_SWITCH"
    assert await reason(_switch(tool_names=["KB_SEARCH", "kb_"])) is None
    with pytest.raises(ValueError, match="must not be empty"):
        KillSwitchPolicy(tool_names=["  "])
    # Integration: the MCP server id, or any A2A agent the call is bound to.
    assert await reason(_switch(integration_ids=["agent-7"]), a2a) == "KILL_SWITCH"
    assert await reason(_switch(integration_ids=["a2a-set:abc"]), a2a) == "KILL_SWITCH"
    assert await reason(_switch(integration_ids=["agent-8"]), a2a) is None
    # Run: this Run only; another Run id (e.g. a child Run's) does not match.
    assert await reason(_switch(run_ids=[run_id])) == "KILL_SWITCH"
    assert await reason(_switch(run_ids=[uuid4()])) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [RuntimePolicyStaleError(age_seconds=99.0), RuntimePolicyUnavailableError("down")],
)
async def test_unreadable_or_stale_operations_policy_fails_closed(error):
    # Freeze time: deny / T3 / POLICY_UNAVAILABLE, never "no switch set".
    operations = MutablePolicyReader()
    operations.error = error
    pack = _kb_pack()
    setup = await governed(pack, {"query": "q"}, operations=operations)
    assert _verdict(setup.call) == ("deny", "T3", "POLICY_UNAVAILABLE")

    # Send time: a call frozen while the policy was readable is not sent.
    operations = MutablePolicyReader()
    setup = await governed(pack, {"query": "q"}, operations=operations)
    assert _verdict(setup.call) == ("allow", "T0", None)
    _, _, payload = _plan(setup)
    operations.error = error
    outcome = await send(setup, payload)
    assert outcome.failure_code is None
    assert '"failure_kind": "policy_denied"' in outcome.public_data["content"]
    assert "POLICY_UNAVAILABLE" in outcome.public_data["content"]
    assert pack.sends == []


@pytest.mark.asyncio
async def test_isolated_invoke_still_applies_the_kill_switch():
    context = context_for()
    isolated = SimpleNamespace(
        active=AsyncMock(return_value=True), invoke=AsyncMock(return_value={"success": True})
    )
    operations = MutablePolicyReader(operations=_switch(tool_names=["kb_search"]))
    catalog = object.__new__(AgentToolCatalog)
    catalog._replay = None
    catalog._isolated = isolated
    catalog._policy_evaluation = PolicyEvaluationService(
        cedar_revisions=_Revisions(), operations=operations
    )

    with pytest.raises(ToolContractChanged) as raised:
        await catalog.invoke({}, context, name="kb_search", arguments={"query": "q"})
    assert raised.value.reason == "kill_switch"
    isolated.invoke.assert_not_awaited()

    operations.error = RuntimePolicyStaleError(age_seconds=99.0)
    with pytest.raises(ToolContractChanged) as raised:
        await catalog.invoke({}, context, name="other", arguments={})
    assert raised.value.reason == "policy_unavailable"
    isolated.invoke.assert_not_awaited()

    operations.error = None
    operations.set_operations(OperationsPolicy())
    assert await catalog.invoke({}, context, name="kb_search", arguments={"query": "q"}) == {
        "success": True
    }


PATROL_RUN_ROW = UUID(int=5)  # ``_remediation(...).run_id``: the patrol run row id
EXECUTION_RUN = UUID(int=77)  # the remediation execution Run


@pytest.mark.asyncio
async def test_remediation_evaluation_applies_the_run_entry(caplog):
    snapshot = context_for().run.policy_snapshot
    remediation = _remediation("restart_workload")
    assert UUID(remediation.run_id) == PATROL_RUN_ROW

    async def decide(policy):
        service = PolicyEvaluationService(
            cedar_revisions=_Revisions(), operations=MutablePolicyReader(operations=policy)
        )
        return await service.evaluate_remediation(
            remediation=remediation,
            snapshot=snapshot,
            finding_level="critical",
            execution_run_id=EXECUTION_RUN,
            scope=OwnerScope.team("system", "team-1"),
            requester_user_id="system",
        )

    # The execution Run id matches (the same id the remediation Activity checks).
    with caplog.at_level("WARNING", logger="app.application.execution.policy_evaluation"):
        decision = await decide(_switch(run_ids=[EXECUTION_RUN]))
    assert (decision.outcome, decision.tier, decision.reason) == (
        "deny",
        RiskTier.T3,
        "KILL_SWITCH",
    )
    assert f"kill switch denied run_id={EXECUTION_RUN}" in caplog.text
    assert "matched=run_ids" in caplog.text
    # The patrol run row id is not an execution Run: no match.
    decision = await decide(_switch(run_ids=[PATROL_RUN_ROW]))
    assert (decision.outcome, decision.tier) == ("require_approval", RiskTier.T1)
    # Remediation actions are not tools: a tool-name entry does not touch them.
    decision = await decide(_switch(tool_names=["restart"]))
    assert decision.tier == RiskTier.T1


class _RemediationObjects:
    async def load_input(self, *, key: str, expected_digest: str) -> dict:
        return {"remediation_id": "rem-1", "session_id": "session-1"}

    async def put_result(self, activity_id: UUID, payload: dict, **_ownership) -> str:
        return "result://remediation"


async def _execute_remediation(kill_switch: KillSwitchPolicy):
    context = ActivityContext(
        worker_id="worker-1",
        claim_generation=1,
        idempotency_key="activity-1",
        owner_user_id="user-1",
        team_id=None,
        run=run_execution_context_for("remediation"),
    )
    reader = MutablePolicyReader(
        operations=OperationsPolicy(
            patrol=PatrolOperationsPolicy(remediation=PatrolRemediationMode.ENABLED),
            kill_switch=kill_switch,
        )
    )
    executor = AsyncMock()
    executor.execute.return_value = {"status": "executed"}
    handler = RemediationActivityHandler(
        objects=_RemediationObjects(), executor=executor, policy_reader=reader
    )
    request = ActivityRequest(
        activity_id=UUID(int=9),
        activity_type="remediation.execute",
        aggregate_type="run",
        aggregate_id=str(context.run.run_id),
        generation=0,
        timeout_at=datetime(2026, 8, 26, tzinfo=UTC),
        input_ref="input://remediation",
        input_digest="a" * 64,
    )
    return context, executor, handler, request


@pytest.mark.asyncio
async def test_remediation_activity_on_a_killed_run_never_contacts_the_actuator(caplog):
    context, executor, handler, request = await _execute_remediation(KillSwitchPolicy())
    handler._policy_reader.set_operations(
        OperationsPolicy(
            patrol=PatrolOperationsPolicy(remediation=PatrolRemediationMode.ENABLED),
            kill_switch=KillSwitchPolicy(run_ids=[context.run.run_id]),
        )
    )
    with caplog.at_level("WARNING", logger="app.application.execution.activities.remediation"):
        outcome = await handler.execute(request, context)
    assert (outcome.status, outcome.failure_code) == ("failed", "POLICY_DENIED")
    assert outcome.public_data["reason"] == "KILL_SWITCH"
    executor.execute.assert_not_awaited()
    executor.get.assert_not_awaited()
    assert f"kill switch denied run_id={context.run.run_id}" in caplog.text


@pytest.mark.asyncio
async def test_remediation_activity_ignores_a_patrol_run_row_entry():
    # Only the execution Run id matches; the patrol run row id does not.
    context, executor, handler, request = await _execute_remediation(
        KillSwitchPolicy(run_ids=[PATROL_RUN_ROW])
    )
    assert context.run.run_id != PATROL_RUN_ROW
    outcome = await handler.execute(request, context)
    assert outcome.status == "succeeded"
    executor.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_kill_switch_denial_logs_one_operator_line(caplog):
    context = context_for()
    service = PolicyEvaluationService(
        cedar_revisions=_Revisions(),
        operations=MutablePolicyReader(operations=_switch(integration_ids=[INTEGRATION])),
    )
    with caplog.at_level("WARNING", logger="app.application.execution.policy_evaluation"):
        reason = await service.kill_switch_reason(
            tool_name="list_issues", integration_ids=(INTEGRATION,), run_id=context.run.run_id
        )
    assert reason == "KILL_SWITCH"
    lines = [r.getMessage() for r in caplog.records if "kill switch denied" in r.getMessage()]
    expected = (
        f"kill switch denied run_id={context.run.run_id} tool=list_issues "
        f"integrations={INTEGRATION} matched=integration_ids"
    )
    assert lines == [expected]
