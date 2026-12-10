"""Reusable pure decision primitives for the universal Run aggregate."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Literal, Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field

from app.application.execution import activity_types
from app.application.execution.content_sanitization import sanitize_content
from app.domain.execution.commands import JsonValue, RegisteredCommand
from app.domain.execution.preview import (
    PREVIEW_CHANGE_LIMIT,
    TOOL_PREVIEW_CHANGED,
    TOOL_PREVIEW_UNSTABLE,
)
from app.domain.execution.run import RunState, RunStatus
from app.domain.execution.tool_contract import ToolApprovalSubject


class ActivityStep(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    activity_type: str
    timeout_seconds: int = Field(gt=0, le=86_400)
    input_ref: str | None
    input_digest: str
    input_payload: dict[str, JsonValue] = Field(default_factory=dict)
    requires_approval: bool = False
    approval_kind: str = "external_effect"
    risk_summary: str = "External side effect"
    # Policy verdict the approval request is issued under (tier, revision and
    # input digest, matched ids); ``None`` for steps that are not policy-evaluated.
    policy_decision: dict[str, JsonValue] | None = None
    # Approval card preview (P4-04) of a workflow step: "ready" carries the
    # digest the aggregate checks against the Run's semantic binding (only
    # remediation plans today) and a sanitized summary.
    preview_status: Literal["none", "ready", "preview_unavailable"] = "none"
    preview_summary: str | None = None
    preview_digest: str | None = None


def _step_cycle(state: RunState, key: str, activity_id: UUID):
    """A workflow step's send after changed plan previews (P4 decision ⑪).

    Returns ``(key, activity_id, record)``: the step's current logical key and
    Activity, and the supersession its re-approval replaces (``None`` at cycle
    0). A changed send without a usable supersession stays the failed Activity.
    """
    record = None
    for cycle in range(1, PREVIEW_CHANGE_LIMIT):
        if (
            settled_status(state, activity_id) != "failed"
            or activity_failure_code(state, activity_id) != TOOL_PREVIEW_CHANGED
        ):
            break
        found = next(
            (
                item
                for item in state.approval_supersessions
                if item.subject_activity_id == activity_id
            ),
            None,
        )
        if found is None or found.changes >= PREVIEW_CHANGE_LIMIT or found.preview_digest is None:
            break
        record = found
        key = f"{key.split(':preview:')[0]}:preview:{cycle}"
        activity_id = activity_identity(state, key)
    return key, activity_id, record


class WorkflowPlan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    steps: tuple[ActivityStep, ...]


def step(
    activity_type: str,
    semantic: dict[str, JsonValue],
    *,
    timeout_seconds: int,
    input_payload: dict[str, JsonValue] | None = None,
    requires_approval: bool = False,
    policy_decision: dict[str, JsonValue] | None = None,
) -> ActivityStep:
    digest = semantic.get("input_digest")
    input_ref = semantic.get("input_ref")
    if not isinstance(timeout_seconds, int) or isinstance(timeout_seconds, bool):
        raise TypeError("timeout_seconds must be an integer")
    if not isinstance(digest, str) or not digest:
        raise ValueError("input_digest is required")
    if input_ref is not None and not isinstance(input_ref, str):
        raise ValueError("input_ref must be a string or null")
    return ActivityStep(
        activity_type=activity_type,
        timeout_seconds=timeout_seconds,
        input_ref=input_ref,
        input_digest=digest,
        input_payload=input_payload or {},
        requires_approval=requires_approval,
        approval_kind="external_effect",
        risk_summary=f"Authorize {activity_type}",
        policy_decision=policy_decision,
    )


def lifecycle_command(
    state: RunState,
    *,
    round_batches: bool = False,
) -> tuple[bool, RegisteredCommand | None]:
    """Return whether common lifecycle state fully determines the next action.

    ``round_batches`` planners keep scheduling while a round's calls are active,
    so a RUNNING Run with active Activities is not idle for them.
    """
    if state.status in {
        RunStatus.COMPLETED,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
    }:
        return True, None
    if state.status == RunStatus.QUEUED:
        return True, command(state, "StartRun", {})
    if state.status == RunStatus.WAITING:
        # WAITING(retry) is idle here on purpose (D6): RetryRun is delivered by
        # the durable backoff timer scheduled in run.py's _decide_FailRun, not
        # by the decision loop — otherwise every retryable failure retried with
        # zero delay (retry storm). WAITING(approval) resumes via
        # DecideApproval / ExpireApproval commands.
        return True, None
    if state.status != RunStatus.RUNNING:
        return True, None
    if state.active_activity_ids and not round_batches:
        return True, None
    return False, None


# CancelRun reason of a workflow Run whose approval-gated step was declined.
PLAN_STEP_DECLINED = "approval_declined"


def next_plan_command(
    state: RunState,
    plan: WorkflowPlan,
    *,
    now: datetime,
    max_retries: int,
) -> RegisteredCommand | None:
    handled, lifecycle = lifecycle_command(state)
    if handled:
        return lifecycle

    for index, activity in enumerate(plan.steps):
        key = f"step:{index}:{activity.activity_type}"
        activity_id = activity_identity(state, key)
        replan = None
        if activity.requires_approval:
            key, activity_id, replan = _step_cycle(state, key, activity_id)
        status = settled_status(state, activity_id)
        if status is None:
            input_payload = activity.input_payload
            if replan is not None:
                # The re-approval binds the plan the superseded send recomputed;
                # the send recomputes against exactly that plan.
                input_payload = {
                    **input_payload,
                    "approved_plan": {
                        "status": "ready",
                        "plan_digest": replan.preview_digest,
                        "preview_changes": replan.changes,
                    },
                }
                activity = activity.model_copy(
                    update={
                        "preview_status": "ready",
                        "preview_digest": replan.preview_digest,
                        "preview_summary": replan.preview_summary,
                    }
                )
            if activity.requires_approval:
                approval = approval_identity(state, key)
                decision = approval_decision(state, approval)
                if decision is None:
                    verdict = activity.policy_decision or {}
                    return request_approval(
                        state,
                        activity_id=activity_id,
                        approval_id=approval,
                        approval_kind=activity.approval_kind,
                        risk_summary=activity.risk_summary,
                        subject_label=activity.activity_type,
                        tier=verdict.get("tier"),
                        policy_revision_digest=verdict.get("policy_revision_digest"),
                        policy_input_digest=verdict.get("policy_input_digest"),
                        matched_policy_ids=tuple(verdict.get("matched_policy_ids") or ()),
                        self_approval_permitted=verdict.get("self_approval_permitted"),
                        preview_status="changed" if replan is not None else activity.preview_status,
                        preview_summary=activity.preview_summary,
                        preview_digest=activity.preview_digest,
                        supersedes_approval_id=replan.approval_id if replan is not None else None,
                    )
                if decision[0] == "declined_with_feedback":
                    # A declined step (reviewer or approval expiry) is never
                    # executed: a workflow has no model to hand the decline
                    # to, so the Run ends here without sending anything.
                    return command(state, "CancelRun", {"reason": PLAN_STEP_DECLINED})
            return request_activity(
                state,
                activity_id=activity_id,
                activity_type=activity.activity_type,
                now=now,
                timeout_seconds=activity.timeout_seconds,
                input_ref=activity.input_ref,
                input_digest=activity.input_digest,
                input_payload=input_payload,
            )
        if status != "succeeded":
            return fail_for_activity(
                state,
                status,
                activity_id=activity_id,
                max_retries=max_retries,
            )
    return command(state, "CompleteRun", {"result_ref": last_result_ref(state)})


def request_activity(
    state: RunState,
    *,
    activity_id: UUID,
    activity_type: str,
    now: datetime,
    timeout_seconds: int,
    input_ref: str | None,
    input_digest: str,
    input_payload: dict[str, JsonValue],
    public_data: dict[str, JsonValue] | None = None,
    parent_activity_id: UUID | None = None,
    invocation_id: UUID | None = None,
    subject_digest: str | None = None,
) -> RegisteredCommand:
    return command(
        state,
        "RequestActivity",
        {
            "activity_id": str(activity_id),
            "activity_type": activity_type,
            "timeout_at": (now + timedelta(seconds=timeout_seconds)).isoformat(),
            "input_ref": input_ref,
            "input_digest": input_digest,
            "input_payload": input_payload,
            "public_data": public_data or {},
            "parent_activity_id": str(parent_activity_id) if parent_activity_id else None,
            "invocation_id": str(invocation_id) if invocation_id else None,
            "subject_digest": subject_digest,
        },
    )


def request_approval(
    state: RunState,
    *,
    activity_id: UUID,
    approval_id: UUID,
    approval_kind: str,
    risk_summary: str,
    subject_label: str,
    choices: list[str] | None = None,
    subject: ToolApprovalSubject | None = None,
    public_preview: dict | None = None,
    tier: str | None = None,
    policy_revision_digest: str | None = None,
    matched_policy_ids: tuple[str, ...] = (),
    preview_digest: str | None = None,
    policy_input_digest: str | None = None,
    self_approval_permitted: bool | None = None,
    preview_status: str = "none",
    preview_summary: str | None = None,
    credential_scopes: tuple[dict[str, str], ...] = (),
    supersedes_approval_id: UUID | str | None = None,
) -> RegisteredCommand:
    """``tier``/``policy_*`` record the policy evaluation the request was issued under.

    ``preview_*`` is the approval card's tool preview (P4-04): a ready preview
    binds ``preview_digest`` (also inside the v2 ``subject``). A ``changed``
    preview re-approves the intent whose approval ``supersedes_approval_id``
    a send-time preview change superseded (decision ⑪).
    """
    payload: dict[str, JsonValue] = {
        "approval_id": str(approval_id),
        "subject_activity_id": str(activity_id),
        "approval_kind": approval_kind,
        "risk_summary": risk_summary[:1024],
        "subject_label": subject_label[:128],
        "subject": subject.model_dump(mode="json") if subject else None,
        "subject_digest": subject.digest if subject else None,
        "tier": tier,
        "policy_revision_digest": policy_revision_digest,
        "policy_input_digest": policy_input_digest,
        "preview_digest": preview_digest,
        "matched_policy_ids": list(matched_policy_ids),
        "self_approval_permitted": self_approval_permitted,
        "preview_status": preview_status,
        "preview_summary": preview_summary,
    }
    if supersedes_approval_id is not None:
        payload["supersedes_approval_id"] = str(supersedes_approval_id)
    if credential_scopes:
        # Approval card: integration and credential names only (P4-03).
        payload["credential_scopes"] = [dict(item) for item in credential_scopes]
    if choices:
        # Clarification card options (already normalized by model.call).
        payload["choices"] = [choice[:200] for choice in choices[:6]]
    if public_preview is not None:
        cleaned = sanitize_content(public_preview)
        encoded_preview = json.dumps(
            cleaned, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        if len(encoded_preview.encode()) > 131_072:
            return command(
                state,
                "FailRun",
                {"failure_code": "TOOL_APPROVAL_PREVIEW_TOO_LARGE", "retryable": False},
            )
        payload["public_preview"] = {
            "arguments_json": encoded_preview,
            "redacted": cleaned != public_preview,
        }
    return command(state, "RequestApproval", payload)


def approval_decision(
    state: RunState,
    approval_id: UUID,
) -> tuple[str, str] | None:
    """One approval's (decision, feedback), or None while still pending."""
    return next(
        (
            (decision, feedback)
            for decided_id, decision, feedback in state.approval_decisions
            if decided_id == approval_id
        ),
        None,
    )


def fail_for_activity(
    state: RunState,
    status: str,
    *,
    activity_id: UUID | None = None,
    max_retries: int,
) -> RegisteredCommand | None:
    if not isinstance(max_retries, int) or isinstance(max_retries, bool):
        raise TypeError("max_retries must be an integer")
    if max_retries < 0 or max_retries > 10:
        raise ValueError("max_retries must be between 0 and 10")
    if status == "unknown":
        return None
    failure = activity_failure_code(state, activity_id) if activity_id is not None else None
    if failure == TOOL_PREVIEW_CHANGED and any(
        item.subject_activity_id == activity_id and item.changes >= PREVIEW_CHANGE_LIMIT
        for item in state.approval_supersessions
    ):
        # The preview changed at every send of the intent: stop re-approving.
        failure = TOOL_PREVIEW_UNSTABLE
    if failure in {"POLICY_DRIFT", TOOL_PREVIEW_CHANGED, TOOL_PREVIEW_UNSTABLE}:
        # The send-time policy verdict differs from the approved one, or a
        # changed preview cannot be re-approved (an effect journal entry binds
        # the invocation, the change limit was reached): nothing was sent; stop
        # rather than retry. A re-approvable change never reaches this point.
        return command(state, "FailRun", {"failure_code": failure, "retryable": False})
    if failure in {"TOOL_CONTRACT_CHANGED", "TOOL_AUTHORIZATION_CHANGED"}:
        return command(
            state,
            "WaitRun",
            {
                "reason": "authorization_changed"
                if failure == "TOOL_AUTHORIZATION_CHANGED"
                else "contract_changed"
            },
        )
    return command(
        state,
        "FailRun",
        {
            "failure_code": (
                activity_failure_code(state, activity_id) if activity_id is not None else None
            )
            or f"ACTIVITY_{status.upper()}",
            "retryable": (
                status == "failed"
                and state.retry_generation < max_retries
                and (
                    activity_id is None
                    or activity_failure_code(state, activity_id) != "REPLAY_MISMATCH"
                )
            ),
        },
    )


# Failure codes of transient Activity faults that the same logical Activity may
# retry as a fresh attempt (RetryActivity) without bumping retry_generation.
RETRYABLE_FAILURES = frozenset(
    {
        "MODEL_PROVIDER_UNAVAILABLE",
        "MODEL_CALL_TIMEOUT",
        "ACTIVITY_TIMEOUT",
        "ACTIVITY_DEFERRED_LIMIT",
        "CONTEXT_PREPARATION_TRANSIENT",
    }
)


def retry_backoff_seconds(attempt: int) -> int:
    """Backoff before ``attempt`` runs: 5s * 2^attempt, capped at 300s."""
    return min(5 * 2**attempt, 300)


class _AttemptPolicy(Protocol):
    max_attempts: int


class _RetryableCall(Protocol):
    recovery_safe: bool


def fail_for_activity_v3(
    state: RunState,
    status: str,
    *,
    activity_id: UUID,
    key: str | None,
    policy: _AttemptPolicy,
    call: _RetryableCall | None = None,
) -> RegisteredCommand | None:
    """Activity-level retry first; never a Run-level (generation) retry.

    A transient failure retries the same logical Activity ``key`` as its next
    attempt while attempts remain. A ``tool.call`` only retries when its frozen
    call contract is recovery-safe (``call.recovery_safe``): a
    non-``native_safe`` tool is never re-run automatically. ``key=None`` marks
    an identity without attempts (a renewed intent), which never retries.
    Every other failed outcome fails the Run with ``retryable=False``: the
    generation bump stays reserved for control-plane faults. Contract or
    authorization drift still parks the Run and unknown outcomes stay
    unsettled, exactly as in ``fail_for_activity``.
    """
    failure = activity_failure_code(state, activity_id) if status == "failed" else None
    if failure in RETRYABLE_FAILURES:
        activity_type = next(
            (
                kind
                for candidate, kind, generation in state.requested_activities
                if candidate == activity_id and generation == state.retry_generation
            ),
            None,
        )
        safe = activity_type is not None and (
            activity_type != activity_types.TOOL_CALL
            or (call is not None and call.recovery_safe is True)
        )
        # max_attempts counts every run of the logical Activity (attempt
        # indices 0 .. max_attempts - 1).
        next_attempt = current_attempt(state, key) + 1 if key is not None else 0
        if safe and key is not None and next_attempt < policy.max_attempts:
            return command(
                state,
                "RetryActivity",
                {
                    "activity_key": key,
                    "failed_activity_id": str(activity_id),
                    "attempt": next_attempt,
                    "backoff_seconds": retry_backoff_seconds(next_attempt),
                },
            )
        return command(state, "FailRun", {"failure_code": failure, "retryable": False})
    return fail_for_activity(state, status, activity_id=activity_id, max_retries=0)


def activity_failure_code(state: RunState, activity_id: UUID) -> str | None:
    return next(
        (
            failure_code
            for candidate, generation, failure_code in state.activity_failure_codes
            if candidate == activity_id and generation == state.retry_generation
        ),
        None,
    )


def activity_identity(state: RunState, key: str, *, attempt: int = 0) -> UUID:
    name = f"opencitadel:{state.run_id}:activity:{state.retry_generation}:{key}"
    # Attempt 0 keeps the historic identity; retries get a fresh one per attempt.
    return uuid5(NAMESPACE_URL, name if attempt == 0 else f"{name}:attempt:{attempt}")


def current_attempt(state: RunState, key: str) -> int:
    return next((count for candidate, count in state.activity_attempts if candidate == key), 0)


def approval_identity(state: RunState, key: str) -> UUID:
    return uuid5(
        NAMESPACE_URL,
        f"opencitadel:{state.run_id}:approval:{state.retry_generation}:{key}",
    )


def settled_status(state: RunState, activity_id: UUID) -> str | None:
    return next(
        (
            status
            for candidate, status, generation in state.settled_activities
            if candidate == activity_id and generation == state.retry_generation
        ),
        None,
    )


def activity_result(
    state: RunState,
    activity_id: UUID,
    *,
    outcomes: Mapping[UUID, dict[str, JsonValue]] | None = None,
) -> tuple[str | None, str | None, dict[str, JsonValue]] | None:
    """One settled activity's (result_ref, result_summary, decision_data).

    The ref and summary live in the aggregate state; the decision payload is
    off-stream and must be supplied via ``outcomes`` (digest-verified by the
    decision source). A recorded digest with no supplied payload is a wiring
    error and fails loud rather than silently planning without tool calls.
    """
    for candidate, generation, result_ref, summary, digest in state.activity_results:
        if candidate == activity_id and generation == state.retry_generation:
            decision_data = (outcomes or {}).get(activity_id)
            if digest is not None and decision_data is None:
                raise ValueError(
                    f"activity {activity_id} recorded a decision digest but no "
                    "decision payload was supplied to the planner"
                )
            return result_ref, summary, decision_data or {}
    return None


def result_refs(state: RunState) -> list[str]:
    # Renewal output is private planner metadata, not a model conversation
    # message. Only the eventually approved tool result belongs in history.
    preparation_ids = {item.prepare_activity_id for item in state.tool_intent_refreshes}
    return [
        result_ref
        for activity_id, generation, result_ref, _, _ in state.activity_results
        if generation == state.retry_generation
        and result_ref is not None
        and activity_id not in preparation_ids
    ]


def last_result_ref(state: RunState) -> str | None:
    refs = result_refs(state)
    return refs[-1] if refs else None


def command(
    state: RunState,
    command_type: str,
    payload: dict[str, JsonValue],
) -> RegisteredCommand:
    return RegisteredCommand(
        command_id=uuid5(
            NAMESPACE_URL,
            f"opencitadel:{state.run_id}:{state.stream_version}:{command_type}",
        ),
        command_type=command_type,
        command_schema_version={
            "RequestActivity": 5,
            "RequestApproval": 3,
            "DeclareRoundBatch": 2,
            "DecideApproval": 4,
            "DecideApprovalBatch": 2,
            "RetryActivity": 1,
            "RecordToolExposure": 1,
            "RecordPlanVersion": 1,
            "ExpireApproval": 2,
        }.get(command_type, 1),
        run_id=state.run_id,
        expected_stream_version=state.stream_version,
        payload=payload,
    )


__all__ = [
    "PLAN_STEP_DECLINED",
    "RETRYABLE_FAILURES",
    "ActivityStep",
    "WorkflowPlan",
    "activity_identity",
    "activity_result",
    "approval_decision",
    "approval_identity",
    "command",
    "current_attempt",
    "fail_for_activity",
    "fail_for_activity_v3",
    "last_result_ref",
    "lifecycle_command",
    "next_plan_command",
    "request_activity",
    "request_approval",
    "result_refs",
    "retry_backoff_seconds",
    "settled_status",
    "step",
]
