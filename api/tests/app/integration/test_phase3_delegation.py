# ruff: noqa: F401,F811 -- owned PostgreSQL fixture graph
"""Phase 3 acceptance (P3-07): ``agent_delegate`` on real PostgreSQL.

The parent's delegate call is approved, the child Run is admitted by the
real ``child_run.start`` handler under the parent's exact definition pin
(admission receipt in the same transaction), runs on the same kernel with
the intersected tool set, and its summary returns to the parent as the
delegate call's tool result.
"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.application.execution import activity_types
from app.application.execution.activities.child_run import ChildRunActivityHandler
from app.application.execution.activity_registry import ActivityRegistry
from app.application.execution.admission import RunAdmissionService
from app.application.execution.agent_tool_catalog import (
    _allowed_tool_names,
    _assemble_delegate,
    _delegation,
)
from app.application.execution.command_ingress import CommandIngress
from app.application.execution.context_read_source import ContextReadSource
from app.application.services.agent_service import BatchDecisionInput
from app.domain.execution.principal import grant_permits, grant_scope
from app.domain.execution.run import delegation_child_run_id
from app.domain.models.session_mode import SessionMode
from app.domain.services.tools.capability_policy import CapabilityPolicy
from app.domain.services.tools.tool_registry import ToolRegistry
from app.domain.services.tools.untrusted import UNTRUSTED_START, wrap_untrusted_text
from app.infrastructure.execution.admission_definition_resolver import (
    AdmissionDefinitionResolver,
    PinnedDefinitionLookup,
)
from app.infrastructure.execution.context_file_authority import ContextInputResourceResolver
from app.infrastructure.execution.context_original_reader import ContextOriginalReader
from app.infrastructure.execution.context_read_service import ContextReadService
from app.infrastructure.execution.delegation_reader import PostgresDelegationReader
from app.infrastructure.execution.postgres_run_principals import PostgresRunPrincipalStore
from app.infrastructure.execution.verified_run_loader import PostgresVerifiedRunLoader
from tests.app.application.execution.test_policy_admission import _PolicyHeads
from tests.app.infrastructure.repositories import (
    test_context_physical_dispatch as physical_dispatch,
)
from tests.app.infrastructure.repositories.test_context_physical_dispatch import (
    budget_binding_fixture,
    compact_runtime,
    configurations,
    datasets,
    fresh_f07_database,
    isolated_database,
    object_sessions,
)
from tests.app.integration.test_phase3_round_batches import (
    Harness,
    RoundTools,
    _call,
    _decide_batch,
    _runtime,
    _tool_messages,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fresh_f07_database")]


class _LateChildRun:
    """Bound to the real handler once the fixture's services exist."""

    activity_type = activity_types.CHILD_RUN_START
    idempotent = True
    handler = None

    async def execute(self, request, context):
        return await self.handler.execute(request, context)


LATE = _LateChildRun()


@pytest.fixture(autouse=True)
def delegation_handler_closure(monkeypatch):
    class Registry(ActivityRegistry):
        def __init__(self):
            super().__init__()
            self.register(LATE)

    monkeypatch.setattr(physical_dispatch, "ActivityRegistry", Registry)


def _principals(work):
    return PostgresRunPrincipalStore(work.db_session)


@pytest.fixture(autouse=True)
def issue_run_principals(monkeypatch):
    """The fixture's parent admission issues its P4-05 principal and grant too."""
    from app.application.execution import admission as admission_module

    class WithPrincipals(admission_module.RunAdmissionService):
        def __init__(self, **kwargs):
            kwargs.setdefault("run_principals", _principals)
            super().__init__(**kwargs)

    monkeypatch.setattr(admission_module, "RunAdmissionService", WithPrincipals)


def _revision_store(r):
    revisions = {r.policy.revision.id: r.policy.revision}

    async def load(revision_id):
        return revisions[revision_id]

    return load


def _bind_child_runs(r):
    admission = RunAdmissionService(
        command_ingress=CommandIngress(writer=None),
        activity_objects=r.objects,
        policy_heads=_PolicyHeads(r.policy),
        definition_resolver=AdmissionDefinitionResolver(),
        definition_lookup=PinnedDefinitionLookup(),
        configuration_resolver=r.admission._configuration_resolver,
        context_resource_resolver=ContextInputResourceResolver(r.objects),
        transaction_factory=lambda: r.uow(r.auth),
        # The parent's frozen revision by id (the fixture's single shared
        # connection cannot open the policy store's own session mid-admission).
        execution_revisions=_revision_store(r),
        run_principals=_principals,
    )
    LATE.handler = ChildRunActivityHandler(
        objects=r.objects,
        admission=admission,
        runs=None,
        poll_interval_seconds=0.05,
        # tool.call's send-time gate chain, through the (stub-built) catalog.
        tools=r.catalog,
        delegations=PostgresDelegationReader(
            uow_factory=r.uow,
            # The lineage-bound manifest lookup and the delegated-source reads.
            context_reads=ContextReadService(
                uow_factory=r.uow,
                objects=r.objects,
                pages=ContextReadSource(
                    reader=ContextOriginalReader(
                        uow_factory=r.uow,
                        sources=r.source_validator,
                        objects=r.objects,
                        storage=r.objects._storage,
                    ),
                    validator=r.source_validator,
                    signing_secret="delegation-original-cursor",
                ),
            ),
            objects=r.objects,
            storage=r.objects._storage,
        ),
    )
    # The fixture's catalog is a controlled stub; apply the production
    # delegate assembly and child-tool narrowing to it.
    build = r.catalog._build

    async def with_delegation(payload, context):
        built = await build(payload, context)
        site = SimpleNamespace(context=context, payload=payload)
        built.packs.extend(await _assemble_delegate(None, site))
        policy = CapabilityPolicy.for_mode(
            SessionMode.AGENT,
            allowed_tool_names=_allowed_tool_names(None, _delegation(payload)),
        )
        built.packs = ToolRegistry.build_tools(policy=policy, candidate_tools=built.packs)
        return built

    r.catalog._build = with_delegation


def _delegate(call_id, arguments):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": "agent_delegate", "arguments": json.dumps(arguments)},
    }


def _lookup(call_id, item):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": "lookup", "arguments": json.dumps({"item": item})},
    }


DELEGATE_TURN = [
    _delegate(
        "delegate-0",
        {
            "brief": "Find fact 3.",
            "context_source_ids": ["task"],
            "tool_allowlist": ["lookup", "shell"],
        },
    )
]


async def _child(h, delegation):
    async with h.r.uow(h.r.auth) as work:
        child = (
            await PostgresVerifiedRunLoader(work.db_session).load(
                delegation.child_run_id, owner_scope=(h.r.scope.user_id, None)
            )
        ).replay.state
        receipt = await work.db_session.scalar(
            text("SELECT manifest_digest FROM execution_definition_admissions WHERE run_id=:run"),
            {"run": delegation.child_run_id},
        )
    return child, receipt


async def _delegate_and_finish(h, *, allow=frozenset()):
    waiting = await h.drive(lambda s: len(s.pending_approvals) == 1)
    # agent_delegate is interactive: a T1 approval first (no auto-approval wired).
    await _decide_batch(h, waiting, [("approved", "")])
    return await h.drive(
        lambda s: s.status.value in {"completed", "failed", "cancelled"}, allow=allow
    )


@pytest.mark.parametrize("compact_runtime", [_runtime([DELEGATE_TURN])], indirect=True)
async def test_p3_a14_child_is_admitted_isolated_under_the_parent_pin(compact_runtime):
    tools = RoundTools()
    h = await Harness(compact_runtime, tools).start()
    _bind_child_runs(h.r)
    try:
        done = await _delegate_and_finish(h)
        (delegation,) = done.delegations
        child, receipt = await _child(h, delegation)
        child_input = await h.r.objects.load_input_bounded(
            key=child.semantic_payload["input_ref"],
            expected_digest=child.semantic_payload["input_digest"],
        )
    finally:
        await h.close()
    # The parent goes on: the child's outcome is a typed tool result.
    assert done.status.value == "completed", (done.status, done.activity_failure_codes)
    assert delegation.status == "completed"
    assert delegation.child_run_id == delegation_child_run_id(done.run_id, delegation.delegation_id)
    # Admitted by the real child_run.start handler: parent's exact pin with
    # its admission receipt, lineage, depth and the intersected tool set.
    assert child.parent_run_id == done.run_id
    assert child.definition_pin == done.definition_pin
    assert receipt == done.definition_pin.manifest_digest
    assert child.policy_snapshot == done.policy_snapshot
    assert child.source_entity_type == "delegation"
    assert child.source_entity_id == str(delegation.delegation_id)
    assert child.semantic_payload["delegation_depth"] == 1
    assert child.semantic_payload["tool_allowlist"] == ["lookup"]
    # Isolation: the brief and the explicit (closure-checked) source only.
    assert child_input["message"] == "Find fact 3."
    # Spec §5.1: the "task" handle is frozen against the delegating turn's
    # manifest (the parent's own input source) into the trusted block.
    assert "context_source_ids" not in child_input
    (frozen,) = child_input["_delegation"]["sources"]
    assert frozen["kind"] == "user"
    assert frozen["parent_ref"]["source_id"] == f"input:{done.run_id}"
    assert frozen["text"] == "Collect the facts, export the approved records."
    assert child_input["_delegation"]["source_boundary"]["current_run_id"] == str(done.run_id)
    assert "conversation" not in child_input
    assert "_context_collection" not in child_input
    assert child_input["_delegation"]["root_run_id"] == str(done.run_id)
    (result,) = _tool_messages(h.r.responses.main[-1])
    assert result["tool_call_id"] == "delegate-0"
    content = json.loads(result["content"])
    assert content["child_run_id"] == str(delegation.child_run_id)
    # The child ran under its parent's requester: its context.prepare read
    # user-scoped history and it completed.
    assert child.status.value == "completed", (child.failure_code, child.activity_failure_codes)
    assert content["success"] is True


A14_TURNS = [
    DELEGATE_TURN,
    # Child round 0: its only tool; child round 1 and the parent's last turn answer.
    [_lookup("child-read", 3)],
]


@pytest.mark.parametrize("compact_runtime", [_runtime(A14_TURNS)], indirect=True)
async def test_p3_a14_completed_child_summary_returns_as_the_tool_result(compact_runtime):
    tools = RoundTools()
    h = await Harness(compact_runtime, tools).start()
    _bind_child_runs(h.r)
    try:
        done = await _delegate_and_finish(h)
        (delegation,) = done.delegations
        child, _ = await _child(h, delegation)
        async with h.r.uow(h.r.auth) as work:
            store = PostgresRunPrincipalStore(work.db_session)
            parent_principal = await store.principal_for(done.run_id)
            child_principal = await store.principal_for(child.run_id)
            parent_grant = await store.grant_for(done.run_id)
            child_grant = await store.grant_for(child.run_id)
            requesters = {}
            for run_id in (done.run_id, child.run_id):
                requesters[run_id] = await work.execution_usage.run_requester(h.r.scope, run_id)
    finally:
        await h.close()
    assert done.status.value == "completed", (done.status, done.activity_failure_codes)
    assert child.status.value == "completed", (child.failure_code, child.activity_failure_codes)
    assert tools.calls == [("lookup", 3)]
    # P4-05 inheritance: same requester (principal and signed admission proof),
    # depth + 1, and a grant narrowed to the delegation allow-list.
    assert child_principal.requester_user_id == parent_principal.requester_user_id
    assert requesters[child.run_id] == requesters[done.run_id] == h.r.principal.user_id
    assert child_principal.depth == parent_principal.depth + 1
    assert child_grant.is_within(parent_grant)
    child_scope = grant_scope(child_grant)
    assert grant_permits(child_scope, tool_name="lookup")
    # A tool the parent may call is denied in the child.
    assert grant_permits(grant_scope(parent_grant), tool_name="export_record")
    assert not grant_permits(child_scope, tool_name="export_record")
    main = h.r.responses.main
    child_first = main[1]
    child_text = json.dumps(child_first["messages"], ensure_ascii=False)
    assert "Find fact 3." in child_text
    # The parent's task reaches the child only as the delegated "task" source
    # (spec §5.1), never as the child's own task or the parent's conversation.
    assert child_text.count("Collect the facts") == 1
    assert any(
        message["content"].startswith(
            "Delegated context (user; source delegated:0):\nCollect the facts"
        )
        for message in child_first["messages"]
    )
    # Intersection: no shell, and no further delegation at max_depth 1.
    assert {tool["function"]["name"] for tool in child_first["tools"]} == {"lookup"}
    (result,) = _tool_messages(main[-1])
    content = json.loads(result["content"])
    assert content["success"] is True
    assert content["child_run_id"] == str(delegation.child_run_id)
    # P4-07: the child's answer reaches the parent fenced as untrusted content.
    assert content["summary"] == wrap_untrusted_text("All round results reviewed.")


OUTSIDE_TURN = [
    _delegate(
        "delegate-0",
        {"brief": "Read the other Run.", "context_source_ids": ["task", "tool:9.9"]},
    )
]


@pytest.mark.parametrize("compact_runtime", [_runtime([OUTSIDE_TURN])], indirect=True)
async def test_p3_source_outside_the_manifest_closure_is_refused_without_a_child(
    compact_runtime,
):
    h = await Harness(compact_runtime, RoundTools()).start()
    _bind_child_runs(h.r)
    try:
        done = await _delegate_and_finish(h)
        (delegation,) = done.delegations
        child, receipt = await _child(h, delegation)
    finally:
        await h.close()
    assert done.status.value == "completed", (done.status, done.activity_failure_codes)
    # Checked against the delegating turn's real manifest: nothing admitted.
    assert child.status.value == "new"
    assert receipt is None
    (result,) = _tool_messages(h.r.responses.main[-1])
    content = json.loads(result["content"])
    assert content == {"failure_kind": "CONTEXT_SOURCE_NOT_IN_CLOSURE", "success": False}


TOOL_SOURCE_TURNS = [
    # Parent round 0 reads a fact; round 1 hands that result to the child.
    [_lookup("parent-read", 3)],
    [_delegate("delegate-0", {"brief": "Summarize fact 3.", "context_source_ids": ["tool:0.0"]})],
]


@pytest.mark.parametrize(
    "compact_runtime", [_runtime(TOOL_SOURCE_TURNS, iterations=3)], indirect=True
)
async def test_p3_delegated_tool_result_reaches_the_childs_first_model_call(compact_runtime):
    tools = RoundTools()
    h = await Harness(compact_runtime, tools).start()
    _bind_child_runs(h.r)
    try:
        done = await _delegate_and_finish(h)
        (delegation,) = done.delegations
        child, _ = await _child(h, delegation)
    finally:
        await h.close()
    assert done.status.value == "completed", (done.status, done.activity_failure_codes)
    assert child.status.value == "completed", (child.failure_code, child.activity_failure_codes)
    assert tools.calls == [("lookup", 3)]
    main = h.r.responses.main
    # Parent round 0 and round 1, then the child's first model call.
    child_first = main[2]
    assert any(m["content"] == "Summarize fact 3." for m in child_first["messages"])
    (delegated,) = [
        m["content"]
        for m in child_first["messages"]
        if m["content"].startswith("Delegated context (tool; source delegated:0):\n")
    ]
    # The parent's tool result, fenced as untrusted as it was for the parent;
    # no internal id of either Run reaches the child's model (HF2).
    body = delegated.split("\n", 1)[1]
    assert body == wrap_untrusted_text(body)
    assert body.startswith(UNTRUSTED_START)
    assert "fact-3" in body
    text_value = json.dumps(child_first, ensure_ascii=False)
    assert str(done.run_id) not in text_value
    assert str(child.run_id) not in text_value
    # The parent's own conversation is not inherited.
    assert "Collect the facts" not in text_value
    (result,) = [m for m in _tool_messages(main[-1]) if m["tool_call_id"] == "delegate-0"]
    assert json.loads(result["content"])["success"] is True


PLATFORM_TURN = [
    _delegate("delegate-0", {"brief": "Read my instructions.", "context_source_ids": ["platform"]})
]


@pytest.mark.parametrize("compact_runtime", [_runtime([PLATFORM_TURN])], indirect=True)
async def test_p3_undelegable_source_in_the_closure_is_refused_without_a_child(compact_runtime):
    h = await Harness(compact_runtime, RoundTools()).start()
    _bind_child_runs(h.r)
    try:
        done = await _delegate_and_finish(h)
        (delegation,) = done.delegations
        child, receipt = await _child(h, delegation)
    finally:
        await h.close()
    assert done.status.value == "completed", (done.status, done.activity_failure_codes)
    assert child.status.value == "new"
    assert receipt is None
    (result,) = _tool_messages(h.r.responses.main[-1])
    content = json.loads(result["content"])
    assert content == {"failure_kind": "DELEGATION_SOURCE_UNSUPPORTED", "success": False}


@pytest.mark.parametrize("compact_runtime", [_runtime([DELEGATE_TURN])], indirect=True)
async def test_p3_kill_switch_after_approval_admits_no_child(compact_runtime, monkeypatch):
    from app.application.execution import policy_evaluation

    h = await Harness(compact_runtime, RoundTools()).start()
    _bind_child_runs(h.r)
    try:
        waiting = await h.drive(lambda s: len(s.pending_approvals) == 1)
        await _decide_batch(h, waiting, [("approved", "")])

        # An operator switches agent_delegate off after the approval.
        async def switched_off(*, tool_name, **_):
            return policy_evaluation.KILL_SWITCH if tool_name == "agent_delegate" else None

        monkeypatch.setattr(
            policy_evaluation.BUILTIN_ONLY_POLICY_EVALUATION, "kill_switch_reason", switched_off
        )
        done = await h.drive(lambda s: s.status.value in {"completed", "failed", "cancelled"})
        (delegation,) = done.delegations
        child, receipt = await _child(h, delegation)
    finally:
        await h.close()
    assert done.status.value == "completed", (done.status, done.activity_failure_codes)
    # The real gate chain (catalog preflight) refused it: nothing admitted.
    assert child.status.value == "new"
    assert receipt is None
    (result,) = _tool_messages(h.r.responses.main[-1])
    content = json.loads(result["content"])
    assert (content["failure_kind"], content["message"]) == ("policy_denied", "KILL_SWITCH")


# --- Task 22: projection, approval lineage, cascade (P3-A14..A16) -------------


async def _load(h, run_id):
    async with h.r.uow(h.r.auth) as work:
        return (
            await PostgresVerifiedRunLoader(work.db_session).load(
                run_id, owner_scope=(h.r.scope.user_id, None)
            )
        ).replay.state


async def _pump(h, *, allow=frozenset()):
    """One kernel pass plus the outbox, so parent -> child cascades are delivered."""
    await h.tick(allow=allow)
    await h.r.kernel.run_outbox_once(limit=50)
    await h.r.kernel.run_inbox_once(limit=20)
    await h.r.kernel.run_projector_once(h.r.scope, limit=200)


async def _until(h, run_id, condition, *, allow=frozenset(), limit=120):
    current = None
    for _ in range(limit):
        await _pump(h, allow=allow)
        current = await _load(h, run_id)
        if condition(current):
            return current
    raise AssertionError(f"condition not reached: {current.status} {current.wait_reason}")


async def _delegation_rows(h, parent_run_id):
    from app.infrastructure.execution.postgres_delegations import read_delegations

    async with h.r.uow(h.r.auth) as work:
        return await read_delegations(work.db_session, parent_run_id)


def _terminal(state):
    return state.status.value in {"completed", "failed", "cancelled"}


TWO_DELEGATIONS = [
    [
        _delegate("delegate-a", {"brief": "Find fact 3.", "tool_allowlist": ["lookup"]}),
        _delegate("delegate-b", {"brief": "Find fact 4.", "tool_allowlist": ["lookup"]}),
    ]
]


@pytest.mark.parametrize("compact_runtime", [_runtime(TWO_DELEGATIONS)], indirect=True)
async def test_p3_a14_two_delegations_results_backfilled_as_tool_results(compact_runtime):
    h = await Harness(compact_runtime, RoundTools()).start()
    _bind_child_runs(h.r)
    try:
        waiting = await h.drive(lambda s: len(s.pending_approvals) == 2)
        await _decide_batch(h, waiting, [("approved", ""), ("approved", "")])
        done = await _until(h, h.r.binding.run_id, _terminal)
        children = [await _load(h, item.child_run_id) for item in done.delegations]
        rows = await _delegation_rows(h, done.run_id)
    finally:
        await h.close()
    assert done.status.value == "completed", (done.status, done.activity_failure_codes)
    assert [item.status for item in done.delegations] == ["completed", "completed"]
    assert [child.status.value for child in children] == ["completed", "completed"]
    # Each child saw only its own brief; both results return as tool results
    # of the delegating calls, in call order.
    results = _tool_messages(h.r.responses.main[-1])
    assert [item["tool_call_id"] for item in results] == ["delegate-a", "delegate-b"]
    contents = [json.loads(item["content"]) for item in results]
    assert [item["child_run_id"] for item in contents] == [
        str(item.child_run_id) for item in done.delegations
    ]
    assert all(item["success"] is True for item in contents)
    # The rebuildable projection: one row per delegation with the brief, the
    # parent as root, and each child's projected status.
    assert [
        (row["child_run_id"], row["brief"], row["status"], row["child_status"]) for row in rows
    ] == [
        (done.delegations[0].child_run_id, "Find fact 3.", "completed", "completed"),
        (done.delegations[1].child_run_id, "Find fact 4.", "completed", "completed"),
    ]
    assert {row["root_run_id"] for row in rows} == {done.run_id}
    assert all(row["budget_fraction"] == 0.25 and row["finished_at"] for row in rows)


GATED_CHILD = [
    [_delegate("delegate-0", {"brief": "Export record 3.", "tool_allowlist": ["export_record"]})],
    # Child round 0: a gated call that needs a reviewer.
    [_call("child-export", "export_record", 3)],
]


@pytest.mark.parametrize("compact_runtime", [_runtime(GATED_CHILD)], indirect=True)
async def test_p3_a15_child_approval_inbox_grouped_by_root_with_brief_and_lineage(
    compact_runtime,
):
    from app.application.services.approval_inbox_service import ApprovalInboxService
    from app.domain.models.authorization import AuthorizationContext
    from app.infrastructure.execution.postgres_run_projection import PostgresRunProjection

    tools = RoundTools()
    h = await Harness(compact_runtime, tools).start()
    _bind_child_runs(h.r)
    inbox = ApprovalInboxService(
        run_projection=PostgresRunProjection(
            session_factory=h.r.sessions,
            authorization=AuthorizationContext.for_principal(h.r.principal, scope=h.r.scope),
        )
    )
    try:
        waiting = await h.drive(lambda s: len(s.pending_approvals) == 1)
        await _decide_batch(h, waiting, [("approved", "")])
        parent = await _until(h, h.r.binding.run_id, lambda s: len(s.delegations) == 1)
        (delegation,) = parent.delegations
        child = await _until(h, delegation.child_run_id, lambda s: len(s.pending_approvals) == 1)
        entries = await inbox.list_approvals(owner_scope=h.r.scope, group_by="root_run")
        # The reviewer decides the child's call from the inbox entry.
        (batch_id,) = {item.batch_id for item in child.pending_approvals}
        service = h.agent_service()
        pending = await service._run_projection.pending_approvals_for_batch(
            batch_id=batch_id, owner_scope=h.r.scope
        )
        await service.decide_approval_batch(
            batch_id=batch_id,
            owner_scope=h.r.scope,
            principal=h.r.principal,
            decisions=[
                BatchDecisionInput(item.invocation_id, item.subject_digest, "approved", "")
                for item in pending
            ],
        )
        done = await _until(h, h.r.binding.run_id, _terminal)
    finally:
        await h.close()
    child_entry, parent_entry = entries
    assert child_entry.run_id == delegation.child_run_id
    assert child_entry.subject_label.startswith("export_record") or "export_record" in (
        child_entry.subject_label + child_entry.risk_summary
    )
    # Lineage of the child's request, and the parent's delegation brief.
    assert child_entry.lineage == {
        "root_run_id": str(parent.run_id),
        "parent_run_id": str(parent.run_id),
        "delegation_id": str(delegation.delegation_id),
    }
    assert child_entry.brief == "Export record 3."
    # The same root's own (decided) delegate approval sits next to it.
    assert parent_entry.run_id == parent.run_id
    assert parent_entry.lineage["root_run_id"] == str(parent.run_id)
    assert parent_entry.lineage["delegation_id"] is None
    assert parent_entry.brief is None
    assert done.status.value == "completed", (done.status, done.activity_failure_codes)
    assert tools.calls == [("export_record", 3)]


class _UnknownChildCall:
    """Fault injection: the child's ``lookup`` send ends with an unknown outcome."""

    def __init__(self, real):
        self.real = real
        self.activity_type = real.activity_type
        self.idempotent = real.idempotent

    async def execute(self, request, context):
        from app.domain.execution.activity import ActivityOutcome

        call = request.input_payload.get("tool_call") or {}
        if call.get("name") == "lookup":
            return ActivityOutcome.unknown(failure_code="EXTERNAL_OUTCOME_UNKNOWN")
        return await self.real.execute(request, context)


A16_TURNS = [
    [_delegate("delegate-0", {"brief": "Write fact 3 once.", "tool_allowlist": ["lookup"]})],
    [_lookup("child-write", 3)],
]


@pytest.mark.parametrize("compact_runtime", [_runtime(A16_TURNS)], indirect=True)
async def test_p3_a16_parent_cancel_cascades_and_child_unknown_effect_preserved(
    compact_runtime,
):
    from app.application.execution.command_ingress import CommandIngress
    from app.domain.execution.commands import CommandContext, RegisteredCommand
    from tests.app.integration.test_phase3_round_batches import _CommittingWriter

    h = await Harness(compact_runtime, RoundTools()).start()
    _bind_child_runs(h.r)
    handlers = h.r.registry._handlers
    (key,) = [item for item in handlers if item[0] == activity_types.TOOL_CALL]
    handlers[key] = _UnknownChildCall(handlers[key])
    unknown = frozenset({"unknown"})
    try:
        waiting = await h.drive(lambda s: len(s.pending_approvals) == 1)
        await _decide_batch(h, waiting, [("approved", "")])
        # Child: one unknown effect -> WAITING(effect). Parent follows it.
        parent = await _until(
            h,
            h.r.binding.run_id,
            lambda s: s.status.value == "waiting" and s.wait_reason == "external_outcome_unknown",
            allow=unknown,
        )
        (delegation,) = parent.delegations
        child = await _load(h, delegation.child_run_id)
        async with h.r.uow(h.r.auth) as work:
            parent_unknown = await work.db_session.scalar(
                text(
                    "SELECT public_payload FROM execution_events WHERE stream_id=:run"
                    " AND event_type='ActivityOutcomeUnknown'"
                ),
                {"run": str(parent.run_id)},
            )
        # The parent is cancelled; the cascade reaches the child.
        await CommandIngress(writer=_CommittingWriter(h.r)).submit(
            RegisteredCommand(
                command_id=uuid4(),
                command_type="CancelRun",
                run_id=parent.run_id,
                payload={"reason": "requested_by_user"},
            ),
            CommandContext(
                owner_user_id=h.r.scope.user_id,
                team_id=None,
                correlation_id=parent.run_id,
                causation_id=None,
                issued_at=datetime.now(UTC),
            ),
        )
        cancelled = await _until(
            h, delegation.child_run_id, lambda s: s.status.value == "cancelled", allow=unknown
        )
        parent_after = await _load(h, parent.run_id)
        rows = await _delegation_rows(h, parent.run_id)
        async with h.r.uow(h.r.auth) as work:
            grant = (
                await work.db_session.execute(
                    text(
                        "SELECT revoked_at, revoked_reason FROM execution_delegated_grants"
                        " WHERE run_id=:run ORDER BY epoch DESC LIMIT 1"
                    ),
                    {"run": delegation.child_run_id},
                )
            ).one()
            cancel_reason = await work.db_session.scalar(
                text(
                    "SELECT public_payload->>'reason' FROM execution_events"
                    " WHERE stream_id=:run AND event_type='RunCancelled'"
                ),
                {"run": str(delegation.child_run_id)},
            )
    finally:
        await h.close()
    # Before the cancel: child WAITING(effect); the parent waits on the same
    # unknown with the child's reference in its public data.
    assert (child.status.value, child.wait_reason) == ("waiting", "external_outcome_unknown")
    assert delegation.status == "unknown"
    assert parent_unknown["failure_code"] == "CHILD_RUN_OUTCOME_UNKNOWN"
    assert parent_unknown["public_data"]["child_run_id"] == str(delegation.child_run_id)
    # The cascade: child cancelled for its parent, its grant withdrawn first.
    assert parent_after.status.value == "cancelled"
    assert cancel_reason == "parent_cancelled"
    assert grant.revoked_at is not None
    assert grant.revoked_reason == "parent_cancelled"
    # The unknown fact is preserved on both sides, never erased by the cancel.
    child_unknown = [
        code
        for _, _, code in cancelled.activity_failure_codes
        if code == "EXTERNAL_OUTCOME_UNKNOWN"
    ]
    assert child_unknown == ["EXTERNAL_OUTCOME_UNKNOWN"]
    assert any(status == "unknown" for _, status, _ in cancelled.settled_activities)
    assert [item.status for item in parent_after.delegations] == ["unknown"]
    assert [(row["status"], row["child_status"]) for row in rows] == [("unknown", "cancelled")]


@pytest.mark.parametrize("compact_runtime", [_runtime(GATED_CHILD)], indirect=True)
async def test_p3_parent_grant_revocation_revokes_the_childs_grant(compact_runtime):
    h = await Harness(compact_runtime, RoundTools()).start()
    _bind_child_runs(h.r)
    try:
        waiting = await h.drive(lambda s: len(s.pending_approvals) == 1)
        await _decide_batch(h, waiting, [("approved", "")])
        parent = await _until(h, h.r.binding.run_id, lambda s: len(s.delegations) == 1)
        (delegation,) = parent.delegations
        # The child waits for its reviewer, holding a live grant.
        await _until(h, delegation.child_run_id, lambda s: len(s.pending_approvals) == 1)
        service = h.agent_service()
        service._run_principals = lambda uow: PostgresRunPrincipalStore(uow.db_session)
        assert await service.revoke_grant(
            parent.run_id, owner_scope=h.r.scope, principal=h.r.principal
        )
        child = await _until(h, delegation.child_run_id, lambda s: bool(s.revoked_grants))
        async with h.r.uow(h.r.auth) as work:
            reasons = {
                row.run_id: row.revoked_reason
                for row in (
                    await work.db_session.execute(
                        text(
                            "SELECT run_id, revoked_reason FROM execution_delegated_grants"
                            " WHERE run_id IN (:parent, :child)"
                        ),
                        {"parent": parent.run_id, "child": delegation.child_run_id},
                    )
                ).all()
            }
    finally:
        await h.close()
    assert reasons == {
        parent.run_id: "requested_by_user",
        delegation.child_run_id: "parent_revoked",
    }
    # The child recorded its own GrantRevoked (so its descendants follow in turn).
    assert len(child.revoked_grants) == 1


async def _cancel(h, run_id):
    from app.application.execution.command_ingress import CommandIngress
    from app.domain.execution.commands import CommandContext, RegisteredCommand
    from tests.app.integration.test_phase3_round_batches import _CommittingWriter

    await CommandIngress(writer=_CommittingWriter(h.r)).submit(
        RegisteredCommand(
            command_id=uuid4(),
            command_type="CancelRun",
            run_id=run_id,
            payload={"reason": "requested_by_user"},
        ),
        CommandContext(
            owner_user_id=h.r.scope.user_id,
            team_id=None,
            correlation_id=run_id,
            causation_id=None,
            issued_at=datetime.now(UTC),
        ),
    )


@pytest.mark.parametrize("compact_runtime", [_runtime([DELEGATE_TURN])], indirect=True)
async def test_p3_parent_cancelled_between_gate_and_admission_admits_no_child(compact_runtime):
    h = await Harness(compact_runtime, RoundTools()).start()
    _bind_child_runs(h.r)
    handler = LATE.handler
    gate = handler._send_gate
    cancelled_at_gate = []

    async def gate_then_cancel(request, context, *args):
        passed = await gate(request, context, *args)
        if not cancelled_at_gate:
            # Not stop_session: a plain CancelRun lands and is applied after
            # the gate passed and before the child's admission transaction.
            await _cancel(h, context.run.run_id)
            await h.r.kernel.run_inbox_once(limit=10)
            cancelled_at_gate.append(context.run.run_id)
        return passed

    handler._send_gate = gate_then_cancel
    try:
        waiting = await h.drive(lambda s: len(s.pending_approvals) == 1)
        await _decide_batch(h, waiting, [("approved", "")])
        parent = None
        for _ in range(60):
            await h.r.kernel.run_inbox_once(limit=10)
            await h.r.kernel.run_projector_once(h.r.scope, limit=200)
            await h.r.kernel.run_decisions_once(limit=4)
            await h.r.kernel.run_activities_once(limit=8)
            await h.r.kernel.run_outbox_once(limit=50)
            parent = await _load(h, h.r.binding.run_id)
            if cancelled_at_gate and parent.status.value == "cancelled":
                break
        (delegation,) = parent.delegations
        child, receipt = await _child(h, delegation)
        async with h.r.uow(h.r.auth) as work:
            queued = await work.db_session.scalar(
                text(
                    "SELECT count(*) FROM execution_command_inbox WHERE stream_id=:run"
                    " AND command_type='CreateRun'"
                ),
                {"run": str(delegation.child_run_id)},
            )
    finally:
        await h.close()
    assert cancelled_at_gate == [parent.run_id]
    assert parent.status.value == "cancelled"
    # The admission guard saw the cancelled parent under its scope lock.
    assert child.status.value == "new"
    assert receipt is None
    assert queued == 0


@pytest.mark.parametrize("compact_runtime", [_runtime(GATED_CHILD)], indirect=True)
async def test_p3_rebuild_writes_cascades_the_live_projector_had_not_reached(compact_runtime):
    from app.infrastructure.execution.postgres_formal_projector import PostgresFormalProjector

    h = await Harness(compact_runtime, RoundTools()).start()
    _bind_child_runs(h.r)
    try:
        waiting = await h.drive(lambda s: len(s.pending_approvals) == 1)
        await _decide_batch(h, waiting, [("approved", "")])
        parent = await _until(h, h.r.binding.run_id, lambda s: len(s.delegations) == 1)
        (delegation,) = parent.delegations
        await _until(h, delegation.child_run_id, lambda s: len(s.pending_approvals) == 1)
        # The parent's RunCancelled is appended, then the scope is rebuilt
        # before any live projector pass reached it.
        await _cancel(h, parent.run_id)
        await h.r.kernel.run_inbox_once(limit=10)
        await PostgresFormalProjector(session_factory=h.r.sessions, authorization=h.r.auth).rebuild(
            h.r.scope
        )
        async with h.r.uow(h.r.auth) as work:
            rows = (
                await work.db_session.execute(
                    text(
                        "SELECT payload->>'action' AS action, payload->>'child_run_id' AS target"
                        " FROM execution_outbox WHERE destination='run.delegation_cascade'"
                    )
                )
            ).all()
        for _ in range(10):
            await h.r.kernel.run_outbox_once(limit=50)
            await h.r.kernel.run_inbox_once(limit=20)
        child = await _load(h, delegation.child_run_id)
    finally:
        await h.close()
    assert ("cancel", str(delegation.child_run_id)) in {(r.action, r.target) for r in rows}
    assert child.status.value == "cancelled"


@pytest.mark.parametrize("compact_runtime", [_runtime(GATED_CHILD)], indirect=True)
async def test_p3_redelivered_cascade_row_is_absorbed(compact_runtime):
    from app.application.execution.delegation_cascade import (
        cascade_outbox_rows,
        decode_cascade,
        deliver_cascade,
    )
    from app.infrastructure.execution.postgres_delegations import PostgresDelegationCascade

    h = await Harness(compact_runtime, RoundTools()).start()
    _bind_child_runs(h.r)
    try:
        waiting = await h.drive(lambda s: len(s.pending_approvals) == 1)
        await _decide_batch(h, waiting, [("approved", "")])
        parent = await _until(h, h.r.binding.run_id, lambda s: len(s.delegations) == 1)
        (delegation,) = parent.delegations
        await _until(h, delegation.child_run_id, lambda s: len(s.pending_approvals) == 1)
        await _cancel(h, parent.run_id)
        child = await _until(h, delegation.child_run_id, lambda s: s.status.value == "cancelled")
        # The same rows delivered again (at-least-once outbox): no new command
        # is accepted and the child's stream does not change.
        async with h.r.uow(h.r.auth) as work:
            event = (
                await PostgresVerifiedRunLoader(work.db_session).load(
                    parent.run_id, owner_scope=(h.r.scope.user_id, None)
                )
            ).replay.state
            stored = await work.db_session.scalar(
                text(
                    "SELECT event_id FROM execution_events WHERE stream_id=:run"
                    " AND event_type='RunCancelled'"
                ),
                {"run": str(parent.run_id)},
            )
        from app.domain.execution.events import StoredEvent

        async with h.r.uow(h.r.auth) as work:
            raw = (
                (
                    await work.db_session.execute(
                        text("SELECT * FROM execution_events WHERE event_id=:id"), {"id": stored}
                    )
                )
                .mappings()
                .one()
            )
        cancelled_event = StoredEvent(
            **{key: raw[key] for key in StoredEvent.model_fields if key in raw}
        )
        port = PostgresDelegationCascade(session_factory=h.r.sessions, authorization=h.r.auth)

        async def inbox_count():
            async with h.r.uow(h.r.auth) as work:
                return await work.db_session.scalar(
                    text("SELECT count(*) FROM execution_command_inbox WHERE stream_id=:run"),
                    {"run": str(delegation.child_run_id)},
                )

        before = await inbox_count()
        for _key, payload in cascade_outbox_rows(event, cancelled_event):
            await deliver_cascade(port, decode_cascade(payload))
        await h.r.kernel.run_inbox_once(limit=20)
        after = await inbox_count()
        again = await _load(h, delegation.child_run_id)
    finally:
        await h.close()
    assert after == before
    assert again.stream_version == child.stream_version
    assert again.status.value == "cancelled"
