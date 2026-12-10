"""PolicyEvaluated facts feed v2 recording manifests and trajectory steps (phase 4)."""

from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pytest

from app.application.evaluation.recording_worker import policy_facts, with_policy_decisions
from app.application.evaluation.trajectory_builder import FORMAL_EVENT_TYPES, build_trajectory
from app.domain.evaluation.errors import ReplayMismatch
from app.domain.evaluation.recording import MatchRule, RecordingManifest, RecordingSlot
from app.domain.evaluation.trajectory import trajectory_digest
from app.domain.execution.tool_contract import RecordedContract
from app.domain.models.tool_policy import CONSERVATIVE_TOOL_POLICY
from app.domain.services.policy.model import RiskTier

RUN = UUID("10000000-0000-0000-0000-000000000001")
REVISION = "sha256:" + "1" * 64
TOOL_ACTIVITY = uuid5(NAMESPACE_URL, f"opencitadel:{RUN}:activity:0:tool:0:0:call-1")
INVOCATION = UUID(int=77)


def _contract(name):
    return RecordedContract(
        name=name,
        pack="test",
        schema_body={},
        policy=CONSERVATIVE_TOOL_POLICY,
        binding_revision="1",
        authority_revision="1",
    )


def _slot(contract):
    return RecordingSlot(
        id=uuid4(),
        tool=contract.name,
        contract_digest=contract.digest,
        match_key=uuid4().hex,
        rule=MatchRule(),
        branch="root",
        ordinal=0,
        object_id=uuid4(),
        result_digest="a" * 64,
        result_bytes=1,
        simulated_effect=True,
    )


def _manifest():
    write, retrieval = _contract("write"), _contract("__retrieval__")
    tool_slot, retrieval_slot = _slot(write), _slot(retrieval)
    manifest = RecordingManifest(
        id=uuid4(),
        job_id=uuid4(),
        source_run_id=RUN,
        catalog_fingerprint="fp",
        contracts=(write, retrieval),
        slots=(tool_slot, retrieval_slot),
        pins=(),
    )
    return manifest, tool_slot, retrieval_slot


def _events(tier="T2"):
    return [
        {
            "stream_version": 5,
            "event_type": "PolicyEvaluated",
            "payload": {
                "invocation_id": str(INVOCATION),
                "tier": tier,
                "policy_revision_digest": REVISION,
                "policy_input_digest": "sha256:" + "2" * 64,
                "matched_policy_ids": ["template.t2.irreversible"],
            },
        },
        {
            "stream_version": 6,
            "event_type": "ActivityRequested",
            "payload": {
                "activity_id": str(TOOL_ACTIVITY),
                "activity_type": "tool.call",
                "invocation_id": str(INVOCATION),
                "generation": 0,
                "attempt": 0,
                "round_index": 0,
                "public_data": {"name": "write", "tool_call_id": "call-1", "arguments": {}},
            },
        },
    ]


def test_formal_event_set_includes_policy_evaluated():
    assert "PolicyEvaluated" in FORMAL_EVENT_TYPES


def test_v2_manifest_writes_policy_decision_into_every_slot():
    manifest, tool_slot, retrieval_slot = _manifest()
    facts = policy_facts(_events())
    upgraded = with_policy_decisions(manifest, {tool_slot.id: str(TOOL_ACTIVITY)}, facts)

    assert upgraded.schema_version == 2
    decisions = {slot.id: slot.policy_decision for slot in upgraded.slots}
    assert decisions[tool_slot.id].tier == RiskTier.T2
    assert decisions[tool_slot.id].policy_revision_digest == REVISION
    # Kernel-internal retrieval is not policy governed: T0 under the frozen revision.
    assert decisions[retrieval_slot.id].tier == RiskTier.T0


def test_manifest_without_policy_facts_stays_v1():
    manifest, tool_slot, _ = _manifest()
    assert with_policy_decisions(manifest, {tool_slot.id: str(TOOL_ACTIVITY)}, {}) is manifest


def test_tool_slot_without_its_policy_fact_fails_recording():
    manifest, tool_slot, _ = _manifest()
    facts = {str(UUID(int=1)): ("T0", REVISION)}
    with pytest.raises(ReplayMismatch) as error:
        with_policy_decisions(manifest, {tool_slot.id: str(TOOL_ACTIVITY)}, facts)
    assert error.value.reason == "recording_policy_decision_missing"


def test_trajectory_step_policy_decision_from_policy_evaluated_and_absent_otherwise():
    events = _events(tier="T3")
    with_policy = build_trajectory(RUN, events, approvals=[], dispatches=[])
    without = build_trajectory(RUN, events[1:], approvals=[], dispatches=[])

    (step,) = with_policy.steps
    assert step.policy_decision == "deny"
    (plain,) = without.steps
    assert plain.policy_decision is None
    assert trajectory_digest(with_policy) != trajectory_digest(without)
    # Absent facts serialize exactly as before the field was filled.
    assert plain.model_dump(mode="json")["policy_decision"] is None
