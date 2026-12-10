"""Policy request/decision model and the four-stage Cedar -> risk tier mapping.

A ``PolicyRequest`` is evaluated by Cedar once per stage (``invoke``, ``auto``,
``single_approval``, ``self_approval``); ``decide`` folds the four Allow/Deny
answers into one ``PolicyDecision``. See ``schema.py`` for the entity and
context encoding policy authors write against.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, JsonValue, field_validator, model_validator

from app.domain.evaluation.dataset import ImmutableModel
from app.domain.json_values import deep_freeze_json, validate_json
from app.domain.services.policy.engine import (
    CedarPolicyEngine,
    CompiledPolicySet,
    PolicyEngineUnavailable,
    StageResult,
)

PolicyOutcome = Literal["allow", "require_approval", "deny"]

STAGES: tuple[str, ...] = ("invoke", "auto", "single_approval", "self_approval")
REMEDIATION_ACTIONS: frozenset[str] = frozenset({"restart", "scale", "rollback"})
# Cedar only accepts schema-declared actions, so every tool shares this action id
# and is identified by ``context.tool.name`` (see schema.py).
TOOL_ACTION_ID = "__any__"

# ``context.args_view`` slots (see schema.py). Values of any other type are omitted.
ARGS_VIEW_STRING_SLOTS: frozenset[str] = frozenset(
    {"currency", "recipient_domain", "namespace", "target_host", "path_prefix"}
)
ARGS_VIEW_LONG_SLOTS: frozenset[str] = frozenset({"amount"})
_CEDAR_LONG_MIN = -(2**63)
_CEDAR_LONG_MAX = 2**63 - 1

POLICY_DENIED = "POLICY_DENIED"
POLICY_UNAVAILABLE = "POLICY_UNAVAILABLE"
# A T2 in a personal workspace: its only possible approver is the requester,
# who may never approve a T2, so the two-person quorum can never be met.
QUORUM_UNSATISFIABLE = "QUORUM_UNSATISFIABLE"


class RiskTier(StrEnum):
    T0 = "T0"
    T1 = "T1"
    T2 = "T2"
    T3 = "T3"


class PolicyPrincipal(ImmutableModel):
    run_id: UUID
    requester_user_id: str
    team_id: str | None
    scope_type: Literal["personal", "team"]
    purpose: str
    definition_pin_digest: str
    depth: int = Field(ge=0)

    @property
    def cedar_uid(self) -> dict[str, str]:
        return {"type": "RunPrincipal", "id": f"agent:{self.run_id}"}

    def cedar_entity(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "requester_user_id": self.requester_user_id,
            "scope_type": self.scope_type,
            "purpose": self.purpose,
            "depth": self.depth,
        }
        if self.team_id is not None:
            attrs["team_id"] = self.team_id
        return {"uid": self.cedar_uid, "attrs": attrs, "parents": []}


class PolicyAction(ImmutableModel):
    name: str = Field(min_length=1)
    family: Literal["tool", "remediation"]
    effect: str
    capability: str
    idempotency: str
    approval: str
    approval_kind: str
    exposure_tier: str
    integration_kind: Literal["native", "mcp", "a2a", "actuator"]

    @model_validator(mode="after")
    def _remediation_is_declared(self) -> PolicyAction:
        if self.family == "remediation" and self.name not in REMEDIATION_ACTIONS:
            raise ValueError(f"unknown remediation action: {self.name}")
        return self

    @property
    def cedar_uid(self) -> dict[str, str]:
        if self.family == "remediation":
            return {"type": "Remediation::Action", "id": self.name}
        return {"type": "Tool::Action", "id": TOOL_ACTION_ID}

    def cedar_context(self) -> dict[str, str]:
        return {
            "name": self.name,
            "family": self.family,
            "effect": self.effect,
            "capability": self.capability,
            "idempotency": self.idempotency,
            "approval": self.approval,
            "approval_kind": self.approval_kind,
            "exposure_tier": self.exposure_tier,
            "integration_kind": self.integration_kind,
        }


class PolicyTarget(ImmutableModel):
    target_digest: str = Field(min_length=1)
    kind: str
    host: str | None
    path_prefix: str | None
    kb_version_id: str | None
    integration_id: str | None

    @property
    def cedar_uid(self) -> dict[str, str]:
        return {"type": "Target", "id": self.target_digest}

    def cedar_entity(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {"kind": self.kind}
        for key in ("host", "path_prefix", "kb_version_id", "integration_id"):
            value = getattr(self, key)
            if value is not None:
                attrs[key] = value
        return {"uid": self.cedar_uid, "attrs": attrs, "parents": []}


class PolicyContext(ImmutableModel):
    # Only fields a tool schema marks ``x-policy-visible``.
    args: dict[str, JsonValue]
    now: datetime
    remaining_budget: int | None
    is_child_run: bool
    batch_size: int = Field(ge=0)
    suspicion_score: float | None = Field(ge=0.0, le=1.0)

    @field_validator("args", mode="after")
    @classmethod
    def _freeze_args(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        validate_json(value, path="args")
        return deep_freeze_json(value)  # type: ignore[return-value]


def args_view(args: dict[str, JsonValue]) -> dict[str, Any]:
    """Project policy-visible args onto the closed Cedar ``args_view`` record.

    Strict typing: no coercion. ``bool`` is not a Long, floats are not Longs,
    and out-of-range integers are dropped rather than failing the whole request.
    """
    view: dict[str, Any] = {}
    for name, value in args.items():
        if name in ARGS_VIEW_LONG_SLOTS:
            if (
                isinstance(value, int)
                and not isinstance(value, bool)
                and _CEDAR_LONG_MIN <= value <= _CEDAR_LONG_MAX
            ):
                view[name] = value
        elif name in ARGS_VIEW_STRING_SLOTS and isinstance(value, str):
            view[name] = value
    return view


class PolicyRequest(ImmutableModel):
    principal: PolicyPrincipal
    action: PolicyAction
    target: PolicyTarget
    context: PolicyContext

    def _cedar_context(self, stage: str) -> dict[str, Any]:
        context: dict[str, Any] = {
            "stage": stage,
            "tool": self.action.cedar_context(),
            "args_view": args_view(self.context.args),
            "is_child_run": self.context.is_child_run,
            "batch_size": self.context.batch_size,
        }
        if self.context.remaining_budget is not None:
            context["remaining_budget"] = self.context.remaining_budget
        if self.context.suspicion_score is not None:
            context["suspicion_score"] = {
                "__extn": {"fn": "decimal", "arg": f"{self.context.suspicion_score:.4f}"}
            }
        return context

    def cedar_requests(self) -> tuple[dict[str, Any], ...]:
        return tuple(
            {
                "principal": self.principal.cedar_uid,
                "action": self.action.cedar_uid,
                "resource": self.target.cedar_uid,
                "context": self._cedar_context(stage),
            }
            for stage in STAGES
        )

    def cedar_entities(self) -> list[dict[str, Any]]:
        return [self.principal.cedar_entity(), self.target.cedar_entity()]

    @property
    def input_digest(self) -> str:
        # ``now`` is excluded: Cedar never sees it, and a wall-clock component
        # would make otherwise identical inputs hash differently.
        payload = self.model_dump(mode="json", exclude={"context": {"now"}})
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class PolicyDecision(ImmutableModel):
    outcome: PolicyOutcome
    tier: RiskTier
    reason: str | None
    matched_policy_ids: tuple[str, ...]
    policy_revision_digest: str
    policy_input_digest: str
    self_approval_permitted: bool
    tier_bumped_by_safety: bool = False
    # The context suspicion the request carried (``context.suspicion_score``),
    # recorded so the send-time evaluation rebuilds the same input. Omitted
    # while absent: every decision evaluated without one keeps its wire form.
    suspicion_score: float | None = Field(
        default=None, ge=0.0, le=1.0, exclude_if=lambda value: value is None
    )


def _ids(*results: StageResult) -> tuple[str, ...]:
    return tuple(dict.fromkeys(r for result in results for r in result.reasons))


def decide(
    engine: CedarPolicyEngine, compiled: CompiledPolicySet, request: PolicyRequest
) -> PolicyDecision:
    common = {
        "policy_revision_digest": compiled.revision_digest,
        "policy_input_digest": request.input_digest,
    }
    try:
        results = engine.authorize_stages(
            requests=request.cedar_requests(),
            compiled=compiled,
            entities=request.cedar_entities(),
        )
    except PolicyEngineUnavailable:
        results = None
    if results is None or len(results) != len(STAGES) or any(r.errors for r in results):
        return PolicyDecision(
            outcome="deny",
            tier=RiskTier.T3,
            reason=POLICY_UNAVAILABLE,
            matched_policy_ids=(),
            self_approval_permitted=False,
            **common,
        )
    invoke, auto, single, self_approval = results
    if not invoke.allowed:
        return PolicyDecision(
            outcome="deny",
            tier=RiskTier.T3,
            reason=POLICY_DENIED,
            matched_policy_ids=_ids(invoke),
            self_approval_permitted=False,
            **common,
        )
    if auto.allowed:
        outcome, tier, matched = "allow", RiskTier.T0, _ids(invoke, auto)
    elif single.allowed:
        outcome, tier, matched = "require_approval", RiskTier.T1, _ids(invoke, single)
    else:
        outcome, tier, matched = "require_approval", RiskTier.T2, _ids(invoke)
    return PolicyDecision(
        outcome=outcome,
        tier=tier,
        reason=None,
        matched_policy_ids=matched,
        self_approval_permitted=self_approval.allowed,
        **common,
    )


def quorum_floor(decision: PolicyDecision, *, scope_type: str) -> PolicyDecision:
    """A T2 in a personal workspace is denied ``QUORUM_UNSATISFIABLE`` (fail closed).

    T2 needs distinct approvers other than the requester; a personal
    workspace has only its owner, so such a request would wait forever.
    Applied after Cedar by every evaluation entry point (runtime tool and
    remediation evaluation, simulation), never inside the policy text.
    """
    if scope_type != "personal" or decision.tier != RiskTier.T2:
        return decision
    return decision.model_copy(
        update={
            "outcome": "deny",
            "tier": RiskTier.T3,
            "reason": QUORUM_UNSATISFIABLE,
            "self_approval_permitted": False,
        }
    )


# An ``external`` detector score at or above this raises the tier by one.
SAFETY_BUMP_THRESHOLD = 0.75
_NEXT_TIER = {RiskTier.T0: RiskTier.T1, RiskTier.T1: RiskTier.T2}


def safety_floor(
    decision: PolicyDecision, *, bump: bool, scope_type: str, tiers: str
) -> PolicyDecision:
    """Raise an allowed or approval-routed tier by at most one for a high safety score.

    Never denies: a deny stays as it is and T2 is not raised to T3 (T3 is a
    deny). T0 becomes a T1 approval. T1 becomes a T2 approval the requester
    may not give only where the Run's governance already works with T2:

    - ``tiers == "template"`` in a team workspace;
    - never in a personal workspace (a T2 there is ``QUORUM_UNSATISFIABLE``);
    - never under ``tiers == "baseline"``: the built-in baseline never
      produces a T2 (spec section 4.4, P4-A01), and its approvers are any team
      member, so a team smaller than the quorum could never approve a
      safety-raised T2 and the Run would wait until the approval expires.
      Under the baseline a safety raise therefore stops at T1 (a raised T0
      still asks for one approval).

    Applied after ``quorum_floor``.
    """
    tier = _NEXT_TIER.get(decision.tier)
    if (
        not bump
        or decision.outcome == "deny"
        or tier is None
        or (tier == RiskTier.T2 and (scope_type == "personal" or tiers != "template"))
    ):
        return decision
    return decision.model_copy(
        update={
            "outcome": "require_approval",
            "tier": tier,
            "tier_bumped_by_safety": True,
            "self_approval_permitted": decision.self_approval_permitted and tier != RiskTier.T2,
        }
    )


__all__ = [
    "POLICY_DENIED",
    "POLICY_UNAVAILABLE",
    "QUORUM_UNSATISFIABLE",
    "SAFETY_BUMP_THRESHOLD",
    "STAGES",
    "PolicyAction",
    "PolicyContext",
    "PolicyDecision",
    "PolicyOutcome",
    "PolicyPrincipal",
    "PolicyRequest",
    "PolicyTarget",
    "RiskTier",
    "args_view",
    "decide",
    "quorum_floor",
    "safety_floor",
]
