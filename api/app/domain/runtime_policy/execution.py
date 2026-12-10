"""Immutable policy values frozen into newly admitted Runs."""

from enum import StrEnum
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _ExecutionPolicyModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AgentDelegationPolicy(_ExecutionPolicyModel):
    max_depth: int = Field(default=1, ge=1, le=2)
    max_fanout: int = Field(default=4, ge=1, le=16)
    default_budget_fraction: float = Field(default=0.25, gt=0, le=1)


class AgentExecutionPolicy(_ExecutionPolicyModel):
    # Added after the b1e268a1 baseline; see ``canonical_policy_payload``.
    POST_BASELINE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "parallel_tool_calls",
            "max_tool_calls_per_round",
            "retrieval_mode",
            "plan_required",
            "plan_threshold_rounds",
            "tool_schema_budget_tokens",
            "tool_search_threshold",
            "code_tool_callbacks_max",
            "run_token_cap",
            "max_attempts",
            "stream_reasoning_summary",
            "delegation",
        }
    )

    max_iterations: int = Field(default=12, ge=1, le=1000)
    max_retries: int = Field(default=2, ge=0, le=10)
    parallel_tool_calls: int = Field(default=4, ge=1, le=8)
    max_tool_calls_per_round: int = Field(default=16, ge=1, le=16)
    retrieval_mode: Literal["always", "on_demand", "off"] = "on_demand"
    plan_required: bool = False
    plan_threshold_rounds: int = Field(default=6, ge=1, le=1000)
    tool_schema_budget_tokens: int = Field(default=8192, ge=1024, le=131072)
    tool_search_threshold: int = Field(default=12, ge=1, le=512)
    code_tool_callbacks_max: int = Field(default=50, ge=1, le=500)
    run_token_cap: int = Field(default=2_000_000, ge=1000)
    max_attempts: int = Field(default=3, ge=1, le=10)
    stream_reasoning_summary: bool = False
    delegation: AgentDelegationPolicy = Field(default_factory=AgentDelegationPolicy)


class ModelResiliencePolicy(_ExecutionPolicyModel):
    enabled: bool = True
    fallback_enabled: bool = False
    allow_cross_provider_fallback: bool = False
    fallback_on_quota_exceeded: bool = True
    allow_cross_provider_fallback_on_quota: bool = True
    max_attempts_per_call: int = Field(default=3, ge=1, le=10)
    max_call_budget_seconds: float = Field(default=120.0, gt=0, le=600)
    breaker_window_seconds: int = Field(default=60, ge=1, le=3_600)
    breaker_error_threshold: int = Field(default=5, ge=1, le=100)
    breaker_open_ttl_seconds: int = Field(default=60, ge=1, le=3_600)
    breaker_halfopen_probe_timeout_seconds: int = Field(default=10, ge=1, le=60)
    fast_fail_on_open_circuit: bool = True


class ActivityExecutionPolicy(_ExecutionPolicyModel):
    tool_timeout_seconds: int = Field(default=120, ge=1, le=86_400)
    mcp_connect_timeout_seconds: int = Field(default=30, ge=1, le=3_600)


class MemoryExecutionPolicy(_ExecutionPolicyModel):
    POST_BASELINE_FIELDS: ClassVar[frozenset[str]] = frozenset({"recall_mode"})

    recall_limit: int = Field(default=20, ge=1, le=100)
    recall_mode: Literal["always", "on_demand", "off"] = "always"
    vector_enabled: bool = False


class KnowledgeChunkPolicy(_ExecutionPolicyModel):
    parent_max_chars: int = Field(default=2_000, gt=100, le=20_000)
    child_max_chars: int = Field(default=400, gt=50, le=5_000)
    overlap: int = Field(default=50, ge=0, le=1_000)

    @model_validator(mode="after")
    def validate_chunk_relationships(self) -> "KnowledgeChunkPolicy":
        if self.child_max_chars > self.parent_max_chars:
            raise ValueError("child_max_chars must not exceed parent_max_chars")
        if self.overlap >= self.child_max_chars:
            raise ValueError("overlap must be smaller than child_max_chars")
        return self


class KnowledgeRetrievalPolicy(_ExecutionPolicyModel):
    vector_top_k: int = Field(default=20, ge=1, le=100)
    bm25_top_k: int = Field(default=20, ge=1, le=100)
    rrf_k: int = Field(default=60, ge=1, le=1_000)
    final_top_k: int = Field(default=8, ge=1, le=30)


class KnowledgeRerankPolicy(_ExecutionPolicyModel):
    enabled: bool = True
    timeout_seconds: float = Field(default=30.0, gt=0, le=180)


class KnowledgeGraphRagPolicy(_ExecutionPolicyModel):
    enabled: bool = True
    max_parent_chunks_per_doc: int = Field(default=200, ge=0, le=5_000)
    concurrency: int = Field(default=3, ge=1, le=20)
    max_chunks: int = Field(default=10_000, ge=1, le=1_000_000)
    max_llm_calls: int = Field(default=10_000, ge=1, le=1_000_000)
    max_tokens: int = Field(default=1_000_000, ge=1, le=1_000_000_000)
    deadline_seconds: float = Field(default=300.0, gt=0, le=3_600)


class KnowledgeOcrMode(StrEnum):
    VISION_LLM = "vision_llm"
    RAPIDOCR = "rapidocr"
    OFF = "off"


class KnowledgeOcrPolicy(_ExecutionPolicyModel):
    mode: KnowledgeOcrMode = KnowledgeOcrMode.VISION_LLM
    max_pages: int = Field(default=50, ge=0, le=1_000)


class KnowledgeDocumentPolicy(_ExecutionPolicyModel):
    max_bytes: int = Field(default=50 * 1_024 * 1_024, ge=1, le=500 * 1_024 * 1_024)
    max_pages: int = Field(default=1_000, ge=1, le=10_000)


class KnowledgeBaseExecutionPolicy(_ExecutionPolicyModel):
    vector_enabled: bool = True
    chunk: KnowledgeChunkPolicy = Field(default_factory=KnowledgeChunkPolicy)
    retrieval: KnowledgeRetrievalPolicy = Field(default_factory=KnowledgeRetrievalPolicy)
    rerank: KnowledgeRerankPolicy = Field(default_factory=KnowledgeRerankPolicy)
    graphrag: KnowledgeGraphRagPolicy = Field(default_factory=KnowledgeGraphRagPolicy)
    ocr: KnowledgeOcrPolicy = Field(default_factory=KnowledgeOcrPolicy)
    document: KnowledgeDocumentPolicy = Field(default_factory=KnowledgeDocumentPolicy)


class GovernanceEscalationPolicy(_ExecutionPolicyModel):
    at_fraction: float = Field(default=0.75, gt=0, lt=1)
    chain: tuple[Literal["approver_group", "team_owner", "webhook"], ...] = (
        "approver_group",
        "team_owner",
        "webhook",
    )
    # Escalation chain's external hop; validated against the outbound SSRF
    # policy again at send time, never written to events or logs.
    webhook_url: str | None = Field(default=None, max_length=2048, pattern=r"^https?://\S+$")


class GovernanceExecutionPolicy(_ExecutionPolicyModel):
    tiers: Literal["baseline", "template"] = "baseline"
    self_approval: Literal["policy", "deny"] = "policy"
    quorum: int = Field(default=2, ge=2, le=5)
    # ``cancel_run`` keeps the pre-governance behaviour (an expired approval
    # cancels the Run); ``decline_with_feedback`` / ``extend_once`` are opt-in.
    on_expire: Literal["cancel_run", "decline_with_feedback", "extend_once"] = "cancel_run"
    escalation: GovernanceEscalationPolicy = Field(default_factory=GovernanceEscalationPolicy)
    require_preview: bool = False
    # Published workspace Cedar revision; ``None`` selects the built-in ``tiers`` text.
    cedar_revision_digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")


class SafetyExecutionPolicy(_ExecutionPolicyModel):
    """Untrusted-content safety for model-visible tool output (P4-07).

    ``secret_scan`` redacts secret spans from tool results before they enter
    a model context (the formal result is unchanged). ``injection_detector``:
    ``heuristic`` records a deterministic suspicion score in the context
    manifest and the policy request; ``external`` also sends the (redacted)
    untrusted text to ``external_endpoint`` from the read-only
    ``safety.classify`` Activity (Agent definition v5), whose score at or
    above 0.75 raises the round's tool tiers by at most one and never denies
    (under ``governance.tiers == "baseline"`` never to T2), falling back to
    the heuristic score on any failure. Runs on definitions without
    ``safety.classify`` (Agent v1-v4, Ask) use the heuristic score only;
    admission logs a warning for them. ``off`` records nothing.
    """

    injection_detector: Literal["off", "heuristic", "external"] = "heuristic"
    # Validated against the outbound SSRF policy again at send time; never
    # written to logs or public data (it may carry a credential). The admin
    # Execution Policy API returns it unmasked to policy administrators, like
    # ``governance.escalation.webhook_url``: a masked read would break the
    # read-edit-publish round trip. Prefer endpoints without URL credentials.
    external_endpoint: str | None = Field(default=None, max_length=2048, pattern=r"^https?://\S+$")
    secret_scan: bool = True

    @model_validator(mode="after")
    def validate_external_endpoint(self) -> "SafetyExecutionPolicy":
        if self.injection_detector == "external" and self.external_endpoint is None:
            raise ValueError("injection_detector=external requires external_endpoint")
        return self


class ExecutionPolicy(_ExecutionPolicyModel):
    POST_BASELINE_FIELDS: ClassVar[frozenset[str]] = frozenset({"governance", "safety"})

    agent: AgentExecutionPolicy = Field(default_factory=AgentExecutionPolicy)
    model_resilience: ModelResiliencePolicy = Field(default_factory=ModelResiliencePolicy)
    activity: ActivityExecutionPolicy = Field(default_factory=ActivityExecutionPolicy)
    memory: MemoryExecutionPolicy = Field(default_factory=MemoryExecutionPolicy)
    knowledge_base: KnowledgeBaseExecutionPolicy = Field(
        default_factory=KnowledgeBaseExecutionPolicy
    )
    governance: GovernanceExecutionPolicy = Field(default_factory=GovernanceExecutionPolicy)
    safety: SafetyExecutionPolicy = Field(default_factory=SafetyExecutionPolicy)


def initial_execution_policy() -> ExecutionPolicy:
    """Seed a new installation without changing schema-v1 decoding defaults.

    Historical revisions and Run snapshots may omit fields whose original
    defaults participate in their canonical digest. Keep those defaults stable;
    the initial revision explicitly records the installation's basic KB mode.
    """
    return ExecutionPolicy(
        knowledge_base=KnowledgeBaseExecutionPolicy(
            vector_enabled=False,
            rerank=KnowledgeRerankPolicy(enabled=False),
            graphrag=KnowledgeGraphRagPolicy(enabled=False),
            ocr=KnowledgeOcrPolicy(mode=KnowledgeOcrMode.OFF),
        )
    )


__all__ = [
    "ActivityExecutionPolicy",
    "AgentDelegationPolicy",
    "AgentExecutionPolicy",
    "ExecutionPolicy",
    "GovernanceEscalationPolicy",
    "GovernanceExecutionPolicy",
    "KnowledgeBaseExecutionPolicy",
    "KnowledgeChunkPolicy",
    "KnowledgeDocumentPolicy",
    "KnowledgeGraphRagPolicy",
    "KnowledgeOcrMode",
    "KnowledgeOcrPolicy",
    "KnowledgeRerankPolicy",
    "KnowledgeRetrievalPolicy",
    "MemoryExecutionPolicy",
    "ModelResiliencePolicy",
    "SafetyExecutionPolicy",
    "initial_execution_policy",
]
