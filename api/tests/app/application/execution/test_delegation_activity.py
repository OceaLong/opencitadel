"""P3-07: ``agent_delegate`` routing, child-Run admission and Delegation facts."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest

from app.application.execution.activities.child_run import (
    ChildRunActivityHandler,
    ChildRunOutcome,
)
from app.application.execution.admission import run_id_for_idempotency_key
from app.domain.execution.activity import ActivityContext, ActivityRequest
from app.domain.execution.commands import CommandEnvelope, RegisteredCommand
from app.domain.execution.run import (
    InvalidRunTransitionError,
    RunAggregate,
    RunStatus,
    delegation_child_run_id,
    delegation_identity,
)
from app.domain.models.scope import OwnerScope
from app.domain.runtime_policy import (
    AgentDelegationPolicy,
    AgentExecutionPolicy,
    ExecutionPolicy,
)
from app.domain.services.tools.delegate_tool import DELEGATE_TOOL_NAME
from app.domain.services.tools.untrusted import wrap_untrusted_text
from tests.app.application.execution.test_agent_v3_decisions import (
    NOW,
    _apply,
    _call,
    _declared,
    _manifest,
    _next,
    _run_to_model,
    _settle,
    _state,
    _v3_state_after_model,
)
from tests.app.execution_test_support import run_execution_context_for

PARENT = UUID("80000000-0000-0000-0000-000000000001")
INVOCATION = UUID(int=7)
OTHER_INVOCATION = UUID(int=8)


def _context(*, max_depth: int = 1, max_fanout: int = 4, team: bool = False):
    manifest = _manifest(3)
    policy = ExecutionPolicy(
        agent=AgentExecutionPolicy(
            delegation=AgentDelegationPolicy(max_depth=max_depth, max_fanout=max_fanout)
        )
    )
    run = run_execution_context_for(
        "agent",
        policy=policy,
        owner_user_id=None if team else "user-1",
        team_id="team-1" if team else None,
    ).model_copy(update={"definition_pin": manifest.pin, "definition_manifest": manifest})
    return ActivityContext(
        activity_id=UUID(int=500),
        generation=0,
        worker_id="worker-1",
        claim_generation=1,
        idempotency_key="activity-1",
        owner_user_id=None if team else "user-1",
        team_id="team-1" if team else None,
        run=run,
    )


PARENT_PAYLOAD = {
    "message": "parent secret conversation turn",
    "conversation": [{"role": "user", "content": "earlier private turn"}],
    "attachments": [{"file_id": "f-1"}],
    "session_id": "session-1",
    "mode": "agent",
    "model_id": "model-1",
    "skill_id": "skill-1",
    "thinking_enabled": False,
    "operator_scope": None,
    "operator_domains": [],
    "resource_bindings": [
        {
            "binding_id": "b-1",
            "resource_kind": "knowledge_base",
            "resource_id": "kb-1",
            "version_id": "v-1",
        }
    ],
}


def _request(
    *,
    brief="整理会议纪要",
    sources=None,
    allowlist=None,
    depth=1,
    active_children=0,
    invocation=INVOCATION,
    parent_tools=("kb_search", "read_file", DELEGATE_TOOL_NAME),
    budget_fraction=0.25,
    frozen=True,
    decision=None,
    run_token_cap=500_000,
    budget_error=None,
    max_rounds=None,
):
    arguments = {"brief": brief}
    if max_rounds is not None:
        arguments["max_rounds"] = max_rounds
    if sources is not None:
        arguments["context_source_ids"] = sources
    if allowlist is not None:
        arguments["tool_allowlist"] = allowlist
    return ActivityRequest(
        activity_id=uuid5(NAMESPACE_URL, f"activity:{invocation}"),
        activity_type="child_run.start",
        aggregate_type="run",
        aggregate_id=str(PARENT),
        generation=0,
        timeout_at=NOW + timedelta(minutes=5),
        input_ref="execution/inputs/parent.json",
        input_digest="d" * 64,
        input_payload={
            "round": 0,
            "tool_call": {
                "call_id": f"call-{invocation.int}",
                "name": DELEGATE_TOOL_NAME,
                "arguments": arguments,
            },
            **({"subject": _subject(invocation).model_dump(mode="json")} if frozen else {}),
            **({"policy_decision": decision.model_dump(mode="json")} if decision else {}),
            "delegation": {
                "delegation_id": str(delegation_identity(PARENT, 0, invocation)),
                "invocation_id": str(invocation),
                "depth": depth,
                "budget_fraction": budget_fraction,
                **({"run_token_cap": run_token_cap} if run_token_cap is not None else {}),
                **({"budget_error": budget_error} if budget_error is not None else {}),
                "active_children": active_children,
                "parent_tools": list(parent_tools),
            },
        },
    )


def _subject(invocation):
    from app.domain.execution.tool_contract import ToolApprovalSubject

    return ToolApprovalSubject(
        invocation_id=invocation,
        originating_activity_id=UUID(int=100),
        tool_call_id=f"call-{invocation.int}",
        tool_name=DELEGATE_TOOL_NAME,
        contract_ref=f"execution/inputs/{PARENT}/contract.json",
        contract_object_digest="a" * 64,
        contract_digest="b" * 64,
        arguments_digest="c" * 64,
        target_digest="d" * 64,
        scope_digest="e" * 64,
        authorization_epoch="f" * 64,
    )


def _decision(outcome="require_approval", tier="T1"):
    from app.domain.services.policy.model import PolicyDecision, RiskTier

    return PolicyDecision(
        outcome=outcome,
        tier=RiskTier(tier),
        reason="POLICY_DENIED" if outcome == "deny" else None,
        matched_policy_ids=(),
        policy_revision_digest="r" * 64,
        policy_input_digest="i" * 64,
        self_approval_permitted=False,
    )


CONTRACT = SimpleNamespace(name=DELEGATE_TOOL_NAME, digest="b" * 64)


class _Gate:
    """AgentToolCatalog.authorize_delegation double: records, or raises ``error``."""

    def __init__(self, error=None) -> None:
        self.error, self.calls = error, []

    async def authorize_delegation(self, payload, context, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error


@pytest.fixture(autouse=True)
def frozen_contracts(monkeypatch):
    from app.application.execution.activities import child_run

    async def load_contract(objects, subject, *, call, request, **_):
        assert subject.tool_name == call["name"]
        return CONTRACT

    monkeypatch.setattr(child_run, "load_contract", load_contract)


def _child_key(invocation=INVOCATION):
    return f"child:{PARENT}:{delegation_identity(PARENT, 0, invocation)}"


class _Objects:
    def __init__(self) -> None:
        self.results: dict[str, dict] = {}

    async def load_input(self, *, key, expected_digest):
        del key, expected_digest
        return dict(PARENT_PAYLOAD)

    async def load_input_bounded(self, *, key, expected_digest, limit):
        assert limit > 0
        return await self.load_input(key=key, expected_digest=expected_digest)

    async def _put(self, activity_id, payload):
        key = f"execution/results/{activity_id}/{len(self.results)}.json"
        self.results[key] = payload
        return key

    async def put_context_result(self, activity_id, payload, *, run):
        del run
        return await self._put(activity_id, payload)

    async def put_result(self, activity_id, payload, *, run_id=None, scope_key=None):
        del run_id, scope_key
        return await self._put(activity_id, payload)


class _Admission:
    def __init__(self, delegations=None, error=None) -> None:
        self.calls: list[dict] = []
        self.delegations = delegations
        self.error = error

    async def admit(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        child = run_id_for_idempotency_key(kwargs["idempotency_key"])
        if self.delegations is not None:
            self.delegations.admitted.add(child)
        return child


class _Delegations:
    def __init__(
        self,
        *,
        status=RunStatus.RUNNING,
        wait_reason=None,
        closure=True,
        failure_code="BUDGET_EXHAUSTED",
        usage_total=1234,
    ) -> None:
        self.status, self.wait_reason, self.closure = status, wait_reason, closure
        self.failure_code, self.usage_total = failure_code, usage_total
        self.closure_calls: list[tuple] = []
        self.admitted: set[UUID] = set()

    async def delegated_sources(self, context, request, handles, *, limit):
        self.closure_calls.append((context.activity_id, request.activity_id, tuple(handles), limit))
        if self.closure is not True:
            raise ValueError(self.closure or "CONTEXT_SOURCE_NOT_IN_CLOSURE")
        return {
            "boundary": {"parent": "boundary"},
            "sources": [
                {"kind": "tool", "parent_ref": {"source_id": handle}, "text": "t", "total_bytes": 1}
                for handle in handles
            ],
        }

    async def child_outcome(self, *, child_run_id, owner_scope):
        del owner_scope
        # Only an admitted child (the fake admission records it) is observable.
        if child_run_id not in self.admitted:
            return None
        return ChildRunOutcome(
            child_run_id=child_run_id,
            status=self.status,
            wait_reason=self.wait_reason,
            failure_code=self.failure_code if self.status == RunStatus.FAILED else None,
            result_ref="execution/results/child-final/x.json"
            if self.status == RunStatus.COMPLETED
            else None,
            summary="纪要已整理：三项决议" if self.status == RunStatus.COMPLETED else None,
            usage_total=self.usage_total,
        )


def _handler(*, delegations=None, objects=None, gate=None, admit_error=None):
    delegations = delegations or _Delegations()
    admission = _Admission(delegations, admit_error)
    handler = ChildRunActivityHandler(
        objects=objects or _Objects(),
        admission=admission,
        runs=SimpleNamespace(),
        delegations=delegations,
        tools=gate or _Gate(),
    )
    return handler, admission


async def _admitted_then_polled(handler, request, context):
    """First execution admits the child; the next poll observes it."""
    first = await handler.execute(request, context)
    assert first.status == "deferred"
    return await handler.execute(request, context)


def _tool_result(objects: _Objects, outcome) -> dict:
    body = objects.results[outcome.result_ref]
    assert body["kind"] == "tool"
    assert body["message"]["role"] == "tool"
    return json.loads(body["message"]["content"])


# --- child_run.start: admission of an isolated child --------------------------


@pytest.mark.asyncio
async def test_p3_a14_two_delegations_isolated_brief_and_tool_intersection():
    delegations = _Delegations()
    handler, admission_spy = _handler(delegations=delegations)
    context = _context()

    first = await handler.execute(
        _request(sources=["tool:0.1"], allowlist=["kb_search", "shell"]), context
    )
    second = await handler.execute(
        _request(brief="起草回复邮件", invocation=OTHER_INVOCATION), context
    )

    assert first.status == second.status == "deferred"
    kwargs = admission_spy.calls[0]
    parent, inv = PARENT, INVOCATION
    del parent, inv
    assert kwargs["idempotency_key"] == _child_key()
    assert kwargs["definition_pin"] == context.run.definition_pin
    assert kwargs["parent_policy_snapshot"] == context.run.policy_snapshot
    assert kwargs["parent_run_id"] == PARENT
    assert kwargs["delegated"] is True
    assert kwargs["family"].value == "agent"
    assert kwargs["source_entity_type"] == "delegation"
    delegation_id = str(delegation_identity(PARENT, 0, INVOCATION))
    assert kwargs["source_entity_id"] == delegation_id
    assert kwargs["owner_scope"] == context.run.owner_scope
    private = kwargs["private_input"]
    assert private["message"] == "整理会议纪要"
    assert "conversation" not in private
    assert "attachments" not in private
    assert private["mode"] == "agent"
    assert private["session_id"] == "session-1"
    assert private["resource_bindings"] == PARENT_PAYLOAD["resource_bindings"]
    assert private["skill_id"] == "skill-1"
    # Spec §5.1: the handle is frozen (parent ref, boundary, bounded excerpt)
    # into the trusted delegation block; no raw handle list reaches the child.
    assert "context_source_ids" not in private
    assert private["_delegation"]["source_boundary"] == {"parent": "boundary"}
    assert private["_delegation"]["sources"] == [
        {"kind": "tool", "parent_ref": {"source_id": "tool:0.1"}, "text": "t", "total_bytes": 1}
    ]
    assert set(kwargs["private_input"]["_delegation"]["tool_allowlist"]) == {"kb_search"}
    assert private["_delegation"]["delegation_id"] == delegation_id
    assert private["_delegation"]["depth"] == 1
    assert private["_delegation"]["root_run_id"] == str(PARENT)
    assert kwargs["workflow"]["delegation_id"] == delegation_id
    assert kwargs["workflow"]["delegation_depth"] == 1
    assert kwargs["workflow"]["tool_allowlist"] == ["kb_search"]
    # Explicit sources are checked against the originating manifest's closure.
    assert delegations.closure_calls == [
        (context.activity_id, _request().activity_id, ("tool:0.1",), 16384)
    ]

    other = admission_spy.calls[1]
    assert other["idempotency_key"] == _child_key(OTHER_INVOCATION)
    assert other["private_input"]["message"] == "起草回复邮件"
    assert "sources" not in other["private_input"]["_delegation"]
    # No allowlist: the child gets exactly the parent's tool set.
    assert set(other["private_input"]["_delegation"]["tool_allowlist"]) == {
        "kb_search",
        "read_file",
        DELEGATE_TOOL_NAME,
    }


@pytest.mark.asyncio
async def test_p3_child_of_a_team_run_keeps_the_team_scope():
    handler, admission_spy = _handler()
    context = _context(team=True)

    await handler.execute(_request(), context)

    assert admission_spy.calls[0]["owner_scope"] == context.run.owner_scope
    assert admission_spy.calls[0]["owner_scope"].team_id == "team-1"


@pytest.mark.asyncio
async def test_p3_child_payload_root_run_id_follows_the_delegation_chain():
    handler, admission_spy = _handler()
    objects = handler._objects
    root = "90000000-0000-0000-0000-000000000009"

    async def child_payload(*, key, expected_digest):
        del key, expected_digest
        return {**PARENT_PAYLOAD, "_delegation": {"root_run_id": root, "depth": 1}}

    objects.load_input = child_payload
    objects.load_input_bounded = lambda **kwargs: child_payload(
        key=kwargs["key"], expected_digest=kwargs["expected_digest"]
    )
    await handler.execute(_request(depth=2), _context(max_depth=2))

    assert admission_spy.calls[0]["private_input"]["_delegation"]["root_run_id"] == root


@pytest.mark.asyncio
async def test_p3_a18_depth_one_child_cannot_delegate():
    objects = _Objects()
    handler, admission_spy = _handler(objects=objects)

    outcome = await handler.execute(_request(depth=2), _context(max_depth=1))

    assert outcome.status == "succeeded"
    result = objects.results[outcome.result_ref]["message"]
    assert json.loads(result["content"])["failure_kind"] == "DELEGATION_DEPTH_EXCEEDED"
    assert json.loads(result["content"])["success"] is False
    assert result["tool_call_id"] == f"call-{INVOCATION.int}"
    assert admission_spy.calls == []


@pytest.mark.asyncio
async def test_p3_fanout_fifth_concurrent_child_rejected():
    objects = _Objects()
    handler, admission_spy = _handler(objects=objects)

    outcome = await handler.execute(_request(active_children=4), _context(max_fanout=4))
    assert _tool_result(objects, outcome)["failure_kind"] == "DELEGATION_FANOUT_EXCEEDED"
    assert admission_spy.calls == []

    allowed = await handler.execute(_request(active_children=3), _context(max_fanout=4))
    assert allowed.status == "deferred"
    assert len(admission_spy.calls) == 1


@pytest.mark.asyncio
async def test_p3_source_outside_closure_rejected():
    objects = _Objects()
    handler, admission_spy = _handler(objects=objects, delegations=_Delegations(closure=False))

    outcome = await handler.execute(_request(sources=["tool:9.9"]), _context())

    assert _tool_result(objects, outcome)["failure_kind"] == "CONTEXT_SOURCE_NOT_IN_CLOSURE"
    assert admission_spy.calls == []


@pytest.mark.asyncio
async def test_p3_undelegable_source_kind_rejected():
    objects = _Objects()
    handler, admission_spy = _handler(
        objects=objects, delegations=_Delegations(closure="DELEGATION_SOURCE_UNSUPPORTED")
    )

    outcome = await handler.execute(_request(sources=["plan"]), _context())

    assert _tool_result(objects, outcome)["failure_kind"] == "DELEGATION_SOURCE_UNSUPPORTED"
    assert admission_spy.calls == []


def test_p3_delegated_excerpt_share_is_bounded_by_the_read_budget():
    from app.application.execution.activities.child_run import delegated_source_limit

    assert delegated_source_limit(65536, 1) == 16384
    assert delegated_source_limit(65536, 32) == 512
    # A quarter of a small read budget, so the child's bounded input read fits.
    assert delegated_source_limit(1024, 1) == 256
    assert delegated_source_limit(1024, 32) == 8


@pytest.mark.asyncio
async def test_p3_invalid_brief_is_a_typed_tool_result():
    objects = _Objects()
    handler, admission_spy = _handler(objects=objects)

    outcome = await handler.execute(_request(brief="   "), _context())

    assert _tool_result(objects, outcome)["failure_kind"] == "DELEGATION_BRIEF_INVALID"
    assert admission_spy.calls == []


@pytest.mark.asyncio
async def test_p3_completed_child_backfills_summary_as_tool_result():
    objects = _Objects()
    handler, _ = _handler(objects=objects, delegations=_Delegations(status=RunStatus.COMPLETED))

    outcome = await _admitted_then_polled(handler, _request(), _context())

    assert outcome.status == "succeeded"
    child = run_id_for_idempotency_key(_child_key())
    content = _tool_result(objects, outcome)
    assert content == {
        "success": True,
        # P4-07: the child's answer reaches the parent model fenced.
        "summary": wrap_untrusted_text("纪要已整理：三项决议"),
        "artifact_refs": [],
        "citations": [],
        "child_run_id": str(child),
    }
    message = objects.results[outcome.result_ref]["message"]
    assert message["tool_call_id"] == f"call-{INVOCATION.int}"
    assert message["name"] == DELEGATE_TOOL_NAME
    assert outcome.public_data["child_run_id"] == str(child)


@pytest.mark.asyncio
async def test_p3_failed_child_is_a_typed_tool_result_not_a_parent_failure():
    objects = _Objects()
    handler, _ = _handler(objects=objects, delegations=_Delegations(status=RunStatus.FAILED))

    outcome = await _admitted_then_polled(handler, _request(), _context())

    assert outcome.status == "succeeded"
    content = _tool_result(objects, outcome)
    assert content["success"] is False
    assert content["failure_kind"] == "CHILD_RUN_FAILED"
    assert content["failure_code"] == "BUDGET_EXHAUSTED"


@pytest.mark.asyncio
async def test_p3_child_unknown_effect_makes_the_delegation_unknown():
    handler, _ = _handler(
        delegations=_Delegations(status=RunStatus.WAITING, wait_reason="external_outcome_unknown")
    )

    outcome = await _admitted_then_polled(handler, _request(), _context())

    assert outcome.status == "unknown"
    assert outcome.failure_code == "CHILD_RUN_OUTCOME_UNKNOWN"
    child = run_id_for_idempotency_key(_child_key())
    assert outcome.public_data["child_run_id"] == str(child)


@pytest.mark.asyncio
async def test_p3_automation_child_run_path_is_unchanged():
    class _Runs:
        async def status_for_run(self, *, run_id, owner_scope):
            del run_id, owner_scope
            return RunStatus.COMPLETED

    admission = _Admission()
    objects = _Objects()

    async def automation_payload(*, key, expected_digest):
        del key, expected_digest
        return {
            "child_family": "agent",
            "child_source_entity_type": "automation",
            "child_source_entity_id": "auto-1",
            "message": "go",
        }

    objects.load_input = automation_payload
    handler = ChildRunActivityHandler(objects=objects, admission=admission, runs=_Runs())
    request = _request().model_copy(update={"input_payload": {}})

    outcome = await handler.execute(request, _context())

    assert outcome.status == "succeeded"
    assert admission.calls[0]["idempotency_key"] == f"child:{PARENT}"
    assert "definition_pin" not in admission.calls[0]


# --- v3 planner: child_run.start requests carry the delegation -----------------


def _delegate(call_id, *, args=None):
    return _call(
        call_id,
        name=DELEGATE_TOOL_NAME,
        effect="interactive",
        activity_type="child_run.start",
        arguments=args or {"brief": f"task {call_id}"},
    )


def _after_model(calls, *, catalog=None, depth=None):
    outcomes = {}
    state = _state()
    if depth is not None:
        state = state.model_copy(
            update={"semantic_payload": {**state.semantic_payload, "delegation_depth": depth}}
        )
    state, request = _run_to_model(state, outcomes)
    data = {"tool_calls": calls}
    if catalog is not None:
        data["catalog"] = {"tool_names": list(catalog), "fingerprint": "fp"}
    state = _settle(state, UUID(request.payload["activity_id"]), outcomes, data)
    return state, outcomes


def test_p3_planner_routes_delegate_calls_with_stable_delegation_identity():
    calls = [_delegate("d1", args={"brief": "a", "budget_fraction": 0.5}), _delegate("d2")]
    state, outcomes = _after_model(calls, catalog=["read_file", DELEGATE_TOOL_NAME], depth=0)

    declaration = _next(state, outcomes)

    assert declaration.command_type == "DeclareRoundBatch"
    requests = declaration.payload["calls"]
    assert [item["activity_type"] for item in requests] == ["child_run.start"] * 2
    first, second = (item["input_payload"]["delegation"] for item in requests)
    activity = UUID(requests[0]["activity_id"])
    assert first["invocation_id"] == str(activity)  # no frozen subject in this fixture
    assert first["delegation_id"] == str(
        uuid5(NAMESPACE_URL, f"opencitadel:{state.run_id}:delegation:0:{activity}")
    )
    assert first["depth"] == 1
    assert first["budget_fraction"] == 0.5
    assert second["budget_fraction"] == 0.25  # policy default
    assert first["parent_tools"] == ["read_file", DELEGATE_TOOL_NAME]
    # Calls dispatched together count each other as concurrent children.
    assert (first["active_children"], second["active_children"]) == (0, 1)
    assert requests[0]["input_payload"]["tool_call"]["name"] == DELEGATE_TOOL_NAME


def test_p3_planner_child_depth_follows_the_runs_delegation_depth():
    state, outcomes = _after_model([_delegate("d1")], depth=1)

    declaration = _next(state, outcomes)

    assert declaration.payload["calls"][0]["input_payload"]["delegation"]["depth"] == 2


def test_p3_planner_counts_started_delegations_as_active_children():
    state, _, declaration = _declared([_delegate("d1"), _call("r1")])
    assert len(state.delegations) == 1
    assert state.delegations[0].status == "started"
    request = declaration.payload["calls"][0]
    # The next round's delegation sees the still-running child.
    from app.application.execution.decisions.agent_v3 import _delegation_payload

    payload = _delegation_payload(
        state,
        activity_id=UUID(int=1),
        invocation_id=None,
        arguments={"brief": "x"},
        catalog_tools=(),
        policy=AgentExecutionPolicy(),
        siblings=0,
    )
    assert payload["active_children"] == 1
    assert request["input_payload"]["delegation"]["active_children"] == 0


# --- RunAggregate: Delegation facts --------------------------------------------


def _envelope(state, name, payload, version=1):
    return CommandEnvelope(
        command_id=uuid5(NAMESPACE_URL, f"{name}:{state.stream_version}"),
        command_type=name,
        command_schema_version=version,
        stream_type="run",
        stream_id=str(state.run_id),
        expected_stream_version=None,
        owner_user_id=state.owner_user_id,
        team_id=state.team_id,
        correlation_id=state.correlation_id,
        causation_id=None,
        issued_at=NOW,
        payload=payload,
    )


def test_p3_delegation_started_event_derives_child_run_id():
    state, _, declaration = _declared([_delegate("d1")])
    call = declaration.payload["calls"][0]
    activity = UUID(call["activity_id"])
    invocation = activity
    delegation_id = delegation_identity(state.run_id, 0, invocation)
    expected_child = run_id_for_idempotency_key(f"child:{state.run_id}:{delegation_id}")
    assert delegation_child_run_id(state.run_id, delegation_id) == expected_child
    # A retried Run (next generation) delegates to a fresh child.
    retried = delegation_identity(state.run_id, 1, invocation)
    assert delegation_child_run_id(state.run_id, retried) != expected_child

    record = state.delegations[0]
    assert record.child_run_id == expected_child
    assert record.delegation_id == delegation_identity(state.run_id, 0, invocation)
    assert record.invocation_id == invocation
    assert record.activity_id == activity
    assert record.budget_fraction == 0.25
    assert record.status == "started"


def test_p3_delegation_completed_and_failed_follow_the_activity():
    aggregate = RunAggregate()
    # interactive calls run alone in a round (spec 4.2), so each delegation is
    # observed from its own round batch.
    state, _, declaration = _declared([_delegate("d1")])
    first = UUID(declaration.payload["calls"][0]["activity_id"])
    completed = aggregate.decide(
        state,
        _envelope(
            state,
            "CompleteActivity",
            {"activity_id": str(first), "generation": 0, "result_ref": "r", "result_summary": "s"},
        ),
    )
    assert [event.event_type for event in completed.events] == [
        "ActivityCompleted",
        "DelegationCompleted",
    ]
    assert _evolve(state, completed.events).delegations[0].status == "completed"

    state, _, declaration = _declared([_delegate("d2")])
    second = UUID(declaration.payload["calls"][0]["activity_id"])
    failed = aggregate.decide(
        state,
        _envelope(
            state,
            "FailActivity",
            {"activity_id": str(second), "generation": 0, "failure_code": "ACTIVITY_TIMEOUT"},
        ),
    )
    assert [event.event_type for event in failed.events] == ["ActivityFailed", "DelegationFailed"]
    assert failed.events[1].public_payload["failure_code"] == "ACTIVITY_TIMEOUT"
    after = _evolve(state, failed.events)
    assert [(item.activity_id, item.status) for item in after.delegations] == [(second, "failed")]


def test_p3_second_delegation_of_a_round_waits_for_the_first():
    state, _, declaration = _declared([_delegate("d1"), _delegate("d2")])
    assert [item["dispatch_now"] for item in declaration.payload["calls"]] == [True, False]
    assert len(state.delegations) == 1


def test_p3_forged_delegation_identity_is_rejected():
    state, outcomes = _v3_state_after_model([_delegate("d1")])
    declaration = _next(state, outcomes)
    payload = json.loads(json.dumps(declaration.payload))
    payload["calls"][0]["input_payload"]["delegation"]["delegation_id"] = str(UUID(int=99))
    forged = declaration.model_copy(update={"payload": payload})

    with pytest.raises(InvalidRunTransitionError, match="delegation identity"):
        _apply(state, forged)


def test_p3_non_delegation_child_run_emits_no_delegation_fact():
    state, _, _ = _declared([_call("r1")])
    assert state.delegations == ()


def _evolve(state, events):
    from app.domain.execution.events import StoredEvent

    aggregate = RunAggregate()
    for event in events:
        state = aggregate.evolve(
            state,
            StoredEvent(
                **event.model_dump(),
                position=state.stream_version + 1,
                event_id=uuid5(NAMESPACE_URL, f"event:{state.stream_version}"),
                stream_type="run",
                stream_id=str(state.run_id),
                stream_version=state.stream_version + 1,
                owner_user_id=state.owner_user_id,
                team_id=state.team_id,
                correlation_id=state.correlation_id,
                causation_id=None,
                occurred_at=NOW,
                prev_hash="0" * 64,
                event_hash="1" * 64,
            ),
        )
    return state


# --- catalog: delegate assembly, child tool intersection, auto-approval --------


def _catalog_for(version: int, payload_extra=None, *, max_depth: int = 1):
    from unittest.mock import AsyncMock

    from tests.app.application.execution.test_agent_tool_catalog import CONTEXT, _catalog, _pinned

    catalog, _, _ = _catalog(None)
    catalog._context_sources = SimpleNamespace(read_for_activity=AsyncMock())
    context = _pinned(version, CONTEXT)
    policy = ExecutionPolicy(
        agent=AgentExecutionPolicy(delegation=AgentDelegationPolicy(max_depth=max_depth))
    )
    snapshot = run_execution_context_for("agent", policy=policy).policy_snapshot
    context = context.model_copy(
        update={"run": context.run.model_copy(update={"policy_snapshot": snapshot})}
    )
    payload = {"session_id": "session-1", "mode": "agent", "resource_bindings": []}
    return catalog, {**payload, **(payload_extra or {})}, context


@pytest.mark.asyncio
@pytest.mark.parametrize(("version", "offered"), [(2, False), (3, True), (4, True)])
async def test_p3_delegate_is_offered_only_to_child_run_routing_pins(version, offered):
    catalog, payload, context = _catalog_for(version)

    snapshot = await catalog.definitions(payload, context)

    assert (DELEGATE_TOOL_NAME in snapshot.tool_names) is offered
    if offered:
        definition = next(d for d in snapshot.definitions if d.name == DELEGATE_TOOL_NAME)
        assert definition.activity_type == "child_run.start"
        assert definition.effect == "interactive"
        assert definition.requires_approval is True


@pytest.mark.asyncio
async def test_p3_child_catalog_is_the_parent_intersection_without_delegate_at_max_depth():
    catalog, payload, context = _catalog_for(
        3,
        {
            "_delegation": {
                "depth": 1,
                "tool_allowlist": ["search_web", "read_file", DELEGATE_TOOL_NAME],
            }
        },
    )

    snapshot = await catalog.definitions(payload, context)

    # Kernel tools (context paging here) are exempt from the delegation
    # allow-list (final review I2); delegate is gone at max depth.
    assert set(snapshot.tool_names) == {"search_web", "read_file", "context_read_source"}


@pytest.mark.asyncio
async def test_p3_child_below_max_depth_keeps_delegate_only_if_allowlisted():
    catalog, payload, context = _catalog_for(
        3, {"_delegation": {"depth": 1, "tool_allowlist": ["read_file"]}}, max_depth=2
    )
    snapshot = await catalog.definitions(payload, context)
    assert set(snapshot.tool_names) == {"read_file", "context_read_source"}

    catalog, payload, context = _catalog_for(
        3,
        {"_delegation": {"depth": 1, "tool_allowlist": ["read_file", DELEGATE_TOOL_NAME]}},
        max_depth=2,
    )
    snapshot = await catalog.definitions(payload, context)
    assert set(snapshot.tool_names) == {"read_file", DELEGATE_TOOL_NAME, "context_read_source"}


@pytest.mark.asyncio
async def test_p3_child_without_readable_allowlist_gets_no_tools():
    catalog, payload, context = _catalog_for(3, {"_delegation": {"depth": 1}})
    snapshot = await catalog.definitions(payload, context)
    assert snapshot.tool_names == ()


def _auto_approval(*, flag: bool, outcome="require_approval", tier="T1", unavailable=False):
    from app.application.execution.agent_tool_catalog import AgentToolCatalog
    from app.domain.runtime_policy import RuntimePolicyUnavailableError
    from app.domain.services.policy.model import PolicyDecision, RiskTier
    from app.domain.services.tools.delegate_tool import DelegateTool
    from app.domain.services.tools.file import FileTool
    from app.domain.services.tools.shell import ShellTool

    class _Operations:
        async def active_operations(self, *, require_fresh, now):
            del require_fresh, now
            if unavailable:
                raise RuntimePolicyUnavailableError("down")
            return SimpleNamespace(
                revision=SimpleNamespace(
                    policy=SimpleNamespace(delegation=SimpleNamespace(auto_approve_read_only=flag))
                )
            )

    decision = PolicyDecision(
        outcome=outcome,
        tier=RiskTier(tier),
        reason=None,
        matched_policy_ids=("template.t1.workspace_write_or_interactive",),
        policy_revision_digest="r" * 64,
        policy_input_digest="i" * 64,
        self_approval_permitted=False,
    )

    async def evaluate(subject, contract, arguments):
        del subject, contract, arguments
        return decision

    catalog = AgentToolCatalog.__new__(AgentToolCatalog)
    catalog._operations = _Operations()
    packs = [DelegateTool(), FileTool(sandbox=object()), ShellTool(sandbox=object())]
    return catalog._delegation_auto_approval(evaluate, packs), decision


@pytest.mark.asyncio
async def test_p3_auto_approve_read_only_releases_only_read_only_allowlists():
    contract = SimpleNamespace(name=DELEGATE_TOOL_NAME)
    evaluate, frozen = _auto_approval(flag=True)

    released = await evaluate(None, contract, {"brief": "b", "tool_allowlist": ["read_file"]})
    assert (released.outcome, released.tier.value) == ("allow", "T0")
    assert released.matched_policy_ids[-1] == "operations.delegation.auto_approve_read_only"
    # Any non-read-only, unknown or implicit (whole parent catalog) tool set keeps it.
    for arguments in (
        {"brief": "b", "tool_allowlist": ["read_file", "shell_execute"]},
        {"brief": "b", "tool_allowlist": ["no_such_tool"]},
        {"brief": "b"},
        {"brief": "b", "tool_allowlist": []},
    ):
        assert await evaluate(None, contract, arguments) == frozen
    # Other tools are never touched.
    other = SimpleNamespace(name="read_file")
    assert await evaluate(None, other, {"tool_allowlist": ["read_file"]}) == frozen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"flag": False},
        {"flag": True, "unavailable": True},
        {"flag": True, "tier": "T2"},
        {"flag": True, "outcome": "deny", "tier": "T3"},
    ],
)
async def test_p3_auto_approve_needs_the_flag_a_readable_policy_and_a_plain_t1(kwargs):
    evaluate, frozen = _auto_approval(**kwargs)
    contract = SimpleNamespace(name=DELEGATE_TOOL_NAME)
    result = await evaluate(None, contract, {"brief": "b", "tool_allowlist": ["read_file"]})
    assert result == frozen


@pytest.mark.asyncio
async def test_p3_polls_of_an_admitted_child_never_readmit_or_recheck():
    delegations = _Delegations()
    handler, admission_spy = _handler(delegations=delegations)
    request, context = _request(sources=["tool:0.1"]), _context()

    for _ in range(3):
        assert (await handler.execute(request, context)).status == "deferred"

    assert len(admission_spy.calls) == 1
    assert len(delegations.closure_calls) == 1


# --- P4-05 inheritance: the child's grant and requester -------------------------


@pytest.mark.asyncio
async def test_p3_child_grant_is_narrowed_to_the_delegation_allowlist():
    from tests.app.application.execution.test_admission_grants import (
        _admit,
        _parent,
        _service,
        _Store,
        _Work,
    )
    from tests.app.application.execution.test_admission_grants import _skill as skill

    log = []
    store, work = _Store(log), _Work(log, skill())
    service, _ = _service(log, store, work)
    parent_id, parent_grant = await _parent(store, tools=("read_file", "kb_search"))

    child_id = await _admit(
        service,
        owner_scope=OwnerScope.team("execution-kernel", "team-1"),
        source_entity_type="delegation",
        source_entity_id="d-1",
        parent_run_id=parent_id,
        delegated=True,
        workflow={"tool_allowlist": ["kb_search"]},
    )

    grant, _ = store.grants[child_id]
    # kb_search is the parent's but not allow-listed; read_file is parent-only now.
    assert grant.tools == ()
    assert grant.is_within(parent_grant)
    other_id = await _admit(
        service,
        owner_scope=OwnerScope.team("execution-kernel", "team-1"),
        source_entity_type="delegation",
        source_entity_id="d-2",
        parent_run_id=parent_id,
        delegated=True,
        workflow={"tool_allowlist": ["read_file"]},
    )
    assert store.grants[other_id][0].tools == ("read_file",)
    assert store.principals[other_id].requester_user_id == "alice"


def test_p3_child_requester_proof_is_the_parents_requester_resealed():
    from app.infrastructure.repositories.db_physical_requester_repository import (
        DBPhysicalRequesterRepository,
    )

    requesters = DBPhysicalRequesterRepository(None, signing_secret="test-secret")
    scope = OwnerScope.personal("alice")
    parent, child = UUID(int=1), UUID(int=2)
    principal = {"user_id": "alice", "global_role": "user", "token_version": 3, "team_roles": {}}
    parent_proof = requesters._seal(
        {
            "version": 1,
            "scope": "user:alice",
            "run_id": str(parent),
            "kind": "user",
            "principal": principal,
        }
    )

    sealed = requesters.inherit(
        parent_proof, scope=scope, parent_run_id=parent, run_id=child, requester_user_id="alice"
    )

    proof = requesters.verify(sealed, scope=scope, run_id=child)
    assert proof["kind"] == "user"
    assert proof["principal"] == principal
    assert proof["delegated_from"] == str(parent)
    with pytest.raises(ValueError, match="inheritance_mismatch"):
        requesters.inherit(
            parent_proof, scope=scope, parent_run_id=parent, run_id=child, requester_user_id="bob"
        )
    forged = {**parent_proof, "signature": "0" * 64}
    with pytest.raises(ValueError, match="proof_invalid"):
        requesters.inherit(
            forged, scope=scope, parent_run_id=parent, run_id=child, requester_user_id="alice"
        )


# --- review I1/M1/M10: send-time gate, typed admission errors, stable keys ----


@pytest.mark.asyncio
async def test_p3_gate_runs_against_the_frozen_subject_before_admission():
    gate = _Gate()
    handler, admission_spy = _handler(gate=gate)
    decision = _decision()

    await handler.execute(_request(decision=decision), _context())

    (call,) = gate.calls
    assert call["name"] == DELEGATE_TOOL_NAME
    assert call["invocation"].invocation_id == INVOCATION
    assert call["contract"] is CONTRACT
    assert call["policy_decision"] == decision
    assert len(admission_spy.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("kill_switch", ("result", "policy_denied", "KILL_SWITCH")),
        ("policy_unavailable", ("result", "policy_denied", "POLICY_UNAVAILABLE")),
        ("policy_drift", ("failed", "POLICY_DRIFT", None)),
        ("authorization_changed", ("failed", "TOOL_AUTHORIZATION_CHANGED", None)),
        ("contract_changed", ("failed", "TOOL_CONTRACT_CHANGED", None)),
    ],
)
async def test_p3_send_time_denials_admit_no_child(reason, expected):
    """Kill switch after approval, Skill dropping agent_delegate, verdict drift."""
    from app.domain.execution.tool_contract import ToolContractChanged

    objects = _Objects()
    handler, admission_spy = _handler(objects=objects, gate=_Gate(ToolContractChanged(reason)))

    outcome = await handler.execute(_request(decision=_decision()), _context())

    assert admission_spy.calls == []
    kind, code, message = expected
    if kind == "result":
        content = _tool_result(objects, outcome)
        assert (content["failure_kind"], content["message"]) == (code, message)
    else:
        assert (outcome.status, outcome.failure_code) == ("failed", code)
        assert outcome.public_data["status"] == "not_sent"


@pytest.mark.asyncio
async def test_p3_frozen_deny_and_unfrozen_invocations_never_admit():
    objects = _Objects()
    gate = _Gate()
    handler, admission_spy = _handler(objects=objects, gate=gate)

    denied = await handler.execute(_request(decision=_decision("deny", "T3")), _context())
    assert _tool_result(objects, denied)["failure_kind"] == "policy_denied"
    unfrozen = await handler.execute(_request(frozen=False), _context())
    assert _tool_result(objects, unfrozen)["failure_kind"] == "DELEGATION_INVOCATION_REQUIRED"
    assert admission_spy.calls == []
    assert gate.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (PermissionError("PARENT_GRANT_REVOKED"), ("failed", "TOOL_AUTHORIZATION_CHANGED")),
        (
            PermissionError("parent_requester_proof_invalid"),
            ("failed", "TOOL_AUTHORIZATION_CHANGED"),
        ),
        (PermissionError("DELEGATION_DEPTH_EXCEEDED"), ("result", "DELEGATION_DEPTH_EXCEEDED")),
        (
            ValueError("CONTEXT_RESOURCE_DEPENDENCIES_UNAVAILABLE"),
            ("result", "DELEGATION_ADMISSION_REFUSED"),
        ),
    ],
)
async def test_p3_admission_errors_are_typed_outcomes(error, expected):
    objects = _Objects()
    handler, _ = _handler(objects=objects, admit_error=error)

    outcome = await handler.execute(_request(), _context())

    kind, code = expected
    if kind == "failed":
        assert (outcome.status, outcome.failure_code) == ("failed", code)
    else:
        assert _tool_result(objects, outcome)["failure_kind"] == code


@pytest.mark.asyncio
async def test_p3_admitted_child_pending_in_the_inbox_is_not_readmitted():
    delegations = _Delegations(status=RunStatus.NEW)
    gate = _Gate()
    handler, admission_spy = _handler(delegations=delegations, gate=gate)

    for _ in range(3):
        assert (await handler.execute(_request(), _context())).status == "deferred"

    assert len(admission_spy.calls) == 1
    assert len(gate.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("flag", "drifts"), [(True, False), (False, True)])
async def test_p3_send_time_evaluation_applies_the_same_auto_approval(flag, drifts):
    """A frozen auto-approval verifies at send; with the flag turned off it drifts."""
    from app.domain.execution.tool_contract import ToolContractChanged
    from app.domain.services.tools.delegate_tool import DelegateTool
    from app.domain.services.tools.file import FileTool

    _, frozen_t1 = _auto_approval(flag=True)
    released, _ = _auto_approval(flag=True)
    contract = SimpleNamespace(name=DELEGATE_TOOL_NAME, connector_bindings={}, connector_id=None)
    arguments = {"brief": "b", "tool_allowlist": ["read_file"]}
    recorded = await released(None, contract, arguments)
    assert recorded.outcome == "allow"

    from app.application.execution.agent_tool_catalog import AgentToolCatalog

    catalog = AgentToolCatalog.__new__(AgentToolCatalog)

    class _Operations:
        async def active_operations(self, *, require_fresh, now):
            return SimpleNamespace(
                revision=SimpleNamespace(
                    policy=SimpleNamespace(delegation=SimpleNamespace(auto_approve_read_only=flag))
                )
            )

    class _Service:
        async def kill_switch_reason(self, **_):
            return None

        async def evaluate_tool(self, **_):
            return frozen_t1

    catalog._operations = _Operations()
    catalog._policy_evaluation = _Service()
    packs = [DelegateTool(), FileTool(sandbox=object())]
    verify = catalog._verify_policy(_context(), None, contract, arguments, recorded, packs)
    if drifts:
        with pytest.raises(ToolContractChanged, match="policy_drift"):
            await verify
    else:
        await verify


# --- re-review follow-ups ------------------------------------------------------


def test_p3_send_time_denials_are_one_mapping_with_tool_call():
    from app.application.execution.activities import child_run, tool_call

    assert child_run.SEND_TIME_DENIALS is tool_call.SEND_TIME_DENIALS


@pytest.mark.asyncio
async def test_p3_credential_leak_is_blocked_like_tool_call():
    from app.domain.execution.tool_contract import ToolContractChanged

    handler, admission_spy = _handler(gate=_Gate(ToolContractChanged("credential_leak")))

    outcome = await handler.execute(_request(decision=_decision()), _context())

    assert (outcome.status, outcome.failure_code) == ("failed", "CREDENTIAL_LEAK_BLOCKED")
    assert outcome.public_data == {"status": "not_sent", "tool_name": DELEGATE_TOOL_NAME}
    assert admission_spy.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (
            ValueError("CONTEXT_RESOURCE_DEPENDENCIES_UNAVAILABLE"),
            "CONTEXT_RESOURCE_DEPENDENCIES_UNAVAILABLE",
        ),
        (ValueError("secret path /var/lib/x failed: token=abc"), "ADMISSION_INVALID"),
    ],
)
async def test_p3_admission_refusal_never_echoes_exception_text(error, reason, caplog):
    objects = _Objects()
    handler, _ = _handler(objects=objects, admit_error=error)

    outcome = await handler.execute(_request(), _context())

    content = _tool_result(objects, outcome)
    assert content == {
        "success": False,
        "failure_kind": "DELEGATION_ADMISSION_REFUSED",
        "message": "The child run could not be admitted.",
        "reason": reason,
    }
    if reason == "ADMISSION_INVALID":
        # Free-form detail stays in the log, never in the model-visible result.
        body = json.dumps(objects.results[outcome.result_ref], ensure_ascii=False)
        assert "token=abc" not in body
        assert "token=abc" not in outcome.public_data["content"]
    assert str(error) in caplog.text


@pytest.mark.asyncio
async def test_p3_admission_authority_error_names_the_frozen_subject():
    handler, _ = _handler(admit_error=PermissionError("PARENT_GRANT_REVOKED"))

    outcome = await handler.execute(_request(), _context())

    assert outcome.failure_code == "TOOL_AUTHORIZATION_CHANGED"
    assert outcome.public_data["contract_drift"]["subject_digest"] == _subject(INVOCATION).digest


# --- P3-07 (Task 21): budget fraction, token cap and max_rounds enforcement ---


@pytest.mark.asyncio
async def test_p3_child_admission_freezes_token_cap_and_rounds():
    handler, admission_spy = _handler()

    await handler.execute(_request(run_token_cap=300_000, max_rounds=3), _context())

    kwargs = admission_spy.calls[0]
    assert kwargs["workflow"]["run_token_cap"] == 300_000
    assert kwargs["workflow"]["max_rounds"] == 3
    assert kwargs["private_input"]["_delegation"]["run_token_cap"] == 300_000
    assert kwargs["private_input"]["_delegation"]["max_rounds"] == 3

    handler, admission_spy = _handler()
    await handler.execute(_request(max_rounds=10_000), _context())
    # Never more rounds than the parent's own frozen limit (default 12).
    assert admission_spy.calls[0]["workflow"]["max_rounds"] == 12

    # A request planned before caps were frozen falls back to fraction x policy cap.
    handler, admission_spy = _handler()
    await handler.execute(_request(run_token_cap=None, budget_fraction=0.5), _context())
    assert admission_spy.calls[0]["workflow"]["run_token_cap"] == 1_000_000


@pytest.mark.asyncio
async def test_p3_invalid_budget_or_rounds_are_typed_and_admit_nothing():
    objects = _Objects()
    handler, admission_spy = _handler(objects=objects)

    invalid = await handler.execute(
        _request(
            budget_fraction=None, run_token_cap=None, budget_error="DELEGATION_BUDGET_INVALID"
        ),
        _context(),
    )
    assert invalid.status == "succeeded"
    assert _tool_result(objects, invalid)["failure_kind"] == "DELEGATION_BUDGET_INVALID"

    rounds = await handler.execute(_request(max_rounds=0), _context())
    assert _tool_result(objects, rounds)["failure_kind"] == "DELEGATION_ARGUMENTS_INVALID"

    # A cap claim above the parent's own cap is never trusted.
    forged = await handler.execute(_request(run_token_cap=9_000_000), _context())
    assert forged.status == "failed"
    assert forged.failure_code == "DELEGATION_INPUT_INVALID"
    assert admission_spy.calls == []


@pytest.mark.asyncio
async def test_p3_a17_child_over_its_cap_backfills_budget_exhausted():
    objects = _Objects()
    handler, _ = _handler(
        objects=objects,
        delegations=_Delegations(status=RunStatus.FAILED, failure_code="RUN_TOKEN_CAP_EXCEEDED"),
    )

    outcome = await _admitted_then_polled(handler, _request(), _context())

    # A successful Activity with a typed result: the parent Run goes on.
    assert outcome.status == "succeeded"
    child = str(run_id_for_idempotency_key(_child_key()))
    assert _tool_result(objects, outcome) == {
        "success": False,
        "failure_kind": "BUDGET_EXHAUSTED",
        "data": {"child_run_id": child},
    }
    assert outcome.public_data["child_run_id"] == child
    # The child's usage reaches the parent's cap through the decision data only.
    assert outcome.decision_data == {"usage_tokens": 1234}
    assert "1234" not in json.dumps(outcome.public_data)


@pytest.mark.asyncio
async def test_p3_child_grant_budget_is_the_frozen_cap_within_the_parent():
    from tests.app.application.execution.test_admission_grants import (
        _admit,
        _parent,
        _service,
        _Store,
        _Work,
    )
    from tests.app.application.execution.test_admission_grants import _skill as skill

    log = []
    store, work = _Store(log), _Work(log, skill())
    service, _ = _service(log, store, work)
    parent_id, parent_grant = await _parent(store)

    child_id = await _admit(
        service,
        owner_scope=OwnerScope.team("execution-kernel", "team-1"),
        source_entity_type="delegation",
        source_entity_id="d-1",
        parent_run_id=parent_id,
        delegated=True,
        workflow={"tool_allowlist": [], "run_token_cap": 1200, "max_rounds": 3},
    )
    grant = store.grants[child_id][0]
    assert grant.budget["run_tokens"] == 1200
    assert grant.budget["max_iterations"] == 3
    assert grant.is_within(parent_grant)

    # A cap above the parent's remaining grant budget is narrowed to it.
    over_id = await _admit(
        service,
        owner_scope=OwnerScope.team("execution-kernel", "team-1"),
        source_entity_type="delegation",
        source_entity_id="d-2",
        parent_run_id=parent_id,
        delegated=True,
        workflow={"tool_allowlist": [], "run_token_cap": 9000},
    )
    assert store.grants[over_id][0].budget["run_tokens"] == 5000


def _parent_usage_state(calls, *, usage_total=0, policy=None):
    policy = policy or ExecutionPolicy(
        agent=AgentExecutionPolicy(retrieval_mode="off", run_token_cap=100_000)
    )
    state, outcomes = _v3_state_after_model(calls, policy=policy)
    return state.model_copy(update={"usage_total": usage_total}), outcomes


def test_p3_planner_child_cap_is_fraction_of_parent_remaining():
    state, outcomes = _parent_usage_state(
        [_delegate("d1", args={"brief": "a", "budget_fraction": 0.5})], usage_total=20_000
    )

    block = _next(state, outcomes).payload["calls"][0]["input_payload"]["delegation"]

    assert block["budget_fraction"] == 0.5
    assert block["run_token_cap"] == 40_000  # 0.5 x (100k - 20k)
    assert "budget_error" not in block


@pytest.mark.parametrize("fraction", [0, 1.5, -0.1, True, "half"])
def test_p3_planner_marks_invalid_fraction_and_no_delegation_starts(fraction):
    state, outcomes = _parent_usage_state(
        [_delegate("d1", args={"brief": "a", "budget_fraction": fraction})]
    )

    declaration = _next(state, outcomes)
    block = declaration.payload["calls"][0]["input_payload"]["delegation"]

    assert block["budget_error"] == "DELEGATION_BUDGET_INVALID"
    assert block["budget_fraction"] is None
    assert "run_token_cap" not in block
    applied = _apply(state, declaration)
    assert applied.delegations == ()  # no DelegationStarted, no child


def test_p3_planner_fraction_sum_counts_started_and_completed_not_failed():
    from app.application.execution.decisions.agent_v3 import _delegation_payload
    from app.domain.execution.run import DelegationRecord

    state, _ = _parent_usage_state([_delegate("d1")])

    def record(index, fraction, status):
        return DelegationRecord(
            delegation_id=UUID(int=900 + index),
            invocation_id=UUID(int=800 + index),
            activity_id=UUID(int=700 + index),
            child_run_id=UUID(int=600 + index),
            budget_fraction=fraction,
            status=status,
        )

    def block(*records, requested=None, siblings=()):
        current = state.model_copy(update={"delegations": records})
        return _delegation_payload(
            current,
            activity_id=UUID(int=1),
            invocation_id=None,
            arguments={"brief": "x", **({"budget_fraction": requested} if requested else {})},
            catalog_tools=(),
            policy=AgentExecutionPolicy(),
            siblings=0,
            sibling_fractions=siblings,
        )

    full = (record(1, 0.5, "started"), record(2, 0.3, "completed"))
    assert block(*full, requested=0.2)["budget_fraction"] == 0.2
    assert block(*full, requested=0.3)["budget_error"] == "DELEGATION_BUDGET_INVALID"
    # A failed delegation's share returns to the parent.
    freed = (record(1, 0.5, "failed"), record(2, 0.3, "completed"))
    assert block(*freed, requested=0.7)["budget_fraction"] == 0.7
    # Earlier siblings of the same dispatch count too.
    assert block(requested=0.5, siblings=(0.6,))["budget_error"] == "DELEGATION_BUDGET_INVALID"


def _complete(state, activity, decision_data, *, command_id=4321):
    return _apply(
        state,
        RegisteredCommand(
            command_id=UUID(int=command_id),
            command_type="CompleteActivity",
            command_schema_version=2,
            run_id=state.run_id,
            expected_stream_version=None,
            payload={
                "activity_id": str(activity),
                "generation": 0,
                "result_ref": "r",
                "result_summary": "s",
                "decision_data": decision_data,
            },
        ),
    )


def _lifecycle(state, name, payload, command_id):
    return _apply(
        state,
        RegisteredCommand(
            command_id=UUID(int=command_id),
            command_type=name,
            command_schema_version=1,
            run_id=state.run_id,
            expected_stream_version=None,
            payload=payload,
        ),
    )


def test_p3_parent_cap_counts_settled_child_usage():
    policy = ExecutionPolicy(agent=AgentExecutionPolicy(retrieval_mode="off", run_token_cap=10_000))
    state, outcomes, declaration = _declared([_delegate("d1")], policy=policy)
    activity = UUID(declaration.payload["calls"][0]["activity_id"])
    assert declaration.payload["calls"][0]["input_payload"]["delegation"]["run_token_cap"] == 2500
    settled = _complete(state, activity, {"usage_tokens": 2500})
    assert settled.delegations[0].status == "completed"
    # The child's usage is folded into the parent's usage_total by the fact.
    assert settled.usage_total == 2500
    outcomes[activity] = {"usage_tokens": 2500}

    under = settled.model_copy(update={"usage_total": 10_000})
    assert _next(under, outcomes).payload["activity_type"] == "context.prepare"
    over = settled.model_copy(update={"usage_total": 10_001})
    failed = _next(over, outcomes)
    assert failed.command_type == "FailRun"
    assert failed.payload["failure_code"] == "RUN_TOKEN_CAP_EXCEEDED"


@pytest.mark.asyncio
async def test_p3_grandchild_usage_reaches_the_root_cap():
    deep = ExecutionPolicy(
        agent=AgentExecutionPolicy(
            retrieval_mode="off",
            run_token_cap=10_000,
            delegation=AgentDelegationPolicy(max_depth=2),
        )
    )
    # The child (depth 1) delegates to a grandchild that used 300 tokens.
    child, child_outcomes = _v3_state_after_model([_delegate("g1")], policy=deep)
    child = child.model_copy(
        update={
            "semantic_payload": {**child.semantic_payload, "delegation_depth": 1},
            "usage_total": 200,  # the child's own settled model usage
        }
    )
    child_declaration = _next(child, child_outcomes)
    assert child_declaration.payload["calls"][0]["input_payload"]["delegation"]["depth"] == 2
    child = _apply(child, child_declaration)
    grandchild = UUID(child_declaration.payload["calls"][0]["activity_id"])
    child = _complete(child, grandchild, {"usage_tokens": 300})
    assert child.usage_total == 500  # own 200 + grandchild 300

    # The root observes the child: its reported usage is the child's whole tree.
    objects = _Objects()
    handler, _ = _handler(
        objects=objects,
        delegations=_Delegations(status=RunStatus.COMPLETED, usage_total=child.usage_total),
    )
    outcome = await _admitted_then_polled(handler, _request(), _context())
    assert outcome.decision_data == {"usage_tokens": 500}

    root, outcomes, declaration = _declared([_delegate("d1")], policy=deep)
    activity = UUID(declaration.payload["calls"][0]["activity_id"])
    root = _complete(root, activity, outcome.decision_data)
    assert root.usage_total == 500
    outcomes[activity] = outcome.decision_data
    over = root.model_copy(update={"usage_total": 10_001})
    assert _next(over, outcomes).payload["failure_code"] == "RUN_TOKEN_CAP_EXCEEDED"


def test_p3_retried_parent_keeps_earlier_generations_child_usage():
    policy = ExecutionPolicy(agent=AgentExecutionPolicy(retrieval_mode="off", run_token_cap=10_000))
    state, _, declaration = _declared(
        [_delegate("d1", args={"brief": "a", "budget_fraction": 0.5})], policy=policy
    )
    activity = UUID(declaration.payload["calls"][0]["activity_id"])
    state = _complete(state, activity, {"usage_tokens": 9_000})
    state = _lifecycle(state, "FailRun", {"failure_code": "MODEL_TIMEOUT", "retryable": True}, 1)
    state = _lifecycle(state, "RetryRun", {}, 2)
    assert state.retry_generation == 1
    # Retrying resets neither the usage nor the fractions already handed out.
    assert state.usage_total == 9_000
    from app.application.execution.decisions.agent_v3 import _delegation_payload

    block = _delegation_payload(
        state,
        activity_id=UUID(int=1),
        invocation_id=None,
        arguments={"brief": "x", "budget_fraction": 0.6},
        catalog_tools=(),
        policy=policy.agent,
        siblings=0,
    )
    assert block["budget_error"] == "DELEGATION_BUDGET_INVALID"
    ok = _delegation_payload(
        state,
        activity_id=UUID(int=1),
        invocation_id=None,
        arguments={"brief": "x", "budget_fraction": 0.5},
        catalog_tools=(),
        policy=policy.agent,
        siblings=0,
    )
    assert ok["run_token_cap"] == 500  # 0.5 x (10k - 9k)
    over = state.model_copy(update={"usage_total": 10_001})
    started = _lifecycle(over, "StartRun", {}, 3) if over.status.value == "queued" else over
    failed = _next(started, {})
    assert failed.command_type == "FailRun"
    assert failed.payload["failure_code"] == "RUN_TOKEN_CAP_EXCEEDED"


# --- P3-07 review fixes: refusals release, unknown reserves, bounds, M1 ---------


@pytest.mark.asyncio
async def test_p3_refusals_release_their_fraction():
    objects = _Objects()
    handler, admission_spy = _handler(objects=objects)
    refused = await handler.execute(_request(active_children=4), _context(max_fanout=4))
    assert refused.decision_data == {"admitted": False}
    assert admission_spy.calls == []

    # The aggregate settles a refusal as DelegationFailed(DELEGATION_REFUSED).
    state, _, declaration = _declared([_delegate("d1")])
    activity = UUID(declaration.payload["calls"][0]["activity_id"])
    settled = _complete(state, activity, {"admitted": False})
    assert settled.delegations[0].status == "failed"
    assert settled.usage_total == 0

    # Four refusals at the default 0.25 leave the whole budget: a fifth is admitted.
    from app.application.execution.decisions.agent_v3 import _delegation_payload
    from app.domain.execution.run import DelegationRecord

    refusals = tuple(
        DelegationRecord(
            delegation_id=UUID(int=900 + index),
            invocation_id=UUID(int=800 + index),
            activity_id=UUID(int=700 + index),
            child_run_id=UUID(int=600 + index),
            budget_fraction=0.25,
            status="failed",
        )
        for index in range(4)
    )
    block = _delegation_payload(
        settled.model_copy(update={"delegations": refusals}),
        activity_id=UUID(int=1),
        invocation_id=None,
        arguments={"brief": "x"},
        catalog_tools=(),
        policy=AgentExecutionPolicy(),
        siblings=0,
    )
    assert block["budget_fraction"] == 0.25
    assert "budget_error" not in block


def test_p3_unknown_delegation_keeps_its_fraction_reserved():
    state, _, declaration = _declared(
        [_delegate("d1", args={"brief": "a", "budget_fraction": 0.8})]
    )
    activity = UUID(declaration.payload["calls"][0]["activity_id"])
    unknown = _apply(
        state,
        RegisteredCommand(
            command_id=UUID(int=4999),
            command_type="MarkActivityOutcomeUnknown",
            command_schema_version=2,
            run_id=state.run_id,
            expected_stream_version=None,
            payload={
                "activity_id": str(activity),
                "generation": 0,
                "failure_code": "CHILD_RUN_OUTCOME_UNKNOWN",
            },
        ),
    )
    assert unknown.delegations[0].status == "unknown"
    from app.application.execution.decisions.agent_v3 import _delegation_payload

    block = _delegation_payload(
        unknown,
        activity_id=UUID(int=1),
        invocation_id=None,
        arguments={"brief": "x", "budget_fraction": 0.25},
        catalog_tools=(),
        policy=AgentExecutionPolicy(),
        siblings=0,
    )
    assert block["budget_error"] == "DELEGATION_BUDGET_INVALID"  # 0.8 still reserved
    small = _delegation_payload(
        unknown,
        activity_id=UUID(int=1),
        invocation_id=None,
        arguments={"brief": "x", "budget_fraction": 0.2},
        catalog_tools=(),
        policy=AgentExecutionPolicy(),
        siblings=0,
    )
    assert small["active_children"] == 1  # the unknown child may still be running


@pytest.mark.asyncio
async def test_p3_depth_two_child_bounds_follow_the_parents_effective_limits():
    deep = ExecutionPolicy(
        agent=AgentExecutionPolicy(
            retrieval_mode="off",
            run_token_cap=100_000,
            delegation=AgentDelegationPolicy(max_depth=2),
        )
    )
    child, outcomes = _v3_state_after_model([_delegate("g1")], policy=deep)
    child = child.model_copy(
        update={
            "semantic_payload": {
                **child.semantic_payload,
                "delegation_depth": 1,
                "run_token_cap": 5000,
                "max_rounds": 3,
            },
            "usage_total": 1000,
        }
    )
    declaration = _next(child, outcomes)
    block = declaration.payload["calls"][0]["input_payload"]["delegation"]
    assert block["depth"] == 2
    assert block["parent_run_token_cap"] == 5000  # the child's frozen cap, not the policy's
    assert block["parent_max_rounds"] == 3
    assert block["run_token_cap"] == 1000  # 0.25 x (5000 - 1000)
    assert _apply(child, declaration).delegations[0].status == "started"

    # The aggregate refuses bounds that are not this Run's effective ones.
    forged = json.loads(json.dumps(declaration.payload))
    forged["calls"][0]["input_payload"]["delegation"]["parent_run_token_cap"] = 100_000
    with pytest.raises(InvalidRunTransitionError, match="bounds"):
        _apply(child, declaration.model_copy(update={"payload": forged}))

    # The activity clamps the child's rounds and cap to those bounds.
    def grandchild_request(**changes):
        request = _request(depth=2, max_rounds=10)
        payload = json.loads(json.dumps(request.input_payload))
        payload["delegation"].update(changes)
        return request.model_copy(update={"input_payload": payload})

    handler, admission_spy = _handler()
    await handler.execute(
        grandchild_request(parent_max_rounds=3, parent_run_token_cap=5000, run_token_cap=1000),
        _context(max_depth=2),
    )
    assert admission_spy.calls[0]["workflow"]["max_rounds"] == 3
    assert admission_spy.calls[0]["workflow"]["run_token_cap"] == 1000
    handler, admission_spy = _handler()
    over = await handler.execute(
        grandchild_request(parent_max_rounds=3, parent_run_token_cap=5000, run_token_cap=6000),
        _context(max_depth=2),
    )
    assert over.failure_code == "DELEGATION_INPUT_INVALID"
    assert admission_spy.calls == []


@pytest.mark.asyncio
async def test_p3_admitted_child_without_result_still_charges_usage():
    objects = _Objects()
    delegations = _Delegations(status=RunStatus.COMPLETED, usage_total=777)
    handler, _ = _handler(objects=objects, delegations=delegations)

    async def no_summary(*, child_run_id, owner_scope):
        del owner_scope
        if child_run_id not in delegations.admitted:
            return None
        return ChildRunOutcome(
            child_run_id=child_run_id, status=RunStatus.COMPLETED, summary=None, usage_total=777
        )

    delegations.child_outcome = no_summary
    outcome = await _admitted_then_polled(handler, _request(), _context())

    assert outcome.status == "succeeded"
    assert _tool_result(objects, outcome)["failure_kind"] == "CHILD_RUN_RESULT_MISSING"
    assert outcome.decision_data == {"usage_tokens": 777}


# --- Task 22: purpose inheritance, replayed delegations ------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("marker", "expected"),
    [
        ({"purpose": "production"}, "production"),
        ({"purpose": "unknown"}, "unknown"),
        (None, "production"),
    ],
)
async def test_p3_child_purpose_is_inherited_from_the_parent(monkeypatch, marker, expected):
    objects = _Objects()
    payload = {**PARENT_PAYLOAD, **({"_execution_usage": marker} if marker else {})}

    async def load_input(*, key, expected_digest):
        del key, expected_digest
        return dict(payload)

    monkeypatch.setattr(objects, "load_input", load_input)
    handler, admission = _handler(objects=objects)
    outcome = await handler.execute(_request(), _context())
    assert outcome.status == "deferred"
    (call,) = admission.calls
    assert call["usage_purpose"] == expected
    # The child's frozen ancestor chain ends with its parent (root first).
    assert call["workflow"]["ancestor_run_ids"] == [str(PARENT)]


class _Replay:
    def __init__(self, active=True):
        self.is_active, self.calls = active, []

    async def active(self, context):
        return self.is_active

    async def tool(self, request, context):
        self.calls.append(request.activity_id)
        return {
            "success": True,
            "summary": "recorded child summary",
            "child_run_id": str(UUID(int=4242)),
            "_kernel_state": {"forged": True},
        }


@pytest.mark.asyncio
async def test_p3_replayed_delegation_serves_its_recorded_result_and_admits_no_child():
    objects = _Objects()
    gate = _Gate()
    handler, admission = _handler(objects=objects, gate=gate)
    replay = _Replay()
    handler._replay = replay
    request = _request()

    outcome = await handler.execute(request, _context())

    assert outcome.status == "succeeded"
    # Aligned by the delegate call's own identity (its delegation): the slot
    # recorded for the source Run's call, never a live child or gate.
    assert replay.calls == [request.activity_id]
    assert admission.calls == []
    assert gate.calls == []
    assert _tool_result(objects, outcome) == {
        "success": True,
        "summary": "recorded child summary",
        "child_run_id": str(UUID(int=4242)),
    }
    assert outcome.decision_data == {"usage_tokens": 0}


@pytest.mark.asyncio
async def test_p3_live_delegation_ignores_an_inactive_replay_runtime():
    handler, admission = _handler()
    handler._replay = _Replay(active=False)
    outcome = await handler.execute(_request(), _context())
    assert outcome.status == "deferred"
    assert len(admission.calls) == 1


def _evaluation_parent(monkeypatch, objects):
    payload = {**PARENT_PAYLOAD, "_execution_usage": {"purpose": "evaluation_subject"}}

    async def load_input(*, key, expected_digest):
        del key, expected_digest
        return dict(payload)

    monkeypatch.setattr(objects, "load_input", load_input)


class _Binder:
    """EvaluationDelegationBinder double: records each binding, or raises ``error``."""

    def __init__(self, error=None) -> None:
        self.error, self.calls = error, []

    async def bind(self, work, **kwargs):
        self.calls.append((work, kwargs))
        if self.error is not None:
            raise self.error


@pytest.mark.asyncio
async def test_p3_evaluation_parent_delegation_fails_closed_without_a_binder(monkeypatch):
    objects = _Objects()
    _evaluation_parent(monkeypatch, objects)
    handler, admission = _handler(objects=objects)
    outcome = await handler.execute(_request(), _context())
    assert outcome.status == "succeeded"
    assert admission.calls == []
    assert outcome.decision_data == {"admitted": False}
    assert (
        _tool_result(objects, outcome)["failure_kind"] == "DELEGATION_EVALUATION_BUDGET_UNAVAILABLE"
    )


@pytest.mark.asyncio
async def test_decision13_evaluation_child_is_bound_in_its_admission_transaction(monkeypatch):
    objects = _Objects()
    _evaluation_parent(monkeypatch, objects)
    binder = _Binder()
    handler, admission = _handler(objects=objects)
    handler._evaluation = binder
    request = _request()
    context = _context()
    outcome = await handler.execute(request, context)
    assert outcome.status == "deferred"
    (call,) = admission.calls
    assert call["usage_purpose"] == "evaluation_subject"
    assert call["source_entity_type"] == "delegation"
    work = object()
    await call["admission_guard"](work)
    ((bound_work, bound),) = binder.calls
    assert bound_work is work
    assert bound == {
        "owner_scope": context.run.owner_scope,
        "parent_run_id": context.run.run_id,
        "child_run_id": run_id_for_idempotency_key(call["idempotency_key"]),
        "delegation_id": UUID(call["source_entity_id"]),
        "tool_allowlist": call["workflow"]["tool_allowlist"],
    }


@pytest.mark.asyncio
async def test_decision13_production_child_is_never_evaluation_bound():
    binder = _Binder()
    handler, admission = _handler()
    handler._evaluation = binder
    assert (await handler.execute(_request(), _context())).status == "deferred"
    (call,) = admission.calls
    if "admission_guard" in call:
        await call["admission_guard"](object())
    assert binder.calls == []


@pytest.mark.asyncio
async def test_decision13_binder_refusal_is_a_typed_tool_result(monkeypatch):
    objects = _Objects()
    _evaluation_parent(monkeypatch, objects)
    binder = _Binder(ValueError("DELEGATION_EVALUATION_SLOT_UNAVAILABLE"))
    handler, admission = _handler(objects=objects)
    handler._evaluation = binder

    async def admit(**kwargs):
        # The guard runs in the admission transaction; its refusal aborts it.
        admission.calls.append(kwargs)
        await kwargs["admission_guard"](object())
        raise AssertionError("unreachable")

    admission.admit = admit
    outcome = await handler.execute(_request(), _context())
    assert outcome.status == "succeeded"
    assert outcome.decision_data == {"admitted": False}
    result = _tool_result(objects, outcome)
    assert result["failure_kind"] == "DELEGATION_ADMISSION_REFUSED"
    assert result["reason"] == "DELEGATION_EVALUATION_SLOT_UNAVAILABLE"


def test_p3_frozen_excerpts_shrink_deterministically_to_the_child_read_limit():
    from app.application.execution.activities.child_run import fit_delegated_sources
    from app.domain.execution.serialization import canonical_json_bytes

    def block():
        return {
            "message": "brief",
            "_delegation": {
                "sources": [
                    {"kind": "tool", "parent_ref": {}, "text": "é" * 3000, "total_bytes": 6000},
                    {"kind": "user", "parent_ref": {}, "text": "x" * 1000, "total_bytes": 1000},
                ]
            },
        }

    first, second = block(), block()
    assert fit_delegated_sources(first, budget=2000)
    assert fit_delegated_sources(second, budget=2000)
    assert first == second  # deterministic
    assert len(canonical_json_bytes(first)) <= 2000
    tool, user = first["_delegation"]["sources"]
    assert tool["total_bytes"] == 6000  # the child still says it is an excerpt
    assert tool["text"]
    assert set(tool["text"]) == {"é"}  # cut on a UTF-8 boundary
    assert user["text"] == "x" * len(user["text"])
    # Already within budget: untouched.
    untouched = block()
    assert fit_delegated_sources(untouched, budget=1_000_000)
    assert untouched == block()
    # Even empty excerpts do not fit: refused.
    assert not fit_delegated_sources(block(), budget=10)


@pytest.mark.asyncio
async def test_p3_delegated_input_over_the_read_limit_is_refused_without_a_child():
    objects = _Objects()

    class Huge(_Delegations):
        async def delegated_sources(self, context, request, handles, *, limit):
            return {
                "boundary": {"parent": "boundary"},
                "sources": [
                    {
                        "kind": "tool",
                        "parent_ref": {"pad": "p" * 70000},
                        "text": "t",
                        "total_bytes": 1,
                    }
                ],
            }

    handler, admission_spy = _handler(objects=objects, delegations=Huge())
    outcome = await handler.execute(_request(sources=["tool:0.1"]), _context())
    assert _tool_result(objects, outcome)["failure_kind"] == "DELEGATION_INPUT_TOO_LARGE"
    assert admission_spy.calls == []
