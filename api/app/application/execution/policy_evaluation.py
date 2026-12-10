"""Run-frozen Cedar policy evaluation for tool calls and remediations.

Every Run evaluates against the governance its policy snapshot froze at
admission (P4-A03): the built-in text of ``governance.tiers`` with, when the
snapshot names one, the published workspace revision ``cedar_revision_digest``
appended. A workspace revision only adds policies; it can never remove a
built-in forbid. ``PolicySimulationService`` and the admin effective view
compose through the same ``compiled_for``/``compile_effective``, so simulation
equals runtime. ``policy_revision_digest`` addresses the composed text.

Fail closed: a snapshot whose revision cannot be loaded, verified or compiled
yields ``deny``/``T3``/``POLICY_UNAVAILABLE`` and never falls back to the
built-in baseline.

Kill switch (Operations Policy ``kill_switch``): read live from
``OperationsPolicyReader.active_operations(require_fresh=True)`` before every
evaluation, not frozen with the Run. A hit is ``deny``/``T3``/``KILL_SWITCH``;
a failed or stale read is ``deny``/``T3``/``POLICY_UNAVAILABLE``. It can only
deny. The send-time preflight checks it on its own (``kill_switch_reason``) so
a switch turned on after the call was frozen stops the send without being
reported as drift.

The same request is built twice for one invocation -- in ``model.call``
(``freeze_calls``) and in the send-time preflight -- so it uses only inputs
that are stable between the two: no wall clock, budget or batch size, and the
reviewer-feedback argument (filled in after a clarification card) is excluded.

Safety (P4-07): the model round's context suspicion reaches the request as
``context.suspicion_score`` and is recorded on the decision; an ``external``
detector score at or above ``SAFETY_BUMP_THRESHOLD`` raises the tier by at
most one (``safety_floor``; never a deny, ``tier_bumped_by_safety``; under
``governance.tiers == "baseline"`` never to T2, since the baseline has no
T2 and a small team could not reach its quorum). At
freeze ``model.call`` supplies it through ``safety_assessment_context``; the
send-time evaluation passes ``SafetyAssessment.recorded(frozen)`` so both
build the same input digest. A decision frozen without a score (every call
frozen before this change) re-evaluates without one: no ``POLICY_DRIFT``.
Evaluations outside ``model.call``'s freeze -- ``code.execute`` tool
callbacks and ``tool.preview`` companion reads -- run without an assessment:
no suspicion score and no safety raise. Their parent call was evaluated (and
raised, when the score called for it) at freeze, so its approval already
covers them.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from pydantic import JsonValue

from app.application.services.runtime_policy_reader import OperationsPolicyReader
from app.domain.evaluation.configuration import digest
from app.domain.execution.activity import ActivityContext
from app.domain.execution.tool_contract import (
    RecordedContract,
    ToolApprovalSubject,
    execution_contract,
)
from app.domain.models.patrol import PatrolRemediation
from app.domain.models.scope import OwnerScope
from app.domain.runtime_policy import (
    CEDAR_SCHEMA_DIGEST,
    CedarPolicyRevision,
    RuntimePolicyIntegrityError,
    RuntimePolicyStaleError,
    RuntimePolicyUnavailableError,
    cedar_revision_digest,
)
from app.domain.runtime_policy.snapshot import RunPolicySnapshot
from app.domain.services.policy.baseline import effective_policy_text
from app.domain.services.policy.engine import (
    CedarPolicyEngine,
    CompiledPolicySet,
    PolicyCompileError,
    compile_policies,
)
from app.domain.services.policy.model import (
    POLICY_UNAVAILABLE,
    PolicyAction,
    PolicyContext,
    PolicyDecision,
    PolicyPrincipal,
    PolicyRequest,
    PolicyTarget,
    RiskTier,
    decide,
    quorum_floor,
    safety_floor,
)
from app.domain.services.policy.schema import CEDAR_SCHEMA_TEXT
from app.domain.services.tools.capability_policy import effective_exposure_tier

logger = logging.getLogger(__name__)

KILL_SWITCH = "KILL_SWITCH"
POLICY_VISIBLE = "x-policy-visible"
_NO_PIN = "sha256:" + "0" * 64
# Policy evaluation never reads the clock; a fixed instant keeps the request
# value-stable (``now`` is excluded from the input digest anyway).
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_INTEGRATION_KINDS = {"mcp": "mcp", "a2a": "a2a"}
_REMEDIATION_EFFECTS = {"rollback": "irreversible"}


@dataclass(frozen=True, slots=True)
class SafetyAssessment:
    """Context suspicion for one model round's tool calls (P4-07).

    ``score`` goes into ``context.suspicion_score``; ``bump`` asks for the
    one-tier safety raise (only an ``external`` detector score can set it).
    """

    score: float | None
    bump: bool = False

    @classmethod
    def recorded(cls, decision: PolicyDecision | None) -> SafetyAssessment | None:
        """What a frozen decision was evaluated with, for the send-time evaluation."""
        if decision is None or (
            decision.suspicion_score is None and not decision.tier_bumped_by_safety
        ):
            return None
        return cls(score=decision.suspicion_score, bump=decision.tier_bumped_by_safety)


_SAFETY_ASSESSMENT: ContextVar[SafetyAssessment | None] = ContextVar(
    "policy_safety_assessment", default=None
)


@contextmanager
def safety_assessment_context(assessment: SafetyAssessment | None) -> Iterator[None]:
    """Evaluate the tool calls frozen inside this block with ``assessment``."""
    token = _SAFETY_ASSESSMENT.set(assessment)
    try:
        yield
    finally:
        _SAFETY_ASSESSMENT.reset(token)


class CedarRevisionSource(Protocol):
    """``RuntimePolicyService.get_cedar`` (or the repository behind it)."""

    async def get_cedar(self, digest: str) -> CedarPolicyRevision: ...


class RepositoryCedarRevisions:
    """``CedarRevisionSource`` over ``RuntimePolicyRepository`` (kernel side)."""

    def __init__(self, repository) -> None:
        self._repository = repository

    async def get_cedar(self, digest: str) -> CedarPolicyRevision:
        return await self._repository.load_cedar_revision(digest)


class PolicyUnavailable(RuntimeError):
    """The Run's frozen policy set cannot be produced; callers deny."""


def _unavailable(
    *, revision_digest: str, input_digest: str, reason: str = POLICY_UNAVAILABLE
) -> PolicyDecision:
    return PolicyDecision(
        outcome="deny",
        tier=RiskTier.T3,
        reason=reason,
        matched_policy_ids=(),
        policy_revision_digest=revision_digest,
        policy_input_digest=input_digest,
        self_approval_permitted=False,
    )


def unavailable_decision() -> PolicyDecision:
    """Fail-closed verdict when no evaluator is bound to a contract-bound catalog."""
    return _unavailable(revision_digest="unavailable", input_digest="unavailable")


def policy_visible_arguments(
    contract: RecordedContract, arguments: Mapping[str, JsonValue]
) -> dict[str, JsonValue]:
    """Arguments the tool schema marks ``x-policy-visible`` (feedback param excluded)."""
    properties = contract.arguments_schema.get("properties") or {}
    feedback = contract.policy.approval_feedback_param
    return {
        name: arguments[name]
        for name, schema in properties.items()
        if name in arguments
        and name != feedback
        and isinstance(schema, Mapping)
        and schema.get(POLICY_VISIBLE) is True
    }


def contract_integration_ids(contract: RecordedContract | None) -> tuple[str, ...]:
    """Integrations a call is bound to: the MCP server, or each bound A2A agent."""
    if contract is None:
        return ()
    identities = dict.fromkeys(contract.connector_bindings)
    if contract.connector_id is not None:
        identities[contract.connector_id] = None
    return tuple(identities)


class PolicyEvaluationService:
    def __init__(
        self,
        *,
        cedar_revisions: CedarRevisionSource,
        engine: CedarPolicyEngine | None = None,
        operations: OperationsPolicyReader | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._cedar_revisions = cedar_revisions
        self._engine = engine or CedarPolicyEngine()
        # ``None`` only where no Operations Policy exists (simulation, the
        # built-in fallback for catalogs wired without the kernel); the kernel
        # always injects the Runtime Policy reader.
        self._operations = operations
        self._clock = clock or (lambda: datetime.now(UTC))
        # Content-addressed: verified workspace texts and compiled effective sets.
        self._workspace: dict[str, str] = {}
        self._compiled: dict[str, CompiledPolicySet] = {}

    async def compiled_for(
        self, snapshot: RunPolicySnapshot, *, family: str = "tool"
    ) -> CompiledPolicySet:
        """The policy set ``snapshot`` froze; raises ``PolicyUnavailable``, never falls back.

        Built-in text of the frozen ``tiers`` plus, when the snapshot names one,
        the published workspace revision appended (``effective_policy_text``).
        """
        governance = snapshot.common.governance
        workspace = await self.workspace_text(governance.cedar_revision_digest)
        return self.compile_effective(
            tiers=governance.tiers, family=family, workspace_text=workspace
        )

    async def workspace_text(self, published: str | None) -> str | None:
        """Load and verify a published workspace revision's text (``None`` passes through)."""
        if published is None:
            return None
        cached = self._workspace.get(published)
        if cached is not None:
            return cached
        try:
            revision = await self._cedar_revisions.get_cedar(published)
        except (RuntimePolicyUnavailableError, RuntimePolicyIntegrityError) as error:
            raise PolicyUnavailable(f"cedar revision {published} unavailable") from error
        if (
            revision.digest != published
            or revision.schema_digest != CEDAR_SCHEMA_DIGEST
            or cedar_revision_digest(revision.text, schema_digest=revision.schema_digest)
            != published
        ):
            raise PolicyUnavailable(f"cedar revision {published} does not verify")
        self._workspace[published] = revision.text
        return revision.text

    def compile_effective(
        self, *, tiers: str, family: str, workspace_text: str | None
    ) -> CompiledPolicySet:
        """Compile the effective set; its revision digest addresses the composed text."""
        text = effective_policy_text(
            tiers=tiers,  # type: ignore[arg-type]
            family=family,  # type: ignore[arg-type]
            workspace_text=workspace_text,
        )
        revision_digest = cedar_revision_digest(text)
        cached = self._compiled.get(revision_digest)
        if cached is not None:
            return cached
        try:
            compiled = compile_policies(
                text, revision_digest=revision_digest, schema_text=CEDAR_SCHEMA_TEXT
            )
        except PolicyCompileError as error:
            raise PolicyUnavailable(f"policy set {revision_digest} does not compile") from error
        self._compiled[revision_digest] = compiled
        return compiled

    async def kill_switch_reason(
        self,
        *,
        tool_name: str | None,
        integration_ids: Iterable[str] = (),
        run_id: UUID | None,
        ancestor_run_ids: Iterable[UUID] = (),
    ) -> str | None:
        """``KILL_SWITCH`` on a hit, ``POLICY_UNAVAILABLE`` on a failed/stale read, else None.

        ``ancestor_run_ids`` (P3-07): a delegated Run is stopped when the
        switch names any Run it was delegated from, so killing a parent stops
        its whole delegation tree.
        """
        if self._operations is None:
            return None
        try:
            active = await self._operations.active_operations(require_fresh=True, now=self._clock())
        except (
            RuntimePolicyUnavailableError,
            RuntimePolicyStaleError,
            RuntimePolicyIntegrityError,
            OSError,
        ):
            logger.warning("operations policy unavailable for kill switch; denying")
            return POLICY_UNAVAILABLE
        identities = tuple(integration_ids)
        switch = active.revision.policy.kill_switch
        matched = switch.matched_list(
            tool_name=tool_name, integration_ids=identities, run_id=run_id
        )
        if matched is None and any(ancestor in switch.run_ids for ancestor in ancestor_run_ids):
            matched = "run_ids:ancestor"
        if matched is None:
            return None
        logger.warning(
            "kill switch denied run_id=%s tool=%s integrations=%s matched=%s",
            run_id,
            tool_name,
            ",".join(identities) or "-",
            matched,
        )
        return KILL_SWITCH

    def tool_request(
        self,
        *,
        subject: ToolApprovalSubject,
        contract: RecordedContract,
        arguments: Mapping[str, JsonValue],
        context: ActivityContext,
        suspicion_score: float | None = None,
    ) -> PolicyRequest:
        run = context.run
        scope = run.owner_scope
        effect_contract = execution_contract(contract).effect_contract
        policy = contract.policy
        visible = policy_visible_arguments(contract, arguments)
        feedback = policy.approval_feedback_param
        intent = {name: value for name, value in arguments.items() if name != feedback}
        return PolicyRequest(
            principal=PolicyPrincipal(
                run_id=run.run_id,
                requester_user_id=scope.user_id,
                team_id=scope.team_id,
                scope_type=scope.type.value,  # type: ignore[arg-type]
                purpose=run.family.value,
                definition_pin_digest=run.definition_pin.manifest_digest
                if run.definition_pin is not None
                else _NO_PIN,
                depth=0,
            ),
            action=PolicyAction(
                name=contract.name,
                family="tool",
                effect=str(policy.effect),
                # The effect-contract capability (native_safe/dedupe_*/
                # resolve_only/manual_only), not ToolExecutionPolicy.capability:
                # the template classifies read-only tools by it.
                capability=str(effect_contract.capability),
                idempotency=str(policy.idempotency),
                approval=str(policy.approval),
                approval_kind=policy.approval_kind,
                exposure_tier=str(
                    effective_exposure_tier(contract.name, tool_pack=contract.pack, policy=policy)
                ),
                integration_kind=_INTEGRATION_KINDS.get(contract.pack, "native"),  # type: ignore[arg-type]
            ),
            target=PolicyTarget(
                target_digest="sha256:" + digest({"rule": "all_arguments_v1", "arguments": intent}),
                kind="tool",
                host=None,
                path_prefix=None,
                kb_version_id=None,
                integration_id=contract.connector_id,
            ),
            context=PolicyContext(
                args=visible,
                now=_EPOCH,
                remaining_budget=None,
                is_child_run=False,
                batch_size=1,
                suspicion_score=suspicion_score,
            ),
        )

    async def evaluate_tool(
        self,
        *,
        subject: ToolApprovalSubject,
        contract: RecordedContract,
        arguments: dict,
        context: ActivityContext,
        kill_switch: bool = True,
        safety: SafetyAssessment | None = None,
    ) -> PolicyDecision:
        """Cedar verdict, preceded by the live kill switch unless ``kill_switch=False``.

        The send-time preflight passes ``False`` after checking the kill switch
        itself, so the frozen-verdict comparison only sees the Run's policy set.
        ``safety`` (else the enclosing ``safety_assessment_context``) supplies
        the suspicion score and the one-tier safety raise.
        """
        assessment = safety if safety is not None else _SAFETY_ASSESSMENT.get()
        score = assessment.score if assessment is not None else None
        request = self.tool_request(
            subject=subject,
            contract=contract,
            arguments=arguments,
            context=context,
            suspicion_score=score,
        )
        snapshot = context.run.policy_snapshot
        try:
            compiled = await self.compiled_for(snapshot, family="tool")
        except PolicyUnavailable:
            logger.warning("policy unavailable for run %s; denying", context.run.run_id)
            return _unavailable(
                revision_digest=snapshot.common.governance.cedar_revision_digest or "unavailable",
                input_digest=request.input_digest,
            )
        if kill_switch:
            reason = await self.kill_switch_reason(
                tool_name=contract.name,
                integration_ids=contract_integration_ids(contract),
                run_id=context.run.run_id,
                ancestor_run_ids=context.run.ancestor_run_ids,
            )
            if reason is not None:
                return _unavailable(
                    revision_digest=compiled.revision_digest,
                    input_digest=request.input_digest,
                    reason=reason,
                )
        scope_type = request.principal.scope_type
        decision = quorum_floor(decide(self._engine, compiled, request), scope_type=scope_type)
        if assessment is None:
            return decision
        decision = safety_floor(
            decision,
            bump=assessment.bump,
            scope_type=scope_type,
            tiers=snapshot.common.governance.tiers,
        )
        return (
            decision.model_copy(update={"suspicion_score": score})
            if score is not None
            else decision
        )

    async def evaluate_remediation(
        self,
        *,
        remediation: PatrolRemediation,
        snapshot: RunPolicySnapshot,
        finding_level: str,
        execution_run_id: UUID | None,
        scope: OwnerScope,
        requester_user_id: str,
    ) -> PolicyDecision:
        """Remediation verdict; ``execution_run_id`` is the execution Run the kill switch checks.

        ``scope`` is the workspace the remediation Run is admitted in and
        ``requester_user_id`` the user who proposed it (``created_by``); both
        evaluations pass the same values so their inputs stay equal. A T2 in a
        personal workspace is denied ``QUORUM_UNSATISFIABLE``.

        At propose that is the patrol execution Run (the remediation Run does
        not exist yet); at send, the remediation execution Run
        (``context.run.run_id``), whose Activity also checks the patrol
        execution Run itself. Never the patrol run row id carried in
        ``remediation.run_id``. ``None`` matches no Run entry. The Cedar request
        itself does not depend on it, so both evaluations build the same input.
        """
        raw_action = str(getattr(remediation.action, "value", remediation.action))
        action = raw_action.removesuffix("_workload")
        try:
            run_id = UUID(str(remediation.run_id))
        except ValueError:
            run_id = UUID(int=0)
        request = PolicyRequest(
            principal=PolicyPrincipal(
                run_id=run_id,
                requester_user_id=requester_user_id,
                team_id=scope.team_id,
                scope_type=scope.type.value,  # type: ignore[arg-type]
                purpose="remediation",
                definition_pin_digest=_NO_PIN,
                depth=0,
            ),
            action=PolicyAction(
                name=action,
                family="remediation",
                effect=_REMEDIATION_EFFECTS.get(action, "external_write"),
                capability="dedupe_resolve",
                idempotency="idempotent_key",
                approval="always",
                approval_kind="tool_effect",
                exposure_tier="core",
                integration_kind="actuator",
            ),
            target=PolicyTarget(
                target_digest=remediation.actuator_target_uid
                or "sha256:"
                + digest(
                    {
                        "namespace": remediation.target_namespace,
                        "kind": remediation.target_kind,
                        "workload": remediation.target_workload,
                    }
                ),
                kind=remediation.target_kind,
                host=None,
                path_prefix=None,
                kb_version_id=None,
                integration_id=None,
            ),
            context=PolicyContext(
                args={"namespace": remediation.target_namespace, "finding_level": finding_level},
                now=_EPOCH,
                remaining_budget=None,
                is_child_run=False,
                batch_size=1,
                suspicion_score=None,
            ),
        )
        try:
            compiled = await self.compiled_for(snapshot, family="remediation")
        except PolicyUnavailable:
            return _unavailable(
                revision_digest=snapshot.common.governance.cedar_revision_digest or "unavailable",
                input_digest=request.input_digest,
            )
        # Remediation actions are not tools and use no integration: only the
        # Run entry applies (and a failed/stale Operations Policy read).
        reason = await self.kill_switch_reason(tool_name=None, run_id=execution_run_id)
        if reason is not None:
            return _unavailable(
                revision_digest=compiled.revision_digest,
                input_digest=request.input_digest,
                reason=reason,
            )
        return quorum_floor(
            decide(self._engine, compiled, request), scope_type=request.principal.scope_type
        )


def policy_drifted(recorded: PolicyDecision, current: PolicyDecision) -> bool:
    """Send-time verdict differs from the frozen one (same revision and input required)."""
    return (
        recorded.policy_revision_digest != current.policy_revision_digest
        or recorded.policy_input_digest != current.policy_input_digest
        or recorded.outcome != current.outcome
        or recorded.tier != current.tier
    )


class _NoPublishedRevisions:
    """Revision source for catalogs wired without the policy repository."""

    async def get_cedar(self, digest: str) -> CedarPolicyRevision:
        raise RuntimePolicyUnavailableError(f"cedar revision {digest} has no source")


# Built-in tiers only; a snapshot naming a published revision fails closed.
BUILTIN_ONLY_POLICY_EVALUATION = PolicyEvaluationService(cedar_revisions=_NoPublishedRevisions())


__all__ = [
    "BUILTIN_ONLY_POLICY_EVALUATION",
    "KILL_SWITCH",
    "POLICY_VISIBLE",
    "CedarRevisionSource",
    "PolicyEvaluationService",
    "PolicyUnavailable",
    "RepositoryCedarRevisions",
    "SafetyAssessment",
    "contract_integration_ids",
    "policy_drifted",
    "policy_visible_arguments",
    "safety_assessment_context",
    "unavailable_decision",
]
