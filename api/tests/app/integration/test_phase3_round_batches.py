# ruff: noqa: F401,F811 -- owned PostgreSQL fixture graph
"""Phase 3 acceptance: round batches and approval batches on real PostgreSQL.

Every kernel transition is real: admission, inbox, decision and activity
workers, the formal projector, context.prepare with real source validation,
and the native model adapter over a mocked HTTP transport. Two independent
kernel runtimes (separate worker identities, claim loops and database
sessions) drain the same queues concurrently.
"""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app.application.execution import activity_types
from app.application.execution.activity_registry import ActivityRegistry
from app.application.execution.command_ingress import CommandIngress
from app.application.execution.decisions.agent_v3 import plan_agent_v3
from app.application.services.agent_service import AgentService, BatchDecisionInput
from app.application.services.approver_eligibility import ApprovalDecisionGate
from app.composition.kernel_runtime import build_execution_kernel_runtime
from app.domain.execution.context_models import ContextCompilation
from app.domain.execution.run import InvalidRunTransitionError, RunAggregate
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.tool_policy import (
    ApprovalMode,
    ToolCapability,
    ToolEffect,
    ToolExecutionPolicy,
    ToolIdempotency,
)
from app.domain.models.tool_result import ToolResult
from app.domain.runtime_policy.execution import GovernanceExecutionPolicy
from app.domain.services.tools.base import BaseTool, tool
from app.domain.services.tools.capability_policy import READ_SAFE
from app.infrastructure.execution.postgres_run_projection import PostgresRunProjection
from app.infrastructure.execution.verified_run_loader import PostgresVerifiedRunLoader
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

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fresh_f07_database")]


class _UnusedChildRunStart:
    """The v3 head's handler closure includes delegation; no Run here delegates."""

    activity_type = activity_types.CHILD_RUN_START
    idempotent = False

    async def execute(self, request, context):
        raise AssertionError("phase-3 round tests never start a child Run")


@pytest.fixture(autouse=True)
def v3_handler_closure(monkeypatch):
    class Registry(ActivityRegistry):
        def __init__(self):
            super().__init__()
            self.register(_UnusedChildRunStart())

    monkeypatch.setattr(physical_dispatch, "ActivityRegistry", Registry)


# A read that a reviewer must still release (sensitive export): gated without
# a side-effect ledger, so the test isolates the approval-batch semantics.
GATED_READ = ToolExecutionPolicy(
    capability=ToolCapability.KNOWLEDGE_READ,
    effect=ToolEffect.READ_ONLY,
    idempotency=ToolIdempotency.SAFE,
    approval=ApprovalMode.ALWAYS,
)


class RoundTools(BaseTool):
    name = "phase3_round"

    def __init__(self, *, delay: float = 0.0):
        super().__init__()
        self.delay = delay
        self.calls: list[tuple[str, int]] = []

    @tool(
        name="lookup",
        description="Read one bounded fact",
        parameters={"item": {"type": "integer"}},
        required=["item"],
        policy=READ_SAFE,
    )
    async def lookup(self, item):
        self.calls.append(("lookup", item))
        await asyncio.sleep(self.delay)
        return ToolResult(success=True, data={"item": item, "fact": f"fact-{item}"})

    @tool(
        name="export_record",
        description="Export one sensitive record after review",
        parameters={"item": {"type": "integer"}},
        required=["item"],
        policy=GATED_READ,
    )
    async def export_record(self, item):
        self.calls.append(("export_record", item))
        return ToolResult(success=True, data={"item": item, "export": f"export-{item}"})


def _call(call_id: str, name: str, item: int) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps({"item": item})},
    }


class ScriptedTurns:
    """Main model turns from a script; summaries delegate to the base fixture."""

    def __init__(self, base, turns):
        self.base, self.turns = base, list(turns)
        self.main, self.summary = base.main, base.summary

    def message(self, wire):
        if wire["max_completion_tokens"] == 1024:
            return self.base.message(wire)
        ordinal = len(self.main)
        self.main.append(wire)
        calls = self.turns[ordinal] if ordinal < len(self.turns) else []
        if not calls:
            return {"role": "assistant", "content": "All round results reviewed."}
        assert wire.get("tools")
        return {"role": "assistant", "content": "", "tool_calls": calls}


def _runtime(turns, **extra):
    return {
        "ordinary": True,
        "ready": True,
        "real_preparation": True,
        "code_definition": True,
        "iterations": 2,
        "context_policy": {"selected_sources": 8, "recent_units": 1},
        "message": "Collect the facts, export the approved records.",
        "response_factory": lambda base: ScriptedTurns(base, turns),
        **extra,
    }


class Harness:
    def __init__(self, r, tools, *, v3=True):
        self.r, self.tools = r, tools
        if v3:
            # Agent v3 Runs plan with the round-batch planner (the code release's
            # head binding); the shared fixture binds the family's legacy planner.
            # The head is v3, v4 (phase 4: v3 planner + tool.preview) or v5
            # (v4 + safety.classify).
            assert r.definition.definition_version in {3, 4, 5}
            key = (r.definition.family, r.definition.definition_version)
            entry = r.definitions._definitions[key]
            r.definitions._definitions[key] = replace(entry, planner=plan_agent_v3)
        build = r.catalog._build

        async def with_round_tools(payload, context):
            built = await build(payload, context)
            built.packs.extend(tools.packs() if hasattr(tools, "packs") else [tools])
            return built

        r.catalog._build = with_round_tools
        self.redis = None
        self.second = None

    async def start(self):
        from redis.asyncio import Redis

        self.redis = Redis()
        self.second = build_execution_kernel_runtime(
            session_factory=self.r.sessions,
            redis=self.redis,
            authorization=self.r.auth,
            activity_registry=self.r.registry,
            definitions=self.r.definitions,
            worker_id="phase3-worker-b",
        )
        return self

    async def close(self):
        if self.redis is not None:
            await self.redis.aclose()

    async def state(self):
        async with self.r.uow(self.r.auth) as work:
            return (
                await PostgresVerifiedRunLoader(work.db_session).load(
                    self.r.binding.run_id, owner_scope=(self.r.scope.user_id, None)
                )
            ).replay.state

    async def tick(self, *, allow=frozenset()):
        r = self.r
        await r.kernel.run_inbox_once(limit=10)
        await r.kernel.run_projector_once(r.scope, limit=200)
        decisions = await r.kernel.run_decisions_once(limit=4)
        assert not decisions.errors, decisions
        assert not decisions.rejected, decisions
        first, second = await asyncio.gather(
            r.kernel.run_activities_once(limit=8),
            self.second.run_activities_once(limit=8),
        )
        for stats in (first, second):
            assert not stats.stale, stats
            for outcome in ("failed", "unknown"):
                assert outcome in allow or not getattr(stats, outcome), stats
        return decisions, first, second

    async def drive(self, until, *, limit=120, allow=frozenset()):
        current = None
        for _ in range(limit):
            await self.tick(allow=allow)
            current = await self.state()
            if until(current):
                await self.r.kernel.run_projector_once(self.r.scope, limit=200)
                return current
        raise AssertionError(f"condition not reached: {current.status} {current.wait_reason}")

    def agent_service(self):
        r = self.r
        projection = PostgresRunProjection(
            session_factory=r.sessions,
            authorization=AuthorizationContext.for_principal(r.principal, scope=r.scope),
        )
        return AgentService(
            uow_factory=lambda *args: r.api_uow(),
            admission_service=None,
            command_ingress=CommandIngress(writer=_CommittingWriter(r)),
            public_projection=None,
            run_projection=projection,
            # Approver eligibility (P4 Task 9) under the default governance.
            approval_gate=ApprovalDecisionGate(governance_for_run=_default_governance),
        )


async def _default_governance(run_id, owner_scope):
    return GovernanceExecutionPolicy()


class _CommittingWriter:
    """The API's command sink: one committed UoW per accepted command."""

    def __init__(self, r):
        self.r = r

    async def receive(self, envelope, **kwargs):
        async with self.r.api_uow() as work:
            await work.execution_commands.receive(envelope, **kwargs)
            await work.commit()
        return True


async def _prepared_manifests(r, state):
    """Every context.prepare manifest the Run recorded, in result order."""
    manifests = []
    for _identity, _generation, ref, _summary, _digest in state.activity_results:
        document = await _context_document(r, ref) if ref else None
        if isinstance(document, dict) and "compilation" in document:
            manifests.append(ContextCompilation.model_validate(document["compilation"]).manifest)
    return manifests


async def _context_document(r, ref):
    try:
        return await r.objects.load_context_document(ref)
    except Exception:  # noqa: BLE001 - tool/model results are not context documents
        return None


def _tool_messages(wire):
    return [item for item in wire["messages"] if item.get("role") == "tool"]


def _status(state, activity_id):
    return next(
        (status for identity, status, _ in state.settled_activities if identity == activity_id),
        None,
    )


def _round_calls(state, round_index=0):
    return next(item for item in state.rounds if item.round_index == round_index).call_order


async def _decide_batch(h, state, verdicts):
    """Decide the Run's single pending batch through the API service."""
    r = h.r
    (batch_id,) = {item.batch_id for item in state.pending_approvals}
    assert batch_id is not None
    service = h.agent_service()
    entries = await service._run_projection.pending_approvals_for_batch(
        batch_id=batch_id, owner_scope=r.scope
    )
    assert len(entries) == len(verdicts)
    outcome = await service.decide_approval_batch(
        batch_id=batch_id,
        owner_scope=r.scope,
        principal=r.principal,
        decisions=[
            BatchDecisionInput(entry.invocation_id, entry.subject_digest, verdict, feedback)
            for entry, (verdict, feedback) in zip(entries, verdicts, strict=True)
        ],
    )
    assert [item.status for item in outcome.results] == ["applied"] * len(verdicts)
    assert outcome.run_id == r.binding.run_id
    return batch_id, entries


SIX_READS = [[_call(f"read-{item}", "lookup", item) for item in range(6)]]


@pytest.mark.parametrize("compact_runtime", [_runtime(SIX_READS)], indirect=True)
async def test_p3_a01_six_read_only_parallel_cap_four_results_in_declared_order(compact_runtime):
    tools = RoundTools(delay=0.4)
    h = await Harness(compact_runtime, tools).start()
    peak, sampling = 0, True

    async def sample():
        nonlocal peak
        while sampling:
            async with h.r.uow(h.r.auth) as work:
                claimed = await work.db_session.scalar(
                    text(
                        "SELECT count(*) FROM execution_activity_tasks "
                        "WHERE activity_type = 'tool.call' AND status IN ('claimed', 'call_started')"
                    )
                )
            peak = max(peak, claimed)
            await asyncio.sleep(0.02)

    sampler = asyncio.create_task(sample())
    try:
        done = await h.drive(lambda s: s.status.value in {"completed", "failed", "cancelled"})
    finally:
        sampling = False
        await sampler
        await h.close()
    assert done.status.value == "completed", (done.status, done.activity_failure_codes)
    # Two independent workers drained the round; the round scheduler kept at
    # most parallel_tool_calls (4) calls claimed at once, and did run them in parallel.
    assert 2 <= peak <= 4, peak
    assert sorted(item for _, item in tools.calls) == list(range(6))
    manifests = await _prepared_manifests(h.r, done)
    assert any(manifest.round_batch_digest for manifest in manifests)
    (round_zero,) = [item for item in done.rounds if item.round_index == 0]
    assert round_zero.batch_digest in {m.round_batch_digest for m in manifests}
    final = h.r.responses.main[-1]
    assert [m["tool_call_id"] for m in _tool_messages(final)] == [f"read-{i}" for i in range(6)]
    assert [json.loads(m["content"])["data"]["item"] for m in _tool_messages(final)] == list(
        range(6)
    )


A04_TURN = [
    [
        _call("gate-0", "export_record", 0),
        _call("free-0", "lookup", 10),
        _call("gate-1", "export_record", 1),
        _call("free-1", "lookup", 11),
        _call("gate-2", "export_record", 2),
    ]
]


@pytest.mark.parametrize("compact_runtime", [_runtime(A04_TURN)], indirect=True)
async def test_p3_a04_approval_batch_three_gated_two_free(compact_runtime, monkeypatch):
    from app.infrastructure.execution import context_source_validation

    validated = []
    original = context_source_validation.placeholder_ref

    async def recording_placeholder_ref(*args, **kwargs):
        ref = await original(*args, **kwargs)
        validated.append(ref.source_id)
        return ref

    monkeypatch.setattr(context_source_validation, "placeholder_ref", recording_placeholder_ref)
    tools = RoundTools()
    h = await Harness(compact_runtime, tools).start()
    try:
        waiting = await h.drive(
            lambda s: (
                len(s.pending_approvals) == 3
                and {("lookup", 10), ("lookup", 11)} <= set(tools.calls)
                and not s.active_activity_ids
            )
        )
        # The free reads finished while the batch was undecided; the Run never parked.
        assert waiting.status.value == "running", waiting.status
        assert not [name for name, _ in tools.calls if name == "export_record"]
        feedback = "Record 2 is out of scope; summarise without it."
        await _decide_batch(
            h,
            waiting,
            [("approved", ""), ("approved", ""), ("declined_with_feedback", feedback)],
        )
        done = await h.drive(lambda s: s.status.value in {"completed", "failed", "cancelled"})
    finally:
        await h.close()
    assert done.status.value == "completed", (done.status, done.activity_failure_codes)
    # Two approved exports ran; the declined one never executed.
    assert sorted(item for name, item in tools.calls if name == "export_record") == [0, 1]
    declined = _round_calls(done)[4]
    assert _status(done, declined) is None
    # The next model input carries one result per call, in call_order, with
    # the declined call as a TOOL_DECLINED placeholder carrying the feedback.
    final = h.r.responses.main[-1]
    results = _tool_messages(final)
    assert [m["tool_call_id"] for m in results] == [
        "gate-0",
        "free-0",
        "gate-1",
        "free-1",
        "gate-2",
    ]
    placeholder = json.loads(results[4]["content"])
    assert placeholder == {"failure_kind": "TOOL_DECLINED", "message": feedback, "success": False}
    # The placeholder's round: source ref went through context_source_validation.
    assert any(source.startswith("round:") for source in validated), validated
    assert any(str(declined) in source for source in validated), validated


def _a05_turn(drift_index):
    calls = [
        _call("gate-0", "export_record", 0),
        _call("gate-1", "export_record", 1),
        _call("free-0", "lookup", 10),
    ]
    calls.insert(drift_index, _call("archive-0", "export_archive", 5))
    return [calls]


class ArchiveV1(BaseTool):
    name = "phase3_archive"

    def __init__(self, calls):
        super().__init__()
        self.calls = calls

    @tool(
        name="export_archive",
        description="Export one archived record after review",
        parameters={"item": {"type": "integer"}},
        required=["item"],
        policy=GATED_READ,
    )
    async def export_archive(self, item):
        self.calls.append(("export_archive", item))
        return ToolResult(success=True, data={"item": item})


class ArchiveV2(ArchiveV1):
    @tool(
        name="export_archive",
        description="Export one archived record, including attachments, after review",
        parameters={"item": {"type": "integer"}, "attachments": {"type": "boolean"}},
        required=["item"],
        policy=GATED_READ,
    )
    async def export_archive(self, item, attachments=True):
        self.calls.append(("export_archive", item))
        return ToolResult(success=True, data={"item": item})


class DriftingTools:
    def __init__(self):
        self.round = RoundTools()
        self.calls = self.round.calls
        self.drifted = False

    def packs(self):
        archive = (ArchiveV2 if self.drifted else ArchiveV1)(self.calls)
        return [self.round, archive]


async def _drift_after_approval(h, tools):
    waiting = await h.drive(lambda s: len(s.pending_approvals) == 3 and not s.active_activity_ids)
    _, entries = await _decide_batch(h, waiting, [("approved", "")] * 3)
    # The archive tool's published contract changes after approval, before it runs.
    tools.drifted = True
    parked = await h.drive(
        lambda s: s.status.value != "running" and not s.active_activity_ids,
        allow=frozenset({"failed"}),
    )
    (archive_entry,) = [e for e in entries if e.subject_label == "export_archive"]
    return parked, archive_entry


def _assert_only_drifted_call_failed(parked, tools, archive):
    calls = _round_calls(parked)
    assert parked.status.value == "waiting"
    assert parked.wait_reason == "contract_changed"
    assert _status(parked, archive) == "failed"
    assert (
        archive,
        parked.retry_generation,
        "TOOL_CONTRACT_CHANGED",
    ) in parked.activity_failure_codes
    # Only the drifted subject is isolated; the other approved and free calls ran.
    assert [_status(parked, item) for item in calls if item != archive] == ["succeeded"] * 3
    assert sorted(tools.calls) == [("export_record", 0), ("export_record", 1), ("lookup", 10)]


# capture_content: the intent-renewal handler reads its whole (small) input object.
@pytest.mark.parametrize(
    "compact_runtime", [_runtime(_a05_turn(3), capture_content=True)], indirect=True
)
async def test_p3_a05_single_subject_drift_isolated(compact_runtime):
    tools = DriftingTools()
    h = await Harness(compact_runtime, tools).start()
    r = compact_runtime
    try:
        parked, archive_entry = await _drift_after_approval(h, tools)
        archive = _round_calls(parked)[3]
        _assert_only_drifted_call_failed(parked, tools, archive)
        # Renewing the intent re-reads the current contract; the old approval
        # is not reused for the changed subject, a new one is requested.
        await h.agent_service().refresh_tool_intent(
            run_id=r.binding.run_id,
            activity_id=archive,
            owner_scope=r.scope,
            principal=r.principal,
            expected_subject_digest=archive_entry.subject_digest,
            reason="Contract updated by the tool owner",
            idempotency_key="a05-refresh",
        )
        await r.kernel.run_inbox_once(limit=10)
        resumed = await h.state()
        assert resumed.status.value == "running"
        # While the Run runs again, a hand-made retry of the drifted call under
        # a subject nobody approved is refused; the old approval does not carry over.
        retry = await _retry_with_unreviewed_subject(r, resumed, archive, "tool:0:3:archive-0")
        with pytest.raises(InvalidRunTransitionError, match="approved subject"):
            RunAggregate().decide(resumed, retry)
        refused = await r.orchestrator.handle(retry)
        assert (refused.status, refused.rejection_code) == ("rejected", "INVALID_TRANSITION")
        renewed = await h.drive(
            lambda s: bool(s.pending_approvals) and not s.active_activity_ids,
        )
    finally:
        await h.close()
    (pending,) = renewed.pending_approvals
    assert pending.approval_id != archive_entry.approval_id
    assert pending.subject_digest not in {None, archive_entry.subject_digest}
    assert ("export_archive", 5) not in tools.calls


async def _retry_with_unreviewed_subject(r, state, activity_id, key):
    from datetime import UTC, datetime
    from uuid import uuid4

    from app.application.execution.decisions.base import activity_identity
    from app.domain.execution.commands import CommandEnvelope
    from app.domain.execution.tool_contract import ToolApprovalSubject

    async with r.uow(r.auth) as work:
        public, internal = (
            await work.db_session.execute(
                text(
                    "SELECT public_payload, internal_payload FROM execution_events "
                    "WHERE event_type = 'ActivityRequested' AND stream_id = :run "
                    "AND public_payload->>'activity_id' = :activity"
                ),
                {"run": str(r.binding.run_id), "activity": str(activity_id)},
            )
        ).one()
    input_payload = dict(internal["input_payload"])
    subject = ToolApprovalSubject.model_validate(input_payload["subject"]).model_copy(
        update={"contract_digest": "7" * 64}
    )
    input_payload["subject"] = subject.model_dump(mode="json")
    payload = {
        **{
            k: v
            for k, v in public.items()
            if k not in {"generation", "definition_digest", "handler_version"}
        },
        "activity_id": str(activity_identity(state, key, attempt=1)),
        "attempt": 1,
        "subject_digest": subject.digest,
        "invocation_id": str(subject.invocation_id),
        "input_payload": input_payload,
    }
    return CommandEnvelope(
        command_id=uuid4(),
        command_type="RequestActivity",
        command_schema_version=5,
        stream_type="run",
        stream_id=str(r.binding.run_id),
        owner_user_id=r.scope.user_id,
        team_id=None,
        correlation_id=r.binding.run_id,
        causation_id=None,
        issued_at=datetime.now(UTC),
        payload=payload,
        expected_stream_version=state.stream_version,
    )


@pytest.mark.parametrize("compact_runtime", [_runtime(_a05_turn(1))], indirect=True)
async def test_p3_a05_drift_mid_round_does_not_hold_back_later_calls(compact_runtime):
    tools = DriftingTools()
    h = await Harness(compact_runtime, tools).start()
    try:
        parked, _ = await _drift_after_approval(h, tools)
    finally:
        await h.close()
    _assert_only_drifted_call_failed(parked, tools, _round_calls(parked)[1])


# The external write is declared last: since P3-06 the call carries its real
# effect, and an external_write is a round barrier (nothing declared after it
# is released until it is terminal), so a later read would never run while
# the write sits unknown.
A06_TURN = [
    [
        _call("free-0", "lookup", 10),
        _call("free-1", "lookup", 11),
        _call("send-0", "send_notice", 7),
    ]
]


@pytest.mark.parametrize("compact_runtime", [_runtime(A06_TURN)], indirect=True)
async def test_p3_a06_unknown_keeps_completed_results(compact_runtime):
    import httpx

    from app.application.execution.effect_service import EffectService
    from app.domain.services.tools.capability_policy import EXTERNAL_WRITE
    from app.infrastructure.execution.postgres_effect_store import PostgresEffectStore

    r = compact_runtime
    sent = []

    async def remote(request):
        sent.append(json.loads(request.content))
        raise httpx.ReadTimeout("response lost after the notice was accepted", request=request)

    class Notice(BaseTool):
        name = "phase3_notice"

        def __init__(self, client):
            super().__init__()
            self.client = client

        @tool(
            name="send_notice",
            description="Send one notice to the external system",
            parameters={"item": {"type": "integer"}},
            required=["item"],
            policy=EXTERNAL_WRITE,
        )
        async def send_notice(self, item):
            response = await self.client.post("/notices", json={"item": item})
            response.raise_for_status()
            return ToolResult(success=True, data=response.json())

    def kernel_uow():
        work = r.uow(r.auth)
        work.session_factory = r.sessions
        return work

    r.registry.resolve("tool.call")._effects = EffectService(
        store=PostgresEffectStore(
            session_factory=r.sessions,
            authorization=r.auth,
            orchestrator=r.orchestrator,
            uow_factory=kernel_uow,
        ),
        objects=r.objects,
        files=None,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(remote), base_url="https://owned-notice.invalid"
    ) as client:
        tools = RoundTools()

        class Packs:
            calls = tools.calls

            def packs(self):
                return [tools, Notice(client)]

        h = await Harness(r, Packs()).start()
        try:
            waiting = await h.drive(
                lambda s: (
                    len(s.pending_approvals) == 1
                    and {("lookup", 10), ("lookup", 11)} <= set(tools.calls)
                    and not s.active_activity_ids
                )
            )
            await _decide_batch(h, waiting, [("approved", "")])
            parked = await h.drive(
                lambda s: s.status.value == "waiting" and not s.active_activity_ids,
                allow=frozenset({"unknown"}),
            )
            calls = _round_calls(parked)
            before = (len(sent), len(r.sends), list(tools.calls), parked.activity_results)
            # More worker passes neither resend the notice nor call the model again.
            for _ in range(5):
                await h.tick(allow=frozenset({"unknown"}))
            after = await h.state()
        finally:
            await h.close()
    assert parked.wait_reason == "external_outcome_unknown", parked.wait_reason
    assert _status(parked, calls[2]) == "unknown"
    assert len(sent) == 1
    # Completed results of the same round keep their result refs.
    refs = {identity: ref for identity, _, ref, _, _ in parked.activity_results}
    assert refs[calls[0]]
    assert refs[calls[1]]
    assert after.status.value == "waiting"
    assert (len(sent), len(r.sends), list(tools.calls), after.activity_results) == before


V2_TURN = [[_call("gate-0", "export_record", 0)]]


@pytest.fixture
def v2_head(monkeypatch):
    """Pin new admissions to the released Agent v2 definition."""
    from app.composition import execution_definitions

    def v2_heads(registry):
        heads = execution_definitions.initial_definition_heads.__wrapped__(registry)
        return tuple(
            next(
                manifest
                for manifest in registry.manifests
                if manifest.family == head.family and manifest.definition_version == 2
            )
            if head.family.value == "agent"
            else head
            for head in heads
        )

    v2_heads.__wrapped__ = execution_definitions.initial_definition_heads
    monkeypatch.setattr(execution_definitions, "initial_definition_heads", v2_heads)


@pytest.mark.usefixtures("v2_head")
@pytest.mark.parametrize("compact_runtime", [_runtime(V2_TURN)], indirect=True)
async def test_p3_v2_pinned_run_unaffected(compact_runtime):
    r = compact_runtime
    assert r.definition.definition_version == 2
    tools = RoundTools()
    h = await Harness(r, tools, v3=False).start()
    try:
        waiting = await h.drive(lambda s: bool(s.pending_approvals) and not s.active_activity_ids)
        # v2 keeps its single-approval semantics: no round batch, parked in WAITING.
        assert waiting.rounds == ()
        assert [item.batch_id for item in waiting.pending_approvals] == [None]
        assert waiting.status.value == "waiting"
        assert waiting.wait_reason == "approval"
        service = h.agent_service()
        await service.decide_approval(
            approval_id=waiting.pending_approvals[0].approval_id,
            owner_scope=r.scope,
            decision="approved",
            principal=r.principal,
        )
        done = await h.drive(lambda s: s.status.value in {"completed", "failed", "cancelled"})
    finally:
        await h.close()
    assert done.status.value == "completed", (done.status, done.activity_failure_codes)
    assert tools.calls == [("export_record", 0)]
    assert not any(manifest.round_batch_digest for manifest in await _prepared_manifests(r, done))
