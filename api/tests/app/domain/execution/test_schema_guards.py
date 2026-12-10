"""CI guards for the schema-evolution rules in app/domain/execution/EVOLUTION.md.

These tests pin behavior that, if it drifts silently, invalidates persisted
data: canonical hashing bytes, the RunState field set vs. its snapshot
serializer version, and the aggregate's registry/evolve coverage.
"""

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from app.domain.execution.run import RunAggregate, RunState
from app.domain.execution.serialization import (
    canonical_json_bytes,
    canonical_state_hash,
)

# --- Golden canonical hashes -------------------------------------------------
#
# If either assertion fails without an intentional serialization change, a
# dependency upgrade (pydantic dump semantics, datetime formatting) has shifted
# the canonical byte form: every persisted event_hash / state_hash would then
# be judged corrupt. Fix the regression — do NOT re-pin these values casually.
# Re-pinning is only correct alongside a snapshot_serializer_version bump and
# (for event hashes) a data reset or explicit re-hash migration.

GOLDEN_STATE_HASH = "5c5fcbfaed49556bbdc98461f1f91a682640b1fb376224def230713797854717"
GOLDEN_JSON_HASH = "879a920caef5b535a825afec94c11844ae2b1027671deacea735423b426ba91b"
# Serializer 11 (2026-11-02): default RunState dump after the approval slot became
# the pending_approvals set and the round/plan/delegation/usage fields were added.
GOLDEN_STATE_HASH_V11 = "b2beb0c73763003b367031871553b85a4f052d1088f3bad3d5ea42cf63fc6eed"
# Serializer 12 (2026-12-01, phase 4): policy_evaluations and approval_activities
# joined the state; then (P4 Task 10, still unreleased serializer 12)
# approval_quorum. The pre-quorum v12 form stays byte-identical.
GOLDEN_STATE_HASH_V12_PRE_QUORUM = (
    "815dbe870583f5833b2f541971687ab3e8576aa8070c6cf4e6a0363e5cc82d3a"
)
# Then (P4 Task 13, still unreleased serializer 12) previews; the pre-preview
# v12 form stays byte-identical.
GOLDEN_STATE_HASH_V12_PRE_PREVIEW = (
    "2424f25beb85b8cede5a0d45d7bd6266a9694d519c536947bbf3f8da335c9038"
)
# Then (P4 Task 15, still unreleased serializer 12) revoked_grants; the
# pre-grant v12 form stays byte-identical.
GOLDEN_STATE_HASH_V12_PRE_GRANT = "5f61b99083871f780f4f62f28d5579ea1f2af0e8ebcb087adbfe3d3667de7003"
# Then (P4 decision ⑪, still unreleased serializer 12) approval_supersessions;
# the pre-supersession v12 form stays byte-identical.
GOLDEN_STATE_HASH_V12_PRE_SUPERSESSION = (
    "80eb77950a17e84ecf7bcfd6aeb15e0416ec4ae481a2cc6ebe0f51b45b79aa6a"
)
GOLDEN_STATE_HASH_V12 = "7dc65098fb9cf6e0880387faac4d95e1dfb3cc2eeb1f8a3f6357d7433fa00286"

# --- RunState field set per serializer version -------------------------------
#
# Changing RunState's fields without bumping snapshot_serializer_version leaves
# stale snapshots parseable-but-wrong (or noisily self-healing under the
# corruption metric). When you change the field set: bump the version in
# RunAggregate AND record the new pair here.

RUN_STATE_FIELDS_BY_SERIALIZER_VERSION = {
    4: (
        "active_activity_ids",
        "activity_failure_codes",
        "activity_generations",
        "activity_results",
        "approval_decisions",
        "correlation_id",
        "failure_code",
        "family",
        "owner_user_id",
        "parent_run_id",
        "pending_approval_activity_id",
        "pending_approval_id",
        "policy_snapshot",
        "requested_activities",
        "result_ref",
        "retry_generation",
        "run_id",
        "semantic_payload",
        "settled_activities",
        "source_entity_id",
        "source_entity_type",
        "started_activity_ids",
        "status",
        "stream_version",
        "team_id",
        "terminal_event_id",
        "wait_reason",
    ),
    # v5 (2026-09-04): approval_decisions tuples gained a feedback slot
    # (clarification cards) — same field names, incompatible inner shape.
    5: (
        "active_activity_ids",
        "activity_failure_codes",
        "activity_generations",
        "activity_results",
        "approval_decisions",
        "correlation_id",
        "failure_code",
        "family",
        "owner_user_id",
        "parent_run_id",
        "pending_approval_activity_id",
        "pending_approval_id",
        "policy_snapshot",
        "requested_activities",
        "result_ref",
        "retry_generation",
        "run_id",
        "semantic_payload",
        "settled_activities",
        "source_entity_id",
        "source_entity_type",
        "started_activity_ids",
        "status",
        "stream_version",
        "team_id",
        "terminal_event_id",
        "wait_reason",
    ),
}

RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[6] = tuple(
    sorted((*RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[5], "started_activity_claims"))
)


RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[7] = tuple(
    sorted(
        (
            *RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[6],
            "effect_operations",
            "pending_approval_subject_digest",
            "approval_subjects",
        )
    )
)

RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[8] = tuple(
    sorted(
        (*RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[7], "activity_subjects", "tool_intent_refreshes")
    )
)
RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[9] = tuple(
    sorted((*RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[8], "definition_pin"))
)
RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[10] = tuple(
    sorted((*RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[9], "definition_manifest"))
)
# v11 (2026-11-02): the single approval slot became the pending_approvals set;
# round batches, activity attempts, plan head, deferred tool exposure,
# delegations and the usage total joined the state.
RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[11] = tuple(
    sorted(
        (
            *(
                f
                for f in RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[10]
                if f
                not in {
                    "pending_approval_id",
                    "pending_approval_activity_id",
                    "pending_approval_subject_digest",
                }
            ),
            "pending_approvals",
            "rounds",
            "activity_attempts",
            "plan_head",
            "exposed_deferred_tools",
            "delegations",
            "usage_total",
        )
    )
)

# v12 (2026-12-01): PolicyEvaluated facts per invocation and the approval ->
# subject Activity map (second line of defence for require_approval verdicts);
# the counted T2 quorum votes of pending approvals (P4 Task 10).
RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[12] = tuple(
    sorted(
        (
            *RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[11],
            "policy_evaluations",
            "approval_activities",
            "approval_quorum",
            "previews",
            "revoked_grants",
            "approval_supersessions",
        )
    )
)

# Fields added after the frozen historical golden forms below; excluded so the
# v5/v6 byte assertions keep verifying canonical-byte stability.
_POST_V6_FIELDS = {
    "definition_pin",
    "definition_manifest",
    "effect_operations",
    "approval_subjects",
    "activity_subjects",
    "tool_intent_refreshes",
    "pending_approvals",
    "rounds",
    "activity_attempts",
    "plan_head",
    "exposed_deferred_tools",
    "delegations",
    "usage_total",
    "policy_evaluations",
    "approval_activities",
    "approval_quorum",
    "previews",
    "revoked_grants",
    "approval_supersessions",
}
# The v5 single approval slot, removed in v11; restored as null in the
# historical forms (canonical-byte stability, not field presence).
_V5_APPROVAL_SLOT: dict[str, None] = {
    "pending_approval_id": None,
    "pending_approval_activity_id": None,
}


def test_canonical_state_hash_golden_bytes() -> None:
    state = RunState(
        run_id=UUID("10000000-0000-0000-0000-0000000000aa"),
        activity_results=((UUID(int=5), 0, "object://r", "sum", "sha256:" + "ab" * 32),),
        settled_activities=((UUID(int=5), "succeeded", 0),),
        stream_version=7,
        owner_user_id="user-golden",
    )

    # Frozen v5 form remains byte-identical; the added nullable claim state is v6.
    historical = {
        **state.model_dump(mode="json", exclude={*_POST_V6_FIELDS, "started_activity_claims"}),
        **_V5_APPROVAL_SLOT,
    }
    assert canonical_state_hash(historical) == GOLDEN_STATE_HASH
    assert (
        canonical_state_hash(
            {**state.model_dump(mode="json", exclude=_POST_V6_FIELDS), **_V5_APPROVAL_SLOT}
        )
        == "d43fbc202289e7315f0abcd4d4e84e16c0b75a15c3881ae8f0feb998f6fe2d26"
    )


def test_p3_serializer_11_golden_state_hash() -> None:
    state = RunState(
        run_id=UUID("10000000-0000-0000-0000-0000000000aa"),
        stream_version=7,
        owner_user_id="user-golden",
    )

    # The v11 form stays byte-identical once the v12 field is set aside.
    v11 = state.model_dump(
        mode="json",
        exclude={
            "policy_evaluations",
            "approval_activities",
            "approval_quorum",
            "previews",
            "revoked_grants",
            "approval_supersessions",
        },
    )
    assert canonical_state_hash(v11) == GOLDEN_STATE_HASH_V11


def test_snapshot_serializer_version_bumped_and_golden_updated() -> None:
    state = RunState(
        run_id=UUID("10000000-0000-0000-0000-0000000000aa"),
        stream_version=7,
        owner_user_id="user-golden",
    )

    assert RunAggregate.snapshot_serializer_version == 12
    assert {"policy_evaluations", "approval_activities"} <= set(
        RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[12]
    )
    assert "policy_evaluations" not in RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[11]
    assert canonical_state_hash(state.model_dump(mode="json")) == GOLDEN_STATE_HASH_V12
    assert "approval_quorum" in RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[12]
    assert (
        canonical_state_hash(
            state.model_dump(
                mode="json",
                exclude={
                    "approval_quorum",
                    "previews",
                    "revoked_grants",
                    "approval_supersessions",
                },
            )
        )
        == GOLDEN_STATE_HASH_V12_PRE_QUORUM
    )
    assert "previews" in RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[12]
    assert (
        canonical_state_hash(
            state.model_dump(
                mode="json", exclude={"previews", "revoked_grants", "approval_supersessions"}
            )
        )
        == GOLDEN_STATE_HASH_V12_PRE_PREVIEW
    )
    assert "revoked_grants" in RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[12]
    assert (
        canonical_state_hash(
            state.model_dump(mode="json", exclude={"revoked_grants", "approval_supersessions"})
        )
        == GOLDEN_STATE_HASH_V12_PRE_GRANT
    )
    assert "approval_supersessions" in RUN_STATE_FIELDS_BY_SERIALIZER_VERSION[12]
    assert (
        canonical_state_hash(state.model_dump(mode="json", exclude={"approval_supersessions"}))
        == GOLDEN_STATE_HASH_V12_PRE_SUPERSESSION
    )


def test_canonical_json_bytes_golden_for_every_scalar_shape() -> None:
    value = {
        "s": "x",
        "i": 3,
        "f": 1.5,
        "b": True,
        "n": None,
        "dt": datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC),
        "u": UUID(int=9),
        "nested": {"list": [1, "two", {"k": "v"}]},
    }

    assert hashlib.sha256(canonical_json_bytes(value)).hexdigest() == GOLDEN_JSON_HASH


def test_run_state_field_set_matches_recorded_serializer_version() -> None:
    version = RunAggregate.snapshot_serializer_version
    recorded = RUN_STATE_FIELDS_BY_SERIALIZER_VERSION.get(version)

    assert recorded is not None, (
        f"snapshot_serializer_version {version} has no recorded RunState field "
        "set; record it in RUN_STATE_FIELDS_BY_SERIALIZER_VERSION"
    )
    assert tuple(sorted(RunState.model_fields)) == recorded, (
        "RunState's field set changed without bumping snapshot_serializer_version "
        "(see EVOLUTION.md)"
    )


def test_serializer_versions_are_never_reused() -> None:
    # A recorded historical version must not be re-recorded with new fields —
    # append a new version instead.
    assert len(RUN_STATE_FIELDS_BY_SERIALIZER_VERSION) == len(
        set(RUN_STATE_FIELDS_BY_SERIALIZER_VERSION)
    )
    assert max(RUN_STATE_FIELDS_BY_SERIALIZER_VERSION) == (RunAggregate.snapshot_serializer_version)


def test_aggregate_construction_self_checks_registry_coverage() -> None:
    # Constructing the aggregate runs _assert_registry_coverage; a divergence
    # between _EVENT_SPECS, _EVOLVED_EVENT_TYPES and the decide handlers would
    # raise here.
    aggregate = RunAggregate()

    assert aggregate.event_registry.registered_names()
    assert aggregate.command_registry.registered_names()
    for name in aggregate.command_registry.registered_names():
        assert callable(getattr(aggregate, f"_decide_{name}"))


def test_all_current_schemas_are_baseline_v1() -> None:
    # The 2026-09 greenfield reset: every event/command re-baselined at v1.
    # Future upgrades append versions with upcasters; latest_version moving
    # past 1 is expected then, but a baseline registered above 1 is not.
    aggregate = RunAggregate()
    for name in aggregate.event_registry.registered_names():
        assert aggregate.event_registry.latest_version(name) >= 1
    for name in aggregate.command_registry.registered_names():
        assert aggregate.command_registry.latest_version(name) >= 1


def test_p3_approval_batch_schema_versions_are_pinned() -> None:
    # 2026-11-04 approval batch (model A): appended versions, never re-baselined.
    aggregate = RunAggregate()
    commands = aggregate.command_registry
    events = aggregate.event_registry
    # Phase 4 (quorum) appended DecideApproval v4 and DecideApprovalBatch v2.
    assert commands.latest_version("DecideApproval") == 4
    assert commands.latest_version("DecideApprovalBatch") == 2
    # Phase 4 (on_expire) appended ExpireApproval v3; the P3 final review
    # (timer deferral backoff) v4.
    assert commands.latest_version("ExpireApproval") == 4
    assert events.latest_version("ApprovalDecided") == 3
    assert events.latest_version("ApprovalBatchExpired") == 1
    assert events.latest_version("ApprovalExpired") == 1
    # Phase 4 appended ApprovalRequested v3 and serializer 12 (see P4_* below).
    assert events.latest_version("ApprovalRequested") == 3
    assert RunAggregate.snapshot_serializer_version == 12


# Phase-3 schema surface that exists now. Extend these constants when later
# tasks register more names (tool exposure, plan version, delegation, usage v2).
P3_EVENT_NAMES = frozenset(
    {
        "RoundBatchDeclared",
        "ApprovalBatchRequested",
        "ApprovalBatchExpired",
        "ActivityAttemptScheduled",
        "ToolExposureChanged",
        "DelegationStarted",
        "DelegationCompleted",
        "DelegationFailed",
        "RunUsageAccrued",
        "PlanVersionProduced",
        "ApprovalTimerDeferred",
    }
)
P3_COMMAND_NAMES = frozenset(
    {
        "DeclareRoundBatch",
        "DecideApprovalBatch",
        "RetryActivity",
        "RecordToolExposure",
        "RecordPlanVersion",
    }
)
P3_LATEST_COMMAND_VERSIONS = {
    "RequestActivity": 5,
    "DecideApproval": 3,
    "ExpireApproval": 2,
    "MarkActivityOutcomeUnknown": 3,
}
# P3 final review I3 (deferred approval timers) appended these after phase 4.
P3_FINAL_COMMAND_VERSIONS = {"ExpireApproval": 4, "EscalateApproval": 2}
P3_LATEST_EVENT_VERSIONS = {
    "ActivityRequested": 5,
    "ApprovalDecided": 3,
    "ActivityOutcomeUnknown": 3,
}


def test_p3_all_phase3_events_and_commands_registered() -> None:
    aggregate = RunAggregate()
    events = aggregate.event_registry
    commands = aggregate.command_registry

    assert events.registered_names() >= P3_EVENT_NAMES
    assert commands.registered_names() >= P3_COMMAND_NAMES
    # Phase 4 appended later versions of some phase-3 names (see P4_* below).
    for name, version in {
        **P3_LATEST_COMMAND_VERSIONS,
        **P4_LATEST_COMMAND_VERSIONS,
        **P3_FINAL_COMMAND_VERSIONS,
    }.items():
        assert commands.latest_version(name) == version, name
    for name, version in {**P3_LATEST_EVENT_VERSIONS, **P4_LATEST_EVENT_VERSIONS}.items():
        assert events.latest_version(name) == version, name
    assert RunAggregate.snapshot_serializer_version == 12


def test_p3_registered_names_and_bumped_versions_are_documented_in_evolution() -> None:
    doc = Path(__file__).resolve().parents[4] / "app" / "domain" / "execution" / "EVOLUTION.md"
    content = doc.read_text(encoding="utf-8")

    marker = "## Phase-3 事件/命令清单"
    assert marker in content
    inventory = content.split(marker, 1)[1].split("\n## ", 1)[0]
    for name in sorted(P3_EVENT_NAMES | P3_COMMAND_NAMES):
        assert f"`{name}`" in inventory, name
    for name, version in {
        **P3_LATEST_COMMAND_VERSIONS,
        **P3_LATEST_EVENT_VERSIONS,
        **P3_FINAL_COMMAND_VERSIONS,
    }.items():
        assert f"`{name}` v{version}" in inventory, name


# Phase-4 schema surface (policy evaluation).
P4_EVENT_NAMES = frozenset(
    {
        "PolicyEvaluated",
        "ApprovalQuorumProgress",
        "ApprovalEscalated",
        "ApprovalExtended",
        "PreviewProduced",
        "GrantRevoked",
        "ApprovalSuperseded",
    }
)
P4_COMMAND_NAMES = frozenset({"EscalateApproval", "RevokeGrant"})
P4_LATEST_COMMAND_VERSIONS = {
    "RequestApproval": 3,
    "DeclareRoundBatch": 2,
    "DecideApproval": 4,
    "DecideApprovalBatch": 2,
    "ExpireApproval": 3,
}
P4_LATEST_EVENT_VERSIONS = {"ApprovalRequested": 3, "ApprovalBatchRequested": 2}


def test_p4_policy_evaluation_schema_is_registered_and_documented() -> None:
    aggregate = RunAggregate()
    assert aggregate.event_registry.registered_names() >= P4_EVENT_NAMES
    assert aggregate.command_registry.registered_names() >= P4_COMMAND_NAMES
    for name, version in {**P4_LATEST_COMMAND_VERSIONS, **P3_FINAL_COMMAND_VERSIONS}.items():
        assert aggregate.command_registry.latest_version(name) == version, name
    for name, version in P4_LATEST_EVENT_VERSIONS.items():
        assert aggregate.event_registry.latest_version(name) == version, name
    doc = Path(__file__).resolve().parents[4] / "app" / "domain" / "execution" / "EVOLUTION.md"
    content = doc.read_text(encoding="utf-8")
    inventory = content.split("## Phase-4 事件/命令清单", 1)[1].split("\n## ", 1)[0]
    for name in P4_EVENT_NAMES | P4_COMMAND_NAMES:
        assert f"`{name}`" in inventory, name
    for name, version in {**P4_LATEST_COMMAND_VERSIONS, **P4_LATEST_EVENT_VERSIONS}.items():
        assert f"`{name}` v{version}" in inventory, name
    assert "serializer 12" in inventory


def test_p4_request_approval_v2_upcasts_with_empty_policy_fields() -> None:
    aggregate = RunAggregate()
    v2 = {
        "approval_id": str(UUID(int=1)),
        "subject_activity_id": str(UUID(int=2)),
        "approval_kind": "tool_effect",
        "risk_summary": "r",
        "subject_label": "l",
        "subject": None,
        "subject_digest": None,
    }
    version, upcast = aggregate.command_registry.upcast("RequestApproval", 2, v2)
    assert version == 3
    assert upcast["tier"] is None
    assert upcast["policy_revision_digest"] is None
    assert upcast["preview_digest"] is None
    assert list(upcast["matched_policy_ids"]) == []


def test_evolution_rules_document_exists_and_names_this_guard() -> None:
    doc = Path(__file__).resolve().parents[4] / "app" / "domain" / "execution" / "EVOLUTION.md"
    content = doc.read_text(encoding="utf-8")

    assert "禁止重定基线" in content
    assert "test_schema_guards.py" in content


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_canonical_bytes_reject_non_finite_numbers(bad: float) -> None:
    with pytest.raises(ValueError, match="non-finite"):
        canonical_json_bytes({"x": bad})
