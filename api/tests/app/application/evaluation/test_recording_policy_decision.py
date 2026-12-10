from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.application.evaluation.recording_authority import RecordingAuthority
from app.domain.evaluation.errors import ReplayMismatch
from app.domain.evaluation.recording import (
    MatchRule,
    RecordedPolicyDecision,
    RecordingManifest,
    RecordingSlot,
)
from app.domain.execution.tool_contract import RecordedContract
from app.domain.models.tool_policy import (
    CONSERVATIVE_TOOL_POLICY,
    ApprovalMode,
    ToolCapability,
    ToolEffect,
    ToolExecutionPolicy,
    ToolIdempotency,
)
from app.domain.services.policy.model import RiskTier

DIGEST = "a" * 64


def _contract():
    return RecordedContract(
        name="write",
        pack="test",
        schema_body={},
        policy=CONSERVATIVE_TOOL_POLICY,
        binding_revision="1",
        authority_revision="1",
    )


def _slot(decision=None, tool="write", digest="c"):
    return RecordingSlot(
        id=uuid4(),
        tool=tool,
        contract_digest=digest,
        match_key=uuid4().hex,
        rule=MatchRule(),
        branch="root",
        ordinal=0,
        object_id=uuid4(),
        result_digest=DIGEST,
        result_bytes=1,
        simulated_effect=True,
        policy_decision=decision,
    )


def _policy(effect):
    return ToolExecutionPolicy(
        capability=ToolCapability.INTEGRATION_READ,
        effect=effect,
        idempotency=ToolIdempotency.SAFE,
        approval=ApprovalMode.NEVER,
    )


def _access(slots, approved, version=None):
    class Repo:
        async def approved(self, *args):
            return approved

    return SimpleNamespace(
        manifest=SimpleNamespace(
            slots=slots, schema_version=version or (2 if slots and slots[0].policy_decision else 1)
        ),
        repo=Repo(),
        scope=None,
    )


def test_recording_v2_slot_carries_policy_decision_and_v1_rejects_it():
    decision = RecordedPolicyDecision(tier=RiskTier.T1, policy_revision_digest="rev")
    contract = _contract()
    slot = _slot(decision, digest=contract.digest)
    base = {
        "id": uuid4(),
        "job_id": uuid4(),
        "source_run_id": uuid4(),
        "catalog_fingerprint": "f",
        "contracts": (contract,),
        "pins": (),
    }
    with pytest.raises(ValueError, match="requires_v2"):
        RecordingManifest(**base, slots=(slot,), schema_version=1)
    # v1 default parses without fabricated decision; v2 round-trips.
    assert RecordingManifest(**base, slots=()).schema_version == 1
    v2 = RecordingManifest(**base, slots=(slot,), schema_version=2)
    assert v2.slots[0].policy_decision == decision
    # v2 requires a decision on every slot: mixed or entirely missing is rejected.
    other = _slot(None, digest=contract.digest)
    for slots in ((slot, other), (other,)):
        with pytest.raises(ValueError, match="recording_policy_decision_missing"):
            RecordingManifest(**base, slots=slots, schema_version=2)
    assert _slot().policy_decision is None


@pytest.mark.asyncio
async def test_replay_gate_uses_policy_decision_tier_over_bool():
    authority = RecordingAuthority.__new__(RecordingAuthority)
    context = SimpleNamespace(run=SimpleNamespace(run_id=uuid4()), activity_id=uuid4())
    t0 = RecordedPolicyDecision(tier=RiskTier.T0, policy_revision_digest="r")
    t2 = RecordedPolicyDecision(tier=RiskTier.T2, policy_revision_digest="r")
    # T0 decision skips the gate even though the bool says approval is required.
    await authority.approve(
        _access([_slot(t0)], approved=False),
        context,
        _policy(ToolEffect.IRREVERSIBLE),
        tool="write",
    )
    # Non-T0 decision requires approval even though the bool says read-only.
    with pytest.raises(ReplayMismatch, match="current_approval_required"):
        await authority.approve(
            _access([_slot(t2)], approved=False),
            context,
            _policy(ToolEffect.READ_ONLY),
            tool="write",
        )
    await authority.approve(
        _access([_slot(t2)], approved=True), context, _policy(ToolEffect.READ_ONLY), tool="write"
    )
    # v1 recording (no decision) falls back to requires_approval().
    with pytest.raises(ReplayMismatch, match="current_approval_required"):
        await authority.approve(
            _access([_slot()], approved=False),
            context,
            _policy(ToolEffect.IRREVERSIBLE),
            tool="write",
        )
    await authority.approve(
        _access([_slot()], approved=False), context, _policy(ToolEffect.READ_ONLY), tool="write"
    )
