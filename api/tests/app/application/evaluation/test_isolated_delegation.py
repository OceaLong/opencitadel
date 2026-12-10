"""Decision 13: isolated evaluation catalogs offer ``agent_delegate`` into isolated children only."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.application.execution.agent_tool_catalog import AgentToolCatalog
from app.application.execution.tool_catalog import CatalogSnapshot, ToolDefinition
from app.domain.execution.tool_contract import ToolContractChanged
from app.domain.services.tools.delegate_tool import DELEGATE_TOOL_NAME
from tests.app.application.execution.test_delegation_activity import _context

EVALUATION = {"_execution_usage": {"purpose": "evaluation_subject"}}


def _definition():
    return ToolDefinition(
        name=DELEGATE_TOOL_NAME,
        tool_schema={"type": "function"},
        requires_approval=True,
        risk_summary="r",
    )


def _catalog(*, replay=False):
    isolated = SimpleNamespace(
        active=AsyncMock(return_value=True),
        definitions=AsyncMock(
            return_value=CatalogSnapshot(
                definitions=(
                    ToolDefinition(
                        name="lookup",
                        tool_schema={"type": "function"},
                        requires_approval=False,
                        risk_summary="r",
                    ),
                ),
                fingerprint="isolated",
            )
        ),
        delegate_definition=AsyncMock(return_value=_definition()),
        authorize_delegation=AsyncMock(return_value=None),
    )
    catalog = object.__new__(AgentToolCatalog)
    catalog._isolated = isolated
    catalog._replay = SimpleNamespace(active=AsyncMock(return_value=replay))
    catalog._verify_kill_switch = AsyncMock(return_value=None)
    catalog._build = AsyncMock(side_effect=AssertionError("ordinary catalog discovered"))
    return catalog, isolated


def _names(snapshot):
    return [definition.name for definition in snapshot.definitions]


@pytest.mark.asyncio
async def test_isolated_catalog_offers_delegate_under_the_live_pin_and_depth_rules():
    catalog, _ = _catalog()
    context = _context()
    assert _names(await catalog.definitions(EVALUATION, context)) == ["lookup", DELEGATE_TOOL_NAME]
    # At max depth (1 by default) a child is never offered the tool.
    child = {**EVALUATION, "_delegation": {"depth": 1, "tool_allowlist": [DELEGATE_TOOL_NAME]}}
    assert _names(await catalog.definitions(child, context)) == ["lookup"]
    # A child below max depth keeps it only when its allow-list names it.
    deep = _context(max_depth=2)
    allowed = {**EVALUATION, "_delegation": {"depth": 1, "tool_allowlist": [DELEGATE_TOOL_NAME]}}
    narrowed = {**EVALUATION, "_delegation": {"depth": 1, "tool_allowlist": ["lookup"]}}
    assert DELEGATE_TOOL_NAME in _names(await catalog.definitions(allowed, deep))
    assert DELEGATE_TOOL_NAME not in _names(await catalog.definitions(narrowed, deep))
    catalog._build.assert_not_called()


@pytest.mark.asyncio
async def test_isolated_delegation_gate_runs_the_environment_check_without_a_send():
    catalog, isolated = _catalog()
    context = _context()
    invocation, contract = SimpleNamespace(tool_name=DELEGATE_TOOL_NAME), object()
    await catalog.authorize_delegation(
        EVALUATION,
        context,
        name=DELEGATE_TOOL_NAME,
        arguments={"brief": "b"},
        invocation=invocation,
        contract=contract,
        policy_decision=None,
    )
    catalog._verify_kill_switch.assert_awaited_once()
    isolated.authorize_delegation.assert_awaited_once_with(
        context, arguments={"brief": "b"}, invocation=invocation, contract=contract
    )
    catalog._build.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"_execution_usage": {"purpose": "production"}}])
async def test_isolated_parent_without_evaluation_purpose_never_delegates(payload):
    catalog, isolated = _catalog()
    with pytest.raises(ToolContractChanged) as raised:
        await catalog.authorize_delegation(
            payload,
            _context(),
            name=DELEGATE_TOOL_NAME,
            arguments={"brief": "b"},
            invocation=SimpleNamespace(tool_name=DELEGATE_TOOL_NAME),
            contract=object(),
            policy_decision=None,
        )
    assert raised.value.reason == "delegation_unsupported"
    isolated.authorize_delegation.assert_not_awaited()


@pytest.mark.asyncio
async def test_replayed_parent_still_never_delegates():
    catalog, isolated = _catalog(replay=True)
    with pytest.raises(ToolContractChanged) as raised:
        await catalog.authorize_delegation(
            EVALUATION,
            _context(),
            name=DELEGATE_TOOL_NAME,
            arguments={"brief": "b"},
            invocation=SimpleNamespace(tool_name=DELEGATE_TOOL_NAME),
            contract=object(),
            policy_decision=None,
        )
    assert raised.value.reason == "delegation_unsupported"
    isolated.authorize_delegation.assert_not_awaited()


@pytest.mark.asyncio
async def test_admission_recheck_of_an_isolated_parent_uses_its_environment_authority():
    catalog, isolated = _catalog()
    context, uow = _context(), object()
    invocation = SimpleNamespace(tool_name=DELEGATE_TOOL_NAME, contract_digest=str(uuid4()))
    await catalog.delegation_admission_guard(uow, context=context, invocation=invocation)
    isolated.authorize_delegation.assert_awaited_once_with(
        context, arguments=None, invocation=invocation, contract=None, uow=uow
    )
    catalog._verify_kill_switch.assert_awaited_once()


def _environment_with(contracts):
    from app.application.evaluation.environment_runtime import EnvironmentRuntime
    from app.domain.models.scope import OwnerScope, Principal
    from app.domain.models.tool_policy import CONSERVATIVE_TOOL_POLICY

    runtime = EnvironmentRuntime(None, None, None)
    policy = CONSERVATIVE_TOOL_POLICY.model_dump(mode="json")
    admission = {
        "config_fingerprint": "f" * 64,
        "contracts": [
            {"name": name, "pack": "fixture", "schema": {"type": "function"}, "policy": policy}
            for name in contracts
        ],
    }
    lease = SimpleNamespace(id=uuid4(), environment_version=uuid4(), generation=1)
    adapter = SimpleNamespace(revision="1")
    target = SimpleNamespace(contracts=())
    runtime.access = AsyncMock(
        return_value=(
            adapter,
            lease,
            (target,),
            (),
            admission,
            OwnerScope.personal("user-1"),
            Principal(user_id="user-1"),
        )
    )
    return runtime


@pytest.mark.asyncio
async def test_environment_tool_named_agent_delegate_is_never_listed_or_sent():
    runtime = _environment_with(["lookup", DELEGATE_TOOL_NAME])
    snapshot = await runtime.definitions(SimpleNamespace())
    assert [d.name for d in snapshot.definitions] == ["lookup"]
    kernel = await runtime.delegate_definition(SimpleNamespace())
    # The delegate contract comes from the kernel descriptor, not the environment.
    assert kernel.contract.pack == "delegate"
    with pytest.raises(ToolContractChanged) as raised:
        await runtime.invoke(
            SimpleNamespace(),
            name=DELEGATE_TOOL_NAME,
            arguments={"brief": "b"},
            invocation=object(),
            contract=object(),
        )
    assert raised.value.reason == "delegation_not_an_environment_tool"
    runtime.access.assert_awaited()
