# ruff: noqa: F401,F811 -- shared pytest fixture (counter)
"""P4-07 external injection detector wiring: definition v5, gate, handler, replay, tier cap."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import httpx
import pytest

from app.application.evaluation import replay_runtime as replay_module
from app.application.evaluation.context_recording import (
    SAFETY_RECORDING_TOOL,
    safety_recording_contract,
    safety_replay_group,
)
from app.application.evaluation.recording_worker import RecordingWorker
from app.application.execution import activity_types
from app.application.execution.activities import safety_classify
from app.application.execution.activities.safety_classify import (
    MAX_CLASSIFY_TOTAL_CHARS,
    SafetyClassifyActivityHandler,
    classification_digest,
    classify_texts,
)
from app.application.execution.decisions.agent_v3 import plan_agent_v3
from app.application.execution.decisions.base import activity_identity
from app.application.execution.decisions.context import context_gate
from app.application.execution.policy_evaluation import (
    PolicyEvaluationService,
    SafetyAssessment,
)
from app.application.execution.run_context import run_execution_context
from app.application.ports.injection_classifier import InjectionClassifierUnavailable
from app.composition.execution_definitions import build_code_definitions
from app.domain.evaluation.errors import ReplayMismatch
from app.domain.evaluation.recording import recording_key
from app.domain.execution.activity import ActivityContext
from app.domain.execution.context_models import ContextMessage, context_digest
from app.domain.execution.family import RunFamily
from app.domain.runtime_policy import ExecutionPolicy, SafetyExecutionPolicy
from app.domain.runtime_policy.execution import GovernanceExecutionPolicy
from app.domain.services.policy.model import RiskTier
from app.infrastructure.adapters.injection_classifier import SsrfSafeInjectionClassifier
from tests.app.application.execution.test_agent_v3_decisions import _settle
from tests.app.application.execution.test_family_decisions import NOW
from tests.app.application.execution.test_family_decisions import _state as family_state
from tests.app.application.execution.test_policy_evaluation import (
    SHELL_POLICY,
    _contract,
    _Revisions,
)
from tests.app.application.execution.test_safety_in_context import (
    EXTERNAL,
    INJECTION,
    KEY_BODY,
    PEM,
    _Classifier,
    _classify_context,
    _classify_request,
    _prepared,
    counter,
    kb_result,
    shell_unit,
)
from tests.app.execution_test_support import run_execution_context_for

REGISTRY = build_code_definitions()
DIGEST = "a" * 64


def _agent(version):
    return next(
        value
        for value in REGISTRY.manifests
        if value.family == RunFamily.AGENT and value.definition_version == version
    )


def _types(manifest):
    return {item.activity_type for item in manifest.handlers}


# --- definition and kernel wiring ---------------------------------------------------------


def test_agent_v5_is_v4_plus_safety_classify_and_v1_to_v4_are_unchanged():
    v4, v5 = _agent(4), _agent(5)
    assert _types(v5) == _types(v4) | {activity_types.SAFETY_CLASSIFY}
    assert all(activity_types.SAFETY_CLASSIFY not in _types(_agent(n)) for n in (1, 2, 3, 4))
    assert (v5.planner_version, v5.compiler_version, v5.context_protocol_version) == (
        "agent.v5",
        v4.compiler_version,
        v4.context_protocol_version,
    )
    assert v5.context_policy == v4.context_policy
    assert REGISTRY.resolve(v5.pin).planner is plan_agent_v3
    # Ask gains no classification definition.
    assert {
        value.definition_version for value in REGISTRY.manifests if value.family == RunFamily.ASK
    } == {1, 2, 3}


def test_kernel_registers_safety_classify_with_its_classifier_and_replay(monkeypatch):
    import app.composition.kernel as kernel

    handlers = []
    monkeypatch.setattr(kernel, "create_activity_registry", lambda *items: handlers.extend(items))
    shared = MagicMock()
    shared.context_runtime.handlers.return_value = ()
    classifier, replay = object(), object()
    kernel._build_activity_registry(shared, injection_classifier=classifier, replay=replay)
    [handler] = [item for item in handlers if isinstance(item, SafetyClassifyActivityHandler)]
    assert handler.activity_type == activity_types.SAFETY_CLASSIFY
    assert handler._classifier is classifier
    assert handler._replay is replay
    assert handler._objects is shared.activity_objects


def test_kernel_runtime_builds_the_ssrf_safe_classifier():
    import inspect

    import app.composition.kernel as kernel

    source = inspect.getsource(kernel.open_kernel_runtime)
    assert "injection_classifier=SsrfSafeInjectionClassifier(" in source
    assert "outbound_policy=outbound_network_policy(settings)" in source


# --- the context gate ---------------------------------------------------------------------


def _gate_state(version=5, safety=EXTERNAL):
    manifest = _agent(version)
    return family_state(
        RunFamily.AGENT,
        policy=ExecutionPolicy(safety=safety),
        definition_pin=manifest.pin,
        definition_manifest=manifest,
    )


def _gate(state, outcomes, round_index=0):
    return context_gate(
        state,
        run_execution_context(state),
        outcomes=outcomes,
        round_index=round_index,
        allow_tools=True,
        now=NOW,
    )


def _ready(state, outcomes, round_index, texts_digest=DIGEST):
    prepare = _gate(state, outcomes, round_index)
    assert prepare.command.payload["activity_type"] == activity_types.CONTEXT_PREPARE
    data = {"context_status": "ready", "context_digest": "e" * 64}
    if texts_digest is not None:
        data["safety_texts_digest"] = texts_digest
    return _settle(state, UUID(prepare.command.payload["activity_id"]), outcomes, data)


def test_gate_requests_safety_classify_keyed_by_the_untrusted_text_digest():
    outcomes = {}
    state = _ready(_gate_state(), outcomes, 0)
    gate = _gate(state, outcomes, 0)
    assert gate.pending
    payload = gate.command.payload
    assert payload["activity_type"] == activity_types.SAFETY_CLASSIFY
    assert UUID(payload["activity_id"]) == activity_identity(state, f"context:safety:{DIGEST}")
    assert payload["input_payload"]["texts_digest"] == DIGEST
    assert payload["input_payload"]["context_digest"] == "e" * 64
    assert payload["input_payload"]["context_ref"].startswith("result://")
    safety = {"suspicion_score": 0.9, "source": "external"}
    state = _settle(state, UUID(payload["activity_id"]), outcomes, {"safety": safety})
    ready = _gate(state, outcomes, 0)
    assert not ready.pending
    assert ready.safety == safety
    assert ready.digest == "e" * 64


def test_gate_reuses_the_classification_of_unchanged_untrusted_text():
    outcomes = {}
    state = _ready(_gate_state(), outcomes, 0)
    classify = _gate(state, outcomes, 0).command
    safety = {"suspicion_score": 0.2, "source": "external"}
    state = _settle(state, UUID(classify.payload["activity_id"]), outcomes, {"safety": safety})
    # The next round's context has the same untrusted text: no new call out.
    state = _ready(state, outcomes, 1)
    ready = _gate(state, outcomes, 1)
    assert not ready.pending
    assert ready.safety == safety
    # New untrusted text is classified again.
    state = _ready(state, outcomes, 2, texts_digest="b" * 64)
    assert _gate(state, outcomes, 2).command.payload["activity_type"] == (
        activity_types.SAFETY_CLASSIFY
    )


@pytest.mark.parametrize(
    ("version", "safety", "texts_digest"),
    [
        (4, EXTERNAL, DIGEST),  # v4 never classifies
        (5, SafetyExecutionPolicy(), DIGEST),  # heuristic detector
        (5, EXTERNAL, None),  # no untrusted text in the context
    ],
)
def test_gate_does_not_classify_without_v5_external_and_untrusted_text(
    version, safety, texts_digest
):
    outcomes = {}
    state = _ready(_gate_state(version, safety), outcomes, 0, texts_digest)
    ready = _gate(state, outcomes, 0)
    assert not ready.pending
    assert ready.safety is None


def test_gate_fails_open_on_a_failed_classification_but_not_on_a_replay_mismatch():
    outcomes = {}
    state = _ready(_gate_state(), outcomes, 0)
    classify = UUID(_gate(state, outcomes, 0).command.payload["activity_id"])
    failed = _settle(
        state, classify, outcomes, status="failed", failure_code="CONTEXT_MANIFEST_MISMATCH"
    )
    ready = _gate(failed, outcomes, 0)
    assert not ready.pending
    assert ready.safety is None
    mismatch = _settle(state, classify, outcomes, status="failed", failure_code="REPLAY_MISMATCH")
    stopped = _gate(mismatch, outcomes, 0)
    assert stopped.pending
    assert stopped.command.command_type == "FailRun"
    assert stopped.command.payload["failure_code"] == "REPLAY_MISMATCH"
    assert stopped.command.payload["retryable"] is False


def test_planner_hands_the_classification_to_model_call():
    from tests.app.application.execution.test_agent_v3_decisions import REGISTRY as V3
    from tests.app.application.execution.test_agent_v3_decisions import _next

    assert V3.resolve(_agent(5).pin).planner is plan_agent_v3
    outcomes = {}
    state = _gate_state()
    for _ in range(4):
        request = _next(state, outcomes)
        kind = request.payload["activity_type"]
        identity = UUID(request.payload["activity_id"])
        if kind == activity_types.MODEL_CALL:
            break
        data = {
            activity_types.CONTEXT_PREPARE: {
                "context_status": "ready",
                "context_digest": "e" * 64,
                "safety_texts_digest": DIGEST,
            },
            activity_types.SAFETY_CLASSIFY: {
                "safety": {"suspicion_score": 0.9, "source": "external"}
            },
        }.get(kind)
        state = _settle(state, identity, outcomes, data)
    assert request.payload["activity_type"] == activity_types.MODEL_CALL
    assert request.payload["input_payload"]["safety"] == {
        "suspicion_score": 0.9,
        "source": "external",
    }


# --- prepare digest and the handler ----------------------------------------------------------


def test_classification_digest_matches_what_is_sent_and_keeps_the_newest_text():
    manifest = SimpleNamespace(
        messages=(
            ContextMessage(role="user", content="the task"),
            *(
                ContextMessage(role="tool", tool_call_id=f"c{i}", content=f"{i}:" + "x" * 16_000)
                for i in range(6)
            ),
        )
    )
    texts = classify_texts(manifest)
    assert sum(map(len, texts)) <= MAX_CLASSIFY_TOTAL_CHARS
    # The bound cut the oldest result, never the newest.
    assert texts[-1].startswith("5:")
    assert not any(text.startswith("0:") for text in texts)
    assert classification_digest(manifest) == context_digest(texts)
    assert classification_digest(SimpleNamespace(messages=manifest.messages[:1])) is None


def _request(prepared, **extra):
    request = _classify_request(prepared)
    request.input_payload.update(extra)
    return request


@pytest.mark.asyncio
async def test_handler_records_the_result_object_for_recording(counter):
    prepared = await _prepared([shell_unit(f"{PEM}\n"), kb_result(INJECTION)])
    digest = classification_digest(prepared.manifest)
    classifier = _Classifier(score=0.9)
    outcome = await SafetyClassifyActivityHandler(
        objects=prepared.objects, classifier=classifier
    ).execute(_request(prepared, texts_digest=digest), _classify_context(prepared, EXTERNAL))
    assert outcome.status == "succeeded"
    body = await prepared.objects.load_result(outcome.result_ref)
    assert body == {
        "kind": "safety_classification",
        "safety": {"suspicion_score": 0.9, "source": "external"},
        "texts_digest": digest,
    }
    assert KEY_BODY not in json.dumps(body)
    # A digest that is not this context's untrusted text is refused.
    mismatch = await SafetyClassifyActivityHandler(
        objects=prepared.objects, classifier=classifier
    ).execute(_request(prepared, texts_digest="f" * 64), _classify_context(prepared, EXTERNAL))
    assert mismatch.failure_code == "CONTEXT_MANIFEST_MISMATCH"


class _Fallbacks:
    def __init__(self):
        self.added = []

    def add(self, amount=1, attributes=None):
        self.added.append((amount, dict(attributes or {})))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("timeout", "external_timeout"),
        ("refused", "external_refused"),
        ("transport", "external_unavailable"),
        ("http_status", "external_unavailable"),
        ("answer", "external_invalid"),
    ],
)
async def test_typed_classifier_failures_fall_back_with_a_reason_and_a_metric(
    reason, expected, counter, monkeypatch, caplog
):
    fallbacks = _Fallbacks()
    monkeypatch.setattr(safety_classify, "_FALLBACKS", fallbacks)
    prepared = await _prepared([kb_result(INJECTION)])
    classifier = _Classifier(error=InjectionClassifierUnavailable(reason, "failed: Error"))
    with caplog.at_level("WARNING", logger=safety_classify.__name__):
        outcome = await SafetyClassifyActivityHandler(
            objects=prepared.objects, classifier=classifier
        ).execute(_classify_request(prepared), _classify_context(prepared, EXTERNAL))
    assert outcome.status == "succeeded"
    assert outcome.decision_data["safety"] == {
        "suspicion_score": 0.5,
        "source": "heuristic",
        "fallback": expected,
    }
    assert fallbacks.added == [(1, {"reason": expected})]
    (record,) = caplog.records
    assert expected in record.getMessage()
    assert "classifier.example" not in record.getMessage()


class _Replay:
    def __init__(self, recorded=None, *, active=True):
        self.recorded, self._active, self.asked = recorded, active, []

    async def active(self, context):
        return self._active

    async def safety(self, request, context, *, texts_digest):
        self.asked.append(texts_digest)
        return self.recorded


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("recorded", "expected"),
    [
        (
            {"safety": {"suspicion_score": 0.95, "source": "external"}, "texts_digest": "x"},
            {"suspicion_score": 0.95, "source": "external"},
        ),
        (
            {"safety": {"suspicion_score": 0.5, "source": "heuristic", "fallback": "x"}},
            {"suspicion_score": 0.5, "source": "heuristic", "fallback": "x"},
        ),
        # No classification results in the recording: the heuristic fallback.
        (None, {"suspicion_score": 0.5, "source": "heuristic", "fallback": "replay_unrecorded"}),
    ],
)
async def test_replay_serves_the_recorded_result_and_never_calls_out(recorded, expected, counter):
    prepared = await _prepared([kb_result(INJECTION)])
    classifier, replay = _Classifier(score=0.1), _Replay(recorded)
    context = _classify_context(prepared, EXTERNAL, source_entity_type="evaluation_recorded_case")
    outcome = await SafetyClassifyActivityHandler(
        objects=prepared.objects, classifier=classifier, replay=replay
    ).execute(_classify_request(prepared), context)
    assert outcome.status == "succeeded"
    assert outcome.decision_data["safety"] == expected
    assert classifier.calls == []
    assert replay.asked == [classification_digest(prepared.manifest)]


@pytest.mark.asyncio
async def test_replay_of_an_invalid_recorded_result_is_a_mismatch(counter):
    prepared = await _prepared([kb_result(INJECTION)])
    replay = _Replay({"safety": {"suspicion_score": 7, "source": "external"}})
    outcome = await SafetyClassifyActivityHandler(
        objects=prepared.objects, classifier=_Classifier(), replay=replay
    ).execute(_classify_request(prepared), _classify_context(prepared, EXTERNAL))
    assert outcome.status == "failed"
    assert outcome.failure_code == "REPLAY_MISMATCH"


# --- recording and the replay runtime ----------------------------------------------------------


class _Lifecycle:
    def __init__(self):
        self.bodies = []

    async def put(self, auth, *, job_id, claim_token, body):
        self.bodies.append(body)
        return uuid4(), "c" * 64, len(body)


def _worker():
    service = SimpleNamespace(auth=lambda scope, principal: None)
    return RecordingWorker(service, _Lifecycle())


@pytest.mark.asyncio
async def test_recording_turns_a_captured_classification_into_one_slot_per_digest():
    worker = _worker()
    step = SimpleNamespace(step_id="step-1", parent_step_id=None)
    safety = {"suspicion_score": 0.95, "source": "external"}
    out = {"kind": "safety_classification", "safety": safety, "texts_digest": DIGEST}
    inp = {"request": {"texts_digest": DIGEST}}
    seen = set()
    contract, slot = await worker._safety_slot(
        None, None, {"id": uuid4()}, "token", step, inp, out, False, seen
    )
    assert contract == safety_recording_contract()
    assert contract.name == SAFETY_RECORDING_TOOL
    assert slot.parallel_group == safety_replay_group(DIGEST)
    assert slot.match_key == recording_key(
        contract.name,
        contract.digest,
        {"texts_digest": DIGEST},
        "root",
        0,
        parallel_group=safety_replay_group(DIGEST),
    )
    assert json.loads(worker.lifecycle.bodies[0]) == {"safety": safety, "texts_digest": DIGEST}
    # A second classification of the same text (a RetryRun generation) is the same slot.
    assert (
        await worker._safety_slot(None, None, {"id": uuid4()}, "t", step, inp, out, False, seen)
    ) is None
    # Nothing classified: nothing to replay.
    empty = {"kind": "safety_classification", "safety": safety}
    assert (
        await worker._safety_slot(None, None, {"id": uuid4()}, "t", step, {}, empty, False, set())
    ) is None
    for bad_inp, redacted in (({"request": {"texts_digest": "b" * 64}}, False), (inp, True)):
        with pytest.raises(ReplayMismatch):
            await worker._safety_slot(
                None, None, {"id": uuid4()}, "t", step, bad_inp, out, redacted, set()
            )


class _Authority:
    def __init__(self, contracts):
        self.manifest = SimpleNamespace(contracts=contracts)

    @asynccontextmanager
    async def open(self, context):
        yield SimpleNamespace(manifest=self.manifest)


@pytest.mark.asyncio
async def test_replay_runtime_serves_the_safety_slot_by_text_digest(monkeypatch):
    contract = safety_recording_contract()
    runtime = replay_module.ReplayRuntime(_Authority((contract,)), None, None)
    matched = []

    async def match(context, tool, digest, args, branch, ordinal, *, parallel_group=""):
        matched.append((tool, digest, args, branch, ordinal, parallel_group))
        return "result"

    async def read(context, contract_, result):
        assert result == "result"
        return {"safety": {"suspicion_score": 0.9, "source": "external"}}

    runtime.adapter.match = match
    monkeypatch.setattr(runtime, "_read", read)
    value = await runtime.safety(None, None, texts_digest=DIGEST)
    assert value["safety"]["suspicion_score"] == 0.9
    assert matched == [
        (
            SAFETY_RECORDING_TOOL,
            contract.digest,
            {"texts_digest": DIGEST},
            "root",
            0,
            safety_replay_group(DIGEST),
        )
    ]
    # A recording made without classification results: the caller falls back.
    bare = replay_module.ReplayRuntime(_Authority(()), None, None)
    assert await bare.safety(None, None, texts_digest=DIGEST) is None


# --- adapter typed failures -------------------------------------------------------------------


def _factory(handler):
    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=kwargs["timeout"])

    return factory


@pytest.mark.asyncio
async def test_classifier_adapter_failures_are_typed_without_the_url():
    async def slow(request):
        raise httpx.ReadTimeout("slow", request=request)

    async def broken(request):
        return httpx.Response(500)

    async def invalid(request):
        return httpx.Response(200, json={"score": 2})

    for handler, reason in ((slow, "timeout"), (broken, "http_status"), (invalid, "answer")):
        adapter = SsrfSafeInjectionClassifier(client_factory=_factory(handler))
        with pytest.raises(InjectionClassifierUnavailable) as raised:
            await adapter.classify("https://c.example/secret-token", ["a"])
        assert raised.value.reason == reason
        assert "secret-token" not in str(raised.value)
    refused = SsrfSafeInjectionClassifier(total_seconds=2.0, operation_seconds=1.0)
    with pytest.raises(InjectionClassifierUnavailable) as raised:
        await refused.classify("http://169.254.169.254/latest", ["a"])
    assert raised.value.reason == "refused"


# --- the baseline cap through the policy service --------------------------------------------


def _team_context(tiers):
    run = run_execution_context_for(
        "agent",
        owner_user_id=None,
        team_id="team-1",
        policy=ExecutionPolicy(governance=GovernanceExecutionPolicy(tiers=tiers)),
    )
    return ActivityContext(
        worker_id="worker",
        claim_generation=1,
        idempotency_key="claim",
        owner_user_id=None,
        team_id="team-1",
        run=run,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tiers", "raised_tier", "bumped"),
    [("baseline", RiskTier.T1, False), ("template", RiskTier.T2, True)],
)
async def test_team_t1_is_raised_to_t2_only_under_the_template_tiers(tiers, raised_tier, bumped):
    service = PolicyEvaluationService(cedar_revisions=_Revisions())
    context = _team_context(tiers)
    contract = _contract("shell_execute", SHELL_POLICY)
    plain = await service.evaluate_tool(
        subject=None,  # type: ignore[arg-type]
        contract=contract,
        arguments={},
        context=context,
    )
    assert (plain.outcome, plain.tier) == ("require_approval", RiskTier.T1)
    raised = await service.evaluate_tool(
        subject=None,  # type: ignore[arg-type]
        contract=contract,
        arguments={},
        context=context,
        safety=SafetyAssessment(score=0.95, bump=True),
    )
    # Never a deny; under the built-in baseline never a T2 a small team
    # could not approve.
    assert raised.outcome == "require_approval"
    assert raised.tier == raised_tier
    assert raised.tier_bumped_by_safety is bumped
    assert raised.suspicion_score == 0.95
    if bumped:
        assert raised.self_approval_permitted is False
