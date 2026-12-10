"""Shared model tool-call intent chain for every Agent planner version.

One parser for the model's tool-call wire format, the intent-renewal chain,
the approval gate (including the clarification → final-approval flow) and the
``tool.call`` input payload. The v1/v2 planner (``agent.py``) and the v3
round-batch planner (``agent_v3.py``) both build on these primitives.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

from app.application.execution import activity_types
from app.application.execution.decisions.base import (
    activity_failure_code,
    activity_identity,
    activity_result,
    approval_decision,
    approval_identity,
    command,
    current_attempt,
    request_activity,
    request_approval,
    settled_status,
)
from app.application.execution.invocation_contracts import (
    credential_scope_entries,
    finalize_subject,
)
from app.domain.execution.commands import JsonValue, RegisteredCommand
from app.domain.execution.preview import (
    PREVIEW_CHANGE_LIMIT,
    TOOL_PREVIEW_CHANGED,
    preview_activity_id,
)
from app.domain.execution.run import RunState
from app.domain.execution.tool_contract import ToolApprovalSubject
from app.domain.execution.tool_intent_refresh import ToolIntentRefreshRecord
from app.domain.services.policy.model import PolicyDecision, RiskTier


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: dict[str, JsonValue]
    requires_approval: bool
    risk_summary: str
    approval_kind: str
    approval_choices: list[str] | None
    approval_feedback_param: str | None
    subject: ToolApprovalSubject | None
    pure_clarification: bool
    # Frozen by model.call (invocation_contracts.freeze_calls); routes the call
    # by tier: T0 runs, T1/T2 need approval, T3 runs as a no-send denial.
    policy_decision: PolicyDecision | None = None
    # Frozen contract's ``effect_contract.preview_capability`` (contract v3).
    preview_capability: str = "none"
    # Frozen credential names the proxy would inject (approval card, P4-03).
    credential_scopes: tuple[dict[str, str], ...] = ()

    @property
    def denied(self) -> bool:
        return self.policy_decision is not None and self.policy_decision.outcome == "deny"


def policy_approval_fields(call: ToolCall) -> dict:
    """``request_approval`` keyword arguments carrying the call's policy evaluation."""
    decision = call.policy_decision
    if decision is None:
        return {}
    return {
        "credential_scopes": call.credential_scopes,
        "tier": decision.tier.value,
        "policy_revision_digest": decision.policy_revision_digest,
        "policy_input_digest": decision.policy_input_digest,
        "matched_policy_ids": decision.matched_policy_ids,
        "self_approval_permitted": decision.self_approval_permitted,
    }


def parse_tool_call(raw: JsonValue) -> ToolCall | None:
    if not isinstance(raw, dict):
        return None
    call_id = raw.get("call_id")
    name = raw.get("name")
    arguments = raw.get("arguments")
    requires_approval = raw.get("requires_approval")
    risk_summary = raw.get("risk_summary")
    approval_kind = raw.get("approval_kind", "tool_effect")
    raw_choices = raw.get("approval_choices")
    if not isinstance(call_id, str) or not call_id.strip():
        return None
    if not isinstance(name, str) or not name.strip():
        return None
    if not isinstance(arguments, dict):
        return None
    if not isinstance(requires_approval, bool):
        return None
    if not isinstance(risk_summary, str) or not risk_summary.strip():
        return None
    if not isinstance(approval_kind, str) or not approval_kind.strip():
        approval_kind = "tool_effect"
    choices: list[str] | None = None
    if isinstance(raw_choices, list):
        cleaned = [item for item in raw_choices if isinstance(item, str) and item.strip()]
        choices = cleaned[:6] or None
    try:
        subject = ToolApprovalSubject.model_validate(raw["subject"]) if raw.get("subject") else None
    except ValueError:
        return None
    feedback_param = raw.get("approval_feedback_param")
    policy_decision = None
    if raw.get("policy_decision") is not None:
        try:
            policy_decision = PolicyDecision.model_validate(raw["policy_decision"])
        except ValueError:
            return None
        if subject is None:
            return None
        # The frozen policy verdict, not the descriptor default, gates the call.
        requires_approval = policy_decision.outcome == "require_approval" or (
            requires_approval and policy_decision.outcome != "deny" and raw.get("renewed") is True
        )
    preview_capability = raw.get("preview_capability", "none")
    if preview_capability not in {"none", "dry_run", "diff", "plan"}:
        return None
    raw_scopes = raw.get("credential_scopes", [])
    if not isinstance(raw_scopes, list):
        return None
    return ToolCall(
        preview_capability=preview_capability,
        credential_scopes=tuple(credential_scope_entries(raw_scopes)),
        call_id=call_id,
        name=name,
        arguments=arguments,
        requires_approval=requires_approval,
        risk_summary=risk_summary,
        approval_kind=approval_kind,
        approval_choices=choices,
        approval_feedback_param=feedback_param if isinstance(feedback_param, str) else None,
        subject=subject,
        pure_clarification=raw.get("pure_clarification") is True,
        policy_decision=policy_decision,
    )


def input_identity(state: RunState) -> tuple[str | None, str]:
    input_ref = state.semantic_payload.get("input_ref")
    input_digest = state.semantic_payload.get("input_digest")
    if input_ref is not None and not isinstance(input_ref, str):
        raise TypeError("input_ref must be a string or null")
    if not isinstance(input_digest, str) or not input_digest:
        raise ValueError("input_digest is required")
    return input_ref, input_digest


def invalid_tool_decision(state: RunState) -> RegisteredCommand:
    return command(
        state,
        "FailRun",
        {"failure_code": "MODEL_TOOL_DECISION_INVALID", "retryable": False},
    )


def tool_renewals(state: RunState, tool_id: UUID) -> list[ToolIntentRefreshRecord]:
    return [
        item
        for item in state.tool_intent_refreshes
        if item.root_activity_id == tool_id and item.generation == state.retry_generation
    ]


@dataclass(frozen=True)
class RenewedIntent:
    """The renewal chain resolved: execute ``call`` as ``activity_id`` under ``tool_key``."""

    call: ToolCall
    activity_id: UUID
    tool_key: str


@dataclass(frozen=True)
class RenewalStep:
    """The renewal chain needs ``command`` first (prepare, wait, or invalid).

    ``activity_id`` is the latest renewal's prepare Activity.
    """

    activity_id: UUID
    command: RegisteredCommand


def resolve_renewal(
    state: RunState,
    call: ToolCall,
    tool_key: str,
    renewals: Sequence[ToolIntentRefreshRecord],
    *,
    outcomes: Mapping[UUID, dict[str, JsonValue]],
    now: datetime,
    timeout_seconds: int,
    input_ref: str | None,
    input_digest: str,
) -> RenewedIntent | RenewalStep:
    """Follow one call's intent-renewal chain to the intent that may execute."""
    renewal = renewals[-1]

    def step(requested: RegisteredCommand) -> RenewalStep:
        return RenewalStep(activity_id=renewal.prepare_activity_id, command=requested)

    original_feedback = approval_decision(state, approval_identity(state, tool_key))
    if call.subject and call.approval_feedback_param and original_feedback:
        args = dict(call.arguments)
        if original_feedback[1]:
            args[call.approval_feedback_param] = original_feedback[1]
        call = replace(call, arguments=args, subject=finalize_subject(call.subject, args))
    # Each successful renewal becomes the immutable input to the next one;
    # failed refresh attempts never change the intent.
    for prior in renewals[:-1]:
        if settled_status(state, prior.prepare_activity_id) == "succeeded":
            previous_result = activity_result(state, prior.prepare_activity_id, outcomes=outcomes)
            previous_call = (
                parse_tool_call(previous_result[2].get("tool_call")) if previous_result else None
            )
            if previous_call is None:
                return step(invalid_tool_decision(state))
            call = previous_call
    prepare_status = settled_status(state, renewal.prepare_activity_id)
    if prepare_status is None:
        if call.subject is None or call.subject.digest != renewal.expected_subject_digest:
            return step(invalid_tool_decision(state))
        return step(
            request_activity(
                state,
                activity_id=renewal.prepare_activity_id,
                parent_activity_id=renewal.activity_id,
                activity_type=activity_types.TOOL_INTENT_REFRESH,
                now=now,
                timeout_seconds=timeout_seconds,
                input_ref=input_ref,
                input_digest=input_digest,
                input_payload={
                    "tool_call": {
                        "call_id": call.call_id,
                        "name": call.name,
                        "arguments": call.arguments,
                    },
                    "previous_subject": call.subject.model_dump(mode="json"),
                },
                public_data={"name": call.name, "kind": "tool"},
            )
        )
    if prepare_status != "succeeded":
        return step(command(state, "WaitRun", {"reason": "tool_intent_refresh_failed"}))
    prepared = activity_result(state, renewal.prepare_activity_id, outcomes=outcomes)
    refreshed_call = parse_tool_call(prepared[2].get("tool_call")) if prepared else None
    if (
        refreshed_call is None
        or refreshed_call.subject is None
        or refreshed_call.subject.originating_activity_id != renewal.prepare_activity_id
    ):
        return step(invalid_tool_decision(state))
    return RenewedIntent(
        call=refreshed_call,
        activity_id=renewal.replacement_activity_id,
        tool_key=f"{tool_key}:refresh:{renewal.refresh_id}",
    )


@dataclass(frozen=True)
class PreviewCycle:
    """One call's send identity after changed previews (P4 decision ⑪).

    Cycle 0 is the call as planned. Each send that failed
    ``TOOL_PREVIEW_CHANGED`` with a recorded supersession moves the call to the
    next cycle: a fresh ``tool_key`` (``<key>:preview:<n>``), Activity identity
    and approval, re-previewed under ``preview_activity_id(invocation, n)``;
    ``supersedes`` is the approval that cycle's re-approval replaces. A changed
    send without a usable supersession (the change limit was reached, or an
    effect journal entry binds the invocation) stays the failed Activity, which
    ``fail_for_activity`` ends with ``TOOL_PREVIEW_UNSTABLE`` /
    ``TOOL_PREVIEW_CHANGED``.
    """

    cycle: int
    tool_key: str
    activity_id: UUID
    attempt: int = 0
    supersedes: UUID | None = None


def preview_cycle(
    state: RunState,
    *,
    tool_key: str,
    activity_id: UUID,
    attempt: int = 0,
    with_attempts: bool = False,
) -> PreviewCycle:
    """Follow one call's changed-preview re-approvals to the send that may run now.

    ``with_attempts`` (v3 logical Activity keys) gives each cycle's key its own
    attempt counter; otherwise every cycle runs as attempt 0.
    """
    current = PreviewCycle(cycle=0, tool_key=tool_key, activity_id=activity_id, attempt=attempt)
    for cycle in range(1, PREVIEW_CHANGE_LIMIT):
        if (
            settled_status(state, current.activity_id) != "failed"
            or activity_failure_code(state, current.activity_id) != TOOL_PREVIEW_CHANGED
        ):
            break
        record = next(
            (
                item
                for item in state.approval_supersessions
                if item.subject_activity_id == current.activity_id
            ),
            None,
        )
        if record is None or record.changes >= PREVIEW_CHANGE_LIMIT:
            break
        key = f"{tool_key}:preview:{cycle}"
        next_attempt = current_attempt(state, key) if with_attempts else 0
        current = PreviewCycle(
            cycle=cycle,
            tool_key=key,
            activity_id=activity_identity(state, key, attempt=next_attempt),
            attempt=next_attempt,
            supersedes=record.approval_id,
        )
    return current


def changed_preview_unavailable(state: RunState) -> RegisteredCommand:
    """A re-preview after a changed preview is unavailable: never approve blind."""
    return command(state, "FailRun", {"failure_code": TOOL_PREVIEW_CHANGED, "retryable": False})


_PREVIEW_TIERS = frozenset({RiskTier.T1, RiskTier.T2})


@dataclass(frozen=True)
class PreviewGate:
    """Where one approval-gated call stands against its ``tool.preview`` (P4-04).

    ``request`` is the ``tool.preview`` Activity still to settle (requested
    before any approval). ``denied``: a T2 under ``require_preview`` has no
    usable preview -> ``PREVIEW_REQUIRED`` (no approval, no send). Otherwise
    ``subject`` is the subject to approve (v2 bound to the preview digest when
    the preview is ready) and ``approval_fields`` the card's preview fields.
    """

    request: RegisteredCommand | None = None
    denied: bool = False
    subject: ToolApprovalSubject | None = None
    approval_fields: Mapping[str, JsonValue] | None = None
    # A re-preview (cycle > 0) that did not produce a ready preview: the
    # changed intent is never approved without one (``changed_preview_unavailable``).
    changed_unavailable: bool = False


def _preview_enabled(state: RunState) -> bool:
    """The Run's frozen definition admits the ``tool.preview`` handler."""
    manifest = state.definition_manifest
    return manifest is not None and any(
        handler.activity_type == activity_types.TOOL_PREVIEW for handler in manifest.handlers
    )


def preview_gate(
    state: RunState,
    call: ToolCall,
    *,
    outcomes: Mapping[UUID, dict[str, JsonValue]],
    now: datetime,
    timeout_seconds: int,
    input_ref: str | None,
    input_digest: str,
    parent_activity_id: UUID | None,
    cycle: PreviewCycle | None = None,
) -> PreviewGate:
    """Resolve one call's preview before its approval request.

    ``cycle`` past 0 re-previews a call whose send found a changed preview:
    a ready re-preview binds the re-approval (card ``changed``, superseding
    ``cycle.supersedes``); any other outcome is ``changed_unavailable``.

    Only T1/T2 ``require_approval`` calls with a frozen subject preview;
    clarification cards (choices / feedback into the call) do not, since their
    arguments are not final. Per tier on a failed or impossible preview: T1 is
    approved without one (card ``preview_unavailable``); T2 likewise unless the
    frozen ``governance.require_preview`` -- then ``PREVIEW_REQUIRED`` denies
    (a T2 clarification call included: it can never have a ready preview).
    """
    subject = call.subject
    decision = call.policy_decision
    if (
        not call.requires_approval
        or subject is None
        or decision is None
        or decision.outcome != "require_approval"
        or decision.tier not in _PREVIEW_TIERS
    ):
        return PreviewGate(subject=subject)
    snapshot = state.policy_snapshot
    required = (
        decision.tier == RiskTier.T2
        and snapshot is not None
        and snapshot.common.governance.require_preview
    )
    if call.approval_choices or call.approval_feedback_param:
        return PreviewGate(denied=True) if required else PreviewGate(subject=subject)
    unavailable = PreviewGate(
        denied=required, subject=subject, approval_fields={"preview_status": "preview_unavailable"}
    )
    if call.preview_capability == "none":
        return PreviewGate(denied=True) if required else PreviewGate(subject=subject)
    if not _preview_enabled(state):
        return unavailable
    index = cycle.cycle if cycle is not None else 0
    activity_id = preview_activity_id(subject.invocation_id, index)
    status = settled_status(state, activity_id)
    if status is None:
        return PreviewGate(
            request=request_activity(
                state,
                activity_id=activity_id,
                parent_activity_id=parent_activity_id,
                activity_type=activity_types.TOOL_PREVIEW,
                now=now,
                timeout_seconds=timeout_seconds,
                input_ref=input_ref,
                input_digest=input_digest,
                # The subject rides under its own key: a preview request binds
                # no subject and can never count as an authorized send.
                input_payload={
                    "tool_call": {
                        "call_id": call.call_id,
                        "name": call.name,
                        "arguments": call.arguments,
                    },
                    "preview_subject": subject.model_dump(mode="json"),
                    **({"preview_cycle": index} if index else {}),
                },
                public_data={"name": call.name, "kind": "tool_preview"},
            )
        )
    result = activity_result(state, activity_id, outcomes=outcomes) if status else None
    data = result[2] if result is not None else {}
    if index:
        # The re-preview's own digest, recorded by its PreviewProduced fact.
        digest = data.get("preview_digest")
        if (
            status != "succeeded"
            or not isinstance(digest, str)
            or (subject.invocation_id, digest) not in state.previews
        ):
            return PreviewGate(changed_unavailable=True)
    else:
        digest = next(
            (value for invocation, value in state.previews if invocation == subject.invocation_id),
            None,
        )
        if status != "succeeded" or digest is None:
            return unavailable
    summary = data.get("summary")
    changed = (
        {"preview_status": "changed", "supersedes_approval_id": str(cycle.supersedes)}
        if index and cycle is not None and cycle.supersedes is not None
        else {"preview_status": "ready"}
    )
    return PreviewGate(
        subject=ToolApprovalSubject.model_validate(
            {**subject.model_dump(mode="json"), "schema_version": 2, "preview_digest": digest}
        ),
        approval_fields={
            "preview_digest": digest,
            **changed,
            "preview_summary": summary if isinstance(summary, str) else None,
        },
    )


@dataclass(frozen=True)
class ApprovalGate:
    """Where one call stands against its approval chain.

    ``request`` is set while ``approval_id`` has no decision yet (the caller
    decides whether to issue it or wait on an already pending request).
    Otherwise ``verdict`` is the deciding verdict (``None`` when no approval is
    required) and ``arguments``/``subject``/``approval_feedback`` are the
    final intent to execute.
    """

    approval_id: UUID | None
    request: RegisteredCommand | None
    verdict: str | None
    arguments: dict[str, JsonValue]
    subject: ToolApprovalSubject | None
    approval_feedback: str
    # PREVIEW_REQUIRED: settle the call as a no-send denial (no approval).
    preview_denied: bool = False


def approval_gate(
    state: RunState,
    call: ToolCall,
    *,
    tool_key: str,
    activity_id: UUID,
    stop_on_refusal: bool = False,
    preview: PreviewGate | None = None,
) -> ApprovalGate:
    """Resolve the approval chain; ``stop_on_refusal`` ends at a non-approved first verdict.

    Without it (v1/v2 semantics) any decided first approval proceeds to the
    feedback/final-approval flow, exactly as those planners always did.
    ``preview`` (``preview_gate``) runs first: its pending ``tool.preview`` is
    the request, a denial ends the chain, and a ready preview's v2 subject is
    the one approved.
    """
    arguments = dict(call.arguments)
    subject = call.subject
    if not call.requires_approval:
        return ApprovalGate(None, None, None, arguments, subject, "")
    preview_fields: Mapping[str, JsonValue] = {}
    if preview is not None:
        if preview.request is not None:
            return ApprovalGate(None, preview.request, None, arguments, subject, "")
        if preview.changed_unavailable:
            return ApprovalGate(
                None, changed_preview_unavailable(state), None, arguments, subject, ""
            )
        if preview.denied:
            return ApprovalGate(None, None, None, arguments, subject, "", preview_denied=True)
        subject = preview.subject
        preview_fields = preview.approval_fields or {}
    approval_id = approval_identity(state, tool_key)
    decision = approval_decision(state, approval_id)
    if decision is None:
        return ApprovalGate(
            approval_id,
            request_approval(
                state,
                activity_id=activity_id,
                approval_id=approval_id,
                approval_kind=call.approval_kind,
                risk_summary=call.risk_summary,
                subject_label=call.name,
                choices=call.approval_choices,
                subject=subject if not call.approval_feedback_param else None,
                public_preview=arguments if subject and not call.approval_feedback_param else None,
                **policy_approval_fields(call),
                **preview_fields,
            ),
            None,
            arguments,
            subject,
            "",
        )
    # Approved with feedback: for clarification approvals this is the option
    # the user picked; it rides into the tool execution and only tools
    # declaring a feedback parameter consume it (data-driven, no name matching).
    verdict, approval_feedback = decision
    if stop_on_refusal and verdict != "approved":
        return ApprovalGate(approval_id, None, verdict, arguments, subject, approval_feedback)
    if subject is not None and call.approval_feedback_param:
        if approval_feedback:
            arguments[call.approval_feedback_param] = approval_feedback
        subject = finalize_subject(subject, arguments)
        # Feedback is part of the final intent. A business write gets a
        # separate exact preview after the choice gate.
        if not call.pure_clarification:
            final_approval = approval_identity(state, f"{tool_key}:final:{subject.digest}")
            final = approval_decision(state, final_approval)
            if final is None:
                return ApprovalGate(
                    final_approval,
                    request_approval(
                        state,
                        activity_id=activity_id,
                        approval_id=final_approval,
                        approval_kind="tool_effect"
                        if call.approval_kind == "clarification"
                        else call.approval_kind,
                        risk_summary=call.risk_summary,
                        subject_label=call.name,
                        subject=subject,
                        public_preview=arguments,
                        **policy_approval_fields(call),
                    ),
                    None,
                    arguments,
                    subject,
                    "",
                )
            verdict = final[0]
        approval_feedback = ""
    return ApprovalGate(approval_id, None, verdict, arguments, subject, approval_feedback)


def tool_call_input_payload(
    *,
    round_index: int,
    call: ToolCall,
    arguments: dict[str, JsonValue],
    catalog_fingerprint: object,
    approval_feedback: str,
    subject: ToolApprovalSubject | None,
    preview_denied: bool = False,
) -> dict[str, JsonValue]:
    return {
        "round": round_index,
        "tool_call": {"call_id": call.call_id, "name": call.name, "arguments": arguments},
        # 目录快照指纹（D9）：tool.call 据此检测目录漂移。
        **(
            {"catalog_fingerprint": catalog_fingerprint}
            if isinstance(catalog_fingerprint, str)
            else {}
        ),
        **({"approval_feedback": approval_feedback} if approval_feedback else {}),
        **({"subject": subject.model_dump(mode="json")} if subject else {}),
        **(
            {"policy_decision": call.policy_decision.model_dump(mode="json")}
            if call.policy_decision is not None
            else {}
        ),
        **({"preview_denied": {"reason": "PREVIEW_REQUIRED"}} if preview_denied else {}),
    }


def tool_call_public_data(call: ToolCall, arguments: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return {"tool_call_id": call.call_id, "name": call.name, "arguments": arguments}


__all__ = [
    "ApprovalGate",
    "PreviewCycle",
    "PreviewGate",
    "RenewalStep",
    "RenewedIntent",
    "ToolCall",
    "approval_gate",
    "changed_preview_unavailable",
    "input_identity",
    "invalid_tool_decision",
    "parse_tool_call",
    "policy_approval_fields",
    "preview_cycle",
    "preview_gate",
    "resolve_renewal",
    "tool_call_input_payload",
    "tool_call_public_data",
    "tool_renewals",
]
