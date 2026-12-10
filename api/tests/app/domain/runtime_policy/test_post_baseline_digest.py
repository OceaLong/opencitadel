"""Fields added after the b1e268a1 baseline must not break stored digests.

The payloads below are exactly what b1e268a1 stored for its seed revisions
(``initial_execution_policy()`` / ``OperationsPolicy()``), with the digests that
commit computed for them.
"""

import json
from uuid import UUID

import pytest

from app.domain.execution.family import RunFamily
from app.domain.runtime_policy import (
    ActiveExecutionPolicy,
    AgentDelegationPolicy,
    AgentExecutionPolicy,
    DelegationOperationsPolicy,
    ExecutionPolicy,
    ExecutionPolicyRevision,
    GovernanceExecutionPolicy,
    MemoryExecutionPolicy,
    OperationsPolicy,
    RuntimePolicyHead,
    derive_run_policy_snapshot,
    initial_execution_policy,
    policy_digest,
    validate_run_policy_snapshot,
)
from tests.app.runtime_policy_cedar_support import NOW

BASELINE_EXECUTION = json.loads(
    '{"agent": {"max_iterations": 12, "max_retries": 2}, "model_resilience": {"enabled": true,'
    ' "fallback_enabled": false, "allow_cross_provider_fallback": false,'
    ' "fallback_on_quota_exceeded": true, "allow_cross_provider_fallback_on_quota": true,'
    ' "max_attempts_per_call": 3, "max_call_budget_seconds": 120.0,'
    ' "breaker_window_seconds": 60, "breaker_error_threshold": 5,'
    ' "breaker_open_ttl_seconds": 60, "breaker_halfopen_probe_timeout_seconds": 10,'
    ' "fast_fail_on_open_circuit": true}, "activity": {"tool_timeout_seconds": 120,'
    ' "mcp_connect_timeout_seconds": 30}, "memory": {"recall_limit": 20,'
    ' "vector_enabled": false}, "knowledge_base": {"vector_enabled": false, "chunk":'
    ' {"parent_max_chars": 2000, "child_max_chars": 400, "overlap": 50}, "retrieval":'
    ' {"vector_top_k": 20, "bm25_top_k": 20, "rrf_k": 60, "final_top_k": 8}, "rerank":'
    ' {"enabled": false, "timeout_seconds": 30.0}, "graphrag": {"enabled": false,'
    ' "max_parent_chunks_per_doc": 200, "concurrency": 3, "max_chunks": 10000,'
    ' "max_llm_calls": 10000, "max_tokens": 1000000, "deadline_seconds": 300.0}, "ocr":'
    ' {"mode": "off", "max_pages": 50}, "document": {"max_bytes": 52428800,'
    ' "max_pages": 1000}}}'
)
BASELINE_EXECUTION_DIGEST = (
    "sha256:9575b0c92b96f515637c9f8032ea7df3502bbe8fc68e08c9676398d9ce0c387b"
)
BASELINE_OPERATIONS = json.loads(
    '{"traffic": {"rate_limit_enabled": true, "requests_per_minute": 120,'
    ' "auth_requests_per_minute": 10, "session_stream_interval_seconds": 15}, "scheduler":'
    ' {"enabled": true, "poll_interval_seconds": 10.0, "max_concurrent_jobs": 5,'
    ' "leader_lease_seconds": 30, "webhook_idempotency_ttl_seconds": 600}, "patrol":'
    ' {"admission": "accepting", "remediation": "disabled"}, "approval":'
    ' {"ttl_minutes": 1440}, "sandbox": {"ttl_minutes": 60, "cleanup_interval_seconds": 300,'
    ' "memory_limit": "2g", "cpu_limit": 2.0, "pids_limit": 512, "pool_enabled": true,'
    ' "pool_size": 2, "idle_timeout_minutes": 30, "warmup_retry_interval_seconds": 0.5,'
    ' "warmup_max_retries": 30, "max_sandboxes_per_node": 4,'
    ' "max_dynamic_sandboxes_global": 0, "admission_min_host_available_mb": 3072,'
    ' "admission_reclaim_target_mb": 4096, "admission_poll_interval_seconds": 2.0,'
    ' "admission_settle_seconds": 8.0, "admission_reclaim_enabled": true,'
    ' "reclaim_leader_lease_seconds": 15}, "resource_gc": {"knowledge_base":'
    ' {"enabled": false, "retention_count": 10, "retention_min_days": 30,'
    ' "batch_size": 50}}, "patrol_retention": {"run_days": 30, "finding_days": 30,'
    ' "collector_evidence_days": 7, "cleanup_batch_size": 100}, "source_access":'
    ' {"url_allowlist": [], "url_denylist": []}}'
)
BASELINE_OPERATIONS_DIGEST = (
    "sha256:2d42237ea8512b2b5245ca9d6722bb0110439ee0c5a24228ae0cd5ff21de1aa5"
)


def test_baseline_payloads_hash_as_b1e268a1_did() -> None:
    assert policy_digest(1, BASELINE_EXECUTION) == BASELINE_EXECUTION_DIGEST
    assert policy_digest(1, BASELINE_OPERATIONS) == BASELINE_OPERATIONS_DIGEST


def test_baseline_revisions_load_with_their_stored_digest() -> None:
    execution = ExecutionPolicy.model_validate(BASELINE_EXECUTION)
    operations = OperationsPolicy.model_validate(BASELINE_OPERATIONS)
    assert policy_digest(1, execution) == BASELINE_EXECUTION_DIGEST
    assert policy_digest(1, operations) == BASELINE_OPERATIONS_DIGEST
    # Today's seed with default post-baseline fields is the same revision content.
    assert policy_digest(1, initial_execution_policy()) == BASELINE_EXECUTION_DIGEST
    assert policy_digest(1, OperationsPolicy()) == BASELINE_OPERATIONS_DIGEST


def test_baseline_run_snapshot_digest_is_unchanged() -> None:
    revision_id = UUID(int=7)
    execution = ExecutionPolicy.model_validate(BASELINE_EXECUTION)
    active = ActiveExecutionPolicy(
        head=RuntimePolicyHead(
            version=1,
            execution_revision_id=revision_id,
            operations_revision_id=UUID(int=8),
            updated_by="seed",
            updated_at=NOW,
        ),
        revision=ExecutionPolicyRevision(
            id=revision_id,
            sequence=1,
            schema_version=1,
            policy=execution,
            digest=BASELINE_EXECUTION_DIGEST,
            created_by="seed",
            note="baseline",
            created_at=NOW,
        ),
    )
    snapshot = derive_run_policy_snapshot(active, RunFamily.AGENT)
    kb = BASELINE_EXECUTION["knowledge_base"]
    baseline_material = {
        "execution_revision_id": str(revision_id),
        "execution_policy_digest": BASELINE_EXECUTION_DIGEST,
        "family": "agent",
        "common": {
            "activity": BASELINE_EXECUTION["activity"],
            "model_resilience": BASELINE_EXECUTION["model_resilience"],
            # Phase 4: Runs admitted now carry the persisted policy marker.
            "policy_governed": True,
        },
        "family_policy": {
            "kind": "agent",
            "agent": BASELINE_EXECUTION["agent"],
            "memory": BASELINE_EXECUTION["memory"],
            "knowledge_retrieval": {
                "vector_enabled": kb["vector_enabled"],
                "graph_enabled": kb["graphrag"]["enabled"],
                "retrieval": kb["retrieval"],
                "rerank": kb["rerank"],
            },
        },
    }
    assert snapshot.snapshot_digest == policy_digest(1, baseline_material)
    assert validate_run_policy_snapshot(snapshot) == snapshot
    # A snapshot stored by b1e268a1 (no marker, default False) still verifies
    # against the digest computed from the original baseline material.
    legacy_material = {
        **baseline_material,
        "common": {
            key: value
            for key, value in baseline_material["common"].items()
            if key != "policy_governed"
        },
    }
    stored = snapshot.model_dump(mode="json")
    stored["common"].pop("policy_governed")
    stored["snapshot_digest"] = policy_digest(1, legacy_material)
    legacy = type(snapshot).model_validate(stored)
    assert legacy.common.policy_governed is False
    assert validate_run_policy_snapshot(legacy) == legacy


def _with_agent(**changes) -> ExecutionPolicy:
    return ExecutionPolicy(agent=AgentExecutionPolicy(**changes))


@pytest.mark.parametrize(
    "changed",
    [
        _with_agent(parallel_tool_calls=2),
        _with_agent(max_tool_calls_per_round=8),
        _with_agent(retrieval_mode="always"),
        _with_agent(plan_required=True),
        _with_agent(plan_threshold_rounds=3),
        _with_agent(tool_schema_budget_tokens=4096),
        _with_agent(tool_search_threshold=6),
        _with_agent(code_tool_callbacks_max=10),
        _with_agent(run_token_cap=1000),
        _with_agent(max_attempts=1),
        _with_agent(stream_reasoning_summary=True),
        _with_agent(delegation=AgentDelegationPolicy(max_depth=2)),
        ExecutionPolicy(memory=MemoryExecutionPolicy(recall_mode="off")),
        ExecutionPolicy(governance=GovernanceExecutionPolicy(tiers="template")),
        ExecutionPolicy(
            governance=GovernanceExecutionPolicy(cedar_revision_digest="sha256:" + "b" * 64)
        ),
    ],
)
def test_non_default_post_baseline_execution_field_changes_digest(changed) -> None:
    assert policy_digest(1, changed) != policy_digest(1, ExecutionPolicy())
    stored = changed.model_dump(mode="json")
    assert policy_digest(1, ExecutionPolicy.model_validate(stored)) == policy_digest(1, changed)


def test_non_default_operations_delegation_changes_digest() -> None:
    changed = OperationsPolicy(delegation=DelegationOperationsPolicy(auto_approve_read_only=True))
    assert policy_digest(1, changed) != BASELINE_OPERATIONS_DIGEST


def _snapshot(policy: ExecutionPolicy):
    revision_id = UUID(int=9)
    active = ActiveExecutionPolicy(
        head=RuntimePolicyHead(
            version=1,
            execution_revision_id=revision_id,
            operations_revision_id=UUID(int=8),
            updated_by="seed",
            updated_at=NOW,
        ),
        revision=ExecutionPolicyRevision(
            id=revision_id,
            sequence=1,
            schema_version=1,
            policy=policy,
            digest=policy_digest(1, policy),
            created_by="seed",
            note="governed",
            created_at=NOW,
        ),
    )
    return derive_run_policy_snapshot(active, RunFamily.AGENT)


def test_run_snapshot_freezes_governance_and_omits_it_when_default() -> None:
    from app.domain.runtime_policy.snapshot import CommonRunPolicy

    assert "governance" in CommonRunPolicy.POST_BASELINE_FIELDS
    default = _snapshot(ExecutionPolicy())
    digest = "sha256:" + "c" * 64
    governed = _snapshot(
        ExecutionPolicy(governance=GovernanceExecutionPolicy(cedar_revision_digest=digest))
    )
    assert governed.common.governance.cedar_revision_digest == digest
    assert governed.snapshot_digest != default.snapshot_digest
    # A stored governed snapshot round-trips and verifies.
    stored = type(governed).model_validate(governed.model_dump(mode="json"))
    assert validate_run_policy_snapshot(stored) == stored
    # A snapshot stored before the field existed (no "governance" key) still verifies.
    legacy = default.model_dump(mode="json")
    legacy["common"].pop("governance")
    assert validate_run_policy_snapshot(type(default).model_validate(legacy))


def test_empty_kill_switch_leaves_operations_digest_unchanged() -> None:
    from app.domain.runtime_policy import KillSwitchPolicy

    assert "kill_switch" in OperationsPolicy.POST_BASELINE_FIELDS
    # An explicit empty kill switch is the baseline revision content.
    explicit = OperationsPolicy.model_validate(
        {
            **BASELINE_OPERATIONS,
            "kill_switch": {"tool_names": [], "integration_ids": [], "run_ids": []},
        }
    )
    assert policy_digest(1, explicit) == BASELINE_OPERATIONS_DIGEST
    # Any entry is new revision content.
    switched = OperationsPolicy(kill_switch=KillSwitchPolicy(tool_names=["shell_execute"]))
    assert policy_digest(1, switched) != BASELINE_OPERATIONS_DIGEST
    # Entry order and duplicates do not change the digest.
    run_a, run_b = UUID(int=1), UUID(int=2)
    assert policy_digest(
        1, OperationsPolicy(kill_switch=KillSwitchPolicy(run_ids=[run_b, run_a, run_a]))
    ) == policy_digest(1, OperationsPolicy(kill_switch=KillSwitchPolicy(run_ids=[run_a, run_b])))
