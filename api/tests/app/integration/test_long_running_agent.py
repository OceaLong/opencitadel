# ruff: noqa: F401,F811 -- real PostgreSQL fixture dependencies
"""A01: actual admission, code planner, Worker and native HTTP send protocol."""

import json
import os
from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from app.domain.services.tools.untrusted import unwrap_untrusted_text
from app.infrastructure.execution.verified_run_loader import PostgresVerifiedRunLoader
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


@pytest.mark.parametrize(
    "compact_runtime",
    [
        {
            "ordinary": True,
            "ready": True,
            "real_preparation": True,
            "iterations": 1,
            "read_original": True,
        },
        pytest.param(
            {
                "ordinary": True,
                "ready": True,
                "real_preparation": True,
                "iterations": 200,
                "code_definition": True,
                "read_early_tool": True,
            },
            marks=pytest.mark.skipif(
                os.environ.get("OPENCITADEL_LONG_SOAK") != "1",
                reason="~25 min soak on CI runners; set OPENCITADEL_LONG_SOAK=1 to run",
            ),
        ),
        {
            "ordinary": True,
            "ready": True,
            "real_preparation": True,
            "iterations": 12,
            "code_definition": True,
        },
    ],
    indirect=True,
    ids=["short", "200-rounds", "production-definition"],
)
async def test_a01_tool_rounds_complete_before_tools_disabled_final_answer(
    compact_runtime, request
):
    runtime = compact_runtime
    iterations = runtime.responses.rounds
    assert runtime.policy.revision.policy.agent.max_iterations == iterations
    kernel = runtime.kernel
    for tick in range(iterations * 8 + 100):
        await kernel.run_projector_once(runtime.scope, limit=100)
        decisions = await kernel.run_decisions_once(now=datetime.now(UTC), limit=1)
        assert not decisions.errors, decisions
        assert not decisions.rejected, decisions
        activities = await kernel.run_activities_once(now=datetime.now(UTC), limit=1)
        assert activities.failed == 0, activities
        diagnosis = (tick, activities, runtime.pack.calls[-6:])
        assert not activities.unknown, diagnosis
        assert not activities.stale, diagnosis
        assert not activities.deferred, diagnosis
        if decisions.submitted == 0 and activities.claimed == 0:
            break
        if tick % 40 == 0:
            print(
                f"tick={tick} model_rounds={len(runtime.responses.main)} tool_results={len(runtime.pack.calls)} summaries={len(runtime.responses.summary)}",
                flush=True,
            )
    async with runtime.uow(runtime.auth) as work:
        state = (
            await PostgresVerifiedRunLoader(work.db_session).load(
                runtime.binding.run_id,
                owner_scope=(runtime.scope.user_id, None),
            )
        ).replay.state
        assert state.status.value == "completed", state.model_dump(mode="json")
        assert state.policy_snapshot.execution_revision_id == runtime.policy.revision.id
        assert await work.db_session.scalar(
            text("SELECT count(*) FROM execution_model_dispatches")
        ) == len(runtime.sends)
    assert len(runtime.responses.main) == iterations + 1
    # Rounds run in order; a v3 round's read-only calls run as one batch, so
    # their order within the round is not defined.
    assert [ordinal for ordinal, _ in runtime.pack.calls] == sorted(
        ordinal for ordinal, _ in runtime.pack.calls
    )
    assert sorted(runtime.pack.calls) == [
        (ordinal, item)
        for ordinal in range(iterations)
        for item in range(2)
        if not (
            runtime.responses.original_source
            and ordinal == runtime.responses.original_round
            and item == 1
        )
    ]
    assert sum(kind == "tool.call" for _, kind, _ in state.requested_activities) == iterations * 2
    if runtime.responses.original_source:
        tool_messages = [
            message
            for message in runtime.responses.main[-1]["messages"]
            if message["role"] == "tool"
        ]
        recovered = [
            json.loads(message["content"])
            for message in tool_messages
            if message.get("tool_call_id") == f"read-{runtime.responses.original_round}-1"
        ]
        assert len(recovered) == 1
        # P4-07: original pages are fenced.
        original, fenced = unwrap_untrusted_text(recovered[0]["data"]["text"])
        assert fenced
        if iterations == 200:
            evidence = json.loads(original)
            assert evidence["data"]["round"] == 0
            assert evidence["data"]["item"] == 0
            assert evidence["data"]["fact"] == 0
            # The early result is absent from the final visible history, but remains readable.
            assert all(message.get("tool_call_id") != "read-0-0" for message in tool_messages)
        else:
            assert original == "retain exact facts"
    assert not runtime.responses.main[-1].get("tools")
    if iterations == 200:
        assert len(state.activity_results) > 64
        assert runtime.responses.summary
    assert all(limit <= 262144 for _, limit in runtime.storage.reads)
    assert all(item["read_bytes"] <= 8388608 for item in runtime.preparation_reads)
    request.node.user_properties.append(
        ("raw_preparation_samples", json.dumps(runtime.preparation_reads))
    )
    request.node.user_properties.extend(
        [
            ("tool_rounds", iterations),
            ("main_model_calls", len(runtime.responses.main)),
            (
                "prepare_read_max_bytes",
                max(item["read_bytes"] for item in runtime.preparation_reads),
            ),
        ]
    )
    print(
        f"prepare_read_max={max(item['read_bytes'] for item in runtime.preparation_reads)}",
        flush=True,
    )


# --- P3-A27: 200 rounds, parallel version (phase-3 Task 30) -------------------

PARALLEL_RUNTIME = {
    "ordinary": True,
    "ready": True,
    "real_preparation": True,
    "iterations": 200,
    "code_definition": True,
    "parallel": 3,
    "external_write_every": 20,
    "message": "Collect the facts round by round and send the periodic notices.",
    # Round 0 is plan-gated (plan_write + read-only tools); the delegated child
    # is narrowed to 2 rounds, below the threshold, so it is never gated.
    "agent_policy": {"plan_required": True, "plan_threshold_rounds": 6},
}
PLAN_UPDATE_ROUND = 100
DELEGATE_ROUND = 150
DELEGATE_BRIEF = "Delegated check: confirm that fact 7 was read."


def _function_call(call_id, name, arguments):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


class ParallelRounds:
    """Scripted parallel rounds: ``parallel`` calls per round.

    Every ``external_write_every``-th round's last call is an approval-gated
    external write (a round barrier, so it is declared last); round 0 writes the
    plan, round ``PLAN_UPDATE_ROUND`` updates it, round ``DELEGATE_ROUND``
    delegates one sub-task. The delegated child answers at once; summaries go to
    the base fixture responder.
    """

    def __init__(self, base, *, rounds, parallel, write_every):
        self.base, self.rounds = base, rounds
        self.parallel, self.write_every = parallel, write_every
        self.main, self.summary, self.child = base.main, base.summary, []

    def round_calls(self, ordinal):
        reads = [
            _function_call(f"read-{ordinal}-{item}", "lookup", {"item": ordinal * 10 + item})
            for item in range(self.parallel)
        ]
        if ordinal == 0:
            plan = {
                "items": [
                    {"item_id": "facts", "title": "Collect the facts"},
                    {"item_id": "notices", "title": "Send the periodic notices"},
                ]
            }
            return [_function_call("plan-0", "plan_write", plan), *reads[:2]]
        if ordinal == PLAN_UPDATE_ROUND:
            update = {"item_id": "facts", "status": "in_progress", "note": "half way"}
            return [_function_call("plan-update", "plan_update", update), *reads[:2]]
        if ordinal == DELEGATE_ROUND:
            brief = {"brief": DELEGATE_BRIEF, "context_source_ids": ["task"], "max_rounds": 2}
            return [_function_call("delegate-0", "agent_delegate", brief)]
        if ordinal % self.write_every == self.write_every - 1:
            return [*reads[:2], _function_call(f"send-{ordinal}", "send_notice", {"item": ordinal})]
        return reads

    def message(self, wire):
        if wire["max_completion_tokens"] == 1024:
            return self.base.message(wire)
        texts = [m.get("content") for m in wire["messages"] if m.get("role") in {"user", "system"}]
        if any(isinstance(text, str) and DELEGATE_BRIEF in text for text in texts):
            self.child.append(wire)
            return {"role": "assistant", "content": "Fact 7 was read."}
        ordinal = len(self.main)
        self.main.append(wire)
        if ordinal == self.rounds:
            assert not wire.get("tools")
            return {"role": "assistant", "content": "All rounds and notices completed."}
        assert wire.get("tools"), ordinal
        return {"role": "assistant", "content": "", "tool_calls": self.round_calls(ordinal)}


def _parallel_runtime():
    def factory(base):
        return ParallelRounds(
            base,
            rounds=PARALLEL_RUNTIME["iterations"],
            parallel=PARALLEL_RUNTIME["parallel"],
            write_every=PARALLEL_RUNTIME["external_write_every"],
        )

    return {**PARALLEL_RUNTIME, "response_factory": factory}


@pytest.fixture
def delegation_closure(monkeypatch):
    """Delegation wiring for this test only (the A01 variants keep theirs)."""
    from app.application.execution import admission as admission_module
    from app.application.execution.activity_registry import ActivityRegistry
    from tests.app.infrastructure.repositories import (
        test_context_physical_dispatch as physical_dispatch,
    )
    from tests.app.integration.test_phase3_delegation import LATE, _principals

    class Registry(ActivityRegistry):
        def __init__(self):
            super().__init__()
            self.register(LATE)

    class WithPrincipals(admission_module.RunAdmissionService):
        def __init__(self, **kwargs):
            kwargs.setdefault("run_principals", _principals)
            super().__init__(**kwargs)

    monkeypatch.setattr(physical_dispatch, "ActivityRegistry", Registry)
    monkeypatch.setattr(admission_module, "RunAdmissionService", WithPrincipals)


def _bind_effects(r):
    from app.application.execution.effect_service import EffectService
    from app.infrastructure.execution.postgres_effect_store import PostgresEffectStore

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


def _notice_pack(client):
    from app.domain.models.tool_result import ToolResult
    from app.domain.services.tools.base import BaseTool, tool
    from app.domain.services.tools.capability_policy import EXTERNAL_WRITE

    class Notice(BaseTool):
        name = "phase3_notice"

        def __init__(self):
            super().__init__()

        @tool(
            name="send_notice",
            description="Send one notice to the external system",
            parameters={"item": {"type": "integer"}},
            required=["item"],
            policy=EXTERNAL_WRITE,
        )
        async def send_notice(self, item):
            response = await client.post("/notices", json={"item": item})
            response.raise_for_status()
            return ToolResult(success=True, data=response.json())

    return Notice()


@pytest.mark.skipif(
    os.environ.get("OPENCITADEL_LONG_SOAK") != "1",
    reason="~15 min soak; set OPENCITADEL_LONG_SOAK=1 to run",
)
@pytest.mark.usefixtures("delegation_closure")
@pytest.mark.parametrize(
    "compact_runtime", [_parallel_runtime()], indirect=True, ids=["200-rounds-parallel"]
)
async def test_p3_a27_two_hundred_parallel_rounds_complete_with_phase1_identities(
    compact_runtime, request
):
    import httpx

    from app.domain.execution.tool_contract import ToolApprovalSubject
    from tests.app.integration.test_phase3_delegation import _bind_child_runs
    from tests.app.integration.test_phase3_plan import _with_plan_tool
    from tests.app.integration.test_phase3_round_batches import (
        Harness,
        RoundTools,
        _decide_batch,
        _prepared_manifests,
    )

    r = compact_runtime
    responses = r.responses
    rounds = PARALLEL_RUNTIME["iterations"]
    assert r.policy.revision.policy.agent.max_iterations == rounds
    sent = []

    async def remote(http_request):
        body = json.loads(http_request.content)
        sent.append(body)
        return httpx.Response(200, json={"accepted": body["item"]})

    _bind_effects(r)
    approved = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(remote), base_url="https://owned-notice.invalid"
    ) as client:
        lookups = RoundTools()
        notices = _notice_pack(client)

        class Packs:
            calls = lookups.calls

            def packs(self):
                return [lookups, notices]

        h = await Harness(r, Packs()).start()
        _with_plan_tool(h)
        _bind_child_runs(r)
        try:
            for _ in range(rounds + 40):
                state = await h.drive(
                    lambda s: (
                        s.status.value in {"completed", "failed", "cancelled"}
                        or (bool(s.pending_approvals) and not s.active_activity_ids)
                    ),
                    limit=400,
                )
                if state.status.value in {"completed", "failed", "cancelled"}:
                    break
                _, entries = await _decide_batch(
                    h, state, [("approved", "")] * len(state.pending_approvals)
                )
                approved.extend(entries)
                if len(responses.main) % 40 == 0:
                    print(f"model_rounds={len(responses.main)} notices={len(sent)}", flush=True)
            done = await h.state()
            manifests = [m for m in await _prepared_manifests(r, done) if m is not None]
        finally:
            await h.close()

    assert done.status.value == "completed", (done.status, done.activity_failure_codes)
    assert done.retry_generation == 0
    assert len(responses.main) == rounds + 1
    assert not responses.main[-1].get("tools")
    writes = [ordinal for ordinal in range(rounds) if ordinal % 20 == 19]
    assert len(writes) == 10
    # Every read ran exactly once (rounds in any interleaving within a round).
    expected_reads = sorted(
        json.loads(call["function"]["arguments"])["item"]
        for ordinal in range(rounds)
        for call in responses.round_calls(ordinal)
        if call["function"]["name"] == "lookup"
    )
    assert sorted(item for name, item in lookups.calls if name == "lookup") == expected_reads
    # No duplicate external writes: one remote call per gated notice.
    assert sorted(body["item"] for body in sent) == writes

    async with r.uow(r.auth) as work:
        operations = (
            await work.db_session.execute(
                text(
                    "SELECT o.invocation_id, o.idempotency_key, count(rc.receipt_id) "
                    "FROM execution_effect_operations o "
                    "LEFT JOIN execution_effect_receipts rc ON rc.operation_id = o.operation_id "
                    "WHERE o.run_id = :run GROUP BY o.invocation_id, o.idempotency_key"
                ),
                {"run": str(done.run_id)},
            )
        ).all()
        retried = await work.db_session.scalar(
            text(
                "SELECT count(*) FROM execution_events "
                "WHERE event_type = 'RunRetried' AND stream_id = :run"
            ),
            {"run": str(done.run_id)},
        )
        requested = (
            await work.db_session.execute(
                text(
                    "SELECT internal_payload FROM execution_events "
                    "WHERE event_type = 'ActivityRequested' AND stream_id = :run"
                ),
                {"run": str(done.run_id)},
            )
        ).scalars()
        subjects = {}
        for internal in requested:
            subject = (internal.get("input_payload") or {}).get("subject")
            if subject:
                parsed = ToolApprovalSubject.model_validate(subject)
                subjects[parsed.invocation_id] = parsed
    assert retried == 0
    # Phase-1 identities: one operation and one receipt per notice, keyed by its invocation.
    assert len(operations) == 10
    assert all(key == f"inv:{invocation}" for invocation, key, _ in operations)
    assert all(count >= 1 for _, _, count in operations), operations
    assert sum(count for _, _, count in operations) == 10
    # Approval identities: every decided entry is exactly the subject the call ran under.
    notice_approvals = [e for e in approved if e.subject_label == "send_notice"]
    assert len(notice_approvals) == 10
    assert {e.invocation_id for e in notice_approvals} == {inv for inv, _, _ in operations}
    for entry in notice_approvals:
        assert subjects[entry.invocation_id].digest == entry.subject_digest
    assert len({e.subject_digest for e in approved}) == len(approved)
    # Each declared round batch reached a model manifest.
    batch_digests = {item.batch_digest for item in done.rounds}
    assert len(done.rounds) == rounds
    assert all(batch_digests)
    assert batch_digests <= {m.round_batch_digest for m in manifests}
    # Plan and delegation ran inside the long Run.
    assert done.plan_head is not None
    assert done.plan_head.version == 2
    (delegation,) = done.delegations
    assert delegation.status == "completed"
    assert len(responses.child) == 1
    # HF3 read budget for every prepare; peak and per-round growth are recorded.
    reads = r.preparation_reads
    assert all(item["read_bytes"] <= 8388608 for item in reads)
    peak = max(item["read_bytes"] for item in reads)
    by_round = {}
    for item in reads:
        if isinstance(item.get("round"), int):
            by_round[item["round"]] = max(by_round.get(item["round"], 0), item["read_bytes"])
    early, late = min(k for k in by_round if k >= 25), max(by_round)
    growth = (by_round[late] - by_round[early]) / max(1, late - early)
    request.node.user_properties.extend(
        [
            ("tool_rounds", rounds),
            ("prepare_read_max_bytes", peak),
            ("prepare_read_growth_bytes_per_round", round(growth)),
            ("raw_preparation_samples", json.dumps(reads)),
        ]
    )
    print(f"prepare_read_max={peak} growth_per_round={growth:.0f}", flush=True)
