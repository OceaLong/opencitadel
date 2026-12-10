"""Dry-run Cedar evaluation for administrators (P4-A24).

``simulate`` evaluates one subject in memory against the effective policy set
runtime would use -- the built-in text of the active ``tiers`` plus the active
(or a draft) workspace text, composed by ``PolicyEvaluationService`` -- and
sends no outbound request, appends no execution event and writes no audit row.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, JsonValue

from app.application.execution.policy_evaluation import PolicyEvaluationService, PolicyUnavailable
from app.application.services.runtime_policy_service import RuntimePolicyService
from app.domain.evaluation.dataset import ImmutableModel
from app.domain.execution.family import RunFamily
from app.domain.models.scope import Principal
from app.domain.runtime_policy import (
    CedarPolicyInvalidError,
    RuntimePolicyUnavailableError,
    derive_run_policy_snapshot,
    validate_cedar_text,
)
from app.domain.services.policy.engine import CedarPolicyEngine
from app.domain.services.policy.model import (
    PolicyAction,
    PolicyContext,
    PolicyDecision,
    PolicyPrincipal,
    PolicyRequest,
    PolicyTarget,
    decide,
    quorum_floor,
)

_SIMULATED_RUN_ID = UUID(int=0)
_SIMULATED_PIN = "sha256:" + "0" * 64


class SimulatedTarget(ImmutableModel):
    target_digest: str = Field(default="sha256:" + "0" * 64, min_length=1)
    kind: str = "tool"
    host: str | None = None
    path_prefix: str | None = None
    kb_version_id: str | None = None
    integration_id: str | None = None


class SimulateSubject(ImmutableModel):
    """A hypothetical call; the requester is always the simulating administrator."""

    action: PolicyAction
    target: SimulatedTarget = Field(default_factory=SimulatedTarget)
    scope_type: Literal["personal", "team"] = "personal"
    team_id: str | None = None
    purpose: str = "simulate"
    depth: int = Field(default=0, ge=0)
    args: dict[str, JsonValue] = Field(default_factory=dict)
    remaining_budget: int | None = None
    is_child_run: bool = False
    batch_size: int = Field(default=1, ge=0)
    suspicion_score: float | None = Field(default=None, ge=0.0, le=1.0)
    # Draft text to evaluate instead of the active policy; validated like a publish.
    text: str | None = None


class PolicySimulationService:
    def __init__(
        self,
        *,
        runtime_policy: RuntimePolicyService,
        engine: CedarPolicyEngine | None = None,
    ) -> None:
        self._runtime_policy = runtime_policy
        self._engine = engine or CedarPolicyEngine()

    async def simulate(self, *, subject: SimulateSubject, actor: Principal) -> PolicyDecision:
        """Same composition as runtime: built-in ``tiers`` text + workspace (or draft) text."""
        active = await self._runtime_policy.get_active_execution()
        family = subject.action.family
        evaluation = PolicyEvaluationService(
            cedar_revisions=self._runtime_policy, engine=self._engine
        )
        if subject.text is not None:
            errors = validate_cedar_text(subject.text)
            if errors:
                raise CedarPolicyInvalidError(errors)
            compiled = evaluation.compile_effective(
                tiers=active.revision.policy.governance.tiers,
                family=family,
                workspace_text=subject.text,
            )
        else:
            snapshot = derive_run_policy_snapshot(
                active, RunFamily.REMEDIATION if family == "remediation" else RunFamily.AGENT
            )
            try:
                compiled = await evaluation.compiled_for(snapshot, family=family)
            except PolicyUnavailable as error:
                raise RuntimePolicyUnavailableError(str(error)) from error
        # Runtime applies the same personal-T2 quorum floor after Cedar.
        return quorum_floor(
            decide(self._engine, compiled, self._request(subject, actor)),
            scope_type=subject.scope_type,
        )

    @staticmethod
    def _request(subject: SimulateSubject, actor: Principal) -> PolicyRequest:
        return PolicyRequest(
            principal=PolicyPrincipal(
                run_id=_SIMULATED_RUN_ID,
                requester_user_id=actor.user_id,
                team_id=subject.team_id,
                scope_type=subject.scope_type,
                purpose=subject.purpose,
                definition_pin_digest=_SIMULATED_PIN,
                depth=subject.depth,
            ),
            action=subject.action,
            target=PolicyTarget(**subject.target.model_dump()),
            context=PolicyContext(
                args=subject.args,
                now=datetime.now(UTC),
                remaining_budget=subject.remaining_budget,
                is_child_run=subject.is_child_run,
                batch_size=subject.batch_size,
                suspicion_score=subject.suspicion_score,
            ),
        )


__all__ = ["PolicySimulationService", "SimulateSubject", "SimulatedTarget"]
