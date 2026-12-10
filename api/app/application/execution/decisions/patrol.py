"""Patrol and remediation workflows."""

from collections.abc import Mapping

from pydantic import ValidationError

from app.application.execution import activity_types
from app.application.execution.decisions.base import WorkflowPlan, step
from app.domain.execution.commands import JsonValue
from app.domain.execution.run import RunFamily
from app.domain.services.policy.model import POLICY_UNAVAILABLE, PolicyDecision

# Activity input flag: the recorded verdict was unreadable, deny before any send.
POLICY_UNAVAILABLE_MARKER = "policy_unavailable"


def _remediation_approval(
    semantic: dict[str, JsonValue],
) -> tuple[bool, dict[str, JsonValue] | None, dict[str, JsonValue]]:
    """Approval routing for a remediation Run, by the tier recorded at propose.

    T0 runs without approval; T1/T2 request approval carrying the tier; T3
    requests no approval (the Activity denies it before any send). A malformed
    verdict fails closed like T3, flagged POLICY_UNAVAILABLE for the Activity.
    A Run admitted before remediations were policy-evaluated has no verdict and
    keeps today's single approval.
    """
    raw = semantic.get("policy_decision")
    if raw is None:
        return True, None, {}
    try:
        decision = PolicyDecision.model_validate(raw)
    except (ValidationError, TypeError):
        return False, None, {POLICY_UNAVAILABLE_MARKER: POLICY_UNAVAILABLE}
    return decision.outcome == "require_approval", decision.model_dump(mode="json"), {}


def _plan_card(semantic: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Approval card preview of a remediation step from the Run's plan card.

    ``ready`` binds the plan digest (checked by the aggregate against the same
    semantic payload); a Run admitted before plans has no card (``none``).
    """
    card = semantic.get("plan_preview")
    if not isinstance(card, Mapping):
        return {}
    if card.get("status") == "ready" and isinstance(card.get("plan_digest"), str):
        summary = card.get("summary")
        return {
            "preview_status": "ready",
            "preview_digest": card["plan_digest"],
            "preview_summary": summary if isinstance(summary, str) else None,
        }
    return {"preview_status": "preview_unavailable"}


def patrol_plan(
    family: RunFamily,
    semantic: dict[str, JsonValue],
    *,
    timeout_seconds: int,
) -> WorkflowPlan:
    requires_approval, policy_decision, input_payload = False, None, {}
    if family == RunFamily.PATROL:
        types = (
            activity_types.PATROL_VALIDATE
            if semantic.get("operation") == "validate"
            else activity_types.PATROL_EXECUTE,
        )
    elif family == RunFamily.REMEDIATION:
        types = (activity_types.REMEDIATION_EXECUTE,)
        requires_approval, policy_decision, input_payload = _remediation_approval(semantic)
    else:
        raise ValueError(f"not a patrol family: {family}")
    preview = _plan_card(semantic) if requires_approval else {}
    return WorkflowPlan(
        steps=tuple(
            step(
                item,
                semantic,
                timeout_seconds=timeout_seconds,
                input_payload=input_payload,
                requires_approval=requires_approval,
                policy_decision=policy_decision if requires_approval else None,
            ).model_copy(update=preview)
            for item in types
        )
    )


__all__ = ["POLICY_UNAVAILABLE_MARKER", "patrol_plan"]
