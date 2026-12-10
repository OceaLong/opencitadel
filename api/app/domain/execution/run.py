"""Pure production Run aggregate shared by every execution family."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.domain.execution.activity import ActivityRequest
from app.domain.execution.aggregate import Decision
from app.domain.execution.commands import (
    CommandEnvelope,
    JsonValue,
    deep_freeze_json,
)
from app.domain.execution.definition import DefinitionManifest, DefinitionPin, ImplementationVersion
from app.domain.execution.effect import (
    EFFECT_COMMAND_MODELS,
    EFFECT_EVENT_TYPES,
    EffectDispatchInternal,
    EffectFact,
    EffectPreparedInternal,
    EffectReceiptInternal,
    EffectState,
    decide_effect,
    evolve_effect,
)
from app.domain.execution.events import NewEvent, StoredEvent
from app.domain.execution.family import RunFamily
from app.domain.execution.preview import (
    PREVIEW_CHANGE_LIMIT,
    PREVIEW_SUMMARY_MAX_CHARS,
    TOOL_PREVIEW_CHANGED,
    preview_cycle_of,
)
from app.domain.execution.principal import grant_id_for
from app.domain.execution.registry import CommandRegistry, EventPayloads, EventRegistry
from app.domain.execution.run_budget import (
    DELEGATION_REFUSED,
    effective_max_rounds,
    effective_run_token_cap,
)
from app.domain.execution.run_plan import PlanHead, plan_id_for
from app.domain.execution.serialization import canonical_json_bytes
from app.domain.execution.timer import ScheduledCommandRequest
from app.domain.execution.tool_contract import ToolApprovalSubject
from app.domain.execution.tool_intent_refresh import RefreshToolIntent, ToolIntentRefreshRecord
from app.domain.models.tool_policy import CHILD_RUN_START_ACTIVITY, TOOL_CALL_ACTIVITY
from app.domain.runtime_policy.errors import RuntimePolicyIntegrityError
from app.domain.runtime_policy.snapshot import (
    RunPolicySnapshot,
    validate_run_policy_snapshot,
)
from app.domain.services.policy.model import PolicyDecision, RiskTier


class RunStatus(StrEnum):
    NEW = "new"
    QUEUED = "queued"
    RUNNING = "running"
    WAITING = "waiting"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATUSES = frozenset({RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED})

# Default human-approval time-to-live in minutes: the pure aggregate's fallback
# when the command carries no ttl_minutes. The configurable surface is
# ``OperationsPolicy.approval.ttl_minutes``, injected into RequestApproval
# payloads by the DecisionWorker at submit time.
DEFAULT_APPROVAL_TTL_MINUTES = 1440
# An approval timer that fires while its approval cannot be decided (the Run
# waits for something else) is scheduled again after an exponential backoff:
# 15 minutes after its first deferral, doubling, capped at 4 hours.
APPROVAL_TIMER_REARM = timedelta(minutes=15)
APPROVAL_TIMER_REARM_CAP = timedelta(hours=4)


def approval_timer_rearm_delay(deferrals: int) -> timedelta:
    """Backoff before a timer deferred ``deferrals`` times before fires again."""
    return min(APPROVAL_TIMER_REARM * (2 ** min(deferrals, 16)), APPROVAL_TIMER_REARM_CAP)


# Actor and feedback of the ``declined_with_feedback`` decision an expired
# approval records under ``governance.on_expire`` (Phase 4).
APPROVAL_EXPIRY_ACTOR = "system:approval-expiry"
APPROVAL_EXPIRY_FEEDBACK = "approval expired"

# Run-level retry backoff (D6): a retryable failure schedules a durable timer
# that delivers RetryRun after min(base * 2^retry_generation, cap) seconds.
# No jitter on purpose — decide() is a pure, deterministic function (its output
# participates in command idempotency and replay), so the same command must
# always schedule the same timer. Cross-replica thundering-herd concerns do not
# apply here: the timer row is unique per (run_id, retry_generation).
RETRY_BACKOFF_BASE_SECONDS = 5
RETRY_BACKOFF_CAP_SECONDS = 300


class InvalidRunTransitionError(ValueError):
    pass


class ExpectedStreamVersionError(ValueError):
    pass


class UnknownRunCommandError(ValueError):
    pass


def decision_data_digest(decision_data: dict[str, JsonValue]) -> str | None:
    """Digest binding an off-stream decision payload to its settlement event."""
    if not decision_data:
        return None
    return "sha256:" + hashlib.sha256(canonical_json_bytes(decision_data)).hexdigest()


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class RoundBatchRecord(_Payload):
    """One declared round batch: the tool calls a single model turn produced."""

    round_index: int
    originating_activity_id: UUID
    call_order: tuple[UUID, ...]
    batch_digest: str


class PendingApproval(_Payload):
    """One undecided approval; ``pending_approvals`` is the only approval slot."""

    approval_id: UUID
    subject_activity_id: UUID
    subject_digest: str | None
    batch_id: UUID | None
    # Distinct approvals this request needs (serializer 12, Phase 4): the
    # Run's frozen ``governance.quorum`` for a T2 that is not a clarification
    # card (the requester answers those), else 1. See ``required_approvals``.
    required_approvals: int = Field(default=1, ge=1, le=5)
    # Request facts the expiry and escalation timers act on (serializer 12,
    # Phase 4): clarification cards never escalate and keep the cancel
    # semantics on expiry; ``tier`` rides on ``ApprovalEscalated``. ``None``
    # only in states built before these fields (replay rebuilds them).
    approval_kind: str | None = None
    tier: RiskTier | None = None


_PreviewDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class ApprovalSupersededPayload(_Payload):
    """An approved intent whose send found a changed preview (P4 decision ⑪).

    Recorded with the ``TOOL_PREVIEW_CHANGED`` failure of the send Activity
    ``subject_activity_id``: nothing was sent and ``approval_id`` never
    authorizes anything again. ``changes`` counts the intent's consecutive
    preview changes (1 for the first); a re-approval is requested only below
    ``PREVIEW_CHANGE_LIMIT``, at the limit the intent fails
    ``TOOL_PREVIEW_UNSTABLE``. A tool call re-previews before its re-approval;
    a workflow step (remediation) carries the recomputed plan its re-approval
    binds (``preview_digest`` / ``preview_summary``, sanitized at production).
    """

    approval_id: UUID
    subject_activity_id: UUID
    subject_digest: _PreviewDigest | None = None
    changes: int = Field(ge=1, le=PREVIEW_CHANGE_LIMIT)
    reason: Literal["preview_changed"] = "preview_changed"
    preview_digest: _PreviewDigest | None = None
    preview_summary: Annotated[str, Field(max_length=PREVIEW_SUMMARY_MAX_CHARS)] | None = None

    @model_validator(mode="after")
    def _summary_needs_digest(self):
        if self.preview_summary is not None and self.preview_digest is None:
            raise ValueError("a superseding preview summary needs its digest")
        return self


class ApprovalSupersession(ApprovalSupersededPayload):
    """RunState record of one ``ApprovalSuperseded`` fact.

    ``superseded_by`` is the re-approval requested for the same intent (set by
    its ``ApprovalRequested``); at most one per superseded approval.
    """

    superseded_by: UUID | None = None


class DelegationRecord(_Payload):
    delegation_id: UUID
    invocation_id: UUID
    activity_id: UUID
    child_run_id: UUID
    budget_fraction: float
    # ``unknown``: the delegation's activity outcome is unknown (P3-07); its
    # fraction stays reserved and its child may still be running.
    status: Literal["started", "completed", "failed", "unknown"]


def delegation_identity(run_id: UUID, retry_generation: int, invocation_id: UUID) -> UUID:
    """``delegation_id``: stable across attempts of one invocation (P3-07)."""
    return uuid5(
        NAMESPACE_URL, f"opencitadel:{run_id}:delegation:{retry_generation}:{invocation_id}"
    )


def delegation_child_run_id(run_id: UUID, delegation_id: UUID) -> UUID:
    """The child Run a delegation admits: the identity its admission key reserves.

    Keyed by the delegation (so by retry generation): a retried Run starts a
    fresh child and never relabels an earlier generation's result. Equals
    ``run_id_for_idempotency_key(f"child:{run_id}:{delegation_id}")``.
    """
    return uuid5(NAMESPACE_URL, f"opencitadel:run:child:{run_id}:{delegation_id}")


class DelegationStartedPayload(_Payload):
    delegation_id: UUID
    invocation_id: UUID
    activity_id: UUID
    child_run_id: UUID
    budget_fraction: float = Field(gt=0, le=1)


class DelegationCompletedPayload(_Payload):
    delegation_id: UUID
    child_run_id: UUID


class DelegationFailedPayload(DelegationCompletedPayload):
    failure_code: Annotated[str, Field(min_length=1, max_length=128)]


class RunUsageAccruedPayload(_Payload):
    activity_id: UUID


class RunUsageAccruedInternal(_Payload):
    """Internal half of ``RunUsageAccrued`` (P3-07): the tokens one settlement charged.

    ``usage_tokens`` is a model call's provider-reported total (or, when the
    provider reported none, a conservative ``estimated`` count) or a child
    Run's ``usage_total`` (its whole delegation tree). The only source of
    ``RunState.usage_total``.
    """

    usage_tokens: int = Field(ge=0)
    source: Literal["model_call", "child_run"]
    estimated: bool = False


class RunState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: UUID
    family: RunFamily | None = None
    source_entity_type: str | None = None
    source_entity_id: str | None = None
    semantic_payload: dict[str, JsonValue] = Field(default_factory=dict)
    policy_snapshot: RunPolicySnapshot | None = None
    status: RunStatus = RunStatus.NEW
    active_activity_ids: tuple[UUID, ...] = ()
    started_activity_ids: tuple[UUID, ...] = ()
    started_activity_claims: tuple[tuple[UUID, int, int | None], ...] = ()
    activity_generations: tuple[tuple[UUID, int], ...] = ()
    settled_activities: tuple[tuple[UUID, str, int], ...] = ()
    activity_failure_codes: tuple[tuple[UUID, int, str], ...] = ()
    requested_activities: tuple[tuple[UUID, str, int], ...] = ()
    # (activity_id, generation, result_ref, result_summary, decision_digest).
    # The full decision payload lives off-stream on the operational activity
    # task row; the digest here binds it to the hash-chained event history.
    activity_results: tuple[tuple[UUID, int, str | None, str | None, str | None], ...] = ()
    effect_operations: tuple[EffectState, ...] = ()
    approval_subjects: tuple[tuple[UUID, UUID, str], ...] = ()
    activity_subjects: tuple[tuple[UUID, int, str], ...] = ()
    tool_intent_refreshes: tuple[ToolIntentRefreshRecord, ...] = ()
    # Undecided approvals, ordered by request. Replaces the serializer-10
    # single slot (pending_approval_id/_activity_id/_subject_digest).
    pending_approvals: tuple[PendingApproval, ...] = ()
    # (approval_id, decision, feedback). feedback carries the reviewer's note —
    # for clarification approvals it is the option the user picked, which the
    # planner injects back into the approved tool call.
    approval_decisions: tuple[tuple[UUID, str, str], ...] = ()
    retry_generation: int = 0
    wait_reason: str | None = None
    failure_code: str | None = None
    result_ref: str | None = None
    parent_run_id: UUID | None = None
    correlation_id: UUID | None = None
    owner_user_id: str | None = None
    team_id: str | None = None
    stream_version: int = 0
    terminal_event_id: UUID | None = None
    definition_pin: DefinitionPin | None = None
    definition_manifest: DefinitionManifest | None = None
    rounds: tuple[RoundBatchRecord, ...] = ()
    # (activity key, attempt count).
    activity_attempts: tuple[tuple[str, int], ...] = ()
    plan_head: PlanHead | None = None
    exposed_deferred_tools: tuple[str, ...] = ()
    delegations: tuple[DelegationRecord, ...] = ()
    usage_total: int = 0
    # (invocation_id, tier, policy_revision_digest) of every PolicyEvaluated fact.
    policy_evaluations: tuple[tuple[UUID, str, str], ...] = ()
    # (approval_id, subject_activity_id) of every approval request, including
    # clarification cards that have no subject digest yet.
    approval_activities: tuple[tuple[UUID, UUID], ...] = ()
    # (approval_id, approver user id): the counted approvals of a pending T2
    # approval still collecting its quorum, in vote order. Cleared once the
    # approval is decided or expires.
    approval_quorum: tuple[tuple[UUID, str], ...] = ()
    # (invocation_id, preview_digest) of every PreviewProduced fact: the dry
    # runs an approval subject (v2) may bind.
    previews: tuple[tuple[UUID, str], ...] = ()
    # grant_id of every GrantRevoked fact (P4-05): the delegated grants this
    # Run's requester (or its cancellation) withdrew.
    revoked_grants: tuple[UUID, ...] = ()
    # Every ApprovalSuperseded fact (P4 decision ⑪): approvals whose send found
    # a changed preview, with the re-approval requested for each.
    approval_supersessions: tuple[ApprovalSupersession, ...] = ()

    def pending_approval(self, approval_id: UUID) -> PendingApproval | None:
        return next(
            (item for item in self.pending_approvals if item.approval_id == approval_id),
            None,
        )

    @field_validator("semantic_payload", mode="after")
    @classmethod
    def _freeze_semantic_payload(
        cls,
        value: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        frozen = deep_freeze_json(value)
        assert isinstance(frozen, dict)
        return frozen


class ModelUsagePayload(_Payload):
    call_identity: UUID
    phase: Literal["dispatch", "settlement"]


class ArtifactProductionPayload(_Payload):
    operation_id: UUID
    artifact_id: UUID
    version: int = Field(ge=1)
    activity_id: UUID
    generation: int = Field(ge=0)
    claim_generation: int = Field(ge=1)

    @model_validator(mode="before")
    @classmethod
    def _experimental_v1_null(cls, value):
        # F05 preapproval tests briefly persisted an extra null field in v1.
        # Preserve the original six-field baseline and never infer authority
        # from that experimental shape. Other events and non-null v1 reject.
        if (
            "invocation_id" not in cls.model_fields
            and isinstance(value, dict)
            and "invocation_id" in value
        ):
            if value["invocation_id"] is not None:
                raise ValueError("v1 cannot establish invocation authority")
            return {key: item for key, item in value.items() if key != "invocation_id"}
        return value


class ArtifactProductionPayloadV2(ArtifactProductionPayload):
    invocation_id: UUID | None = None


class EmptyPayload(_Payload):
    pass


class CreateRunPayload(_Payload):
    family: RunFamily
    source_entity_type: Annotated[str, Field(min_length=1, max_length=64)]
    source_entity_id: Annotated[str, Field(min_length=1, max_length=255)]
    parent_run_id: UUID | None = None
    semantic_payload: dict[str, JsonValue]
    public_input: dict[str, JsonValue] = Field(default_factory=dict)
    policy_snapshot: RunPolicySnapshot


class RunCreatedPayload(_Payload):
    family: RunFamily
    source_entity_type: Annotated[str, Field(min_length=1, max_length=64)]
    source_entity_id: Annotated[str, Field(min_length=1, max_length=255)]
    parent_run_id: UUID | None = None
    input: dict[str, JsonValue] = Field(default_factory=dict)


class RunCreatedInternalPayload(_Payload):
    semantic_payload: dict[str, JsonValue] = Field(default_factory=dict)
    policy_snapshot: dict[str, JsonValue]


class CreateRunPayloadV2(CreateRunPayload):
    # Legacy records stay readable. A missing pin is never upgraded to latest;
    # production admission supplies an exact pin and routing rejects legacy work.
    definition_pin: DefinitionPin | None = None


class RunCreatedInternalPayloadV2(RunCreatedInternalPayload):
    definition_pin: DefinitionPin | None = None


class CreateRunPayloadV3(CreateRunPayloadV2):
    definition_manifest: DefinitionManifest | None = None


class RunCreatedInternalPayloadV3(RunCreatedInternalPayloadV2):
    definition_manifest: DefinitionManifest | None = None


class WaitRunPayload(_Payload):
    reason: Annotated[str, Field(min_length=1, max_length=128)]


class CompleteRunPayload(_Payload):
    result_ref: Annotated[str, Field(min_length=1)] | None = None


class FailRunPayload(_Payload):
    failure_code: Annotated[str, Field(min_length=1, max_length=128)]
    retryable: bool = False


class RunFailedPayload(_Payload):
    failure_code: Annotated[str, Field(min_length=1, max_length=128)]


class CancelRunPayload(_Payload):
    reason: Annotated[str, Field(min_length=1, max_length=128)] = "requested"


class RequestActivityPayload(_Payload):
    activity_id: UUID
    activity_type: Annotated[str, Field(min_length=1, max_length=128)]
    timeout_at: datetime
    input_ref: Annotated[str, Field(min_length=1)] | None = None
    input_digest: Annotated[str, Field(min_length=1, max_length=128)]
    input_payload: dict[str, JsonValue] = Field(default_factory=dict)
    public_data: dict[str, JsonValue] = Field(default_factory=dict)


class RequestActivityPayloadV2(RequestActivityPayload):
    parent_activity_id: UUID | None = None
    invocation_id: UUID | None = None


class RequestActivityPayloadV3(RequestActivityPayloadV2):
    subject_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class ActivityRequestedPayloadV3(RequestActivityPayloadV3):
    generation: int | None = Field(default=None, ge=0)


class RequestActivityPayloadV4(RequestActivityPayloadV3):
    handler_version: ImplementationVersion | None = None
    definition_digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None


class ActivityRequestedPayloadV4(RequestActivityPayloadV4):
    generation: int | None = Field(default=None, ge=0)


class ActivityRequestedPayloadV2(RequestActivityPayloadV2):
    generation: int | None = Field(default=None, ge=0)


class ActivityRequestedInternalPayload(_Payload):
    input_payload: dict[str, JsonValue] = Field(default_factory=dict)


class ActivityResultPayload(_Payload):
    activity_id: UUID
    generation: int = Field(ge=0)
    result_ref: Annotated[str, Field(min_length=1)] | None = None
    result_summary: Annotated[str, Field(max_length=4096)] | None = None
    decision_data: dict[str, JsonValue] = Field(default_factory=dict)
    public_data: dict[str, JsonValue] = Field(default_factory=dict)


class ActivityCompletedInternalPayload(_Payload):
    decision_digest: Annotated[str, Field(min_length=1, max_length=128)] | None = None


class ActivityFailurePayload(_Payload):
    activity_id: UUID
    generation: int = Field(ge=0)
    failure_code: Annotated[str, Field(min_length=1, max_length=128)]


class ActivityResultPayloadV2(ActivityResultPayload):
    claim_generation: int | None = Field(default=None, ge=1)


class ActivityFailurePayloadV2(ActivityFailurePayload):
    claim_generation: int | None = Field(default=None, ge=1)


class ActivityFailurePayloadV3(ActivityFailurePayloadV2):
    public_data: dict[str, JsonValue] = Field(default_factory=dict)


def _unknown_claim(payload):
    return {**payload, "claim_generation": None}


def _unknown_event_claim(payloads):
    return EventPayloads(public=_unknown_claim(payloads.public), internal=payloads.internal)


class RequestApprovalPayload(_Payload):
    approval_id: UUID
    subject_activity_id: UUID
    approval_kind: Annotated[str, Field(min_length=1, max_length=64)]
    risk_summary: Annotated[str, Field(min_length=1, max_length=1024)]
    subject_label: Annotated[str, Field(min_length=1, max_length=128)]
    # Bounds mirror OperationsPolicy.approval.ttl_minutes (1 minute .. 30 days).
    ttl_minutes: Annotated[int, Field(ge=1, le=43_200)] | None = None
    # Clarification approvals: selectable options the reviewer picks from
    # (rendered as the clarification card); the pick returns via
    # DecideApproval.feedback. Greenfield v1 extension (pre-release window).
    choices: tuple[Annotated[str, Field(min_length=1, max_length=200)], ...] | None = Field(
        default=None, max_length=6
    )


class DecideApprovalPayload(_Payload):
    approval_id: UUID
    decision: Literal["approved", "rejected"]
    actor_user_id: Annotated[str, Field(min_length=1, max_length=255)]
    feedback: Annotated[str, Field(max_length=2048)] = ""


class RequestApprovalPayloadV2(RequestApprovalPayload):
    public_preview: dict[str, JsonValue] = Field(default_factory=dict)
    subject: ToolApprovalSubject | None = None
    subject_digest: str | None = None

    @model_validator(mode="after")
    def _bound_subject(self):
        if (self.subject is None) != (self.subject_digest is None):
            raise ValueError("approval subject and digest must be paired")
        if self.subject is not None and self.subject.digest != self.subject_digest:
            raise ValueError("approval subject digest mismatch")
        return self


class ApprovalRequestedPayloadV2(RequestApprovalPayload):
    subject_digest: str | None = None
    public_preview: dict[str, JsonValue] = Field(default_factory=dict)


class ApprovalRequestedInternalV2(_Payload):
    subject: ToolApprovalSubject | None = None


class DecideApprovalPayloadV2(DecideApprovalPayload):
    expected_subject_digest: str | None = None


class ExpireApprovalPayload(_Payload):
    approval_id: UUID


class ExpireApprovalPayloadV2(ExpireApprovalPayload):
    # Batch timers address the whole approval batch: approval_id == batch_id.
    batch_id: UUID | None = None


ApprovalVerdict = Literal["approved", "rejected", "declined_with_feedback"]


class DecideApprovalPayloadV3(DecideApprovalPayloadV2):
    # declined_with_feedback records the reviewer's note without cancelling the
    # Run; the next context.prepare turns it into a TOOL_DECLINED placeholder.
    decision: ApprovalVerdict
    batch_id: UUID | None = None


class BatchDecisionItem(_Payload):
    approval_id: UUID
    expected_subject_digest: str | None
    decision: ApprovalVerdict
    feedback: Annotated[str, Field(max_length=2048)] = ""


class DecideApprovalBatchPayload(_Payload):
    batch_id: UUID
    actor_user_id: Annotated[str, Field(min_length=1, max_length=255)]
    decisions: tuple[BatchDecisionItem, ...] = Field(min_length=1, max_length=16)


class ApprovalBatchExpiredPayload(_Payload):
    batch_id: UUID
    approval_ids: tuple[UUID, ...] = Field(min_length=1, max_length=16)


class ExpireApprovalPayloadV3(ExpireApprovalPayloadV2):
    """Phase 4 ``on_expire``: the TTL an ``extend_once`` extension adds, and
    whether this timer is the extension's (a second expiry never extends)."""

    ttl_minutes: Annotated[int, Field(ge=1, le=43_200)] | None = None
    extended: bool = False


class ExpireApprovalPayloadV4(ExpireApprovalPayloadV3):
    """P3 final review I3: how often this timer was deferred because the
    approval could not be decided (drives the re-arm backoff)."""

    deferrals: int = Field(default=0, ge=0, le=1000)


class ApprovalExtendedPayload(_Payload):
    approval_id: UUID
    new_expires_at: datetime
    batch_id: UUID | None = None


EscalationLevel = Literal["approver_group", "team_owner", "webhook"]


class EscalateApprovalPayload(_Payload):
    # Batch timers address the whole approval batch: approval_id == batch_id.
    approval_id: UUID
    level: EscalationLevel
    batch_id: UUID | None = None


class EscalateApprovalPayloadV2(EscalateApprovalPayload):
    """P3 final review I3: deferrals of this timer (re-arm backoff)."""

    deferrals: int = Field(default=0, ge=0, le=1000)


class ApprovalTimerDeferredPayload(_Payload):
    """An approval timer fired while its approval could not be decided.

    The Run waited for something else (an unknown external outcome, a Run
    retry); the same timer is due again at ``due_at``. Identities only.
    """

    approval_id: UUID
    batch_id: UUID | None = None
    command_type: Literal["ExpireApproval", "EscalateApproval"]
    due_at: datetime


class ApprovalEscalatedPayload(_Payload):
    """A still-pending approval reached an escalation level (notice only).

    Carries identities, tier and level only -- never the subject, its
    arguments or the escalation webhook URL.
    """

    approval_id: UUID
    level: EscalationLevel
    batch_id: UUID | None = None
    tier: RiskTier | None = None


class RequestActivityPayloadV5(RequestActivityPayloadV4):
    attempt: int = Field(default=0, ge=0)
    round_index: int | None = Field(default=None, ge=0)
    concurrency_group: Annotated[str, Field(min_length=1, max_length=64)] | None = None


class ActivityRequestedPayloadV5(RequestActivityPayloadV5):
    generation: int | None = Field(default=None, ge=0)


class RoundBatchCallPayload(RequestActivityPayloadV5):
    requires_approval: bool = False
    dispatch_now: bool = False


class DeclareRoundBatchPayload(_Payload):
    round_index: int = Field(ge=0)
    originating_activity_id: UUID
    calls: tuple[RoundBatchCallPayload, ...] = Field(min_length=1, max_length=16)
    approvals: tuple[RequestApprovalPayloadV2, ...] = Field(default=(), max_length=16)
    batch_id: UUID | None = None
    # Bounds mirror OperationsPolicy.approval.ttl_minutes (1 minute .. 30 days).
    ttl_minutes: Annotated[int, Field(ge=1, le=43_200)] | None = None


class ApprovalBatchSubject(_Payload):
    approval_id: UUID
    subject_activity_id: UUID
    subject_digest: str | None
    subject_label: Annotated[str, Field(min_length=1, max_length=128)]
    risk_summary: Annotated[str, Field(min_length=1, max_length=1024)]
    approval_kind: Annotated[str, Field(min_length=1, max_length=64)]
    public_preview: dict[str, JsonValue] = Field(default_factory=dict)


class ApprovalBatchRequestedPayload(_Payload):
    batch_id: UUID
    subjects: tuple[ApprovalBatchSubject, ...] = Field(min_length=1, max_length=16)
    batch_digest: str
    expires_at: datetime
    lineage: dict[str, JsonValue] | None = None


class ApprovalBatchInternal(_Payload):
    subjects: tuple[ToolApprovalSubject | None, ...]


class RetryActivityPayload(_Payload):
    """Schedule the next attempt of one logical Activity after a backoff."""

    activity_key: Annotated[str, Field(min_length=1, max_length=256)]
    failed_activity_id: UUID
    attempt: int = Field(ge=1)
    backoff_seconds: int = Field(ge=0, le=300)


class ActivityAttemptScheduledPayload(_Payload):
    activity_key: Annotated[str, Field(min_length=1, max_length=256)]
    attempt: int = Field(ge=1)
    failed_activity_id: UUID
    due_at: datetime


_ToolName = Annotated[str, Field(min_length=1, max_length=255)]


class RecordToolExposurePayload(_Payload):
    """Deferred tools a round's tool_search hits expose from the next round on (P3-06)."""

    round_index: int = Field(ge=0)
    # tool_search returns at most 8 names per call, 16 calls per round.
    tool_names: tuple[_ToolName, ...] = Field(min_length=1, max_length=128)


class ToolExposureChangedPayload(_Payload):
    round_index: int = Field(ge=0)
    # The newly exposed names (sorted); exposed_total counts the whole set after.
    tool_names: tuple[_ToolName, ...] = Field(min_length=1, max_length=128)
    exposed_total: int = Field(ge=1)


class RecordPlanVersionPayload(_Payload):
    """A plan version a settled ``plan_write``/``plan_update`` call stored (P3-08).

    ``PlanVersionProduced`` carries the same shape; ``activity_id`` is the
    tool call whose trusted kernel state named the version.
    """

    plan_id: UUID
    version: int = Field(ge=1)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_from_round: int = Field(ge=0)
    activity_id: UUID


_PolicyDigest = Annotated[str, Field(min_length=1, max_length=128)]
_PolicyId = Annotated[str, Field(min_length=1, max_length=256)]
# Fields RequestApproval/ApprovalRequested v3 (and the batch subject v2) add;
# the upcasters fill exactly these defaults into older payloads.
POLICY_APPROVAL_DEFAULTS: dict[str, JsonValue] = {
    "tier": None,
    "policy_revision_digest": None,
    "policy_input_digest": None,
    "preview_digest": None,
    "matched_policy_ids": [],
    "self_approval_permitted": None,
    "credential_scopes": [],
    "preview_status": "none",
    "preview_summary": None,
    "supersedes_approval_id": None,
}


class ApprovalCredentialScope(_Payload):
    """One integration credential the approved call would use (approval card).

    Names only: the integration's name and the scope string. The model forbids
    any other key, so a credential value can never be frozen on an approval.
    """

    integration_name: Annotated[str, Field(min_length=1, max_length=128)]
    scope: Annotated[str, Field(min_length=1, max_length=256)]


class _PolicyApprovalFields(_Payload):
    """Policy evaluation an approval request was issued under (Phase 4)."""

    tier: RiskTier | None = None
    policy_revision_digest: _PolicyDigest | None = None
    # Needed for the PolicyEvaluated fact that precedes the request.
    policy_input_digest: _PolicyDigest | None = None
    preview_digest: _PolicyDigest | None = None
    matched_policy_ids: tuple[_PolicyId, ...] = Field(default=(), max_length=64)
    # PolicyDecision.self_approval_permitted, read by approver eligibility.
    # Optional within v3: requests issued before it was carried leave None and
    # decisions on them use the baseline self-approval rule.
    self_approval_permitted: bool | None = None
    # Credential scopes the call would use, for the approval card (P4-03):
    # frozen by ``freeze_calls`` from the tool's MCP server (``url`` /
    # ``header:<name>`` / ``env:<name>`` of each ``secret://`` reference);
    # empty for native and A2A tools.
    credential_scopes: tuple[ApprovalCredentialScope, ...] = Field(default=(), max_length=32)
    # Approval card preview (P4-04): "ready" binds ``preview_digest`` (and the
    # subject v2); "preview_unavailable" when the dry run failed or cannot run;
    # "none" when the tool has no preview. The summary is sanitized at production.
    # "changed" (decision ⑪) is a ready preview that replaces the one the
    # superseded approval ``supersedes_approval_id`` bound: the re-approval.
    preview_status: Literal["ready", "changed", "preview_unavailable", "none"] = "none"
    preview_summary: Annotated[str, Field(max_length=PREVIEW_SUMMARY_MAX_CHARS)] | None = None
    supersedes_approval_id: UUID | None = None

    @model_validator(mode="after")
    def _paired_policy_fields(self):
        present = {
            self.tier is not None,
            self.policy_revision_digest is not None,
            self.policy_input_digest is not None,
        }
        if len(present) != 1:
            raise ValueError("approval policy tier, revision and input digest must be paired")
        if self.self_approval_permitted is not None and self.tier is None:
            raise ValueError("self_approval_permitted requires a policy tier")
        ready = self.preview_status in {"ready", "changed"}
        if ready != (self.preview_digest is not None):
            raise ValueError("a ready preview status pairs with its preview digest")
        if self.preview_summary is not None and not ready:
            raise ValueError("a preview summary requires a ready preview")
        if (self.preview_status == "changed") != (self.supersedes_approval_id is not None):
            raise ValueError("a changed preview pairs with the approval it supersedes")
        return self


class RequestApprovalPayloadV3(_PolicyApprovalFields, RequestApprovalPayloadV2):
    pass


class ApprovalRequestedPayloadV3(_PolicyApprovalFields, ApprovalRequestedPayloadV2):
    pass


class ApprovalBatchSubjectV2(_PolicyApprovalFields, ApprovalBatchSubject):
    pass


class ApprovalBatchRequestedPayloadV2(ApprovalBatchRequestedPayload):
    subjects: tuple[ApprovalBatchSubjectV2, ...] = Field(min_length=1, max_length=16)


class DeclareRoundBatchPayloadV2(DeclareRoundBatchPayload):
    approvals: tuple[RequestApprovalPayloadV3, ...] = Field(default=(), max_length=16)


class PolicyEvaluatedPayload(_Payload):
    """One tool invocation's frozen policy evaluation, recorded before it is acted on."""

    invocation_id: UUID
    tier: RiskTier
    policy_revision_digest: _PolicyDigest
    policy_input_digest: _PolicyDigest
    matched_policy_ids: tuple[_PolicyId, ...] = Field(default=(), max_length=64)


class RevokeGrantPayload(_Payload):
    """Withdraw the Run's delegated grant (user revocation, Run cancellation).

    Command and ``GrantRevoked`` event share this shape: the grant identity
    (``grant_id_for(run_id, epoch)`` of this Run) and a reason code, nothing
    about the grant's scope.
    """

    grant_id: UUID
    epoch: int = Field(default=1, ge=1, le=1_000_000)
    reason: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")]


class PreviewProducedPayload(_Payload):
    """One invocation's ``tool.preview`` dry run (P4-04); the body stays off-stream."""

    invocation_id: UUID
    preview_digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    kind: Literal["dry_run", "diff", "plan"]
    summary: Annotated[str, Field(max_length=PREVIEW_SUMMARY_MAX_CHARS)]


_ApproverId = Annotated[str, Field(min_length=1, max_length=255)]
# ``GovernanceExecutionPolicy.quorum`` is at most 5, so a pending approval
# never holds more than four counted approvals.
_QUORUM_VOTERS_MAX = 5


class DecideApprovalPayloadV4(DecideApprovalPayloadV3):
    """Phase 4 quorum: earlier voters the deciding transaction found ineligible.

    The transaction that submits this vote re-checks, under the approver lock,
    every earlier vote on this approval (read from the event stream and the
    command inbox, never from a projection). ``revoked_approvers`` are those
    whose voter no longer stands; the Run drops their recorded votes. A vote
    the check did not see is kept, so a lagging read never drops a valid
    vote. Ignored by approvals that need one approval.
    """

    revoked_approvers: tuple[_ApproverId, ...] = Field(default=(), max_length=_QUORUM_VOTERS_MAX)


class BatchDecisionItemV2(BatchDecisionItem):
    revoked_approvers: tuple[_ApproverId, ...] = Field(default=(), max_length=_QUORUM_VOTERS_MAX)


class DecideApprovalBatchPayloadV2(DecideApprovalBatchPayload):
    decisions: tuple[BatchDecisionItemV2, ...] = Field(min_length=1, max_length=16)


class ApprovalQuorumProgressPayload(_Payload):
    """A counted approval of a T2 approval that has not reached its quorum yet.

    ``approvers`` are every approval counted after this vote (``approvals`` of
    ``required``); ``dropped_approvers`` are earlier votes whose voters lost
    their standing and no longer count.
    """

    approval_id: UUID
    approvals: int = Field(ge=1, le=_QUORUM_VOTERS_MAX)
    required: int = Field(ge=2, le=_QUORUM_VOTERS_MAX)
    actor_user_id: _ApproverId
    approvers: tuple[_ApproverId, ...] = Field(min_length=1, max_length=_QUORUM_VOTERS_MAX)
    dropped_approvers: tuple[_ApproverId, ...] = Field(default=(), max_length=_QUORUM_VOTERS_MAX)
    batch_id: UUID | None = None

    @model_validator(mode="after")
    def _consistent_count(self):
        if self.approvals != len(self.approvers) or len(set(self.approvers)) != self.approvals:
            raise ValueError("quorum approvals must count distinct approvers")
        if self.actor_user_id != self.approvers[-1] or self.approvals >= self.required:
            raise ValueError("quorum progress must record an unfinished vote by its actor")
        return self


_OUTCOME_TIERS = {
    "allow": {RiskTier.T0},
    "require_approval": {RiskTier.T1, RiskTier.T2},
    "deny": {RiskTier.T3},
}


def activity_policy_decision(input_payload: dict[str, JsonValue]) -> PolicyDecision | None:
    """The frozen ``policy_decision`` a tool.call Activity carries, validated."""
    raw = input_payload.get("policy_decision")
    if raw is None:
        return None
    try:
        decision = PolicyDecision.model_validate(raw)
    except ValidationError as exc:
        raise InvalidRunTransitionError("Activity policy decision is invalid") from exc
    if decision.tier not in _OUTCOME_TIERS[decision.outcome]:
        raise InvalidRunTransitionError("Activity policy outcome and tier disagree")
    return decision


def round_batch_digest(calls: tuple[RequestActivityPayloadV2, ...]) -> str:
    """Digest of a round's calls in declaration order (invocation, else activity)."""
    return hashlib.sha256(
        canonical_json_bytes([str(call.invocation_id or call.activity_id) for call in calls])
    ).hexdigest()


_COMMAND_PAYLOADS: dict[str, type[BaseModel]] = {
    "RecordModelUsage": ModelUsagePayload,
    "RecordArtifactVersionProduced": ArtifactProductionPayload,
    "CreateRun": CreateRunPayload,
    "StartRun": EmptyPayload,
    "WaitRun": WaitRunPayload,
    "ResumeRun": EmptyPayload,
    "RetryRun": EmptyPayload,
    "CompleteRun": CompleteRunPayload,
    "FailRun": FailRunPayload,
    "CancelRun": CancelRunPayload,
    "RequestActivity": RequestActivityPayload,
    "MarkActivityCallStarted": ActivityResultPayload,
    "CompleteActivity": ActivityResultPayload,
    "FailActivity": ActivityFailurePayload,
    "MarkActivityOutcomeUnknown": ActivityFailurePayload,
    "RequestApproval": RequestApprovalPayload,
    "DecideApproval": DecideApprovalPayload,
    "ExpireApproval": ExpireApprovalPayload,
    "RefreshToolIntent": RefreshToolIntent,
    "DeclareRoundBatch": DeclareRoundBatchPayload,
    "DecideApprovalBatch": DecideApprovalBatchPayload,
    "RetryActivity": RetryActivityPayload,
    "EscalateApproval": EscalateApprovalPayload,
    "RecordToolExposure": RecordToolExposurePayload,
    "RecordPlanVersion": RecordPlanVersionPayload,
    "RevokeGrant": RevokeGrantPayload,
}

_COMMAND_PAYLOADS.update(EFFECT_COMMAND_MODELS)

# name -> (public payload model, internal payload model). The internal model is
# mandatory: events with no internal data declare EmptyPayload, so accidental
# internal leakage fails at emit time instead of surfacing on a later replay.
_EVENT_SPECS: dict[str, tuple[type[BaseModel], type[BaseModel]]] = {
    "ModelUsageRecorded": (EmptyPayload, ModelUsagePayload),
    "ArtifactVersionProduced": (EmptyPayload, ArtifactProductionPayload),
    "RunCreated": (RunCreatedPayload, RunCreatedInternalPayload),
    "RunStarted": (EmptyPayload, EmptyPayload),
    "RunWaiting": (WaitRunPayload, EmptyPayload),
    "RunResumed": (EmptyPayload, EmptyPayload),
    "RunRetried": (EmptyPayload, EmptyPayload),
    "RunCompleted": (CompleteRunPayload, EmptyPayload),
    "RunFailed": (RunFailedPayload, EmptyPayload),
    "RunCancelled": (CancelRunPayload, EmptyPayload),
    "RunAttemptFailed": (FailRunPayload, EmptyPayload),
    "ActivityRequested": (RequestActivityPayload, ActivityRequestedInternalPayload),
    "ActivityCallStarted": (ActivityResultPayload, EmptyPayload),
    "ActivityCompleted": (ActivityResultPayload, ActivityCompletedInternalPayload),
    "ActivityFailed": (ActivityFailurePayload, EmptyPayload),
    "ActivityOutcomeUnknown": (ActivityFailurePayload, EmptyPayload),
    "ActivityCancelled": (ActivityFailurePayload, EmptyPayload),
    "ApprovalRequested": (RequestApprovalPayload, EmptyPayload),
    "ApprovalDecided": (DecideApprovalPayload, EmptyPayload),
    "ApprovalExpired": (ExpireApprovalPayload, EmptyPayload),
    "ToolIntentRefreshRequested": (ToolIntentRefreshRecord, EmptyPayload),
    "RoundBatchDeclared": (RoundBatchRecord, EmptyPayload),
    "ApprovalBatchRequested": (ApprovalBatchRequestedPayload, ApprovalBatchInternal),
    "ApprovalBatchExpired": (ApprovalBatchExpiredPayload, EmptyPayload),
    "ActivityAttemptScheduled": (ActivityAttemptScheduledPayload, EmptyPayload),
    "PolicyEvaluated": (PolicyEvaluatedPayload, EmptyPayload),
    "PreviewProduced": (PreviewProducedPayload, EmptyPayload),
    "ApprovalSuperseded": (ApprovalSupersededPayload, EmptyPayload),
    "ApprovalQuorumProgress": (ApprovalQuorumProgressPayload, EmptyPayload),
    "ApprovalEscalated": (ApprovalEscalatedPayload, EmptyPayload),
    "ApprovalExtended": (ApprovalExtendedPayload, EmptyPayload),
    "ApprovalTimerDeferred": (ApprovalTimerDeferredPayload, EmptyPayload),
    "ToolExposureChanged": (ToolExposureChangedPayload, EmptyPayload),
    "PlanVersionProduced": (RecordPlanVersionPayload, EmptyPayload),
    "GrantRevoked": (RevokeGrantPayload, EmptyPayload),
    "DelegationStarted": (DelegationStartedPayload, EmptyPayload),
    "DelegationCompleted": (DelegationCompletedPayload, EmptyPayload),
    "DelegationFailed": (DelegationFailedPayload, EmptyPayload),
    "RunUsageAccrued": (RunUsageAccruedPayload, RunUsageAccruedInternal),
}

for _effect_event in EFFECT_EVENT_TYPES:
    _EVENT_SPECS[_effect_event] = (
        EffectFact,
        EffectPreparedInternal
        if _effect_event == "EffectOperationPrepared"
        else EffectDispatchInternal
        if _effect_event == "EffectDispatchStarted"
        else EffectReceiptInternal
        if _effect_event
        in {
            "EffectReceiptRecorded",
            "EffectOutcomeObserved",
            "EffectManualResolutionAccepted",
            "EffectResultAttached",
            "EffectIntegrityConflict",
        }
        else EmptyPayload,
    )

# Every event type evolve() handles, maintained by hand next to the if-chain.
# The registry self-check in __init__ cross-references this set against
# _EVENT_SPECS, so registering an event without teaching evolve() about it (or
# vice versa) fails at aggregate construction instead of on a later replay.
_EVOLVED_EVENT_TYPES = frozenset(
    {
        "ModelUsageRecorded",
        "ArtifactVersionProduced",
        "RunCreated",
        "RunStarted",
        "RunWaiting",
        "RunResumed",
        "RunRetried",
        "RunCompleted",
        "RunFailed",
        "RunCancelled",
        "RunAttemptFailed",
        "ActivityRequested",
        "ActivityCallStarted",
        "ActivityCompleted",
        "ActivityFailed",
        "ActivityOutcomeUnknown",
        "ActivityCancelled",
        "ApprovalRequested",
        "ApprovalDecided",
        "ApprovalExpired",
        "ToolIntentRefreshRequested",
        "RoundBatchDeclared",
        "ApprovalBatchRequested",
        "ApprovalBatchExpired",
        "ActivityAttemptScheduled",
        "PolicyEvaluated",
        "PreviewProduced",
        "ApprovalSuperseded",
        "ApprovalQuorumProgress",
        "ApprovalEscalated",
        "ApprovalExtended",
        "ApprovalTimerDeferred",
        "ToolExposureChanged",
        "PlanVersionProduced",
        "GrantRevoked",
        "DelegationStarted",
        "DelegationCompleted",
        "DelegationFailed",
        "RunUsageAccrued",
    }
)


_EVOLVED_EVENT_TYPES = _EVOLVED_EVENT_TYPES | EFFECT_EVENT_TYPES


def expiry_declines(state: RunState, approval_kind: str | None) -> bool:
    """Whether an expired approval is declined with feedback (the Run goes on).

    Needs a frozen ``on_expire`` other than ``cancel_run`` (``extend_once``
    declines on its second expiry). Agent planners hand a declined call back
    to the model as ``TOOL_DECLINED``; the remediation planner ends the Run
    without sending (``approval_declined``). Other families keep the cancel
    semantics, and so does a clarification card (declining it would pass
    "approval expired" on as the picked option). Shared by the aggregate and
    the projector's notification wording.
    """
    snapshot = state.policy_snapshot
    on_expire = snapshot.common.governance.on_expire if snapshot is not None else "cancel_run"
    return (
        on_expire != "cancel_run"
        and state.family in {RunFamily.AGENT, RunFamily.REMEDIATION}
        and approval_kind is not None
        and approval_kind != "clarification"
    )


def required_approvals(state: RunState, tier: object, approval_kind: str) -> int:
    """Distinct ``approved`` votes an approval request needs (P4 T2 quorum).

    A T2 needs the Run's frozen ``governance.quorum`` (2 when the Run has no
    snapshot); a clarification card is the requester's question to answer and
    the T2 quorum applies to the final approval that follows it. Every other
    request needs one approval, as before.
    """
    if tier is None or RiskTier(str(tier)) != RiskTier.T2 or approval_kind == "clarification":
        return 1
    snapshot = state.policy_snapshot
    return snapshot.common.governance.quorum if snapshot is not None else 2


def approval_supersession(state: RunState, approval_id: UUID) -> ApprovalSupersession | None:
    """The ``ApprovalSuperseded`` record of ``approval_id`` (decision ⑪), if any."""
    return next(
        (item for item in state.approval_supersessions if item.approval_id == approval_id),
        None,
    )


def preview_reapproval_chain(state: RunState, activity_id: UUID) -> tuple[UUID, ...]:
    """``activity_id`` and the send Activities that replaced it after changed previews.

    Each ``ApprovalSuperseded`` whose re-approval was requested hands the
    intent to the Activity that re-approval addresses (decision ⑪); the last
    element is the intent's current send Activity. Derived from formal Run
    state only, so context assembly can recompute it.
    """
    chain = [activity_id]
    for _ in range(PREVIEW_CHANGE_LIMIT):
        record = next(
            (
                item
                for item in state.approval_supersessions
                if item.subject_activity_id == chain[-1] and item.superseded_by is not None
            ),
            None,
        )
        successor = (
            next(
                (
                    subject
                    for approval, subject in state.approval_activities
                    if approval == record.superseded_by
                ),
                None,
            )
            if record is not None
            else None
        )
        if successor is None or successor in chain:
            break
        chain.append(successor)
    return tuple(chain)


def live_approved_approvals(state: RunState) -> frozenset[UUID]:
    """Approved approvals that still authorize: none superseded by a changed preview."""
    superseded = {item.approval_id for item in state.approval_supersessions}
    return frozenset(
        approval_id
        for approval_id, decision, _ in state.approval_decisions
        if decision == "approved" and approval_id not in superseded
    )


class RunAggregate:
    """One deterministic state machine for all execution lifecycles."""

    state_type = RunState
    snapshot_serializer_version = 12

    def __init__(self) -> None:
        self.command_registry = CommandRegistry()
        for name, payload_type in _COMMAND_PAYLOADS.items():
            self.command_registry.register(name, 1, payload_type)
        self.event_registry = EventRegistry()
        for name, (public_model, internal_model) in _EVENT_SPECS.items():
            self.event_registry.register(
                name,
                1,
                public_model,
                internal_model=internal_model,
            )
        self.command_registry.register(
            "CreateRun",
            2,
            CreateRunPayloadV2,
            upcast_from_previous=lambda p: {**p, "definition_pin": None},
        )
        self.event_registry.register(
            "RunCreated",
            2,
            RunCreatedPayload,
            internal_model=RunCreatedInternalPayloadV2,
            upcast_from_previous=lambda p: EventPayloads(
                public=p.public, internal={**p.internal, "definition_pin": None}
            ),
        )
        self.command_registry.register(
            "CreateRun",
            3,
            CreateRunPayloadV3,
            upcast_from_previous=lambda p: {**p, "definition_manifest": None},
        )
        self.event_registry.register(
            "RunCreated",
            3,
            RunCreatedPayload,
            internal_model=RunCreatedInternalPayloadV3,
            upcast_from_previous=lambda p: EventPayloads(
                public=p.public, internal={**p.internal, "definition_manifest": None}
            ),
        )
        for name in (
            "MarkActivityCallStarted",
            "CompleteActivity",
            "FailActivity",
            "MarkActivityOutcomeUnknown",
        ):
            model = (
                ActivityResultPayloadV2
                if name in ("MarkActivityCallStarted", "CompleteActivity")
                else ActivityFailurePayloadV2
            )
            self.command_registry.register(name, 2, model, upcast_from_previous=_unknown_claim)
        for name in (
            "ActivityCallStarted",
            "ActivityCompleted",
            "ActivityFailed",
            "ActivityOutcomeUnknown",
        ):
            model = (
                ActivityResultPayloadV2
                if name in ("ActivityCallStarted", "ActivityCompleted")
                else ActivityFailurePayloadV2
            )
            self.event_registry.register(
                name,
                2,
                model,
                internal_model=_EVENT_SPECS[name][1],
                upcast_from_previous=_unknown_event_claim,
            )
        self.command_registry.register(
            "FailActivity",
            3,
            ActivityFailurePayloadV3,
            upcast_from_previous=lambda p: {**p, "public_data": {}},
        )
        self.event_registry.register(
            "ActivityFailed",
            3,
            ActivityFailurePayloadV3,
            internal_model=EmptyPayload,
            upcast_from_previous=lambda p: EventPayloads(
                public={**p.public, "public_data": {}}, internal=p.internal
            ),
        )
        # P3-07: an unknown outcome carries public data too (a delegation's
        # child_run_id: the child Run that holds the unknown effect's facts).
        self.command_registry.register(
            "MarkActivityOutcomeUnknown",
            3,
            ActivityFailurePayloadV3,
            upcast_from_previous=lambda p: {**p, "public_data": {}},
        )
        self.event_registry.register(
            "ActivityOutcomeUnknown",
            3,
            ActivityFailurePayloadV3,
            internal_model=EmptyPayload,
            upcast_from_previous=lambda p: EventPayloads(
                public={**p.public, "public_data": {}}, internal=p.internal
            ),
        )
        self.command_registry.register(
            "RequestActivity",
            2,
            RequestActivityPayloadV2,
            upcast_from_previous=lambda p: {**p, "parent_activity_id": None, "invocation_id": None},
        )
        self.event_registry.register(
            "ActivityRequested",
            2,
            ActivityRequestedPayloadV2,
            internal_model=ActivityRequestedInternalPayload,
            upcast_from_previous=lambda p: EventPayloads(
                public={
                    **p.public,
                    "parent_activity_id": None,
                    "invocation_id": None,
                    "generation": None,
                },
                internal=p.internal,
            ),
        )
        self.command_registry.register(
            "RecordArtifactVersionProduced",
            2,
            ArtifactProductionPayloadV2,
            upcast_from_previous=lambda p: {**p, "invocation_id": None},
        )
        self.event_registry.register(
            "ArtifactVersionProduced",
            2,
            EmptyPayload,
            internal_model=ArtifactProductionPayloadV2,
            upcast_from_previous=lambda p: EventPayloads(
                public=p.public, internal={**p.internal, "invocation_id": None}
            ),
        )
        self.command_registry.register(
            "RequestActivity",
            3,
            RequestActivityPayloadV3,
            upcast_from_previous=lambda p: {**p, "subject_digest": None},
        )
        self.event_registry.register(
            "ActivityRequested",
            3,
            ActivityRequestedPayloadV3,
            internal_model=ActivityRequestedInternalPayload,
            upcast_from_previous=lambda p: EventPayloads(
                public={**p.public, "subject_digest": None}, internal=p.internal
            ),
        )
        self.command_registry.register(
            "RequestActivity",
            4,
            RequestActivityPayloadV4,
            upcast_from_previous=lambda p: {
                **p,
                "handler_version": None,
                "definition_digest": None,
            },
        )
        self.event_registry.register(
            "ActivityRequested",
            4,
            ActivityRequestedPayloadV4,
            internal_model=ActivityRequestedInternalPayload,
            upcast_from_previous=lambda p: EventPayloads(
                public={**p.public, "handler_version": None, "definition_digest": None},
                internal=p.internal,
            ),
        )
        self.command_registry.register(
            "RequestActivity",
            5,
            RequestActivityPayloadV5,
            upcast_from_previous=lambda p: {
                **p,
                "attempt": 0,
                "round_index": None,
                "concurrency_group": None,
            },
        )
        self.event_registry.register(
            "ActivityRequested",
            5,
            ActivityRequestedPayloadV5,
            internal_model=ActivityRequestedInternalPayload,
            upcast_from_previous=lambda p: EventPayloads(
                public={
                    **p.public,
                    "attempt": 0,
                    "round_index": None,
                    "concurrency_group": None,
                },
                internal=p.internal,
            ),
        )
        self.command_registry.register(
            "ExpireApproval",
            2,
            ExpireApprovalPayloadV2,
            upcast_from_previous=lambda p: {**p, "batch_id": None},
        )
        for command_name, event_name, model, fields in (
            (
                "RequestApproval",
                "ApprovalRequested",
                RequestApprovalPayloadV2,
                {"subject": None, "subject_digest": None},
            ),
            (
                "DecideApproval",
                "ApprovalDecided",
                DecideApprovalPayloadV2,
                {"expected_subject_digest": None},
            ),
        ):
            self.command_registry.register(
                command_name, 2, model, upcast_from_previous=lambda p, f=fields: {**p, **f}
            )
            self.event_registry.register(
                event_name,
                2,
                ApprovalRequestedPayloadV2 if event_name == "ApprovalRequested" else model,
                internal_model=ApprovalRequestedInternalV2
                if event_name == "ApprovalRequested"
                else EmptyPayload,
                upcast_from_previous=lambda p, f=fields: EventPayloads(
                    public={
                        **p.public,
                        **{key: value for key, value in f.items() if key != "subject"},
                    },
                    internal={**p.internal, "subject": None} if "subject" in f else p.internal,
                ),
            )
        self.command_registry.register(
            "DecideApproval",
            3,
            DecideApprovalPayloadV3,
            upcast_from_previous=lambda p: {**p, "batch_id": None},
        )
        self.event_registry.register(
            "ApprovalDecided",
            3,
            DecideApprovalPayloadV3,
            internal_model=EmptyPayload,
            upcast_from_previous=lambda p: EventPayloads(
                public={**p.public, "batch_id": None}, internal=p.internal
            ),
        )
        # Phase 4: approvals carry the policy evaluation they were issued under.
        self.command_registry.register(
            "RequestApproval",
            3,
            RequestApprovalPayloadV3,
            upcast_from_previous=lambda p: {**p, **POLICY_APPROVAL_DEFAULTS},
        )
        self.event_registry.register(
            "ApprovalRequested",
            3,
            ApprovalRequestedPayloadV3,
            internal_model=ApprovalRequestedInternalV2,
            upcast_from_previous=lambda p: EventPayloads(
                public={**p.public, **POLICY_APPROVAL_DEFAULTS}, internal=p.internal
            ),
        )
        self.command_registry.register(
            "DeclareRoundBatch",
            2,
            DeclareRoundBatchPayloadV2,
            upcast_from_previous=lambda p: {
                **p,
                "approvals": [
                    {**item, **POLICY_APPROVAL_DEFAULTS} for item in p.get("approvals") or ()
                ],
            },
        )
        self.event_registry.register(
            "ApprovalBatchRequested",
            2,
            ApprovalBatchRequestedPayloadV2,
            internal_model=ApprovalBatchInternal,
            upcast_from_previous=lambda p: EventPayloads(
                public={
                    **p.public,
                    "subjects": [
                        {**item, **POLICY_APPROVAL_DEFAULTS}
                        for item in p.public.get("subjects") or ()
                    ],
                },
                internal=p.internal,
            ),
        )
        # Phase 4 quorum: votes carry the prior voters re-checked at decision time.
        self.command_registry.register(
            "DecideApproval",
            4,
            DecideApprovalPayloadV4,
            upcast_from_previous=lambda p: {**p, "revoked_approvers": []},
        )
        self.command_registry.register(
            "DecideApprovalBatch",
            2,
            DecideApprovalBatchPayloadV2,
            upcast_from_previous=lambda p: {
                **p,
                "decisions": [
                    {**item, "revoked_approvers": []} for item in p.get("decisions") or ()
                ],
            },
        )
        # Phase 4 on_expire: a timer scheduled before v3 is a first expiry whose
        # extend_once extension falls back to the default approval TTL.
        self.command_registry.register(
            "ExpireApproval",
            3,
            ExpireApprovalPayloadV3,
            upcast_from_previous=lambda p: {**p, "ttl_minutes": None, "extended": False},
        )
        # P3 final review I3: a timer scheduled before v4/v2 was never deferred.
        self.command_registry.register(
            "ExpireApproval",
            4,
            ExpireApprovalPayloadV4,
            upcast_from_previous=lambda p: {**p, "deferrals": 0},
        )
        self.command_registry.register(
            "EscalateApproval",
            2,
            EscalateApprovalPayloadV2,
            upcast_from_previous=lambda p: {**p, "deferrals": 0},
        )
        self._assert_registry_coverage()

    def _assert_registry_coverage(self) -> None:
        """Fail at construction when a wiring seam is missing, not on replay."""
        registered_events = self.event_registry.registered_names()
        if registered_events != _EVOLVED_EVENT_TYPES:
            raise RuntimeError(
                "event registry and evolve() coverage diverged: "
                f"{sorted(registered_events ^ _EVOLVED_EVENT_TYPES)}"
            )
        for name in self.command_registry.registered_names():
            if name not in EFFECT_COMMAND_MODELS and getattr(self, f"_decide_{name}", None) is None:
                raise RuntimeError(f"registered command {name} has no _decide_{name} handler")

    def initial_state(self, stream_id: str) -> RunState:
        return RunState(run_id=UUID(stream_id))

    @staticmethod
    def _reapproval_requested(
        state: RunState, superseded: object, approval_id: object
    ) -> tuple[ApprovalSupersession, ...]:
        """Link a re-approval (``supersedes_approval_id``) to its supersession record."""
        if superseded is None:
            return state.approval_supersessions
        superseded_id = UUID(str(superseded))
        return tuple(
            item.model_copy(update={"superseded_by": UUID(str(approval_id))})
            if item.approval_id == superseded_id
            else item
            for item in state.approval_supersessions
        )

    def evolve(self, state: RunState, event: StoredEvent) -> RunState:
        self._validate_event(state, event)
        payload = event.public_payload
        common = {"stream_version": event.stream_version}

        if event.event_type in EFFECT_EVENT_TYPES:
            return state.model_copy(
                update={
                    **common,
                    "effect_operations": evolve_effect(state.effect_operations, event),
                }
            )
        if event.event_type in {"ArtifactVersionProduced", "ModelUsageRecorded"}:
            # ModelUsageRecorded is metering only; usage_total comes from
            # RunUsageAccrued alone (P3-07).
            return state.model_copy(update=common)
        if event.event_type == "RunUsageAccrued":
            return state.model_copy(
                update={
                    **common,
                    "usage_total": state.usage_total + int(event.internal_payload["usage_tokens"]),
                }
            )
        if event.event_type == "RunCreated":
            raw_pin = event.internal_payload.get("definition_pin")
            pin = DefinitionPin.model_validate(raw_pin) if raw_pin is not None else None
            raw_manifest = event.internal_payload.get("definition_manifest")
            manifest = (
                DefinitionManifest.model_validate(raw_manifest)
                if raw_manifest is not None
                else None
            )
            if manifest is not None:
                if pin is None:
                    raise ValueError("definition manifest has no formal pin")
                manifest.require_pin(pin)
            if pin is not None and pin.family.value != payload["family"]:
                raise ValueError("Run definition family mismatch")
            raw_snapshot = event.internal_payload.get("policy_snapshot")
            try:
                policy_snapshot = RunPolicySnapshot.model_validate(raw_snapshot)
            except ValidationError as exc:
                raise RuntimePolicyIntegrityError(
                    "RunCreated policy snapshot is missing or invalid"
                ) from exc
            validate_run_policy_snapshot(policy_snapshot)
            if policy_snapshot.family.value != payload["family"]:
                raise RuntimePolicyIntegrityError(
                    "RunCreated policy snapshot family does not match public metadata"
                )
            return state.model_copy(
                update={
                    **common,
                    "family": RunFamily(payload["family"]),
                    "definition_pin": pin,
                    "definition_manifest": manifest,
                    "source_entity_type": payload["source_entity_type"],
                    "source_entity_id": payload["source_entity_id"],
                    "semantic_payload": event.internal_payload.get("semantic_payload", {}),
                    "policy_snapshot": policy_snapshot,
                    "parent_run_id": self._optional_uuid(payload["parent_run_id"]),
                    "correlation_id": event.correlation_id,
                    "owner_user_id": event.owner_user_id,
                    "team_id": event.team_id,
                    "status": RunStatus.QUEUED,
                }
            )
        if event.event_type == "RunStarted":
            return state.model_copy(
                update={**common, "status": RunStatus.RUNNING, "wait_reason": None}
            )
        if event.event_type == "RunWaiting":
            return state.model_copy(
                update={
                    **common,
                    "status": RunStatus.WAITING,
                    "wait_reason": payload["reason"],
                }
            )
        if event.event_type == "RunResumed":
            return state.model_copy(
                update={**common, "status": RunStatus.RUNNING, "wait_reason": None}
            )
        if event.event_type == "RunAttemptFailed":
            return state.model_copy(
                update={
                    **common,
                    "status": RunStatus.WAITING,
                    "wait_reason": "retry",
                    "failure_code": payload["failure_code"],
                }
            )
        if event.event_type == "RunRetried":
            return state.model_copy(
                update={
                    **common,
                    "status": RunStatus.QUEUED,
                    "retry_generation": state.retry_generation + 1,
                    "wait_reason": None,
                    "failure_code": None,
                    # A new generation restarts the workflow from round 0,
                    # with every logical Activity back at attempt 0.
                    "rounds": (),
                    "activity_attempts": (),
                }
            )
        if event.event_type == "ApprovalRequested":
            # Waiting model A: a single approval parks an idle Run (the v2
            # behaviour every persisted ApprovalRequested was decided under);
            # with Activities still in flight the Run keeps RUNNING and
            # WaitRun(approval) parks it once nothing is dispatchable.
            waiting = (
                {"status": RunStatus.WAITING, "wait_reason": "approval"}
                if not state.active_activity_ids
                else {}
            )
            return state.model_copy(
                update={
                    **common,
                    **waiting,
                    "approval_subjects": (
                        *state.approval_subjects,
                        (
                            UUID(str(payload["approval_id"])),
                            UUID(str(payload["subject_activity_id"])),
                            str(payload["subject_digest"]),
                        ),
                    )
                    if payload.get("subject_digest")
                    else state.approval_subjects,
                    "pending_approvals": (
                        *state.pending_approvals,
                        PendingApproval(
                            approval_id=UUID(str(payload["approval_id"])),
                            subject_activity_id=UUID(str(payload["subject_activity_id"])),
                            subject_digest=payload.get("subject_digest"),
                            batch_id=None,
                            required_approvals=required_approvals(
                                state, payload.get("tier"), str(payload["approval_kind"])
                            ),
                            approval_kind=str(payload["approval_kind"]),
                            tier=payload.get("tier"),
                        ),
                    ),
                    "approval_activities": (
                        *state.approval_activities,
                        (
                            UUID(str(payload["approval_id"])),
                            UUID(str(payload["subject_activity_id"])),
                        ),
                    ),
                    "approval_supersessions": self._reapproval_requested(
                        state, payload.get("supersedes_approval_id"), payload["approval_id"]
                    ),
                }
            )
        if event.event_type == "RoundBatchDeclared":
            return state.model_copy(
                update={
                    **common,
                    "rounds": (*state.rounds, RoundBatchRecord.model_validate(payload)),
                }
            )
        if event.event_type == "ApprovalBatchRequested":
            # Waiting model A: a batch approval request records the pending set
            # but never moves the Run to WAITING; WaitRun(approval) does that.
            batch_id = UUID(str(payload["batch_id"]))
            subjects = [ApprovalBatchSubjectV2.model_validate(item) for item in payload["subjects"]]
            return state.model_copy(
                update={
                    **common,
                    "approval_subjects": (
                        *state.approval_subjects,
                        *(
                            (item.approval_id, item.subject_activity_id, item.subject_digest)
                            for item in subjects
                            if item.subject_digest
                        ),
                    ),
                    "pending_approvals": (
                        *state.pending_approvals,
                        *(
                            PendingApproval(
                                approval_id=item.approval_id,
                                subject_activity_id=item.subject_activity_id,
                                subject_digest=item.subject_digest,
                                batch_id=batch_id,
                                required_approvals=required_approvals(
                                    state, item.tier, item.approval_kind
                                ),
                                approval_kind=item.approval_kind,
                                tier=item.tier,
                            )
                            for item in subjects
                        ),
                    ),
                    "approval_activities": (
                        *state.approval_activities,
                        *((item.approval_id, item.subject_activity_id) for item in subjects),
                    ),
                }
            )
        if event.event_type == "ApprovalSuperseded":
            return state.model_copy(
                update={
                    **common,
                    "approval_supersessions": (
                        *state.approval_supersessions,
                        ApprovalSupersession.model_validate(payload),
                    ),
                }
            )
        if event.event_type == "PreviewProduced":
            return state.model_copy(
                update={
                    **common,
                    "previews": (
                        *state.previews,
                        (UUID(str(payload["invocation_id"])), str(payload["preview_digest"])),
                    ),
                }
            )
        if event.event_type == "PolicyEvaluated":
            return state.model_copy(
                update={
                    **common,
                    "policy_evaluations": (
                        *state.policy_evaluations,
                        (
                            UUID(str(payload["invocation_id"])),
                            str(payload["tier"]),
                            str(payload["policy_revision_digest"]),
                        ),
                    ),
                }
            )
        if event.event_type == "GrantRevoked":
            return state.model_copy(
                update={
                    **common,
                    "revoked_grants": (*state.revoked_grants, UUID(str(payload["grant_id"]))),
                }
            )
        if event.event_type == "DelegationStarted":
            # A later attempt of the same invocation re-starts its delegation.
            started = DelegationRecord(**payload, status="started")
            return state.model_copy(
                update={
                    **common,
                    "delegations": (
                        *(
                            item
                            for item in state.delegations
                            if item.delegation_id != started.delegation_id
                        ),
                        started,
                    ),
                }
            )
        if event.event_type in {"DelegationCompleted", "DelegationFailed"}:
            settled_id = UUID(str(payload["delegation_id"]))
            status = "completed" if event.event_type == "DelegationCompleted" else "failed"
            return state.model_copy(
                update={
                    **common,
                    "delegations": tuple(
                        item.model_copy(update={"status": status})
                        if item.delegation_id == settled_id
                        else item
                        for item in state.delegations
                    ),
                }
            )
        if event.event_type == "PlanVersionProduced":
            return state.model_copy(
                update={
                    **common,
                    "plan_head": PlanHead(
                        plan_id=UUID(str(payload["plan_id"])),
                        version=int(payload["version"]),
                        digest=str(payload["digest"]),
                        created_from_round=int(payload["created_from_round"]),
                    ),
                }
            )
        if event.event_type == "ToolExposureChanged":
            return state.model_copy(
                update={
                    **common,
                    "exposed_deferred_tools": tuple(
                        sorted({*state.exposed_deferred_tools, *payload["tool_names"]})
                    ),
                }
            )
        if event.event_type == "ActivityAttemptScheduled":
            attempts = dict(state.activity_attempts)
            attempts[str(payload["activity_key"])] = int(payload["attempt"])
            return state.model_copy(
                update={
                    **common,
                    "activity_attempts": tuple(sorted(attempts.items())),
                }
            )
        if event.event_type in {
            "ApprovalBatchExpired",
            "ApprovalEscalated",
            "ApprovalExtended",
            "ApprovalTimerDeferred",
        }:
            # ApprovalBatchExpired: each item's ApprovalExpired already settled
            # it; this is the batch summary fact for projections. Escalation,
            # extension and a deferred timer are notices: the approval stays
            # pending and the timers carry what happens next.
            return state.model_copy(update=common)
        if event.event_type == "ApprovalQuorumProgress":
            approval_id = UUID(str(payload["approval_id"]))
            return state.model_copy(
                update={
                    **common,
                    "approval_quorum": (
                        *(item for item in state.approval_quorum if item[0] != approval_id),
                        *((approval_id, str(voter)) for voter in payload["approvers"]),
                    ),
                }
            )
        if event.event_type == "ApprovalDecided":
            approval_id = UUID(str(payload["approval_id"]))
            decisions = {
                decided_id: (decision, feedback)
                for decided_id, decision, feedback in state.approval_decisions
            }
            decisions[approval_id] = (
                str(payload["decision"]),
                str(payload.get("feedback") or ""),
            )
            return state.model_copy(
                update={
                    **common,
                    "pending_approvals": tuple(
                        item for item in state.pending_approvals if item.approval_id != approval_id
                    ),
                    "approval_quorum": tuple(
                        item for item in state.approval_quorum if item[0] != approval_id
                    ),
                    "approval_decisions": tuple(
                        sorted(
                            (
                                (decided_id, decision, feedback)
                                for decided_id, (decision, feedback) in decisions.items()
                            ),
                            key=lambda item: str(item[0]),
                        )
                    ),
                }
            )
        if event.event_type == "ApprovalExpired":
            approval_id = UUID(str(payload["approval_id"]))
            decisions = {
                decided_id: (decision, feedback)
                for decided_id, decision, feedback in state.approval_decisions
            }
            decisions[approval_id] = ("expired", "")
            return state.model_copy(
                update={
                    **common,
                    "pending_approvals": tuple(
                        item for item in state.pending_approvals if item.approval_id != approval_id
                    ),
                    "approval_quorum": tuple(
                        item for item in state.approval_quorum if item[0] != approval_id
                    ),
                    "approval_decisions": tuple(
                        sorted(
                            (
                                (decided_id, decision, feedback)
                                for decided_id, (decision, feedback) in decisions.items()
                            ),
                            key=lambda item: str(item[0]),
                        )
                    ),
                }
            )
        if event.event_type in {"RunCompleted", "RunFailed", "RunCancelled"}:
            status = {
                "RunCompleted": RunStatus.COMPLETED,
                "RunFailed": RunStatus.FAILED,
                "RunCancelled": RunStatus.CANCELLED,
            }[event.event_type]
            return state.model_copy(
                update={
                    **common,
                    "status": status,
                    "active_activity_ids": (),
                    "started_activity_ids": (),
                    "started_activity_claims": (),
                    "terminal_event_id": event.event_id,
                    "result_ref": payload.get("result_ref"),
                    "failure_code": payload.get("failure_code"),
                    "wait_reason": None,
                    "pending_approvals": (),
                    "approval_quorum": (),
                }
            )
        if event.event_type == "ActivityRequested":
            activity_id = UUID(str(payload["activity_id"]))
            generations = dict(state.activity_generations)
            generations[activity_id] = state.retry_generation
            return state.model_copy(
                update={
                    **common,
                    "active_activity_ids": tuple(
                        sorted((*state.active_activity_ids, activity_id), key=str)
                    ),
                    "activity_generations": tuple(
                        sorted(generations.items(), key=lambda item: str(item[0]))
                    ),
                    "activity_subjects": (
                        *state.activity_subjects,
                        (activity_id, state.retry_generation, payload["subject_digest"]),
                    )
                    if payload.get("subject_digest")
                    else state.activity_subjects,
                    "requested_activities": tuple(
                        sorted(
                            (
                                *state.requested_activities,
                                (
                                    activity_id,
                                    str(payload["activity_type"]),
                                    state.retry_generation,
                                ),
                            ),
                            key=lambda item: str(item[0]),
                        )
                    ),
                }
            )
        if event.event_type == "ToolIntentRefreshRequested":
            return state.model_copy(
                update={
                    **common,
                    "tool_intent_refreshes": (
                        *state.tool_intent_refreshes,
                        ToolIntentRefreshRecord.model_validate(payload),
                    ),
                }
            )
        if event.event_type == "ActivityCallStarted":
            activity_id = UUID(str(payload["activity_id"]))
            return state.model_copy(
                update={
                    **common,
                    "started_activity_ids": tuple(
                        sorted({*state.started_activity_ids, activity_id}, key=str)
                    ),
                    "started_activity_claims": tuple(
                        sorted(
                            {
                                *state.started_activity_claims,
                                (
                                    activity_id,
                                    int(payload["generation"]),
                                    payload.get("claim_generation"),
                                ),
                            },
                            key=lambda item: (str(item[0]), item[1], item[2] or 0),
                        )
                    ),
                }
            )
        if event.event_type in {
            "ActivityCompleted",
            "ActivityFailed",
            "ActivityOutcomeUnknown",
            "ActivityCancelled",
        }:
            activity_id = UUID(str(payload["activity_id"]))
            generation = int(payload["generation"])
            status = {
                "ActivityCompleted": "succeeded",
                "ActivityFailed": "failed",
                "ActivityOutcomeUnknown": "unknown",
                "ActivityCancelled": "cancelled",
            }[event.event_type]
            activity_results = state.activity_results
            if event.event_type == "ActivityCompleted":
                decision_digest = event.internal_payload.get("decision_digest")
                if decision_digest is not None and not isinstance(decision_digest, str):
                    raise ValueError("Activity decision_digest must be a string")
                # Result references are rehydrated as provider conversation history.
                # Preserve their causal event order; UUID order is deterministic but
                # semantically meaningless and can place a tool result before the
                # assistant tool call that produced it.
                activity_results = (
                    *state.activity_results,
                    (
                        activity_id,
                        generation,
                        payload.get("result_ref"),
                        payload.get("result_summary"),
                        decision_digest,
                    ),
                )
            activity_failure_codes = tuple(
                item
                for item in state.activity_failure_codes
                if not (item[0] == activity_id and item[1] == generation)
            )
            if event.event_type in {
                "ActivityFailed",
                "ActivityOutcomeUnknown",
                "ActivityCancelled",
            }:
                failure_code = payload.get("failure_code")
                if not isinstance(failure_code, str) or not failure_code:
                    raise ValueError("failed Activity requires a failure code")
                activity_failure_codes = tuple(
                    sorted(
                        (
                            *activity_failure_codes,
                            (activity_id, generation, failure_code),
                        ),
                        key=lambda item: (str(item[0]), item[1]),
                    )
                )
            delegations = (
                tuple(
                    item.model_copy(update={"status": "unknown"})
                    if item.activity_id == activity_id and item.status == "started"
                    else item
                    for item in state.delegations
                )
                if event.event_type == "ActivityOutcomeUnknown"
                else state.delegations
            )
            return state.model_copy(
                update={
                    **common,
                    "delegations": delegations,
                    "active_activity_ids": tuple(
                        item for item in state.active_activity_ids if item != activity_id
                    ),
                    "started_activity_ids": tuple(
                        item for item in state.started_activity_ids if item != activity_id
                    ),
                    "started_activity_claims": tuple(
                        item for item in state.started_activity_claims if item[0] != activity_id
                    ),
                    "settled_activities": tuple(
                        sorted(
                            (
                                *(
                                    item
                                    for item in state.settled_activities
                                    if not (item[0] == activity_id and item[2] == generation)
                                ),
                                (activity_id, status, generation),
                            ),
                            key=lambda item: str(item[0]),
                        )
                    ),
                    "activity_results": activity_results,
                    "activity_failure_codes": activity_failure_codes,
                }
            )
        raise ValueError(f"unknown Run event: {event.event_type}")

    def decide(self, state: RunState, command: CommandEnvelope) -> Decision:
        self._validate_target(state, command)
        if command.command_type not in _COMMAND_PAYLOADS:
            raise UnknownRunCommandError(command.command_type)
        _, normalized_payload = self.command_registry.upcast(
            command.command_type, command.command_schema_version, command.payload
        )
        if (
            command.expected_stream_version is not None
            and command.expected_stream_version != state.stream_version
        ):
            raise ExpectedStreamVersionError(
                "expected stream version "
                f"{command.expected_stream_version}, current {state.stream_version}"
            )

        payload = self.command_registry.latest(command.command_type).model.model_validate(
            normalized_payload
        )
        if command.command_type in EFFECT_COMMAND_MODELS:
            return decide_effect(self, state, command.command_type, payload)
        # Only receipt-verified metadata can be appended after termination.
        # The transactional adapter verifies the durable receipt before decide.
        if command.command_type == "RecordModelUsage":
            if state.status == RunStatus.NEW:
                raise InvalidRunTransitionError("usage requires an admitted Run")
            return self._decide_RecordModelUsage(state, payload)
        if command.command_type == "RecordArtifactVersionProduced":
            if state.status == RunStatus.NEW:
                raise InvalidRunTransitionError("production requires an admitted Run")
            return self._decide_RecordArtifactVersionProduced(state, payload)
        if state.status in TERMINAL_STATUSES:
            matching = {
                RunStatus.COMPLETED: "CompleteRun",
                RunStatus.FAILED: "FailRun",
                RunStatus.CANCELLED: "CancelRun",
            }[state.status]
            if command.command_type == matching:
                return Decision(events=())
            # A durable approval timer (expiry or escalation) may still fire
            # after the Run has already terminated (its cancellation raced the
            # timer claim). It is moot, so absorb it idempotently instead of
            # dead-lettering.
            if command.command_type in {"ExpireApproval", "EscalateApproval"}:
                return Decision(events=())
            # Revoking a finished Run's grant only updates the grant row; the
            # stream records nothing more.
            if command.command_type == "RevokeGrant":
                return Decision(events=())
            raise InvalidRunTransitionError(
                f"cannot handle {command.command_type} from terminal {state.status}"
            )

        if any(item.integrity_conflict for item in state.effect_operations) and (
            command.command_type
            in {
                "StartRun",
                "ResumeRun",
                "RetryRun",
                "CompleteRun",
                "RequestActivity",
                "RequestApproval",
                "DecideApproval",
                "DecideApprovalBatch",
                "RefreshToolIntent",
                "DeclareRoundBatch",
                "RetryActivity",
            }
            or (command.command_type == "FailRun" and payload.retryable)
        ):
            raise InvalidRunTransitionError("conflicting external evidence requires quarantine")

        # RequestApproval, DeclareRoundBatch, FailRun and RetryActivity schedule
        # durable timers whose due times are derived from the issuing command's
        # clock; the handlers need the envelope's issued_at, so they are
        # dispatched explicitly rather than by name.
        if command.command_type == "RequestApproval":
            return self._decide_RequestApproval(state, payload, issued_at=command.issued_at)
        if command.command_type == "FailRun":
            return self._decide_FailRun(state, payload, issued_at=command.issued_at)
        if command.command_type == "DeclareRoundBatch":
            return self._decide_DeclareRoundBatch(state, payload, issued_at=command.issued_at)
        if command.command_type == "RetryActivity":
            return self._decide_RetryActivity(state, payload, issued_at=command.issued_at)
        if command.command_type == "ExpireApproval":
            return self._decide_ExpireApproval(state, payload, issued_at=command.issued_at)
        if command.command_type == "EscalateApproval":
            return self._decide_EscalateApproval(state, payload, issued_at=command.issued_at)

        handler = getattr(self, f"_decide_{command.command_type}", None)
        if handler is None:
            raise UnknownRunCommandError(command.command_type)
        return handler(state, payload)

    def _decide_PrepareEffectOperation(self, state, payload):
        return decide_effect(self, state, "PrepareEffectOperation", payload)

    def _decide_StartEffectDispatch(self, state, payload):
        return decide_effect(self, state, "StartEffectDispatch", payload)

    def _decide_RecordEffectObservation(self, state, payload):
        return decide_effect(self, state, "RecordEffectObservation", payload)

    def _decide_ResolveActivityOutcome(self, state, payload):
        return decide_effect(self, state, "ResolveActivityOutcome", payload)

    def _decide_SupplyActivityResult(self, state, payload):
        return decide_effect(self, state, "SupplyActivityResult", payload)

    def _decide_AbandonEffectResolution(self, state, payload):
        return decide_effect(self, state, "AbandonEffectResolution", payload)

    def _decide_RefreshToolIntent(self, state, payload):
        if any(item.refresh_id == payload.refresh_id for item in state.tool_intent_refreshes):
            return Decision(events=())
        if (
            state.family != "agent"
            or state.status != RunStatus.WAITING
            or state.wait_reason
            not in {
                "contract_changed",
                "authorization_changed",
                "tool_intent_refresh_failed",
            }
            or state.active_activity_ids
        ):
            raise InvalidRunTransitionError("Run is not waiting for tool intent renewal")
        if (payload.activity_id, "failed", state.retry_generation) not in state.settled_activities:
            raise InvalidRunTransitionError("Only a definitely unsent failed intent can be renewed")
        prior = next(
            (
                item
                for item in reversed(state.tool_intent_refreshes)
                if payload.activity_id in {item.prepare_activity_id, item.replacement_activity_id}
                and item.generation == state.retry_generation
            ),
            None,
        )
        root_id = prior.root_activity_id if prior else payload.activity_id
        latest = next(
            (
                item
                for item in reversed(state.tool_intent_refreshes)
                if item.root_activity_id == root_id and item.generation == state.retry_generation
            ),
            None,
        )
        if latest is not prior:
            raise InvalidRunTransitionError("Tool intent was already superseded")
        recorded = next(
            (
                value
                for activity, generation, value in state.activity_subjects
                if activity == payload.activity_id and generation == state.retry_generation
            ),
            None,
        )
        if recorded is None and prior and payload.activity_id == prior.prepare_activity_id:
            recorded = prior.expected_subject_digest
        if recorded != payload.expected_subject_digest:
            raise InvalidRunTransitionError("Tool intent subject changed")
        failure = next(
            (
                code
                for activity, generation, code in state.activity_failure_codes
                if activity == payload.activity_id and generation == state.retry_generation
            ),
            None,
        )
        if failure not in {
            "TOOL_CONTRACT_CHANGED",
            "TOOL_AUTHORIZATION_CHANGED",
            "TOOL_INTENT_REFRESH_FAILED",
        }:
            raise InvalidRunTransitionError("Activity failure does not permit intent renewal")
        if any(
            item.spec.activity_id == payload.activity_id
            and item.state not in {"prepared", "not_applied"}
            for item in state.effect_operations
        ):
            raise InvalidRunTransitionError(
                "An uncertain or applied effect must be reconciled first"
            )
        if sum(item.root_activity_id == root_id for item in state.tool_intent_refreshes) >= 20:
            raise InvalidRunTransitionError("Tool intent renewal limit reached")
        record = ToolIntentRefreshRecord(
            **payload.model_dump(),
            root_activity_id=root_id,
            prepare_activity_id=uuid5(payload.refresh_id, "prepare"),
            replacement_activity_id=uuid5(payload.refresh_id, "replacement"),
            generation=state.retry_generation,
        )
        return Decision(
            events=(
                self._new_event("ToolIntentRefreshRequested", record.model_dump(mode="json")),
                self._new_event("RunResumed", {}),
            )
        )

    def _decide_RevokeGrant(self, state: RunState, payload: RevokeGrantPayload) -> Decision:
        if state.status == RunStatus.NEW:
            raise InvalidRunTransitionError("uncreated Run has no grant")
        if payload.grant_id != grant_id_for(state.run_id, payload.epoch):
            raise InvalidRunTransitionError("grant does not belong to this Run")
        if payload.grant_id in state.revoked_grants:
            return Decision(events=())
        return Decision(events=(self._new_event("GrantRevoked", payload.model_dump(mode="json")),))

    def _decide_RecordToolExposure(
        self, state: RunState, payload: RecordToolExposurePayload
    ) -> Decision:
        if state.status != RunStatus.RUNNING:
            raise InvalidRunTransitionError("tool exposure requires a running Run")
        known = set(state.exposed_deferred_tools)
        added = sorted(set(payload.tool_names) - known)
        if not added:
            # Exposure only grows; a repeat is an idempotent no-op.
            return Decision(events=())
        return Decision(
            events=(
                self._new_event(
                    "ToolExposureChanged",
                    ToolExposureChangedPayload(
                        round_index=payload.round_index,
                        tool_names=tuple(added),
                        exposed_total=len(known) + len(added),
                    ).model_dump(mode="json"),
                ),
            )
        )

    def _decide_RecordPlanVersion(
        self, state: RunState, payload: RecordPlanVersionPayload
    ) -> Decision:
        if state.status != RunStatus.RUNNING:
            raise InvalidRunTransitionError("plan version requires a running Run")
        if payload.plan_id != plan_id_for(state.run_id):
            raise InvalidRunTransitionError("plan does not belong to this Run")
        if not any(
            activity_id == payload.activity_id
            and status == "succeeded"
            and generation == state.retry_generation
            for activity_id, status, generation in state.settled_activities
        ):
            # Only a plan call of the current generation names a new version.
            raise InvalidRunTransitionError("plan version requires a succeeded plan call")
        head = state.plan_head
        if head is not None and head.version == payload.version and head.digest == payload.digest:
            # Recording the current head again is an idempotent no-op.
            return Decision(events=())
        expected = head.version + 1 if head is not None else 1
        if payload.version != expected:
            raise InvalidRunTransitionError(f"plan version must be {expected}")
        return Decision(
            events=(self._new_event("PlanVersionProduced", payload.model_dump(mode="json")),)
        )

    def _decide_RecordModelUsage(self, state, payload):
        return Decision(
            events=(
                self._new_event(
                    "ModelUsageRecorded", {}, internal_payload=payload.model_dump(mode="json")
                ),
            )
        )

    def _decide_RecordArtifactVersionProduced(self, state, payload):
        return Decision(
            events=(
                self._new_event(
                    "ArtifactVersionProduced", {}, internal_payload=payload.model_dump(mode="json")
                ),
            )
        )

    def _decide_CreateRun(self, state: RunState, payload: CreateRunPayload) -> Decision:
        if state.status != RunStatus.NEW:
            raise InvalidRunTransitionError("Run can only be created once")
        policy_snapshot = validate_run_policy_snapshot(payload.policy_snapshot)
        pin = getattr(payload, "definition_pin", None)
        manifest = getattr(payload, "definition_manifest", None)
        if manifest is not None:
            if pin is None:
                raise InvalidRunTransitionError("definition manifest requires its exact pin")
            manifest.require_pin(pin)
        if pin is not None and pin.family != payload.family:
            raise InvalidRunTransitionError("definition pin family mismatch")
        if policy_snapshot.family is not payload.family:
            raise RuntimePolicyIntegrityError(
                "CreateRun policy snapshot family does not match Run family"
            )
        return Decision(
            events=(
                self._new_event(
                    "RunCreated",
                    RunCreatedPayload(
                        family=payload.family,
                        source_entity_type=payload.source_entity_type,
                        source_entity_id=payload.source_entity_id,
                        parent_run_id=payload.parent_run_id,
                        input=payload.public_input,
                    ).model_dump(mode="json"),
                    internal_payload={
                        "semantic_payload": payload.semantic_payload,
                        "policy_snapshot": policy_snapshot.model_dump(mode="json"),
                        "definition_pin": pin.model_dump(mode="json") if pin is not None else None,
                        "definition_manifest": manifest.model_dump(mode="json")
                        if manifest is not None
                        else None,
                    },
                ),
            )
        )

    def _decide_StartRun(self, state: RunState, payload: EmptyPayload) -> Decision:
        del payload
        if state.status != RunStatus.QUEUED:
            raise InvalidRunTransitionError("Run can only start from queued")
        return self._event("RunStarted", {})

    def _decide_WaitRun(self, state: RunState, payload: WaitRunPayload) -> Decision:
        if state.status != RunStatus.RUNNING:
            raise InvalidRunTransitionError("Run can only wait from running")
        if payload.reason == "approval" and not state.pending_approvals:
            raise InvalidRunTransitionError("approval wait requires a pending approval")
        return self._event("RunWaiting", payload.model_dump(mode="json"))

    def _decide_ResumeRun(self, state: RunState, payload: EmptyPayload) -> Decision:
        del payload
        if state.status != RunStatus.WAITING or state.wait_reason in {
            "retry",
            "external_outcome_unknown",
            "result_material_missing",
        }:
            raise InvalidRunTransitionError("Run is not resumable")
        return self._event("RunResumed", {})

    def _decide_RetryRun(self, state: RunState, payload: EmptyPayload) -> Decision:
        del payload
        if state.status != RunStatus.WAITING or state.wait_reason != "retry":
            raise InvalidRunTransitionError("Run has no retryable failure")
        if state.active_activity_ids:
            raise InvalidRunTransitionError("active Activities must settle before retry")
        return self._event("RunRetried", {})

    def _policy_evaluated(
        self,
        state: RunState,
        *,
        invocation_id: UUID,
        tier: RiskTier,
        policy_revision_digest: str,
        policy_input_digest: str,
        matched_policy_ids: tuple[str, ...],
    ) -> tuple[NewEvent, ...]:
        """PolicyEvaluated for an invocation, once; a different later verdict is refused."""
        recorded = next(
            (
                (recorded_tier, revision)
                for candidate, recorded_tier, revision in state.policy_evaluations
                if candidate == invocation_id
            ),
            None,
        )
        if recorded is not None:
            if recorded != (str(tier), policy_revision_digest):
                raise InvalidRunTransitionError(
                    "invocation was already evaluated under another policy"
                )
            return ()
        return (
            self._new_event(
                "PolicyEvaluated",
                PolicyEvaluatedPayload(
                    invocation_id=invocation_id,
                    tier=tier,
                    policy_revision_digest=policy_revision_digest,
                    policy_input_digest=policy_input_digest,
                    matched_policy_ids=matched_policy_ids,
                ).model_dump(mode="json"),
            ),
        )

    @staticmethod
    def _approved_invocation(state: RunState, payload: RequestActivityPayload) -> bool:
        """Second line of defence: a require_approval verdict needs a granted approval.

        Matches an approved approval bound to the exact subject digest, or one
        whose card addressed this Activity (clarification cards carry no digest
        until the reviewer answers), or a subject digest already accepted earlier
        (a retry attempt of an approved intent). An approval superseded by a
        changed preview (decision ⑪) never counts again, and its subject digest
        counts again only through a live re-approval bound to it (a preview
        that flapped back to the superseded one).
        """
        approved = live_approved_approvals(state)
        digest = getattr(payload, "subject_digest", None)
        superseded = {item.subject_digest for item in state.approval_supersessions}
        return (
            any(
                approval_id in approved and bound == digest
                for approval_id, _, bound in state.approval_subjects
            )
            or any(
                approval_id in approved and activity_id == payload.activity_id
                for approval_id, activity_id in state.approval_activities
            )
            or (
                digest is not None
                and digest not in superseded
                and any(bound == digest for _, _, bound in state.activity_subjects)
            )
        )

    @staticmethod
    def _preview_required(state: RunState, decision: PolicyDecision | None) -> bool:
        """``PREVIEW_REQUIRED`` applies: a T2 approval under a frozen ``require_preview``.

        The marker only makes tool.call settle as a no-send denial, so it is
        admitted without an approval exactly when the frozen policy demands it.
        """
        snapshot = state.policy_snapshot
        return (
            decision is not None
            and decision.outcome == "require_approval"
            and decision.tier == RiskTier.T2
            and snapshot is not None
            and snapshot.common.governance.require_preview
        )

    @staticmethod
    def _declined_activity(state: RunState, activity_id: UUID) -> bool:
        """An approval addressed to this Activity was ``declined_with_feedback``."""
        declined = {
            approval_id
            for approval_id, decision, _ in state.approval_decisions
            if decision == "declined_with_feedback"
        }
        return any(
            approval_id in declined and subject_activity_id == activity_id
            for approval_id, subject_activity_id in state.approval_activities
        )

    def _approval_policy_events(
        self,
        state: RunState,
        approvals: tuple[RequestApprovalPayloadV3, ...],
    ) -> tuple[NewEvent, ...]:
        events: list[NewEvent] = []
        for approval in approvals:
            self._require_bound_preview(state, approval)
            if approval.tier is None:
                continue
            if approval.tier == RiskTier.T3:
                raise InvalidRunTransitionError("a policy-denied invocation cannot be approved")
            # A clarification card without its final subject has no invocation
            # yet; the final approval or the Activity request records it.
            if approval.subject is None:
                continue
            # The payload validator pairs tier with both digests.
            events.extend(
                self._policy_evaluated(
                    state,
                    invocation_id=approval.subject.invocation_id,
                    tier=approval.tier,
                    policy_revision_digest=str(approval.policy_revision_digest),
                    policy_input_digest=str(approval.policy_input_digest),
                    matched_policy_ids=approval.matched_policy_ids,
                )
            )
        return tuple(events)

    @staticmethod
    def _remediation_plan_bound(state: RunState, approval: RequestApprovalPayloadV3) -> bool:
        """A remediation step approval's preview is the Run's own Actuator plan.

        The only subject-less ready preview: the digest equals the ready plan
        card frozen in the remediation Run's semantic payload at admission
        (the same plan the digest-bound Run input carries).
        """
        card = state.semantic_payload.get("plan_preview")
        return (
            state.family == RunFamily.REMEDIATION
            and isinstance(card, Mapping)
            and card.get("status") == "ready"
            and approval.preview_status == "ready"
            and card.get("plan_digest") == approval.preview_digest
        )

    @staticmethod
    def _remediation_replan_bound(state: RunState, approval: RequestApprovalPayloadV3) -> bool:
        """A remediation re-approval binds the plan its superseded send recomputed."""
        record = (
            approval_supersession(state, approval.supersedes_approval_id)
            if approval.supersedes_approval_id is not None
            else None
        )
        return (
            state.family == RunFamily.REMEDIATION
            and record is not None
            and record.subject_digest is None
            and approval.preview_status == "changed"
            and record.preview_digest is not None
            and record.preview_digest == approval.preview_digest
        )

    @staticmethod
    def _approved_replan(state: RunState, activity_id: UUID, approved_plan: object) -> bool:
        """``approved_plan`` names the plan a live re-approval of this step bound."""
        if not isinstance(approved_plan, Mapping):
            return False
        live = live_approved_approvals(state)
        return any(
            approval_id in live
            and subject_activity_id == activity_id
            and any(
                record.superseded_by == approval_id
                and record.preview_digest is not None
                and record.preview_digest == approved_plan.get("plan_digest")
                for record in state.approval_supersessions
            )
            for approval_id, subject_activity_id in state.approval_activities
        )

    @staticmethod
    def _require_reapproval(state: RunState, approval: RequestApprovalPayloadV3) -> None:
        """A changed-preview re-approval (decision ⑪) replaces exactly its superseded intent.

        The superseded approval's send failed ``TOOL_PREVIEW_CHANGED`` below the
        change limit and has no re-approval yet; the new request addresses a
        fresh Activity. A tool call's new subject is the superseded one with
        only its preview digest replaced (same invocation, arguments, target,
        scope and epoch: rebuilt from the invocation's earlier preview it must
        hash to the superseded digest); a workflow step binds the recomputed
        plan recorded with the supersession.
        """
        record = approval_supersession(state, approval.supersedes_approval_id)
        if record is None:
            raise InvalidRunTransitionError("approval was not superseded by a changed preview")
        if record.superseded_by is not None:
            raise InvalidRunTransitionError("superseded approval was already re-requested")
        if record.changes >= PREVIEW_CHANGE_LIMIT:
            raise InvalidRunTransitionError("preview changed too often to request approval")
        if approval.approval_kind == "clarification" or approval.choices is not None:
            raise InvalidRunTransitionError("a clarification card cannot re-approve a preview")
        if approval.subject_activity_id == record.subject_activity_id or any(
            activity_id == approval.subject_activity_id
            for activity_id, _, _ in (*state.requested_activities, *state.settled_activities)
        ):
            raise InvalidRunTransitionError("a re-approval addresses a fresh Activity")
        subject = approval.subject
        if record.subject_digest is None:
            if subject is not None:
                raise InvalidRunTransitionError("a workflow re-approval binds no tool subject")
            return
        if subject is None or subject.preview_digest is None:
            raise InvalidRunTransitionError("a tool re-approval binds its new preview")
        # A preview that flapped back (P0 -> P1 -> P0) re-approves the very
        # subject it superseded: allowed, but only under this new approval id
        # (the superseded approval itself never authorizes again).
        if subject.digest != record.subject_digest and not any(
            invocation == subject.invocation_id
            and subject.model_copy(update={"preview_digest": earlier}).digest
            == record.subject_digest
            for invocation, earlier in state.previews
        ):
            raise InvalidRunTransitionError("re-approval subject is not the superseded intent")

    @staticmethod
    def _require_bound_preview(state: RunState, approval: RequestApprovalPayloadV3) -> None:
        """A preview on an approval is the invocation's own PreviewProduced dry run.

        The subject (v2) and the request carry the same digest, recorded for
        that invocation; a subject binding a preview needs the ready status.
        """
        subject = approval.subject
        bound = subject.preview_digest if subject is not None else None
        if approval.preview_digest is None and bound is None:
            return
        if subject is None and (
            RunAggregate._remediation_plan_bound(state, approval)
            or RunAggregate._remediation_replan_bound(state, approval)
        ):
            return
        if (
            subject is None
            or bound != approval.preview_digest
            or (subject.invocation_id, bound) not in state.previews
        ):
            raise InvalidRunTransitionError("approval preview is not this invocation's preview")

    def _decide_RequestApproval(
        self,
        state: RunState,
        payload: RequestApprovalPayloadV3,
        *,
        issued_at: datetime,
    ) -> Decision:
        # Activities may still be in flight (round batches keep dispatching);
        # evolve parks the Run in WAITING(approval) only when it is idle.
        if state.status != RunStatus.RUNNING:
            raise InvalidRunTransitionError("approval requires a running Run")
        if state.pending_approval(payload.approval_id) is not None:
            raise InvalidRunTransitionError("approval identity was already requested")
        prior = next(
            (
                decision
                for decided_id, decision, _ in state.approval_decisions
                if decided_id == payload.approval_id
            ),
            None,
        )
        if prior is not None:
            raise InvalidRunTransitionError("approval identity was already decided")
        if payload.supersedes_approval_id is not None:
            self._require_reapproval(state, payload)
        policy_events = self._approval_policy_events(state, (payload,))
        # Mirror the Activity-request timeout: a durable command fences the
        # approval so an unanswered one cannot pin the Run forever. The timer
        # cancels itself when the Run reaches any terminal state; firing after
        # the approval was decided is a no-op.
        ttl_minutes = payload.ttl_minutes or DEFAULT_APPROVAL_TTL_MINUTES
        due_at = issued_at + timedelta(minutes=ttl_minutes)
        timeout = self._approval_timer(
            state,
            key=f"opencitadel:approval-timeout:{payload.approval_id}",
            due_at=due_at,
            causation_id=payload.approval_id,
            command_type="ExpireApproval",
            command_schema_version=3,
            payload=ExpireApprovalPayloadV3(
                approval_id=payload.approval_id, ttl_minutes=ttl_minutes
            ),
        )
        # A clarification card is the requester's own question: nobody above
        # the requester is asked to answer it.
        escalations = (
            ()
            if payload.approval_kind == "clarification"
            else self._escalation_timers(
                state,
                approval_id=payload.approval_id,
                batch_id=None,
                issued_at=issued_at,
                ttl_minutes=ttl_minutes,
            )
        )
        return Decision(
            events=(
                *policy_events,
                self._new_event(
                    "ApprovalRequested",
                    payload.model_dump(mode="json", exclude={"subject"}),
                    internal_payload={
                        "subject": payload.subject.model_dump(mode="json")
                        if payload.subject
                        else None
                    },
                ),
            ),
            scheduled_commands=(timeout, *escalations),
        )

    def _approval_timer(
        self,
        state: RunState,
        *,
        key: str,
        due_at: datetime,
        causation_id: UUID,
        command_type: str,
        command_schema_version: int,
        payload: BaseModel,
    ) -> ScheduledCommandRequest:
        """One durable approval timer (expiry or escalation).

        Only Run termination cancels it. Timer cancellation matches by event
        type per stream, so cancelling on "ApprovalDecided" would also cancel
        the timers of other still-pending approvals; a timer that fires after
        its approval was settled is an idempotent no-op instead. Identities are
        per approval (or batch) and purpose, so no timer replaces another.
        """
        timer_id = uuid5(NAMESPACE_URL, key)
        return ScheduledCommandRequest(
            timer_id=timer_id,
            due_at=due_at,
            command=CommandEnvelope(
                command_id=timer_id,
                command_type=command_type,
                command_schema_version=command_schema_version,
                stream_type="run",
                stream_id=str(state.run_id),
                expected_stream_version=None,
                owner_user_id=state.owner_user_id,
                team_id=state.team_id,
                correlation_id=state.correlation_id or causation_id,
                causation_id=causation_id,
                issued_at=due_at,
                payload=payload.model_dump(mode="json"),
            ),
            cancellation_event_types=frozenset({"RunCompleted", "RunFailed", "RunCancelled"}),
            cancellation_activity_id=None,
        )

    def _escalation_timers(
        self,
        state: RunState,
        *,
        approval_id: UUID,
        batch_id: UUID | None,
        issued_at: datetime,
        ttl_minutes: int,
    ) -> tuple[ScheduledCommandRequest, ...]:
        """``EscalateApproval`` timers per the Run's frozen ``governance.escalation``.

        The chain's first level is the audience the request itself notified;
        every later level escalates in order, the first at
        ``issued_at + ttl * at_fraction`` and the rest spread evenly over the
        remaining TTL. ``webhook`` needs a configured URL. A Run without a
        frozen policy (pre-policy streams) does not escalate.
        """
        snapshot = state.policy_snapshot
        if snapshot is None:
            return ()
        escalation = snapshot.common.governance.escalation
        levels = [
            level
            for level in dict.fromkeys(escalation.chain[1:])
            if level != "webhook" or escalation.webhook_url
        ]
        ttl = timedelta(minutes=ttl_minutes)
        kind = "approval-batch-escalation" if batch_id is not None else "approval-escalation"
        return tuple(
            self._approval_timer(
                state,
                key=f"opencitadel:{kind}:{approval_id}:{level}",
                due_at=issued_at
                + ttl
                * (escalation.at_fraction + (1 - escalation.at_fraction) * index / len(levels)),
                causation_id=approval_id,
                command_type="EscalateApproval",
                command_schema_version=1,
                payload=EscalateApprovalPayload(
                    approval_id=approval_id, level=level, batch_id=batch_id
                ),
            )
            for index, level in enumerate(levels)
        )

    def _decide_DeclareRoundBatch(
        self,
        state: RunState,
        payload: DeclareRoundBatchPayloadV2,
        *,
        issued_at: datetime,
    ) -> Decision:
        if state.status != RunStatus.RUNNING:
            raise InvalidRunTransitionError("round batch requires a running Run")
        if any(item.round_index == payload.round_index for item in state.rounds):
            raise InvalidRunTransitionError("round batch was already declared")
        call_ids = [call.activity_id for call in payload.calls]
        if len(set(call_ids)) != len(call_ids):
            raise InvalidRunTransitionError("round batch repeats an Activity identity")
        invocation_ids = [call.invocation_id for call in payload.calls if call.invocation_id]
        if len(set(invocation_ids)) != len(invocation_ids):
            raise InvalidRunTransitionError("round batch repeats an invocation identity")
        calls_by_id = {call.activity_id: call for call in payload.calls}
        batch_digest = round_batch_digest(payload.calls)
        events: list[NewEvent] = [
            self._new_event(
                "RoundBatchDeclared",
                RoundBatchRecord(
                    round_index=payload.round_index,
                    originating_activity_id=payload.originating_activity_id,
                    call_order=tuple(call_ids),
                    batch_digest=batch_digest,
                ).model_dump(mode="json"),
            )
        ]
        activity_requests: list[ActivityRequest] = []
        scheduled: list[ScheduledCommandRequest] = []
        for call in payload.calls:
            if call.round_index is not None and call.round_index != payload.round_index:
                raise InvalidRunTransitionError("round batch call belongs to another round")
            if not call.dispatch_now:
                continue
            if call.requires_approval:
                raise InvalidRunTransitionError("approval-gated call cannot dispatch now")
            request = RequestActivityPayloadV5.model_validate(
                {
                    **call.model_dump(exclude={"requires_approval", "dispatch_now"}),
                    "round_index": payload.round_index,
                }
            )
            dispatched = self._decide_RequestActivity(state, request)
            events.extend(dispatched.events)
            activity_requests.extend(dispatched.activity_requests)
            scheduled.extend(dispatched.scheduled_commands)
        if payload.approvals:
            approval_ids = [item.approval_id for item in payload.approvals]
            if len(set(approval_ids)) != len(approval_ids):
                raise InvalidRunTransitionError("approval batch repeats an approval identity")
            decided = {decided_id for decided_id, _, _ in state.approval_decisions}
            pending = {item.approval_id for item in state.pending_approvals}
            if decided.intersection(approval_ids) or pending.intersection(approval_ids):
                raise InvalidRunTransitionError("approval identity was already requested")
            for approval in payload.approvals:
                subject_call = calls_by_id.get(approval.subject_activity_id)
                if subject_call is None or not subject_call.requires_approval:
                    raise InvalidRunTransitionError(
                        "approval subject is not an approval-gated call of this round"
                    )
                if subject_call.dispatch_now:
                    raise InvalidRunTransitionError("approval-gated call cannot dispatch now")
                if approval.choices is not None:
                    raise InvalidRunTransitionError("clarification approvals cannot be batched")
                if approval.supersedes_approval_id is not None:
                    # A changed-preview re-approval is always a single request.
                    raise InvalidRunTransitionError("re-approvals cannot be batched")
            events.extend(self._approval_policy_events(state, payload.approvals))
            batch_id = payload.batch_id or uuid5(
                NAMESPACE_URL,
                "opencitadel:approval-batch:"
                f"{state.run_id}:{state.retry_generation}:{payload.round_index}",
            )
            ttl_minutes = payload.ttl_minutes or DEFAULT_APPROVAL_TTL_MINUTES
            expires_at = issued_at + timedelta(minutes=ttl_minutes)
            events.append(
                self._new_event(
                    "ApprovalBatchRequested",
                    ApprovalBatchRequestedPayloadV2(
                        batch_id=batch_id,
                        subjects=tuple(
                            ApprovalBatchSubjectV2(
                                approval_id=item.approval_id,
                                subject_activity_id=item.subject_activity_id,
                                subject_digest=item.subject_digest,
                                subject_label=item.subject_label,
                                risk_summary=item.risk_summary,
                                approval_kind=item.approval_kind,
                                public_preview=item.public_preview,
                                tier=item.tier,
                                policy_revision_digest=item.policy_revision_digest,
                                policy_input_digest=item.policy_input_digest,
                                preview_digest=item.preview_digest,
                                matched_policy_ids=item.matched_policy_ids,
                                self_approval_permitted=item.self_approval_permitted,
                                credential_scopes=item.credential_scopes,
                                preview_status=item.preview_status,
                                preview_summary=item.preview_summary,
                            )
                            for item in payload.approvals
                        ),
                        batch_digest=batch_digest,
                        expires_at=expires_at,
                    ).model_dump(mode="json"),
                    internal_payload={
                        "subjects": [
                            item.subject.model_dump(mode="json") if item.subject else None
                            for item in payload.approvals
                        ]
                    },
                )
            )
            # One expiry (and one escalation per level) for the whole batch:
            # the items share expires_at, and each firing acts on every item
            # still pending then. Individual decisions do not cancel the batch
            # timers: once every item is settled they are idempotent no-ops.
            scheduled.append(
                self._approval_timer(
                    state,
                    key=f"opencitadel:approval-batch-timeout:{batch_id}",
                    due_at=expires_at,
                    causation_id=batch_id,
                    command_type="ExpireApproval",
                    command_schema_version=3,
                    payload=ExpireApprovalPayloadV3(
                        approval_id=batch_id, batch_id=batch_id, ttl_minutes=ttl_minutes
                    ),
                )
            )
            scheduled.extend(
                self._escalation_timers(
                    state,
                    approval_id=batch_id,
                    batch_id=batch_id,
                    issued_at=issued_at,
                    ttl_minutes=ttl_minutes,
                )
            )
        return Decision(
            events=tuple(events),
            activity_requests=tuple(activity_requests),
            scheduled_commands=tuple(scheduled),
        )

    @staticmethod
    def _awaits_approval(state: RunState) -> bool:
        """Approvals are decidable while RUNNING (model A), parked on them, or
        parked on an activity-retry backoff (whose timer resumes the Run)."""
        return state.status == RunStatus.RUNNING or (
            state.status == RunStatus.WAITING
            and state.wait_reason in {"approval", "activity_retry"}
        )

    def _cancel_active_activities(self, state: RunState) -> tuple[NewEvent, ...]:
        generations = dict(state.activity_generations)
        return tuple(
            self._new_event(
                "ActivityCancelled",
                {
                    "activity_id": str(activity_id),
                    "generation": generations[activity_id],
                    "failure_code": "ACTIVITY_CANCELLED",
                },
            )
            for activity_id in state.active_activity_ids
        )

    def _timer_targets(
        self, state: RunState, approval_id: UUID, batch_id: UUID | None
    ) -> tuple[PendingApproval, ...]:
        """The approvals an approval timer still acts on (empty: the timer is inert).

        Approval timers are idempotent: once the approval (or every item of the
        batch) was decided, or the Run otherwise moved on, they do nothing.
        """
        # A timer firing while the Run waits for another reason (an unknown
        # external outcome, a Run retry) is not consumed: ``_rearmed`` keeps
        # it due, so the approval still expires / escalates once decidable.
        if not self._awaits_approval(state):
            return ()
        return self._pending_targets(state, approval_id, batch_id)

    @staticmethod
    def _pending_targets(
        state: RunState, approval_id: UUID, batch_id: UUID | None
    ) -> tuple[PendingApproval, ...]:
        if batch_id is not None:
            return tuple(item for item in state.pending_approvals if item.batch_id == batch_id)
        single = state.pending_approval(approval_id)
        return (single,) if single is not None else ()

    def _rearmed(
        self,
        state: RunState,
        *,
        command_type: str,
        command_schema_version: int,
        payload: BaseModel,
        issued_at: datetime,
    ) -> Decision:
        """An approval timer that fired while its approval is not decidable.

        While the approval is still pending (the Run waits for an unknown
        external outcome, a Run retry, ...) the same timer is scheduled again
        after ``approval_timer_rearm_delay(deferrals)`` (15 min, doubling, cap
        4 h), carrying ``deferrals + 1`` (deterministic: a timer's
        ``issued_at`` is its due time), so on_expire / escalation still apply
        once the Run can decide it again. A settled approval's timer stays inert.
        """
        if self._awaits_approval(state) or not self._pending_targets(
            state, payload.approval_id, payload.batch_id
        ):
            return Decision(events=())
        deferrals = getattr(payload, "deferrals", 0)
        due_at = issued_at + approval_timer_rearm_delay(deferrals)
        model = (
            ExpireApprovalPayloadV4
            if command_type == "ExpireApproval"
            else EscalateApprovalPayloadV2
        )
        payload = model.model_validate(
            {**payload.model_dump(mode="json"), "deferrals": deferrals + 1}
        )
        identity = canonical_json_bytes(payload.model_dump(mode="json")).decode()
        # A durable timer must be caused by a persisted event.
        return Decision(
            events=(
                self._new_event(
                    "ApprovalTimerDeferred",
                    ApprovalTimerDeferredPayload(
                        approval_id=payload.approval_id,
                        batch_id=payload.batch_id,
                        command_type=command_type,
                        due_at=due_at,
                    ).model_dump(mode="json"),
                ),
            ),
            scheduled_commands=(
                self._approval_timer(
                    state,
                    key=f"opencitadel:approval-timer-rearm:{command_type}:{identity}:"
                    f"{due_at.isoformat()}",
                    due_at=due_at,
                    causation_id=payload.approval_id,
                    command_type=command_type,
                    command_schema_version=command_schema_version,
                    payload=payload,
                ),
            ),
        )

    def _decide_EscalateApproval(
        self,
        state: RunState,
        payload: EscalateApprovalPayload,
        *,
        issued_at: datetime,
    ) -> Decision:
        if not self._awaits_approval(state):
            return self._rearmed(
                state,
                command_type="EscalateApproval",
                command_schema_version=2,
                payload=payload,
                issued_at=issued_at,
            )
        return Decision(
            events=tuple(
                self._new_event(
                    "ApprovalEscalated",
                    ApprovalEscalatedPayload(
                        approval_id=item.approval_id,
                        level=payload.level,
                        batch_id=item.batch_id,
                        tier=item.tier,
                    ).model_dump(mode="json"),
                )
                for item in self._timer_targets(state, payload.approval_id, payload.batch_id)
            )
        )

    def _decide_ExpireApproval(
        self,
        state: RunState,
        payload: ExpireApprovalPayloadV3,
        *,
        issued_at: datetime,
    ) -> Decision:
        if not self._awaits_approval(state):
            return self._rearmed(
                state,
                command_type="ExpireApproval",
                command_schema_version=4,
                payload=payload,
                issued_at=issued_at,
            )
        expiring = self._timer_targets(state, payload.approval_id, payload.batch_id)
        if not expiring:
            return Decision(events=())
        snapshot = state.policy_snapshot
        # Pre-policy Runs keep the historical behaviour (cancel).
        on_expire = snapshot.common.governance.on_expire if snapshot is not None else "cancel_run"
        if on_expire == "extend_once" and not payload.extended:
            # One more TTL, exactly once: the extension timer carries
            # ``extended`` and its expiry declines with feedback.
            ttl_minutes = payload.ttl_minutes or DEFAULT_APPROVAL_TTL_MINUTES
            new_expires_at = issued_at + timedelta(minutes=ttl_minutes)
            return Decision(
                events=tuple(
                    self._new_event(
                        "ApprovalExtended",
                        ApprovalExtendedPayload(
                            approval_id=item.approval_id,
                            new_expires_at=new_expires_at,
                            batch_id=item.batch_id,
                        ).model_dump(mode="json"),
                    )
                    for item in expiring
                ),
                scheduled_commands=(
                    self._approval_timer(
                        state,
                        key=f"opencitadel:approval-timeout-extension:{payload.approval_id}",
                        due_at=new_expires_at,
                        causation_id=payload.approval_id,
                        command_type="ExpireApproval",
                        command_schema_version=3,
                        payload=ExpireApprovalPayloadV3(
                            approval_id=payload.approval_id,
                            batch_id=payload.batch_id,
                            ttl_minutes=ttl_minutes,
                            extended=True,
                        ),
                    ),
                ),
            )
        events: list[NewEvent] = [
            self._new_event("ApprovalExpired", {"approval_id": str(item.approval_id)})
            for item in expiring
        ]
        if payload.batch_id is not None:
            events.append(
                self._new_event(
                    "ApprovalBatchExpired",
                    ApprovalBatchExpiredPayload(
                        batch_id=payload.batch_id,
                        approval_ids=tuple(item.approval_id for item in expiring),
                    ).model_dump(mode="json"),
                )
            )
        if not all(expiry_declines(state, item.approval_kind) for item in expiring):
            # "rejected" semantics: drain in-flight Activities and advance the
            # Run to a terminal CANCELLED state so it is no longer stuck.
            events.extend(self._cancel_active_activities(state))
            events.append(self._new_event("RunCancelled", {"reason": "approval_expired"}))
            return Decision(events=tuple(events))
        # decline_with_feedback (or the second expiry of extend_once): each
        # expired call is declined, the model is told why, the Run goes on.
        # The decision also clears any T2 votes collected so far.
        events.extend(
            self._new_event(
                "ApprovalDecided",
                DecideApprovalPayloadV3(
                    approval_id=item.approval_id,
                    decision="declined_with_feedback",
                    actor_user_id=APPROVAL_EXPIRY_ACTOR,
                    feedback=APPROVAL_EXPIRY_FEEDBACK,
                    expected_subject_digest=item.subject_digest,
                    batch_id=item.batch_id,
                ).model_dump(mode="json"),
            )
            for item in expiring
        )
        return self._settle_decisions(state, tuple(events), rejected=False)

    def _pending_for_decision(
        self,
        state: RunState,
        approval_id: UUID,
        expected_subject_digest: str | None,
        batch_id: UUID | None,
    ) -> PendingApproval:
        pending = state.pending_approval(approval_id)
        if not self._awaits_approval(state) or pending is None:
            raise InvalidRunTransitionError("approval is not pending")
        if batch_id is not None and pending.batch_id != batch_id:
            raise InvalidRunTransitionError("approval belongs to another approval batch")
        if expected_subject_digest != pending.subject_digest:
            raise InvalidRunTransitionError("approval subject changed")
        return pending

    def _settle_decisions(
        self,
        state: RunState,
        decided: tuple[NewEvent, ...],
        *,
        rejected: bool,
    ) -> Decision:
        if rejected:
            return Decision(
                events=(
                    *decided,
                    *self._cancel_active_activities(state),
                    self._new_event("RunCancelled", {"reason": "approval_rejected"}),
                )
            )
        # Only an approval wait resumes on a decision; an activity-retry wait
        # stays parked until its backoff timer delivers ResumeRun.
        if state.status == RunStatus.WAITING and state.wait_reason == "approval":
            return Decision(events=(*decided, self._new_event("RunResumed", {})))
        return Decision(events=decided)

    def _quorum_vote(
        self,
        state: RunState,
        pending: PendingApproval,
        *,
        decision: str,
        actor_user_id: str,
        revoked_approvers: tuple[str, ...],
        batch_id: UUID | None,
    ) -> NewEvent | None:
        """``ApprovalQuorumProgress`` for a counted vote short of the quorum, else None.

        Only an ``approved`` vote on an approval needing several approvals is
        counted: the same approver twice is refused, and a recorded vote whose
        voter the deciding transaction found ineligible (``revoked``) is dropped. Any other
        verdict -- and the vote that reaches the quorum -- settles the approval
        (None: the caller emits ``ApprovalDecided``), so one ``rejected``
        terminates a T2 immediately.
        """
        required = pending.required_approvals
        if decision != "approved" or required == 1:
            return None
        recorded = tuple(
            voter
            for approval_id, voter in state.approval_quorum
            if approval_id == pending.approval_id
        )
        if actor_user_id in recorded:
            raise InvalidRunTransitionError("duplicate approver")
        counted = tuple(voter for voter in recorded if voter not in revoked_approvers)
        approvers = (*counted, actor_user_id)
        if len(approvers) >= required:
            return None
        return self._new_event(
            "ApprovalQuorumProgress",
            ApprovalQuorumProgressPayload(
                approval_id=pending.approval_id,
                approvals=len(approvers),
                required=required,
                actor_user_id=actor_user_id,
                approvers=approvers,
                dropped_approvers=tuple(voter for voter in recorded if voter not in counted),
                batch_id=batch_id,
            ).model_dump(mode="json"),
        )

    def _decide_DecideApproval(
        self,
        state: RunState,
        payload: DecideApprovalPayloadV4,
    ) -> Decision:
        pending = self._pending_for_decision(
            state, payload.approval_id, payload.expected_subject_digest, payload.batch_id
        )
        progress = self._quorum_vote(
            state,
            pending,
            decision=payload.decision,
            actor_user_id=payload.actor_user_id,
            revoked_approvers=payload.revoked_approvers,
            batch_id=payload.batch_id,
        )
        if progress is not None:
            # Still collecting approvals: the approval stays pending, no resume.
            return Decision(events=(progress,))
        decided = self._new_event(
            "ApprovalDecided", payload.model_dump(mode="json", exclude={"revoked_approvers"})
        )
        return self._settle_decisions(state, (decided,), rejected=payload.decision == "rejected")

    def _decide_DecideApprovalBatch(
        self,
        state: RunState,
        payload: DecideApprovalBatchPayloadV2,
    ) -> Decision:
        approval_ids = [item.approval_id for item in payload.decisions]
        if len(set(approval_ids)) != len(approval_ids):
            raise InvalidRunTransitionError("approval batch decision repeats an approval")
        # All-or-nothing: any stale subject (or a duplicate quorum approver)
        # rejects the whole batch. The service filters changed subjects before
        # submitting. A T2 item short of its quorum records its vote and stays
        # pending; the other items settle now and are not held back by it.
        events: list[NewEvent] = []
        decided = False
        for item in payload.decisions:
            pending = self._pending_for_decision(
                state, item.approval_id, item.expected_subject_digest, payload.batch_id
            )
            progress = self._quorum_vote(
                state,
                pending,
                decision=item.decision,
                actor_user_id=payload.actor_user_id,
                revoked_approvers=item.revoked_approvers,
                batch_id=payload.batch_id,
            )
            if progress is not None:
                events.append(progress)
                continue
            decided = True
            events.append(
                self._new_event(
                    "ApprovalDecided",
                    DecideApprovalPayloadV3(
                        approval_id=item.approval_id,
                        decision=item.decision,
                        actor_user_id=payload.actor_user_id,
                        feedback=item.feedback,
                        expected_subject_digest=item.expected_subject_digest,
                        batch_id=payload.batch_id,
                    ).model_dump(mode="json"),
                )
            )
        if not decided:
            return Decision(events=tuple(events))
        return self._settle_decisions(
            state,
            tuple(events),
            rejected=any(item.decision == "rejected" for item in payload.decisions),
        )

    def _decide_CompleteRun(self, state: RunState, payload: CompleteRunPayload) -> Decision:
        if state.status != RunStatus.RUNNING or state.active_activity_ids:
            raise InvalidRunTransitionError("Run is not ready to complete")
        return self._event("RunCompleted", payload.model_dump(mode="json"))

    def _decide_FailRun(
        self,
        state: RunState,
        payload: FailRunPayload,
        *,
        issued_at: datetime,
    ) -> Decision:
        if state.status not in {RunStatus.RUNNING, RunStatus.WAITING}:
            raise InvalidRunTransitionError("Run cannot fail from its current state")
        if payload.retryable and state.wait_reason in {
            "external_outcome_unknown",
            "result_material_missing",
        }:
            raise InvalidRunTransitionError("unknown external effects cannot retry the Run")
        if payload.retryable:
            # D6: the retry is timer-driven instead of decision-loop-driven. A
            # durable, deterministic timer delivers RetryRun after exponential
            # backoff; the decision loop treats WAITING(retry) as idle (see
            # decisions/base.py lifecycle_command), which prevents the old
            # zero-delay retry storm. The timer cancels itself if the Run is
            # retried (this timer fired), cancelled, or otherwise terminated
            # before it fires.
            delay_seconds = min(
                RETRY_BACKOFF_BASE_SECONDS * (2**state.retry_generation),
                RETRY_BACKOFF_CAP_SECONDS,
            )
            due_at = issued_at + timedelta(seconds=delay_seconds)
            timer_id = uuid5(
                NAMESPACE_URL,
                f"opencitadel:run-retry:{state.run_id}:{state.retry_generation}",
            )
            retry = ScheduledCommandRequest(
                timer_id=timer_id,
                due_at=due_at,
                command=CommandEnvelope(
                    command_id=timer_id,
                    command_type="RetryRun",
                    command_schema_version=1,
                    stream_type="run",
                    stream_id=str(state.run_id),
                    expected_stream_version=None,
                    owner_user_id=state.owner_user_id,
                    team_id=state.team_id,
                    correlation_id=state.correlation_id or state.run_id,
                    causation_id=None,
                    issued_at=due_at,
                    payload={},
                ),
                cancellation_event_types=frozenset(
                    {
                        "RunRetried",
                        "RunCancelled",
                        "RunCompleted",
                        "RunFailed",
                    }
                ),
                cancellation_activity_id=None,
            )
            return Decision(
                events=(
                    self._new_event(
                        "RunAttemptFailed",
                        payload.model_dump(mode="json"),
                    ),
                ),
                scheduled_commands=(retry,),
            )
        event_payload: dict[str, JsonValue] = {
            "failure_code": payload.failure_code,
        }
        return self._event("RunFailed", event_payload)

    def _decide_RetryActivity(
        self,
        state: RunState,
        payload: RetryActivityPayload,
        *,
        issued_at: datetime,
    ) -> Decision:
        """Schedule the next attempt of one failed logical Activity (P3-03).

        Unlike FailRun(retryable) this never bumps ``retry_generation``: every
        settled Activity keeps its outcome and only ``activity_key`` moves to a
        fresh attempt identity. The Run parks in WAITING(activity_retry) until a
        durable timer delivers ResumeRun after the backoff; Activities already
        in flight keep settling meanwhile.
        """
        if state.status != RunStatus.RUNNING:
            raise InvalidRunTransitionError("activity retry requires a running Run")
        if (
            payload.failed_activity_id,
            "failed",
            state.retry_generation,
        ) not in state.settled_activities:
            raise InvalidRunTransitionError("activity retry requires a failed Activity")
        current = next(
            (count for key, count in state.activity_attempts if key == payload.activity_key),
            0,
        )
        if payload.attempt != current + 1:
            raise InvalidRunTransitionError("activity retry attempt is not the next attempt")
        due_at = issued_at + timedelta(seconds=payload.backoff_seconds)
        timer_id = uuid5(
            NAMESPACE_URL,
            f"opencitadel:activity-retry:{state.run_id}:{state.retry_generation}:"
            f"{payload.activity_key}:{payload.attempt}",
        )
        resume = ScheduledCommandRequest(
            timer_id=timer_id,
            due_at=due_at,
            command=CommandEnvelope(
                command_id=timer_id,
                command_type="ResumeRun",
                command_schema_version=1,
                stream_type="run",
                stream_id=str(state.run_id),
                expected_stream_version=None,
                owner_user_id=state.owner_user_id,
                team_id=state.team_id,
                correlation_id=state.correlation_id or state.run_id,
                causation_id=payload.failed_activity_id,
                issued_at=due_at,
                payload={},
            ),
            cancellation_event_types=frozenset(
                {"RunResumed", "RunCancelled", "RunCompleted", "RunFailed"}
            ),
            cancellation_activity_id=None,
        )
        return Decision(
            events=(
                self._new_event(
                    "ActivityAttemptScheduled",
                    ActivityAttemptScheduledPayload(
                        activity_key=payload.activity_key,
                        attempt=payload.attempt,
                        failed_activity_id=payload.failed_activity_id,
                        due_at=due_at,
                    ).model_dump(mode="json"),
                ),
                self._new_event("RunWaiting", {"reason": "activity_retry"}),
            ),
            scheduled_commands=(resume,),
        )

    def _decide_CancelRun(self, state: RunState, payload: CancelRunPayload) -> Decision:
        if state.status == RunStatus.NEW:
            raise InvalidRunTransitionError("uncreated Run cannot be cancelled")
        # RunCancelled's evolve clears pending_approvals with the other
        # in-flight sets.
        return Decision(
            events=(
                *self._cancel_active_activities(state),
                self._new_event("RunCancelled", payload.model_dump(mode="json")),
            )
        )

    def _decide_RequestActivity(
        self,
        state: RunState,
        payload: RequestActivityPayload,
    ) -> Decision:
        if state.status != RunStatus.RUNNING:
            raise InvalidRunTransitionError("Activities require a running Run")
        required_digest = getattr(payload, "definition_digest", None)
        handler_version = getattr(payload, "handler_version", None)
        if state.definition_pin is not None:
            if state.definition_manifest is None:
                raise InvalidRunTransitionError("pinned Run lacks its immutable handler closure")
            state.definition_manifest.require_pin(state.definition_pin)
            declared_version = state.definition_manifest.handler_version(payload.activity_type)
            if (
                required_digest is not None
                and required_digest != state.definition_pin.manifest_digest
            ):
                raise InvalidRunTransitionError("Activity definition differs from its Run")
            if handler_version is not None and handler_version != declared_version:
                raise InvalidRunTransitionError(
                    "Activity handler differs from its frozen definition"
                )
            required_digest, handler_version = (
                state.definition_pin.manifest_digest,
                declared_version,
            )
        elif required_digest is not None or handler_version is not None:
            raise InvalidRunTransitionError("unpinned Run cannot invent a definition binding")
        if payload.activity_id in state.active_activity_ids:
            return Decision(events=())
        if any(
            activity_id == payload.activity_id for activity_id, _, _ in state.settled_activities
        ):
            raise InvalidRunTransitionError("Activity identity was already settled")
        raw_subject = payload.input_payload.get("subject")
        if raw_subject is not None:
            subject = ToolApprovalSubject.model_validate(raw_subject)
            if (
                payload.subject_digest != subject.digest
                or payload.invocation_id != subject.invocation_id
            ):
                raise InvalidRunTransitionError("Activity invocation binding mismatch")
        # A declined call (declined_with_feedback, by a reviewer or on expiry)
        # still settles through its tool.call Activity on the v2 planner path:
        # the handler returns TOOL_DECLINED without preparing or sending.
        declined = payload.input_payload.get("approval_declined")
        if declined is not None and not self._declined_activity(state, payload.activity_id):
            raise InvalidRunTransitionError("declined call has no declined approval")
        policy_events: tuple[NewEvent, ...] = ()
        decision = activity_policy_decision(payload.input_payload)
        preview_denied = payload.input_payload.get("preview_denied")
        if preview_denied is not None and not self._preview_required(state, decision):
            raise InvalidRunTransitionError("preview denial without a required preview")
        if decision is not None:
            invocation_id = getattr(payload, "invocation_id", None)
            if invocation_id is None:
                raise InvalidRunTransitionError("an Activity policy decision needs its invocation")
            if (
                decision.outcome == "require_approval"
                and declined is None
                and preview_denied is None
                and not self._approved_invocation(state, payload)
            ):
                raise InvalidRunTransitionError("approval-gated invocation has no approved subject")
            policy_events = self._policy_evaluated(
                state,
                invocation_id=invocation_id,
                tier=decision.tier,
                policy_revision_digest=decision.policy_revision_digest,
                policy_input_digest=decision.policy_input_digest,
                matched_policy_ids=decision.matched_policy_ids,
            )
        # A superseded approval (changed preview, decision ⑪) authorizes no attempt.
        approved = live_approved_approvals(state)
        approved_plan = payload.input_payload.get("approved_plan")
        if approved_plan is not None and not self._approved_replan(
            state, payload.activity_id, approved_plan
        ):
            raise InvalidRunTransitionError("re-approved plan is not this Activity's approval")
        if getattr(payload, "attempt", 0) > 0 and payload.subject_digest is not None:
            # A retry attempt has a fresh Activity identity, so the approval it
            # inherits is located by the exact subject digest, not the identity.
            # A retry repeats a known intent: its digest was either sent for
            # approval (then approved at least once, an earlier rejection
            # notwithstanding) or already ran without a gate. A digest that is
            # neither is a new, unreviewed subject and is refused.
            requested = {
                approval_id
                for approval_id, _, digest in state.approval_subjects
                if digest == payload.subject_digest
            }
            ran_ungated = any(
                digest == payload.subject_digest for _, _, digest in state.activity_subjects
            )
            if (requested and not requested & approved) or (not requested and not ran_ungated):
                raise InvalidRunTransitionError("Activity does not match approved subject")
        else:
            bound = [
                digest
                for approval_id, activity_id, digest in state.approval_subjects
                if activity_id == payload.activity_id and approval_id in approved
            ]
            if bound and payload.subject_digest != bound[-1]:
                raise InvalidRunTransitionError("Activity does not match approved subject")
        request = ActivityRequest(
            activity_id=payload.activity_id,
            activity_type=payload.activity_type,
            aggregate_type="run",
            aggregate_id=str(state.run_id),
            generation=state.retry_generation,
            timeout_at=payload.timeout_at,
            input_ref=payload.input_ref,
            input_digest=payload.input_digest,
            input_payload=payload.input_payload,
            definition_digest=required_digest,
            handler_version=handler_version,
        )
        timer_id = uuid5(
            NAMESPACE_URL,
            f"opencitadel:activity-timeout:{payload.activity_id}:{state.retry_generation}",
        )
        timeout = ScheduledCommandRequest(
            timer_id=timer_id,
            due_at=payload.timeout_at,
            command=CommandEnvelope(
                command_id=timer_id,
                command_type="FailActivity",
                command_schema_version=1,
                stream_type="run",
                stream_id=str(state.run_id),
                expected_stream_version=None,
                owner_user_id=state.owner_user_id,
                team_id=state.team_id,
                correlation_id=state.correlation_id or payload.activity_id,
                causation_id=payload.activity_id,
                issued_at=payload.timeout_at,
                payload={
                    "activity_id": str(payload.activity_id),
                    "generation": state.retry_generation,
                    "failure_code": "ACTIVITY_TIMEOUT",
                },
            ),
            cancellation_event_types=frozenset(
                {
                    "ActivityCompleted",
                    "ActivityFailed",
                    "ActivityOutcomeUnknown",
                    "ActivityCancelled",
                    "RunCompleted",
                    "RunFailed",
                    "RunCancelled",
                }
            ),
            cancellation_activity_id=payload.activity_id,
        )
        return Decision(
            events=(
                *policy_events,
                self._new_event(
                    "ActivityRequested",
                    {
                        **payload.model_dump(
                            mode="json",
                            exclude={"input_payload"},
                        ),
                        "generation": state.retry_generation,
                        "definition_digest": required_digest,
                        "handler_version": handler_version,
                    },
                    internal_payload={"input_payload": payload.input_payload},
                ),
                *self._delegation_started(state, payload),
            ),
            activity_requests=(request,),
            scheduled_commands=(timeout,),
        )

    def _delegation_started(self, state: RunState, payload) -> tuple[NewEvent, ...]:
        """``DelegationStarted`` for a ``child_run.start`` carrying a delegation (P3-07).

        The planner's identities are re-derived here, never trusted: the
        delegation id from (Run, generation, invocation) and the child Run id
        from the admission key ``child:{run_id}:{invocation_id}``. An Activity
        without a frozen invocation is keyed by its own identity.
        """
        raw = payload.input_payload.get("delegation")
        if payload.activity_type != CHILD_RUN_START_ACTIVITY or raw is None:
            return ()
        if not isinstance(raw, Mapping):
            raise InvalidRunTransitionError("delegation input is invalid")
        if raw.get("budget_error") is not None:
            # P3-07: an invalid budget fraction admits no child; the activity
            # answers DELEGATION_BUDGET_INVALID, so no delegation starts.
            if (
                raw.get("budget_error") != "DELEGATION_BUDGET_INVALID"
                or raw.get("budget_fraction") is not None
            ):
                raise InvalidRunTransitionError("delegation input is invalid")
            return ()
        self._validate_delegation_bounds(state, raw)
        invocation_id = getattr(payload, "invocation_id", None) or payload.activity_id
        try:
            claimed = UUID(str(raw.get("delegation_id")))
            claimed_invocation = UUID(str(raw.get("invocation_id")))
            started = DelegationStartedPayload(
                delegation_id=claimed,
                invocation_id=invocation_id,
                activity_id=payload.activity_id,
                child_run_id=delegation_child_run_id(state.run_id, claimed),
                budget_fraction=raw.get("budget_fraction"),
            )
        except (TypeError, ValueError, ValidationError) as exc:
            raise InvalidRunTransitionError("delegation input is invalid") from exc
        if claimed_invocation != invocation_id or claimed != delegation_identity(
            state.run_id, state.retry_generation, invocation_id
        ):
            raise InvalidRunTransitionError("delegation identity mismatch")
        return (self._new_event("DelegationStarted", started.model_dump(mode="json")),)

    @staticmethod
    def _validate_delegation_bounds(state: RunState, raw: Mapping) -> None:
        """The child's cap and rounds stay within this Run's effective ones (P3-07).

        ``parent_run_token_cap``/``parent_max_rounds`` must equal this Run's
        effective (frozen semantic, else policy) values, and the child's
        ``run_token_cap`` must not exceed the cap. Blocks planned before the
        bounds were carried have neither key and are left to the activity.
        """
        if "parent_run_token_cap" not in raw and "parent_max_rounds" not in raw:
            return
        agent = getattr(validated_run_policy_snapshot(state).family_policy, "agent", None)
        if agent is None:
            raise InvalidRunTransitionError("delegation requires an Agent policy")
        cap = effective_run_token_cap(state.semantic_payload, agent.run_token_cap)
        rounds = effective_max_rounds(state.semantic_payload, agent.max_iterations)
        child_cap = raw.get("run_token_cap")
        if (
            raw.get("parent_run_token_cap") != cap
            or raw.get("parent_max_rounds") != rounds
            or type(child_cap) is not int
            or not 1 <= child_cap <= cap
        ):
            raise InvalidRunTransitionError("delegation budget bounds are invalid")

    def _delegation_settled(
        self,
        state: RunState,
        activity_id: UUID,
        failure_code: str | None,
        decision_data: Mapping[str, JsonValue] | None = None,
    ) -> tuple[NewEvent, ...]:
        """``DelegationCompleted``/``DelegationFailed`` when a delegation's Activity settles.

        A refusal before any child was admitted (``decision_data.admitted`` is
        false) settles as ``DelegationFailed(DELEGATION_REFUSED)``, which
        releases its budget fraction (P3-07). An unknown delegation that later
        resolves settles from ``unknown`` the same way.
        """
        record = next(
            (
                item
                for item in state.delegations
                if item.activity_id == activity_id and item.status in {"started", "unknown"}
            ),
            None,
        )
        if record is None:
            return ()
        if failure_code is None and (decision_data or {}).get("admitted") is False:
            failure_code = DELEGATION_REFUSED
        if failure_code is None:
            return (
                self._new_event(
                    "DelegationCompleted",
                    DelegationCompletedPayload(
                        delegation_id=record.delegation_id, child_run_id=record.child_run_id
                    ).model_dump(mode="json"),
                ),
            )
        return (
            self._new_event(
                "DelegationFailed",
                DelegationFailedPayload(
                    delegation_id=record.delegation_id,
                    child_run_id=record.child_run_id,
                    failure_code=failure_code,
                ).model_dump(mode="json"),
            ),
        )

    def _usage_accrued(self, state: RunState, payload) -> tuple[NewEvent, ...]:
        """``RunUsageAccrued`` for a settled model call or child Run (P3-07).

        The handler reports ``usage_tokens`` in the digest-bound decision
        data: a model call's provider-reported total (``usage_estimated``
        when it is a conservative estimate) or a child Run's ``usage_total``.
        A ``tool.call`` never charges (its decision data is not usage); a
        ``child_run.start`` charges as ``child_run``; other kernel activities
        that spend model tokens charge as ``model_call``.
        """
        kind = next(
            (
                activity_type
                for activity_id, activity_type, generation in state.requested_activities
                if activity_id == payload.activity_id and generation == payload.generation
            ),
            None,
        )
        source = (
            None
            if kind is None or kind == TOOL_CALL_ACTIVITY
            else "child_run"
            if kind == CHILD_RUN_START_ACTIVITY
            else "model_call"
        )
        tokens = payload.decision_data.get("usage_tokens")
        if source is None or type(tokens) is not int or tokens < 0:
            return ()
        return (
            self._new_event(
                "RunUsageAccrued",
                RunUsageAccruedPayload(activity_id=payload.activity_id).model_dump(mode="json"),
                internal_payload=RunUsageAccruedInternal(
                    usage_tokens=tokens,
                    source=source,
                    estimated=payload.decision_data.get("usage_estimated") is True,
                ).model_dump(mode="json"),
            ),
        )

    def _decide_MarkActivityCallStarted(
        self,
        state: RunState,
        payload: ActivityResultPayload,
    ) -> Decision:
        RunAggregate._validate_active_generation(state, payload)
        claim = payload.claim_generation
        if claim is None and payload.activity_id in state.started_activity_ids:
            return Decision(events=())
        if (payload.activity_id, payload.generation, claim) in state.started_activity_claims:
            return Decision(events=())
        return self._event("ActivityCallStarted", payload.model_dump(mode="json"))

    def _decide_CompleteActivity(
        self,
        state: RunState,
        payload: ActivityResultPayload,
    ) -> Decision:
        if RunAggregate._is_duplicate_settlement(state, payload, expected_status="succeeded"):
            return Decision(events=())
        RunAggregate._validate_active_generation(state, payload)
        operation = next(
            (
                item
                for item in state.effect_operations
                if item.spec.activity_id == payload.activity_id
                and item.spec.generation == payload.generation
            ),
            None,
        )
        if operation is not None and (
            operation.state != "applied"
            or operation.awaiting_result
            or operation.integrity_conflict
        ):
            raise InvalidRunTransitionError("external effect lacks confirmed complete result")
        # The decision payload itself stays off-stream (on the operational
        # activity task row, written in the same transaction); the event only
        # carries a digest that binds that row to the hash-chained history.
        return Decision(
            events=(
                self._new_event(
                    "ActivityCompleted",
                    payload.model_dump(
                        mode="json",
                        exclude={"decision_data"},
                    ),
                    internal_payload={
                        "decision_digest": decision_data_digest(payload.decision_data),
                    },
                ),
                *self._preview_produced(payload),
                *self._usage_accrued(state, payload),
                *self._delegation_settled(state, payload.activity_id, None, payload.decision_data),
            )
        )

    def _preview_produced(self, payload: ActivityResultPayload) -> tuple[NewEvent, ...]:
        """PreviewProduced for a completed ``tool.preview`` Activity.

        Recognised by identity, not by type name: the Activity id must be
        ``preview_activity_id(invocation_id, cycle)`` of the invocation it
        names (cycle 0, or a re-preview after a changed preview), so no other
        Activity can record a preview for an invocation.
        """
        data = payload.public_data
        raw_invocation = data.get("invocation_id")
        if "preview_digest" not in data or not isinstance(raw_invocation, str):
            return ()
        try:
            invocation_id = UUID(raw_invocation)
        except ValueError:
            return ()
        if preview_cycle_of(invocation_id, payload.activity_id) is None:
            return ()
        try:
            produced = PreviewProducedPayload(
                invocation_id=invocation_id,
                preview_digest=data["preview_digest"],
                kind=data.get("kind"),
                summary=data.get("summary"),
            )
        except ValidationError as exc:
            raise InvalidRunTransitionError("tool preview result is invalid") from exc
        return (self._new_event("PreviewProduced", produced.model_dump(mode="json")),)

    def _decide_FailActivity(
        self,
        state: RunState,
        payload: ActivityFailurePayload,
    ) -> Decision:
        if RunAggregate._is_duplicate_settlement(state, payload, expected_status="failed"):
            return Decision(events=())
        RunAggregate._validate_active_generation(state, payload)
        operation = next(
            (
                item
                for item in state.effect_operations
                if item.spec.activity_id == payload.activity_id
                and item.spec.generation == payload.generation
            ),
            None,
        )
        if operation is not None and operation.state not in {"prepared", "not_applied"}:
            raise InvalidRunTransitionError("uncertain external effects cannot settle failed")
        return Decision(
            events=(
                self._new_event("ActivityFailed", payload.model_dump(mode="json")),
                *self._delegation_settled(state, payload.activity_id, payload.failure_code),
                *self._preview_superseded(state, payload),
            )
        )

    @staticmethod
    def _authorizing_approval(state: RunState, activity_id: UUID) -> UUID | None:
        """The live approved approval a send Activity ran under (subject digest first)."""
        live = live_approved_approvals(state)
        digest = next(
            (
                value
                for candidate, generation, value in state.activity_subjects
                if candidate == activity_id and generation == state.retry_generation
            ),
            None,
        )
        bound = [
            approval_id
            for approval_id, _, value in state.approval_subjects
            if digest is not None and value == digest and approval_id in live
        ]
        addressed = [
            approval_id
            for approval_id, subject_activity_id in state.approval_activities
            if subject_activity_id == activity_id and approval_id in live
        ]
        candidates = bound or addressed
        return candidates[-1] if candidates else None

    def _preview_superseded(
        self, state: RunState, payload: ActivityFailurePayload
    ) -> tuple[NewEvent, ...]:
        """``ApprovalSuperseded`` when an approved send found a changed preview (decision ⑪).

        Only a ``TOOL_PREVIEW_CHANGED`` failure of an Activity a live approval
        authorized; nothing was sent. An Activity with an effect journal entry
        (prepared by an earlier claim, never dispatched) binds the invocation's
        one operation and cannot hand it to a re-approval: no record, the Run
        fails ``TOOL_PREVIEW_CHANGED``. A remediation send carries the plan it
        recomputed (``public_data.plan_preview``), which the re-approval binds.
        """
        if payload.failure_code != TOOL_PREVIEW_CHANGED:
            return ()
        if any(item.spec.activity_id == payload.activity_id for item in state.effect_operations):
            return ()
        approval_id = self._authorizing_approval(state, payload.activity_id)
        if approval_id is None:
            return ()
        prior = next(
            (item for item in state.approval_supersessions if item.superseded_by == approval_id),
            None,
        )
        digest = next(
            (
                value
                for candidate, generation, value in state.activity_subjects
                if candidate == payload.activity_id and generation == state.retry_generation
            ),
            None,
        )
        plan: dict[str, JsonValue] = {}
        card = getattr(payload, "public_data", {}).get("plan_preview")
        if (
            state.family == RunFamily.REMEDIATION
            and isinstance(card, Mapping)
            and card.get("status") == "ready"
        ):
            plan = {
                "preview_digest": card.get("plan_digest"),
                "preview_summary": card.get("summary"),
            }
        try:
            record = ApprovalSupersededPayload(
                approval_id=approval_id,
                subject_activity_id=payload.activity_id,
                subject_digest=digest,
                changes=min((prior.changes if prior else 0) + 1, PREVIEW_CHANGE_LIMIT),
                **plan,
            )
        except ValidationError as exc:
            raise InvalidRunTransitionError("recomputed plan preview is invalid") from exc
        return (self._new_event("ApprovalSuperseded", record.model_dump(mode="json")),)

    def _decide_MarkActivityOutcomeUnknown(
        self,
        state: RunState,
        payload: ActivityFailurePayload,
    ) -> Decision:
        if RunAggregate._is_duplicate_settlement(state, payload, expected_status="unknown"):
            return Decision(events=())
        RunAggregate._validate_active_generation(state, payload)
        return Decision(
            events=(
                self._new_event("ActivityOutcomeUnknown", payload.model_dump(mode="json")),
                self._new_event("RunWaiting", {"reason": "external_outcome_unknown"}),
            )
        )

    @staticmethod
    def _validate_active_generation(
        state: RunState,
        payload: ActivityResultPayload | ActivityFailurePayload,
    ) -> None:
        if payload.activity_id not in state.active_activity_ids:
            raise InvalidRunTransitionError("Activity is not active")
        expected = dict(state.activity_generations)[payload.activity_id]
        if payload.generation != expected:
            raise InvalidRunTransitionError("stale Activity generation")

    @staticmethod
    def _is_duplicate_settlement(
        state: RunState,
        payload: ActivityResultPayload | ActivityFailurePayload,
        *,
        expected_status: str,
    ) -> bool:
        settled = {
            activity_id: (status, generation)
            for activity_id, status, generation in state.settled_activities
        }.get(payload.activity_id)
        if settled is None:
            return False
        if settled == (expected_status, payload.generation):
            return True
        raise InvalidRunTransitionError("Activity has a different settled outcome")

    def _new_event(
        self,
        event_type: str,
        public_payload: dict[str, JsonValue],
        internal_payload: dict[str, JsonValue] | None = None,
    ) -> NewEvent:
        """Emit one event, write-side validated against the registry.

        A typo'd event type or a payload that no longer matches the registered
        model fails here — before anything is persisted — instead of surfacing
        as an unreplayable stream later.
        """
        version = self.event_registry.latest_version(event_type)
        internal = internal_payload or {}
        self.event_registry.validate_new(
            event_type,
            version,
            EventPayloads(public=dict(public_payload), internal=dict(internal)),
        )
        return NewEvent(
            event_type=event_type,
            event_schema_version=version,
            public_payload=public_payload,
            internal_payload=internal,
        )

    def _event(self, event_type: str, payload: dict[str, JsonValue]) -> Decision:
        return Decision(events=(self._new_event(event_type, payload),))

    @staticmethod
    def _validate_target(state: RunState, command: CommandEnvelope) -> None:
        if command.stream_type != "run":
            raise ValueError("command is not addressed to a Run")
        if command.stream_id != str(state.run_id):
            raise ValueError("command belongs to a different Run")

    def _validate_event(self, state: RunState, event: StoredEvent) -> None:
        if event.stream_type != "run" or event.stream_id != str(state.run_id):
            raise ValueError("event belongs to a different Run")
        if event.stream_version != state.stream_version + 1:
            raise ValueError("Run event versions must be contiguous")
        expected_schema_version = self.event_registry.latest_version(event.event_type)
        if event.event_schema_version != expected_schema_version:
            raise ValueError(
                f"unsupported {event.event_type} schema version: {event.event_schema_version}"
            )
        if event.event_type != "RunCreated" and state.status == RunStatus.NEW:
            raise InvalidRunTransitionError("RunCreated must be the first event")
        if state.status in TERMINAL_STATUSES and event.event_type not in (
            {
                "ArtifactVersionProduced",
                "ModelUsageRecorded",
            }
            | (EFFECT_EVENT_TYPES - {"EffectOperationPrepared", "EffectDispatchStarted"})
        ):
            raise InvalidRunTransitionError("terminal Run cannot evolve")

    @staticmethod
    def _optional_uuid(value: JsonValue) -> UUID | None:
        return None if value is None else UUID(str(value))


def validated_run_policy_snapshot(state: RunState) -> RunPolicySnapshot:
    """Return the cryptographically valid snapshot of an admitted Run."""
    if state.family is None or state.policy_snapshot is None:
        raise RuntimePolicyIntegrityError("created Run is missing its policy snapshot")
    snapshot = validate_run_policy_snapshot(state.policy_snapshot)
    if snapshot.family != state.family:
        raise RuntimePolicyIntegrityError("Run state policy snapshot family mismatch")
    return snapshot


__all__ = [
    "TERMINAL_STATUSES",
    "ActivityAttemptScheduledPayload",
    "ApprovalBatchExpiredPayload",
    "ApprovalBatchInternal",
    "ApprovalBatchRequestedPayload",
    "ApprovalBatchSubject",
    "ApprovalQuorumProgressPayload",
    "ApprovalVerdict",
    "BatchDecisionItem",
    "BatchDecisionItemV2",
    "DecideApprovalBatchPayload",
    "DecideApprovalBatchPayloadV2",
    "DecideApprovalPayloadV3",
    "DecideApprovalPayloadV4",
    "DeclareRoundBatchPayload",
    "DelegationCompletedPayload",
    "DelegationFailedPayload",
    "DelegationRecord",
    "DelegationStartedPayload",
    "ExpectedStreamVersionError",
    "ExpireApprovalPayloadV2",
    "ExpireApprovalPayloadV4",
    "InvalidRunTransitionError",
    "PendingApproval",
    "PlanHead",
    "PreviewProducedPayload",
    "RecordPlanVersionPayload",
    "RecordToolExposurePayload",
    "RequestActivityPayloadV5",
    "RetryActivityPayload",
    "RevokeGrantPayload",
    "RoundBatchCallPayload",
    "RoundBatchRecord",
    "RunAggregate",
    "RunFamily",
    "RunState",
    "RunStatus",
    "ToolExposureChangedPayload",
    "UnknownRunCommandError",
    "decision_data_digest",
    "delegation_child_run_id",
    "delegation_identity",
    "expiry_declines",
    "required_approvals",
    "round_batch_digest",
    "validated_run_policy_snapshot",
]
