"""Phase-4 Task 6: run-frozen policy evaluation, two-point consistency, PolicyEvaluated."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest

from app.application.execution.activities.model_call import _normalize_tool_calls
from app.application.execution.activities.tool_call import ToolCallActivityHandler
from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.agent_tool_catalog import AgentToolCatalog, _BuiltCatalog
from app.application.execution.decisions.tool_intent import (
    approval_gate,
    parse_tool_call,
    tool_call_input_payload,
)
from app.application.execution.invocation_contracts import freeze_calls
from app.application.execution.policy_evaluation import PolicyEvaluationService
from app.domain.evaluation.configuration import digest as content_digest
from app.domain.execution.activity import ActivityContext, ActivityRequest
from app.domain.execution.family import RunFamily
from app.domain.execution.run import InvalidRunTransitionError, RunAggregate, RunStatus
from app.domain.execution.tool_contract import (
    RecordedContract,
    ToolApprovalSubject,
    execution_contract,
)
from app.domain.models.scope import OwnerScope, Principal
from app.domain.models.tool_policy import ToolExecutionPolicy
from app.domain.models.tool_result import ToolResult
from app.domain.runtime_policy import (
    CEDAR_SCHEMA_DIGEST,
    CedarPolicyRevision,
    ExecutionPolicy,
    GovernanceExecutionPolicy,
    RuntimePolicyUnavailableError,
    cedar_revision_digest,
)
from app.domain.runtime_policy.snapshot import derive_run_policy_snapshot
from app.domain.services.policy.baseline import TEMPLATE_POLICY_TEXT, effective_policy_text
from app.domain.services.policy.model import RiskTier
from app.domain.services.tools.base import BaseTool, tool
from app.domain.services.tools.knowledge_base_tools import KnowledgeBaseTool
from app.domain.services.tools.shell import ShellTool
from tests.app.domain.execution.test_universal_run import (
    command,
    decide_and_replay,
)
from tests.app.domain.services.policy.test_baseline_equivalence import platform_tool_policies
from tests.app.execution_test_support import run_execution_context_for
from tests.app.runtime_policy_cedar_support import cedar_service

NOW = datetime(2026, 11, 30, tzinfo=UTC)

KB_POLICY = KnowledgeBaseTool.kb_search._tool_policy
SHELL_POLICY = ShellTool.shell_execute._tool_policy

# Workspace text only: at runtime it is appended to the built-in baseline.
WORKSPACE_TEXT = """
@id("ws.kb_search.auto")
permit(principal, action, resource)
when { context.stage == "auto" && context.tool.name == "kb_search" };
@id("ws.shell.rm_rf")
forbid(principal, action, resource)
when { context.tool.name == "shell_execute"
    && context.args_view has path_prefix && context.args_view.path_prefix like "*rm -rf*" };
"""


class _Storage:
    def __init__(self):
        self.data = {}

    async def put_bytes(self, key, value):
        self.data[key] = value

    async def get_bytes(self, key):
        return self.data[key]


class _Revisions:
    def __init__(self, *texts: str):
        self.revisions = {}
        for text in texts:
            self.add(text)
        self.reads = 0

    def add(self, text: str) -> str:
        digest = cedar_revision_digest(text)
        self.revisions[digest] = CedarPolicyRevision(
            id=UUID(int=len(self.revisions) + 1),
            sequence=len(self.revisions) + 1,
            schema_version=1,
            digest=digest,
            text=text,
            schema_digest=CEDAR_SCHEMA_DIGEST,
            created_by="admin",
            note="test",
            created_at=NOW,
        )
        return digest

    async def get_cedar(self, digest: str) -> CedarPolicyRevision:
        self.reads += 1
        if digest not in self.revisions:
            raise RuntimePolicyUnavailableError("Cedar policy revision is missing")
        return self.revisions[digest]


def _pack(name: str, policy: ToolExecutionPolicy, parameters: dict, required: list[str]):
    class _Pack(BaseTool):
        def __init__(self):
            super().__init__()
            self.sends = []

        @tool(
            name=name,
            description=name,
            parameters=parameters,
            required=required,
            policy=policy,
        )
        async def call(self, **arguments):
            self.sends.append(arguments)
            return ToolResult(success=True, data="ok")

    _Pack.name = name
    return _Pack()


def _kb_pack():
    return _pack("kb_search", KB_POLICY, {"query": {"type": "string"}}, ["query"])


def _shell_pack():
    # ``path_prefix`` is the policy-visible view of the command (args_view slot).
    return _pack(
        "shell_execute",
        SHELL_POLICY,
        {"path_prefix": {"type": "string", "x-policy-visible": True}},
        ["path_prefix"],
    )


def _legacy_run(run):
    """The same Run context as admitted before policy evaluation (no persisted marker)."""
    from app.domain.runtime_policy import policy_digest
    from app.domain.runtime_policy.snapshot import _digest_material

    snapshot = run.policy_snapshot
    common = snapshot.common.model_copy(update={"policy_governed": False})
    legacy = snapshot.model_copy(
        update={
            "common": common,
            "snapshot_digest": policy_digest(
                1,
                _digest_material(
                    execution_revision_id=snapshot.execution_revision_id,
                    execution_policy_digest=snapshot.execution_policy_digest,
                    family=snapshot.family,
                    common=common,
                    family_policy=snapshot.family_policy,
                ),
            ),
        }
    )
    return type(run).model_validate({**run.model_dump(), "policy_snapshot": legacy})


def _context(
    cedar_digest: str | None, *, tiers: str = "baseline", legacy: bool = False
) -> ActivityContext:
    policy = ExecutionPolicy(
        governance=GovernanceExecutionPolicy(tiers=tiers, cedar_revision_digest=cedar_digest)
    )
    run = run_execution_context_for("agent", policy=policy)
    if legacy:
        run = _legacy_run(run)
    return ActivityContext(
        worker_id="worker",
        claim_generation=1,
        idempotency_key="claim",
        owner_user_id="user-1",
        team_id=None,
        run=run,
    )


async def _governed(
    pack,
    arguments,
    *,
    revisions: _Revisions,
    cedar_digest: str | None,
    evaluator: bool = True,
    legacy: bool = False,
):
    context = _context(cedar_digest, legacy=legacy)
    authority = {
        "scope": context.run.owner_scope.model_dump(mode="json"),
        "authorization_epoch": "a" * 64,
    }
    uow = SimpleNamespace(
        execution_usage=SimpleNamespace(
            invocation_authority=AsyncMock(return_value=authority), authorize_tool=AsyncMock()
        ),
        evaluation_recording=SimpleNamespace(connector_binding=AsyncMock()),
        commit=AsyncMock(),
    )

    @asynccontextmanager
    async def factory():
        yield uow

    catalog = object.__new__(AgentToolCatalog)
    catalog._uow_factory = factory
    catalog._contract_capture = None
    catalog._replay = None
    catalog._isolated = None
    catalog._policy_evaluation = PolicyEvaluationService(cedar_revisions=revisions)
    catalog._build = AsyncMock(return_value=_BuiltCatalog(packs=[pack], fingerprint="fp"))
    snapshot = await catalog.definitions({}, context)
    if not evaluator:
        # A contract-bound snapshot from a catalog that bound no evaluator.
        snapshot = snapshot.model_copy(update={"policy": None})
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
    calls = _normalize_tool_calls(
        [{"id": "call-1", "function": {"name": snapshot.tool_names[0], "arguments": arguments}}],
        snapshot.definitions,
    )
    await freeze_calls(objects, model_request, snapshot, calls)
    return SimpleNamespace(
        context=context, catalog=catalog, objects=objects, model=model_request, call=calls[0]
    )


def _tool_request(setup, input_payload: dict) -> ActivityRequest:
    return setup.model.model_copy(
        update={
            "activity_id": UUID(int=102),
            "activity_type": "tool.call",
            "input_payload": input_payload,
        }
    )


def _plan(setup):
    """Planner view: the gate and tool.call payload for the frozen call."""
    call = parse_tool_call(setup.call)
    assert call is not None
    gate = approval_gate(setup_state(), call, tool_key="tool:0:0:call-1", activity_id=UUID(int=102))
    payload = tool_call_input_payload(
        round_index=0,
        call=call,
        arguments=gate.arguments,
        catalog_fingerprint="fp",
        approval_feedback=gate.approval_feedback,
        subject=gate.subject,
    )
    return call, gate, payload


def setup_state():
    events: list = []
    decide_and_replay(
        RunAggregate(),
        events,
        command(
            "CreateRun",
            0,
            {
                "family": "agent",
                "source_entity_type": "session",
                "source_entity_id": "session-1",
                "parent_run_id": None,
                "semantic_payload": {},
            },
        ),
    )
    state = decide_and_replay(RunAggregate(), events, command("StartRun", 1))
    assert state.status == RunStatus.RUNNING
    return state


def _request_activity(state, call, payload) -> object:
    envelope = command(
        "RequestActivity",
        state.stream_version,
        {
            "activity_id": str(UUID(int=102)),
            "activity_type": "tool.call",
            "timeout_at": (NOW + timedelta(minutes=5)).isoformat(),
            "input_ref": None,
            "input_digest": "a" * 64,
            "input_payload": payload,
            "public_data": {},
            "parent_activity_id": None,
            "invocation_id": str(call.subject.invocation_id),
            "subject_digest": call.subject.digest,
        },
    ).model_copy(update={"command_schema_version": 5})
    return RunAggregate().decide(state, envelope)


@pytest.mark.asyncio
async def test_workspace_permit_kb_search_is_t0_and_executes_without_approval():
    revisions = _Revisions(WORKSPACE_TEXT)
    digest = cedar_revision_digest(WORKSPACE_TEXT)
    pack = _kb_pack()
    setup = await _governed(pack, {"query": "q"}, revisions=revisions, cedar_digest=digest)
    decision = setup.call["policy_decision"]
    assert (decision["outcome"], decision["tier"]) == ("allow", "T0")
    # The reported revision addresses the composed (baseline + workspace) set.
    assert decision["policy_revision_digest"] == _effective_digest(WORKSPACE_TEXT)
    assert digest != _effective_digest(WORKSPACE_TEXT)
    assert "ws.kb_search.auto" in decision["matched_policy_ids"]

    call, gate, payload = _plan(setup)
    assert call.requires_approval is False
    assert gate.request is None
    decided = _request_activity(setup_state(), call, payload)
    assert [e.event_type for e in decided.events] == ["PolicyEvaluated", "ActivityRequested"]

    outcome = await ToolCallActivityHandler(objects=setup.objects, tools=setup.catalog).execute(
        _tool_request(setup, payload), setup.context
    )
    assert outcome.status == "succeeded"
    assert pack.sends == [{"query": "q"}]


@pytest.mark.asyncio
async def test_workspace_forbid_shell_rm_rf_is_t3_denied_without_approval():
    revisions = _Revisions(WORKSPACE_TEXT)
    digest = cedar_revision_digest(WORKSPACE_TEXT)
    pack = _shell_pack()
    setup = await _governed(
        pack, {"path_prefix": "rm -rf /"}, revisions=revisions, cedar_digest=digest
    )
    decision = setup.call["policy_decision"]
    assert (decision["outcome"], decision["tier"], decision["reason"]) == (
        "deny",
        "T3",
        "POLICY_DENIED",
    )
    assert decision["matched_policy_ids"] == ["ws.shell.rm_rf"]

    call, gate, payload = _plan(setup)
    # Expected: no ApprovalRequested -- the denied call goes straight to tool.call.
    assert call.requires_approval is False
    assert gate.request is None
    decided = _request_activity(setup_state(), call, payload)
    assert "ApprovalRequested" not in [e.event_type for e in decided.events]

    outcome = await ToolCallActivityHandler(objects=setup.objects, tools=setup.catalog).execute(
        _tool_request(setup, payload), setup.context
    )
    assert outcome.status == "succeeded"
    assert outcome.public_data["status"] == "failed"
    assert '"failure_kind": "policy_denied"' in outcome.public_data["content"]
    assert "POLICY_DENIED" in outcome.public_data["content"]
    assert pack.sends == []


@pytest.mark.asyncio
async def test_baseline_shell_still_requires_single_approval():
    setup = await _governed(
        _shell_pack(), {"path_prefix": "ls"}, revisions=_Revisions(), cedar_digest=None
    )
    call, gate, _ = _plan(setup)
    assert setup.call["policy_decision"]["tier"] == "T1"
    assert call.requires_approval is True
    assert gate.request is not None
    assert gate.request.command_type == "RequestApproval"
    assert gate.request.payload["tier"] == "T1"


@pytest.mark.asyncio
async def test_run_uses_frozen_revision_after_new_publish_new_run_uses_new():
    service, repository, _, _ = cedar_service()
    before = repository.active_execution
    first = await service.publish_cedar(
        text=WORKSPACE_TEXT,
        note="v1",
        actor_user_id="admin-1",
        expected_head_version=before.head.version,
        expected_active_revision_id=before.revision.id,
    )
    admitted = derive_run_policy_snapshot(first, RunFamily.AGENT)
    # v2 turns the workspace kb_search rule from an auto permit into an auto forbid.
    tightened = WORKSPACE_TEXT.replace(
        '@id("ws.kb_search.auto")\npermit', '@id("ws.kb_search.auto")\nforbid'
    )
    assert tightened != WORKSPACE_TEXT
    second = await service.publish_cedar(
        text=tightened,
        note="v2",
        actor_user_id="admin-1",
        expected_head_version=first.head.version,
        expected_active_revision_id=first.revision.id,
    )
    fresh = derive_run_policy_snapshot(second, RunFamily.AGENT)
    evaluation = PolicyEvaluationService(cedar_revisions=service)

    old_set = await evaluation.compiled_for(admitted)
    new_set = await evaluation.compiled_for(fresh)
    assert admitted.common.governance.cedar_revision_digest == cedar_revision_digest(WORKSPACE_TEXT)
    assert old_set.revision_digest == _effective_digest(WORKSPACE_TEXT)
    assert new_set.revision_digest == _effective_digest(tightened)
    assert "ws.kb_search.auto" in old_set.policy_ids

    # The already-admitted Run keeps evaluating kb_search as T0 after the publish.
    revisions = _Revisions(WORKSPACE_TEXT, tightened)
    old_run = await _governed(
        _kb_pack(),
        {"query": "q"},
        revisions=revisions,
        cedar_digest=admitted.common.governance.cedar_revision_digest,
    )
    new_run = await _governed(
        _kb_pack(),
        {"query": "q"},
        revisions=revisions,
        cedar_digest=fresh.common.governance.cedar_revision_digest,
    )
    assert old_run.call["policy_decision"]["tier"] == "T0"
    assert new_run.call["policy_decision"]["tier"] == "T1"


@pytest.mark.asyncio
async def test_missing_cedar_revision_fails_closed_never_baseline_allow():
    missing = "sha256:" + "e" * 64
    pack = _kb_pack()
    setup = await _governed(pack, {"query": "q"}, revisions=_Revisions(), cedar_digest=missing)
    decision = setup.call["policy_decision"]
    # Baseline would make read-only kb_search T0/allow; a missing revision denies.
    assert (decision["outcome"], decision["tier"], decision["reason"]) == (
        "deny",
        "T3",
        "POLICY_UNAVAILABLE",
    )
    _, _, payload = _plan(setup)
    outcome = await ToolCallActivityHandler(objects=setup.objects, tools=setup.catalog).execute(
        _tool_request(setup, payload), setup.context
    )
    assert "POLICY_UNAVAILABLE" in outcome.public_data["content"]
    assert pack.sends == []


@pytest.mark.asyncio
async def test_second_evaluation_mismatch_raises_policy_drift():
    revisions = _Revisions(WORKSPACE_TEXT)
    digest = cedar_revision_digest(WORKSPACE_TEXT)
    pack = _kb_pack()
    setup = await _governed(pack, {"query": "q"}, revisions=revisions, cedar_digest=digest)
    _, _, payload = _plan(setup)
    # Tamper with the frozen verdict: the send-time evaluation disagrees.
    drifted = {
        **payload,
        "policy_decision": {**payload["policy_decision"], "policy_input_digest": "sha256:x"},
    }
    outcome = await ToolCallActivityHandler(objects=setup.objects, tools=setup.catalog).execute(
        _tool_request(setup, drifted), setup.context
    )
    assert outcome.status == "failed"
    assert outcome.failure_code == "POLICY_DRIFT"
    assert outcome.public_data["contract_drift"]["reason"] == "policy_drift"
    assert pack.sends == []


def test_policy_evaluated_event_precedes_request_approval_and_payload_v3_has_tier():
    state = setup_state()
    subject = subject_for(state)
    payload = {
        "approval_id": str(UUID(int=900)),
        "subject_activity_id": str(UUID(int=901)),
        "approval_kind": "tool_effect",
        "risk_summary": "write",
        "subject_label": "write_file",
        "subject": subject.model_dump(mode="json"),
        "subject_digest": subject.digest,
        "tier": "T2",
        "policy_revision_digest": "sha256:" + "1" * 64,
        "policy_input_digest": "sha256:" + "2" * 64,
        "preview_digest": None,
        "matched_policy_ids": ["template.t2.irreversible"],
    }
    envelope = command("RequestApproval", state.stream_version, payload).model_copy(
        update={"command_schema_version": 3}
    )
    decision = RunAggregate().decide(state, envelope)
    assert [e.event_type for e in decision.events] == ["PolicyEvaluated", "ApprovalRequested"]
    evaluated, requested = decision.events
    assert evaluated.public_payload["invocation_id"] == str(subject.invocation_id)
    assert evaluated.public_payload["tier"] == "T2"
    assert requested.event_schema_version == 3
    assert requested.public_payload["tier"] == "T2"
    assert requested.public_payload["matched_policy_ids"] == ["template.t2.irreversible"]

    # T3 never requests approval.
    denied = envelope.model_copy(update={"payload": {**payload, "tier": "T3"}})
    with pytest.raises(InvalidRunTransitionError):
        RunAggregate().decide(state, denied)


def test_round_batch_items_carry_their_own_tier_and_t3_sibling_does_not_block():
    state = setup_state()
    gated = subject_for(state, call_id="gated")
    denied = subject_for(state, call_id="denied")

    def call(index, subject, *, requires_approval, dispatch_now, decision=None):
        return {
            "activity_id": str(UUID(int=600 + index)),
            "invocation_id": str(subject.invocation_id),
            "subject_digest": subject.digest,
            "activity_type": "tool.call",
            "timeout_at": (NOW + timedelta(minutes=5)).isoformat(),
            "input_digest": "a" * 64,
            "input_payload": {
                "subject": subject.model_dump(mode="json"),
                **({"policy_decision": decision} if decision else {}),
            },
            "requires_approval": requires_approval,
            "dispatch_now": dispatch_now,
        }

    deny = {
        "outcome": "deny",
        "tier": "T3",
        "reason": "POLICY_DENIED",
        "matched_policy_ids": ["ws.shell.rm_rf"],
        "policy_revision_digest": "sha256:" + "1" * 64,
        "policy_input_digest": "sha256:" + "3" * 64,
        "self_approval_permitted": False,
    }
    payload = {
        "round_index": 0,
        "originating_activity_id": str(UUID(int=101)),
        "calls": [
            call(0, gated, requires_approval=True, dispatch_now=False),
            call(1, denied, requires_approval=False, dispatch_now=True, decision=deny),
        ],
        "approvals": [
            {
                "approval_id": str(UUID(int=700)),
                "subject_activity_id": str(UUID(int=600)),
                "approval_kind": "tool_effect",
                "risk_summary": "write",
                "subject_label": "write_file",
                "subject": gated.model_dump(mode="json"),
                "subject_digest": gated.digest,
                "tier": "T1",
                "policy_revision_digest": "sha256:" + "1" * 64,
                "policy_input_digest": "sha256:" + "2" * 64,
                "preview_digest": None,
                "matched_policy_ids": ["baseline.single.all"],
            }
        ],
    }
    envelope = command("DeclareRoundBatch", state.stream_version, payload).model_copy(
        update={"command_schema_version": 2}
    )
    decision = RunAggregate().decide(state, envelope)
    types = [e.event_type for e in decision.events]
    assert types == [
        "RoundBatchDeclared",
        "PolicyEvaluated",
        "ActivityRequested",
        "PolicyEvaluated",
        "ApprovalBatchRequested",
    ]
    assert decision.events[1].public_payload["tier"] == "T3"
    assert decision.events[3].public_payload["tier"] == "T1"
    batch = decision.events[4]
    assert batch.event_schema_version == 2
    assert batch.public_payload["subjects"][0]["tier"] == "T1"


def test_effect_contract_capability_reaches_context_tool_capability():
    """Template T0 needs read_only + native_safe; the descriptor capability says 'read'."""
    service = PolicyEvaluationService(cedar_revisions=_Revisions())
    context = _context(None, tiers="template")
    contract = _contract("kb_search", KB_POLICY)
    request = service.tool_request(
        subject=None,  # type: ignore[arg-type]
        contract=contract,
        arguments={"query": "q"},
        context=context,
    )
    assert request.action.capability == "native_safe"
    assert str(KB_POLICY.capability) != "native_safe"


@pytest.mark.asyncio
async def test_template_read_only_native_safe_tool_is_t0_not_t2():
    service = PolicyEvaluationService(cedar_revisions=_Revisions())
    context = _context(None, tiers="template")
    decision = await service.evaluate_tool(
        subject=None,  # type: ignore[arg-type]
        contract=_contract("kb_search", KB_POLICY),
        arguments={"query": "q"},
        context=context,
    )
    assert decision.tier == RiskTier.T0
    assert decision.policy_revision_digest == cedar_revision_digest(TEMPLATE_POLICY_TEXT)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["personal", "team"])
async def test_runtime_baseline_equals_requires_approval_for_every_platform_tool(scope):
    """P4-A01 over the real runtime request builder (contract -> PolicyRequest)."""
    service = PolicyEvaluationService(cedar_revisions=_Revisions())
    context = _context(None)
    if scope == "team":
        context = context.model_copy(
            update={
                "owner_user_id": None,
                "team_id": "team-1",
                "run": run_execution_context_for("agent", owner_user_id=None, team_id="team-1"),
            }
        )
    entries = platform_tool_policies()
    assert len(entries) >= 30
    for name, pack, policy in entries:
        contract = _contract(
            name.replace(":", "_"), policy, pack=pack if pack in {"mcp", "a2a"} else "native"
        )
        decision = await service.evaluate_tool(
            subject=None,  # type: ignore[arg-type]
            contract=contract,
            arguments={},
            context=context,
        )
        expected = RiskTier.T1 if policy.requires_approval() else RiskTier.T0
        assert decision.tier == expected, name


@pytest.mark.asyncio
async def test_compiled_sets_are_cached_per_revision_digest():
    revisions = _Revisions(WORKSPACE_TEXT)
    digest = cedar_revision_digest(WORKSPACE_TEXT)
    service = PolicyEvaluationService(cedar_revisions=revisions)
    snapshot = _context(digest).run.policy_snapshot
    first = await service.compiled_for(snapshot)
    second = await service.compiled_for(snapshot)
    assert first is second
    assert revisions.reads == 1


def _effective_digest(workspace_text, *, tiers="baseline", family="tool") -> str:
    return cedar_revision_digest(
        effective_policy_text(tiers=tiers, family=family, workspace_text=workspace_text)
    )


def _contract(name: str, policy: ToolExecutionPolicy, *, pack: str = "native") -> RecordedContract:
    return execution_contract(
        RecordedContract(
            name=name,
            pack=pack,
            schema_body={
                "type": "function",
                "function": {
                    "name": name,
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            policy=policy,
            binding_revision="b",
            authority_revision="a",
        )
    )


def subject_for(state, call_id: str = "call-1") -> ToolApprovalSubject:
    return ToolApprovalSubject(
        invocation_id=uuid5(NAMESPACE_URL, f"invocation:{call_id}"),
        originating_activity_id=UUID(int=101),
        tool_call_id=call_id,
        tool_name="write_file",
        contract_ref=f"execution/inputs/{state.run_id}/contract",
        contract_object_digest="c" * 64,
        contract_digest="d" * 64,
        arguments_digest=content_digest({"call": call_id}),
        target_digest="e" * 64,
        scope_digest="f" * 64,
        authorization_epoch="a" * 64,
    )


def _remediation(action: str):
    from app.domain.models.patrol import PatrolRemediation

    return PatrolRemediation(
        pack_id="pack",
        run_id=str(UUID(int=5)),
        finding_id="f",
        check_result_id="c",
        fingerprint="fp",
        action=action,
        target_namespace="prod",
        target_workload="api",
        params_hash="h",
        idempotency_key="k",
        created_by="system",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tiers", "action", "expected"),
    [
        ("baseline", "restart_workload", RiskTier.T1),
        ("baseline", "rollback_workload", RiskTier.T1),
        ("template", "restart_workload", RiskTier.T1),
        ("template", "rollback_workload", RiskTier.T2),
    ],
)
async def test_remediation_tiers_follow_frozen_governance(tiers, action, expected):
    service = PolicyEvaluationService(cedar_revisions=_Revisions())
    snapshot = _context(None, tiers=tiers).run.policy_snapshot
    decision = await service.evaluate_remediation(
        remediation=_remediation(action),
        snapshot=snapshot,
        finding_level="critical",
        execution_run_id=None,
        scope=OwnerScope.team("system", "team-1"),
        requester_user_id="system",
    )
    assert decision.tier == expected


def test_template_manual_only_rule_is_tool_scoped_and_irreversible_rule_is_separate():
    from app.domain.services.policy.engine import CedarPolicyEngine, compile_policies
    from app.domain.services.policy.model import decide
    from app.domain.services.policy.schema import CEDAR_SCHEMA_TEXT

    compiled = compile_policies(
        TEMPLATE_POLICY_TEXT, revision_digest="sha256:t", schema_text=CEDAR_SCHEMA_TEXT
    )
    assert {"template.t2.manual_only_external_write", "template.t2.irreversible"} <= set(
        compiled.policy_ids
    )
    # A remediation carrying external_write/manual_only must not hit the tool-only rule.
    assert decide(CedarPolicyEngine(), compiled, _remediation_request()).tier == RiskTier.T1


def _remediation_request():
    from app.domain.services.policy.model import (
        PolicyAction,
        PolicyContext,
        PolicyPrincipal,
        PolicyRequest,
        PolicyTarget,
    )

    return PolicyRequest(
        principal=PolicyPrincipal(
            run_id=UUID(int=5),
            requester_user_id="system",
            team_id=None,
            scope_type="team",
            purpose="remediation",
            definition_pin_digest="sha256:" + "0" * 64,
            depth=0,
        ),
        action=PolicyAction(
            name="restart",
            family="remediation",
            effect="external_write",
            capability="manual_only",
            idempotency="idempotent_key",
            approval="always",
            approval_kind="tool_effect",
            exposure_tier="core",
            integration_kind="actuator",
        ),
        target=PolicyTarget(
            target_digest="sha256:" + "9" * 64,
            kind="Deployment",
            host=None,
            path_prefix=None,
            kb_version_id=None,
            integration_id=None,
        ),
        context=PolicyContext(
            args={},
            now=NOW,
            remaining_budget=None,
            is_child_run=False,
            batch_size=1,
            suspicion_score=None,
        ),
    )


# --- Composition: built-in tiers text + appended workspace text ---------------


def _decide_template(workspace_text: str | None, *, effect: str, capability: str):
    from app.domain.services.policy.engine import CedarPolicyEngine
    from app.domain.services.policy.model import decide

    service = PolicyEvaluationService(cedar_revisions=_Revisions())
    compiled = service.compile_effective(
        tiers="template", family="tool", workspace_text=workspace_text
    )
    request = _remediation_request()
    action = request.action.model_copy(
        update={
            "name": "drop_table",
            "family": "tool",
            "effect": effect,
            "capability": capability,
            "integration_kind": "native",
        }
    )
    return decide(CedarPolicyEngine(), compiled, request.model_copy(update={"action": action}))


def test_workspace_forbid_adds_to_the_builtin_policies():
    forbid = """
@id("ws.no_drop")
forbid(principal, action, resource) when { context.tool.name == "drop_table" };
"""
    base = _decide_template(None, effect="workspace_write", capability="native_safe")
    added = _decide_template(forbid, effect="workspace_write", capability="native_safe")
    assert base.tier == RiskTier.T1
    assert (added.outcome, added.tier, added.matched_policy_ids) == (
        "deny",
        RiskTier.T3,
        ("ws.no_drop",),
    )


def test_workspace_text_cannot_remove_a_builtin_forbid():
    # The template forbids every non-invoke stage for irreversible effects (T2).
    permit_all = """
@id("ws.allow_everything")
permit(principal, action, resource);
"""
    decision = _decide_template(permit_all, effect="irreversible", capability="native_safe")
    assert decision.tier == RiskTier.T2
    assert decision.outcome == "require_approval"


@pytest.mark.asyncio
async def test_simulate_and_runtime_decide_the_same_for_the_same_request():
    from app.application.services.policy_simulation_service import (
        PolicySimulationService,
        SimulateSubject,
    )

    service, repository, _, _ = cedar_service()
    before = repository.active_execution
    active = await service.publish_cedar(
        text=WORKSPACE_TEXT,
        note="ws",
        actor_user_id="admin-1",
        expected_head_version=before.head.version,
        expected_active_revision_id=before.revision.id,
    )
    snapshot = derive_run_policy_snapshot(active, RunFamily.AGENT)
    runtime_service = PolicyEvaluationService(cedar_revisions=service)
    contract = _contract("shell_execute", SHELL_POLICY)
    context = _context(snapshot.common.governance.cedar_revision_digest)
    request = runtime_service.tool_request(
        subject=None,  # type: ignore[arg-type]
        contract=contract,
        arguments={},
        context=context,
    )
    runtime = await runtime_service.evaluate_tool(
        subject=None,  # type: ignore[arg-type]
        contract=contract,
        arguments={},
        context=context,
    )
    simulated = await PolicySimulationService(runtime_policy=service).simulate(
        subject=SimulateSubject(action=request.action, scope_type="personal"),
        actor=Principal(user_id="admin-1"),
    )
    assert (simulated.outcome, simulated.tier, simulated.policy_revision_digest) == (
        runtime.outcome,
        runtime.tier,
        runtime.policy_revision_digest,
    )
    assert simulated.matched_policy_ids == runtime.matched_policy_ids
    assert runtime.policy_revision_digest == _effective_digest(WORKSPACE_TEXT)


@pytest.mark.asyncio
async def test_colliding_builtin_id_is_rejected_at_publish():
    from app.domain.runtime_policy import CedarPolicyInvalidError

    service, repository, _, _ = cedar_service()
    before = repository.active_execution
    with pytest.raises(CedarPolicyInvalidError) as raised:
        await service.publish_cedar(
            text='@id("template.t2.irreversible")\npermit(principal, action, resource);\n',
            note="collide",
            actor_user_id="admin-1",
            expected_head_version=before.head.version,
            expected_active_revision_id=before.revision.id,
        )
    assert raised.value.data["errors"] == [
        "policy @id `template.t2.irreversible` collides with a built-in policy @id"
    ]
    assert repository.writes == 0


def test_builtin_policy_ids_match_the_compiled_builtin_texts():
    from app.domain.services.policy.baseline import (
        BASELINE_POLICY_TEXT,
        BUILTIN_POLICY_IDS,
        REMEDIATION_BASELINE_POLICY_TEXT,
    )
    from app.domain.services.policy.engine import compile_policies
    from app.domain.services.policy.schema import CEDAR_SCHEMA_TEXT

    compiled = set()
    for text in (BASELINE_POLICY_TEXT, REMEDIATION_BASELINE_POLICY_TEXT, TEMPLATE_POLICY_TEXT):
        compiled |= set(
            compile_policies(text, revision_digest="d", schema_text=CEDAR_SCHEMA_TEXT).policy_ids
        )
    assert compiled == BUILTIN_POLICY_IDS


# --- Fix round 2 -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_snapshot_without_evaluator_cannot_produce_an_ungoverned_call():
    pack = _kb_pack()
    setup = await _governed(
        pack, {"query": "q"}, revisions=_Revisions(), cedar_digest=None, evaluator=False
    )
    # Freeze fails closed: T3 / POLICY_UNAVAILABLE instead of the legacy gate.
    decision = setup.call["policy_decision"]
    assert (decision["outcome"], decision["tier"], decision["reason"]) == (
        "deny",
        "T3",
        "POLICY_UNAVAILABLE",
    )
    _, _, payload = _plan(setup)
    outcome = await ToolCallActivityHandler(objects=setup.objects, tools=setup.catalog).execute(
        _tool_request(setup, payload), setup.context
    )
    assert "POLICY_UNAVAILABLE" in outcome.public_data["content"]
    # An intent without its verdict in a governed Run is refused at send time.
    bare = {key: value for key, value in payload.items() if key != "policy_decision"}
    outcome = await ToolCallActivityHandler(objects=setup.objects, tools=setup.catalog).execute(
        _tool_request(setup, bare), setup.context
    )
    assert outcome.failure_code == "POLICY_DRIFT"
    assert pack.sends == []


@pytest.mark.asyncio
async def test_pre_upgrade_intent_keeps_the_legacy_gate():
    pack = _kb_pack()
    setup = await _governed(
        pack, {"query": "q"}, revisions=_Revisions(), cedar_digest=None, legacy=True
    )
    assert setup.context.run.policy_snapshot.common.policy_governed is False
    _, _, payload = _plan(setup)
    # Frozen before policy evaluation existed: no verdict on the intent.
    legacy = {key: value for key, value in payload.items() if key != "policy_decision"}
    outcome = await ToolCallActivityHandler(objects=setup.objects, tools=setup.catalog).execute(
        _tool_request(setup, legacy), setup.context
    )
    assert outcome.status == "succeeded"
    assert pack.sends == [{"query": "q"}]


@pytest.mark.asyncio
async def test_isolated_catalog_snapshots_are_bound_to_the_policy_evaluator():
    from app.application.execution.tool_catalog import CatalogSnapshot

    context = _context(None)
    isolated = SimpleNamespace(
        active=AsyncMock(return_value=True),
        definitions=AsyncMock(return_value=CatalogSnapshot(definitions=(), fingerprint="iso")),
    )
    catalog = object.__new__(AgentToolCatalog)
    catalog._replay = None
    catalog._isolated = isolated
    catalog._policy_evaluation = PolicyEvaluationService(cedar_revisions=_Revisions())
    snapshot = await catalog.definitions({}, context)
    assert snapshot.fingerprint == "iso"
    decision = await snapshot.policy(None, _contract("kb_search", KB_POLICY), {"query": "q"})
    assert decision.tier == RiskTier.T0


@pytest.mark.asyncio
async def test_publishing_a_new_revision_mid_run_causes_no_send_time_drift():
    revisions = _Revisions(WORKSPACE_TEXT)
    digest = cedar_revision_digest(WORKSPACE_TEXT)
    pack = _kb_pack()
    setup = await _governed(pack, {"query": "q"}, revisions=revisions, cedar_digest=digest)
    _, _, payload = _plan(setup)
    # A new revision is published after the call was frozen; the Run keeps its own.
    revisions.add(WORKSPACE_TEXT.replace("ws.kb_search.auto", "ws.kb_search.auto.v2"))
    outcome = await ToolCallActivityHandler(objects=setup.objects, tools=setup.catalog).execute(
        _tool_request(setup, payload), setup.context
    )
    assert outcome.status == "succeeded"
    assert pack.sends == [{"query": "q"}]


_ACTIVITY = UUID(int=901)
_APPROVAL = UUID(int=900)


def _approval_gated_request(state, subject, *, activity_id=_ACTIVITY):
    decision = {
        "outcome": "require_approval",
        "tier": "T1",
        "reason": None,
        "matched_policy_ids": ["baseline.single.all"],
        "policy_revision_digest": "sha256:" + "1" * 64,
        "policy_input_digest": "sha256:" + "2" * 64,
        "self_approval_permitted": False,
    }
    return command(
        "RequestActivity",
        state.stream_version,
        {
            "activity_id": str(activity_id),
            "activity_type": "tool.call",
            "timeout_at": (NOW + timedelta(minutes=5)).isoformat(),
            "input_ref": None,
            "input_digest": "a" * 64,
            "input_payload": {
                "subject": subject.model_dump(mode="json"),
                "policy_decision": decision,
            },
            "public_data": {},
            "parent_activity_id": None,
            "invocation_id": str(subject.invocation_id),
            "subject_digest": subject.digest,
        },
    ).model_copy(update={"command_schema_version": 5})


def _approval(state, subject, *, approval_id=_APPROVAL, with_subject=True):
    return command(
        "RequestApproval",
        state.stream_version,
        {
            "approval_id": str(approval_id),
            "subject_activity_id": str(UUID(int=901)),
            "approval_kind": "tool_effect" if with_subject else "clarification",
            "risk_summary": "write",
            "subject_label": "write_file",
            "subject": subject.model_dump(mode="json") if with_subject else None,
            "subject_digest": subject.digest if with_subject else None,
            "tier": "T1",
            "policy_revision_digest": "sha256:" + "1" * 64,
            "policy_input_digest": "sha256:" + "2" * 64,
            "preview_digest": None,
            "matched_policy_ids": ["baseline.single.all"],
        },
    ).model_copy(update={"command_schema_version": 3})


def _decide_approval(state, approval_id=_APPROVAL, *, digest=None):
    return command(
        "DecideApproval",
        state.stream_version,
        {
            "approval_id": str(approval_id),
            "decision": "approved",
            "actor_user_id": "user-2",
            "feedback": "",
            "expected_subject_digest": digest,
        },
    ).model_copy(update={"command_schema_version": 2})


def _run_events():
    events: list = []
    decide_and_replay(
        RunAggregate(),
        events,
        command(
            "CreateRun",
            0,
            {
                "family": "agent",
                "source_entity_type": "session",
                "source_entity_id": "session-1",
                "parent_run_id": None,
                "semantic_payload": {},
            },
        ),
    )
    decide_and_replay(RunAggregate(), events, command("StartRun", 1))
    return events


def test_require_approval_activity_without_approved_subject_is_rejected():
    state = setup_state()
    subject = subject_for(state)
    with pytest.raises(InvalidRunTransitionError, match="no approved subject"):
        RunAggregate().decide(state, _approval_gated_request(state, subject))


@pytest.mark.parametrize("with_subject", [True, False])
def test_require_approval_activity_with_approved_subject_is_accepted(with_subject):
    # with_subject=False: a clarification card (no digest until answered) that
    # addressed this Activity -- the pure-clarification tool.call path.
    from app.domain.execution.aggregate import replay
    from tests.app.domain.execution.test_universal_run import RUN_ID

    events = _run_events()
    state = replay(RunAggregate(), events, stream_id=str(RUN_ID)).state
    subject = subject_for(state)
    state = decide_and_replay(
        RunAggregate(), events, _approval(state, subject, with_subject=with_subject)
    )
    state = decide_and_replay(
        RunAggregate(),
        events,
        _decide_approval(state, digest=subject.digest if with_subject else None),
    )
    decision = RunAggregate().decide(state, _approval_gated_request(state, subject))
    assert "ActivityRequested" in [event.event_type for event in decision.events]


def test_policy_schema_upcasts_fill_empty_policy_fields():
    from app.domain.execution.registry import EventPayloads

    aggregate = RunAggregate()
    empty = {
        "tier": None,
        "policy_revision_digest": None,
        "policy_input_digest": None,
        "preview_digest": None,
    }
    approval_v2 = {
        "approval_id": str(UUID(int=1)),
        "subject_activity_id": str(UUID(int=2)),
        "approval_kind": "tool_effect",
        "risk_summary": "r",
        "subject_label": "l",
        "subject_digest": None,
        "public_preview": {},
    }
    version, upcast = aggregate.event_registry.upcast(
        "ApprovalRequested", 2, EventPayloads(public=approval_v2, internal={"subject": None})
    )
    assert version == 3
    assert {key: upcast.public[key] for key in empty} == empty
    assert list(upcast.public["matched_policy_ids"]) == []

    batch_v1 = {
        "batch_id": str(UUID(int=3)),
        "subjects": [
            {
                "approval_id": str(UUID(int=1)),
                "subject_activity_id": str(UUID(int=2)),
                "subject_digest": None,
                "subject_label": "l",
                "risk_summary": "r",
                "approval_kind": "tool_effect",
                "public_preview": {},
            }
        ],
        "batch_digest": "b" * 64,
        "expires_at": NOW.isoformat(),
        "lineage": None,
    }
    version, upcast = aggregate.event_registry.upcast(
        "ApprovalBatchRequested", 1, EventPayloads(public=batch_v1, internal={"subjects": [None]})
    )
    assert version == 2
    (subject,) = upcast.public["subjects"]
    assert {key: subject[key] for key in empty} == empty

    declare_v1 = {
        "round_index": 0,
        "originating_activity_id": str(UUID(int=4)),
        "calls": [
            {
                "activity_id": str(UUID(int=5)),
                "activity_type": "tool.call",
                "timeout_at": NOW.isoformat(),
                "input_digest": "a" * 64,
            }
        ],
        "approvals": [
            {
                "approval_id": str(UUID(int=6)),
                "subject_activity_id": str(UUID(int=5)),
                "approval_kind": "tool_effect",
                "risk_summary": "r",
                "subject_label": "l",
            }
        ],
    }
    version, upcast = aggregate.command_registry.upcast("DeclareRoundBatch", 1, declare_v1)
    assert version == 2
    (approval,) = upcast["approvals"]
    assert {key: approval[key] for key in empty} == empty
    assert list(approval["matched_policy_ids"]) == []


@pytest.mark.asyncio
async def test_catalog_without_injected_service_uses_builtin_tiers_and_fails_closed_on_published():
    context = _context(None)
    catalog = object.__new__(AgentToolCatalog)
    evaluate = catalog._policy_evaluator(context)
    decision = await evaluate(None, _contract("kb_search", KB_POLICY), {"query": "q"})
    assert (decision.outcome, decision.tier) == ("allow", RiskTier.T0)

    published = _context("sha256:" + "d" * 64)
    evaluate = catalog._policy_evaluator(published)
    decision = await evaluate(None, _contract("kb_search", KB_POLICY), {"query": "q"})
    assert (decision.outcome, decision.reason) == ("deny", "POLICY_UNAVAILABLE")
