"""Activity that admits and non-blockingly observes a linked child Run.

Two callers share it: automation Runs (a child described by the Run input)
and ``agent_delegate`` calls of Agent v3 Runs (P3-07), whose request carries
a ``delegation`` block. A delegation's child sees only the brief, explicit
context source handles and the parent's binding subset; its result returns to
the parent as the delegate call's tool result.
"""

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from app.application.execution import activity_types
from app.application.execution.activities.tool_call import SEND_TIME_DENIALS
from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.admission import (
    RunAdmissionService,
    run_id_for_idempotency_key,
)
from app.application.execution.decisions.context import context_enabled
from app.application.execution.invocation_contracts import load_contract
from app.application.ports.queries import RunProjectionPort
from app.domain.execution.activity import (
    ActivityContext,
    ActivityOutcome,
    ActivityRequest,
)
from app.domain.execution.commands import JsonValue
from app.domain.execution.run import RunFamily, RunStatus
from app.domain.execution.run_budget import (
    BUDGET_EXHAUSTED,
    DELEGATION_BUDGET_INVALID,
    RUN_TOKEN_CAP_EXCEEDED,
    child_token_cap,
)
from app.domain.execution.serialization import canonical_json_bytes
from app.domain.execution.tool_contract import (
    ToolApprovalSubject,
    ToolContractChanged,
    ToolPreparationFailed,
)
from app.domain.models.scope import OwnerScope
from app.domain.runtime_policy import AgentDelegationPolicy
from app.domain.services.policy.model import POLICY_DENIED, PolicyDecision
from app.domain.services.tools.delegate_tool import (
    DELEGATE_BRIEF_MAX_CHARS,
    DELEGATE_MAX_SOURCES,
    DELEGATE_MAX_TOOLS,
)
from app.domain.services.tools.errors import ToolInvocationError
from app.domain.services.tools.untrusted import wrap_untrusted_text

logger = logging.getLogger(__name__)
DELEGATION_ADMISSION_REFUSED_MESSAGE = "The child run could not be admitted."
# Admission guard refusal: the parent is terminal or has a CancelRun queued.
PARENT_NOT_RUNNING = "parent_not_running"
# Bounded share of the child's final answer the parent sees inline; the rest
# stays readable from the child Run, never absorbed into the parent context.
DELEGATION_SUMMARY_MAX_CHARS = 8000
# Parent Run input keys a delegated child inherits (bindings and session
# runtime); conversation, attachments and the parent message never pass.
_INHERITED_INPUT_KEYS = (
    "session_id",
    "model_id",
    "skill_id",
    # P3-11: the parent's listed skills (re-frozen at the child's admission;
    # loading narrows under the child's delegated allow-list as for the parent).
    "skill_bindings",
    "temperature_override",
    "thinking_enabled",
    "operator_scope",
    "operator_domains",
    "resource_bindings",
)


@dataclass(frozen=True)
class ChildRunOutcome:
    """The formal state of a delegated child Run, as the parent may observe it."""

    child_run_id: UUID
    status: RunStatus
    wait_reason: str | None = None
    failure_code: str | None = None
    result_ref: str | None = None
    usage_total: int = 0
    artifact_refs: tuple[str, ...] = ()
    citations: tuple[JsonValue, ...] = ()
    # Head of the child's final answer (completed children only), read bounded.
    summary: str | None = None


# Refusal for a handle in the closure whose kind cannot be handed to a child
# (platform, plan, skill, reasoning, summaries, effect ledgers, placeholders).
DELEGATION_SOURCE_UNSUPPORTED = "DELEGATION_SOURCE_UNSUPPORTED"
CONTEXT_SOURCE_NOT_IN_CLOSURE = "CONTEXT_SOURCE_NOT_IN_CLOSURE"
DELEGATION_INPUT_TOO_LARGE = "DELEGATION_INPUT_TOO_LARGE"
# Input keys admission adds again for the child (frozen skill text, catalog,
# files), estimated from the parent's own, plus slack for the admission markers.
_ADMISSION_ADDED_KEYS = ("_context_skill", "_context_skill_catalog", "_context_files")
_ADMISSION_SLACK_BYTES = 2048
# Bytes of delegated source text frozen into the child's input, across all
# sources (each gets an equal share). Also bounded by a quarter of the frozen
# context read budget, so the child's bounded input read always fits.
DELEGATED_SOURCES_MAX_BYTES = 16384


def delegated_source_limit(read_bytes: int, count: int) -> int:
    """Per-source excerpt bytes for ``count`` delegated sources."""
    total = min(DELEGATED_SOURCES_MAX_BYTES, read_bytes // 4)
    return max(4, total // max(count, 1))


class DelegationReader(Protocol):
    async def delegated_sources(
        self,
        context: ActivityContext,
        request: ActivityRequest,
        handles: Sequence[str],
        *,
        limit: int,
    ) -> dict[str, JsonValue]:
        """Freeze the delegated handles against the originating turn's manifest (P3-07).

        ``{"boundary": <parent manifest boundary>, "sources": [{"kind",
        "parent_ref", "text", "total_bytes"}, ...]}`` in handle order; raises
        ``ValueError(CONTEXT_SOURCE_NOT_IN_CLOSURE)`` for a handle outside the
        closure and ``ValueError(DELEGATION_SOURCE_UNSUPPORTED)`` for one whose
        kind is not delegable.
        """

    async def child_outcome(
        self, *, child_run_id: UUID, owner_scope: OwnerScope
    ) -> ChildRunOutcome | None: ...


def _admission_added_bytes(parent_payload: dict[str, JsonValue]) -> int:
    added = {key: parent_payload[key] for key in _ADMISSION_ADDED_KEYS if key in parent_payload}
    return len(canonical_json_bytes(added)) + _ADMISSION_SLACK_BYTES


def _utf8_prefix(text: str, limit: int) -> str:
    raw = text.encode()
    end = min(limit, len(raw))
    while end < len(raw) and end > 0 and raw[end] & 0xC0 == 0x80:
        end -= 1
    return raw[:end].decode()


def fit_delegated_sources(private_input: dict[str, JsonValue], *, budget: int) -> bool:
    """Shrink the frozen excerpts in place until the serialized input fits ``budget``.

    Deterministic: every excerpt is cut to half its current byte length (on a
    UTF-8 boundary) per step, ``total_bytes`` kept, so the child still says it
    saw an excerpt. False when even empty excerpts do not fit.
    """
    sources = private_input["_delegation"]["sources"]
    while len(canonical_json_bytes(private_input)) > budget:
        if not any(entry["text"] for entry in sources):
            return False
        for entry in sources:
            entry["text"] = _utf8_prefix(entry["text"], len(entry["text"].encode()) // 2)
    return True


def _read_bytes(context: ActivityContext) -> int:
    """The frozen context read budget the child inherits (released default otherwise)."""
    definition = context.run.definition_manifest
    if context_enabled(definition):
        return definition.context_policy.read_bytes
    return 65536


def _parent_purpose(parent_payload: dict[str, JsonValue]) -> str:
    """The purpose the parent was admitted with (its trusted usage marker)."""
    marker = parent_payload.get("_execution_usage")
    purpose = marker.get("purpose") if isinstance(marker, dict) else None
    # A judge Run never delegates (Ask family); anything else unknown stays unknown.
    if purpose in {"production", "evaluation_subject", "unknown"}:
        return str(purpose)
    return "unknown" if purpose is not None else "production"


class ChildRunActivityHandler:
    activity_type = activity_types.CHILD_RUN_START
    idempotent = True

    def __init__(
        self,
        *,
        objects: ActivityObjectStore,
        admission: RunAdmissionService,
        runs: RunProjectionPort,
        poll_interval_seconds: float = 1.0,
        delegations: DelegationReader | None = None,
        tools=None,
        replay=None,
        evaluation=None,
    ) -> None:
        self._objects = objects
        # Evaluation replay (P3-07): a recorded delegation is served, never re-run.
        self._replay = replay
        # Evaluation child binding (decision 13): an evaluation subject's child
        # joins the parent's budget namespace, lineage, slot and environment in
        # its admission transaction (EvaluationDelegationBinder).
        self._evaluation = evaluation
        # The tool catalog's send-time gate (AgentToolCatalog.authorize_delegation).
        self._tools = tools
        self._admission = admission
        self._runs = runs
        self._poll_interval = poll_interval_seconds
        self._delegations = delegations

    async def execute(
        self,
        request: ActivityRequest,
        context: ActivityContext,
    ) -> ActivityOutcome:
        if request.input_ref is None:
            return ActivityOutcome.failed(failure_code="ACTIVITY_INPUT_MISSING")
        if request.input_payload.get("delegation") is not None:
            # Context-enabled Runs read their input bounded, like tool.call.
            definition = context.run.definition_manifest
            if context_enabled(definition):
                payload = await self._objects.load_input_bounded(
                    key=request.input_ref,
                    expected_digest=request.input_digest,
                    limit=definition.context_policy.read_bytes,
                )
            else:
                payload = await self._objects.load_input(
                    key=request.input_ref, expected_digest=request.input_digest
                )
            return await self._execute_delegation(request, context, payload)
        payload = await self._objects.load_input(
            key=request.input_ref,
            expected_digest=request.input_digest,
        )
        family_value = payload.get("child_family", RunFamily.AGENT.value)
        source_type = payload.get("child_source_entity_type")
        source_id = payload.get("child_source_entity_id")
        if not all(isinstance(item, str) and item for item in (source_type, source_id)):
            return ActivityOutcome.failed(failure_code="CHILD_RUN_SOURCE_INVALID")
        # A team-owned parent run must keep its team scope for the child run,
        # otherwise the child (and its tools/evidence) silently drops to the
        # owner's personal scope and loses team visibility.
        scope = (
            OwnerScope.team(context.owner_user_id or "execution-kernel", context.team_id)
            if context.team_id
            else OwnerScope.personal(context.owner_user_id or "execution-kernel")
        )
        child_run_id = await self._admission.admit(
            family=RunFamily(str(family_value)),
            source_entity_type=str(source_type),
            source_entity_id=str(source_id),
            owner_scope=scope,
            private_input={
                key: value for key, value in payload.items() if not key.startswith("child_")
            },
            public_input={"triggered_by_run": request.aggregate_id},
            workflow={"retrieval_required": False, "tool_required": False},
            idempotency_key=f"child:{request.aggregate_id}",
            parent_run_id=UUID(request.aggregate_id),
            correlation_id=context.run.correlation_id,
        )
        status = await self._runs.status_for_run(
            run_id=child_run_id,
            owner_scope=scope,
        )
        if status == RunStatus.COMPLETED:
            return ActivityOutcome.succeeded(
                result_ref=f"execution://run/{child_run_id}",
                result_summary=str(child_run_id),
            )
        if status in {RunStatus.FAILED, RunStatus.CANCELLED}:
            return ActivityOutcome.failed(failure_code=f"CHILD_RUN_{status.value.upper()}")
        return ActivityOutcome.deferred(retry_after_seconds=self._poll_interval)

    async def _execute_delegation(
        self,
        request: ActivityRequest,
        context: ActivityContext,
        parent_payload: dict[str, JsonValue],
    ) -> ActivityOutcome:
        """Admit (idempotently) and observe one delegation's child Run.

        Refusals (depth, fan-out, closure, brief, send-time denials) and child
        failures are typed tool results for the model, never a failure of the
        parent Run; authority and frozen-verdict drift settle like tool.call.
        """
        delegation = request.input_payload.get("delegation")
        call = request.input_payload.get("tool_call")
        if not isinstance(delegation, dict) or not isinstance(call, dict):
            return ActivityOutcome.failed(failure_code="DELEGATION_INPUT_INVALID")
        arguments = call.get("arguments")
        if (
            not isinstance(arguments, dict)
            or not isinstance(call.get("call_id"), str)
            or not isinstance(call.get("name"), str)
        ):
            return ActivityOutcome.failed(failure_code="DELEGATION_INPUT_INVALID")
        try:
            delegation_id = UUID(str(delegation["delegation_id"]))
            depth = int(delegation["depth"])
            active_children = int(delegation.get("active_children", 0))
        except (KeyError, TypeError, ValueError):
            return ActivityOutcome.failed(failure_code="DELEGATION_INPUT_INVALID")
        family_policy = context.run.policy_snapshot.family_policy
        if family_policy.kind != "agent":
            return ActivityOutcome.failed(failure_code="DELEGATION_INPUT_INVALID")
        if self._replay is not None and await self._replay.active(context):
            # A replayed evaluation Run: the source Run's recorded delegate
            # result, aligned by this call's identity (so by its delegation),
            # returns as the tool result; no child is admitted or re-run.
            recorded = await self._replay.tool(request, context)
            if isinstance(recorded, dict):
                # Recorded output is never trusted kernel state.
                recorded = {key: value for key, value in recorded.items() if key != "_kernel_state"}
            return await self._tool_result(
                request, context, call, recorded, decision_data={"usage_tokens": 0}
            )
        if self._delegations is None or self._tools is None:
            return ActivityOutcome.failed(failure_code="DELEGATION_UNAVAILABLE")
        # Keyed by the delegation (so by retry generation), as the aggregate's
        # DelegationStarted derives it: attempts of one delegation share a child.
        idempotency_key = f"child:{request.aggregate_id}:{delegation_id}"
        child_run_id = run_id_for_idempotency_key(idempotency_key)
        owner_scope = context.run.owner_scope
        observed = await self._delegations.child_outcome(
            child_run_id=child_run_id, owner_scope=owner_scope
        )
        if observed is None:
            # Not admitted yet: gates and admission run only until it is.
            refusal = await self._admit_child(
                request,
                context,
                call,
                arguments=arguments,
                parent_payload=parent_payload,
                delegation=delegation,
                delegation_id=delegation_id,
                depth=depth,
                active_children=active_children,
                policy=family_policy.agent.delegation,
                idempotency_key=idempotency_key,
            )
            return refusal or ActivityOutcome.deferred(retry_after_seconds=self._poll_interval)
        # The child's usage_total (its own and its descendants', P3-07) is
        # charged to the parent by RunUsageAccrued; it never enters public data.
        child_usage = {"usage_tokens": observed.usage_total}
        if observed.status == RunStatus.COMPLETED:
            if observed.summary is None:
                # Admitted and finished: a typed result that still charges usage.
                return await self._tool_result(
                    request,
                    context,
                    call,
                    {
                        "success": False,
                        "failure_kind": "CHILD_RUN_RESULT_MISSING",
                        "child_run_id": str(child_run_id),
                    },
                    decision_data=child_usage,
                )
            return await self._tool_result(
                request,
                context,
                call,
                {
                    "success": True,
                    # The child's answer is model-authored from content the
                    # parent never saw: fenced like any untrusted tool output.
                    "summary": wrap_untrusted_text(observed.summary[:DELEGATION_SUMMARY_MAX_CHARS]),
                    "artifact_refs": list(observed.artifact_refs),
                    "citations": list(observed.citations),
                    "child_run_id": str(child_run_id),
                },
                decision_data=child_usage,
            )
        if observed.status in {RunStatus.FAILED, RunStatus.CANCELLED}:
            return await self._tool_result(
                request,
                context,
                call,
                backfill_for_child_failure(
                    observed.failure_code, child_run_id, status=observed.status
                ),
                decision_data=child_usage,
            )
        if (
            observed.status == RunStatus.WAITING
            and observed.wait_reason == "external_outcome_unknown"
        ):
            # The child's unknown effect is the parent's: settle it as unknown
            # (the parent waits) and point at the child that holds the facts.
            return ActivityOutcome(
                status="unknown",
                failure_code="CHILD_RUN_OUTCOME_UNKNOWN",
                public_data={"child_run_id": str(child_run_id)},
            )
        # NEW (admitted, CreateRun not applied yet), RUNNING or WAITING.
        return ActivityOutcome.deferred(retry_after_seconds=self._poll_interval)

    async def _admit_child(
        self,
        request: ActivityRequest,
        context: ActivityContext,
        call: dict[str, JsonValue],
        *,
        arguments: dict[str, JsonValue],
        parent_payload: dict[str, JsonValue],
        delegation: dict[str, JsonValue],
        delegation_id: UUID,
        depth: int,
        active_children: int,
        policy: AgentDelegationPolicy,
        idempotency_key: str,
    ) -> ActivityOutcome | None:
        """Admit the isolated child, or the typed refusal; ``None`` once admitted."""
        brief = arguments.get("brief")
        if not isinstance(brief, str) or not brief.strip() or len(brief) > DELEGATE_BRIEF_MAX_CHARS:
            return await self._refused(request, context, call, "DELEGATION_BRIEF_INVALID")
        if depth > policy.max_depth:
            return await self._refused(request, context, call, "DELEGATION_DEPTH_EXCEEDED")
        if active_children >= policy.max_fanout:
            return await self._refused(request, context, call, "DELEGATION_FANOUT_EXCEEDED")
        if delegation.get("budget_error") is not None:
            return await self._refused(request, context, call, DELEGATION_BUDGET_INVALID)
        evaluation = _parent_purpose(parent_payload) == "evaluation_subject"
        if evaluation and self._evaluation is None:
            # Without the binder an evaluation child would spend outside the
            # evaluation budget: fail closed.
            return await self._refused(
                request, context, call, "DELEGATION_EVALUATION_BUDGET_UNAVAILABLE"
            )
        agent = context.run.policy_snapshot.family_policy.agent
        run_token_cap = _child_cap(delegation, agent.run_token_cap)
        if run_token_cap is None:
            return ActivityOutcome.failed(failure_code="DELEGATION_INPUT_INVALID")
        raw_rounds = arguments.get("max_rounds")
        if raw_rounds is not None and (type(raw_rounds) is not int or raw_rounds < 1):
            return await self._refused(request, context, call, "DELEGATION_ARGUMENTS_INVALID")
        # Never more rounds than the parent's own effective (frozen) limit.
        parent_rounds = delegation.get("parent_max_rounds")
        limit = (
            min(parent_rounds, agent.max_iterations)
            if type(parent_rounds) is int and parent_rounds >= 1
            else agent.max_iterations
        )
        max_rounds = min(raw_rounds or limit, limit)
        sources = _names(arguments.get("context_source_ids"), limit=DELEGATE_MAX_SOURCES)
        requested_tools = _names(arguments.get("tool_allowlist"), limit=DELEGATE_MAX_TOOLS)
        parent_tools = _names(delegation.get("parent_tools"), limit=None)
        if sources is None or requested_tools is None or parent_tools is None:
            return await self._refused(request, context, call, "DELEGATION_ARGUMENTS_INVALID")
        frozen_sources = None
        if sources:
            # Spec §5.1: each handle resolves against the delegating turn's
            # manifest now, into frozen source refs and a bounded excerpt; the
            # child names them ``delegated:<n>`` (Run-independent).
            try:
                frozen_sources = await self._delegations.delegated_sources(
                    context,
                    request,
                    sources,
                    limit=delegated_source_limit(_read_bytes(context), len(sources)),
                )
            except ValueError as error:
                code = (
                    DELEGATION_SOURCE_UNSUPPORTED
                    if str(error) == DELEGATION_SOURCE_UNSUPPORTED
                    else CONTEXT_SOURCE_NOT_IN_CLOSURE
                )
                return await self._refused(request, context, call, code)
        denied, subject = await self._send_gate(request, context, call, delegation, parent_payload)
        if denied is not None:
            return denied
        # The child may never hold a tool its parent could not call: the
        # allowlist only narrows the parent's own catalog (exact names).
        allowed = set(parent_tools)
        if arguments.get("tool_allowlist") is not None:
            allowed &= set(requested_tools)
        tool_allowlist = sorted(allowed)

        parent_delegation = parent_payload.get("_delegation")
        root_run_id = (
            parent_delegation.get("root_run_id") if isinstance(parent_delegation, dict) else None
        ) or request.aggregate_id
        private_input: dict[str, JsonValue] = {
            key: parent_payload[key] for key in _INHERITED_INPUT_KEYS if key in parent_payload
        }
        private_input.update(
            message=brief,
            mode="agent",
            _delegation={
                "delegation_id": str(delegation_id),
                "depth": depth,
                "tool_allowlist": tool_allowlist,
                "root_run_id": str(root_run_id),
                "max_rounds": max_rounds,
                "run_token_cap": run_token_cap,
                # The frozen delegated sources (trusted: only a delegated
                # admission keeps ``_delegation``); the child's context
                # preparation adds each one as ``delegated:<n>``.
                **(
                    {
                        "source_boundary": frozen_sources["boundary"],
                        "sources": frozen_sources["sources"],
                    }
                    if frozen_sources is not None
                    else {}
                ),
            },
        )
        if frozen_sources is not None and not fit_delegated_sources(
            private_input,
            budget=_read_bytes(context) - _admission_added_bytes(parent_payload),
        ):
            # Even empty excerpts do not fit the child's bounded input read.
            return await self._refused(request, context, call, DELEGATION_INPUT_TOO_LARGE)
        try:
            await self._admission.admit(
                family=RunFamily.AGENT,
                source_entity_type="delegation",
                source_entity_id=str(delegation_id),
                owner_scope=context.run.owner_scope,
                private_input=private_input,
                public_input={
                    "triggered_by_run": request.aggregate_id,
                    "delegation_id": str(delegation_id),
                },
                workflow={
                    "delegation_id": str(delegation_id),
                    "delegation_depth": depth,
                    # Root first (P3-07): a kill switch naming any of them
                    # stops this child's sends.
                    "ancestor_run_ids": [
                        *(str(item) for item in context.run.ancestor_run_ids),
                        request.aggregate_id,
                    ],
                    "tool_allowlist": tool_allowlist,
                    # Enforced by the child's planner; also bound its grant budget.
                    "run_token_cap": run_token_cap,
                    "max_rounds": max_rounds,
                },
                idempotency_key=idempotency_key,
                parent_run_id=UUID(request.aggregate_id),
                correlation_id=context.run.correlation_id,
                definition_pin=context.run.definition_pin,
                # The parent's frozen policy, never the current head (spec §5).
                parent_policy_snapshot=context.run.policy_snapshot,
                # Evaluation children stay evaluation (spec §5.2): the
                # parent's admitted purpose, never the production default.
                usage_purpose=_parent_purpose(parent_payload),
                delegated=True,
                **self._admission_guard(
                    context,
                    subject,
                    evaluation_child=(
                        (run_id_for_idempotency_key(idempotency_key), delegation_id, tool_allowlist)
                        if evaluation
                        else None
                    ),
                ),
            )
        except ToolContractChanged as error:
            if error.reason == PARENT_NOT_RUNNING:
                # The parent was cancelled (or ended) before the child's
                # CreateRun could commit: nothing admitted, fraction released.
                return await self._refused(request, context, call, "DELEGATION_PARENT_NOT_RUNNING")
            # P4-05: the gate re-checked in the admission transaction (a
            # revocation or kill switch landed after the gate); nothing admitted.
            if error.reason in SEND_TIME_DENIALS:
                return await self._refused(
                    request, context, call, "policy_denied", message=SEND_TIME_DENIALS[error.reason]
                )
            return _not_sent(call, "TOOL_AUTHORIZATION_CHANGED", "authorization_changed", subject)
        except PermissionError as error:
            # Grant/requester inheritance (P4-05) refused the child.
            if str(error) == "DELEGATION_DEPTH_EXCEEDED":
                return await self._refused(request, context, call, "DELEGATION_DEPTH_EXCEEDED")
            return _not_sent(call, "TOOL_AUTHORIZATION_CHANGED", "authorization_changed", subject)
        except ValueError as error:
            # Never echo exception text to the model: a fixed message and a
            # stable reason code; the detail stays in the log.
            reason = _reason_code(error)
            logger.warning(
                "delegated admission refused run_id=%s reason=%s detail=%s",
                request.aggregate_id,
                reason,
                error,
            )
            return await self._refused(
                request,
                context,
                call,
                "DELEGATION_ADMISSION_REFUSED",
                message=DELEGATION_ADMISSION_REFUSED_MESSAGE,
                reason=reason,
            )
        return None

    def _admission_guard(self, context, subject, *, evaluation_child=None) -> dict:
        """Checks run inside the child's admission transaction (one commit with CreateRun).

        An evaluation subject's child is first bound to its parent's evaluation
        (namespace, lineage, slot, environment); those locks precede the event
        append lock, as for every evaluation command. Then the delegate gate's
        re-check (authority, grant, kill switch), then the parent's liveness
        under its scope append lock (P3-07): a parent that was cancelled (or is
        being cancelled) between the gate and here never gains a child its
        cascade could miss.
        """
        recheck = getattr(self._tools, "delegation_admission_guard", None)
        parent_open = getattr(self._delegations, "parent_open", None)
        if (
            (recheck is None or subject is None)
            and parent_open is None
            and evaluation_child is None
        ):
            return {}

        async def guard(work):
            if evaluation_child is not None:
                child_run_id, delegation_id, tool_allowlist = evaluation_child
                await self._evaluation.bind(
                    work,
                    owner_scope=context.run.owner_scope,
                    parent_run_id=context.run.run_id,
                    child_run_id=child_run_id,
                    delegation_id=delegation_id,
                    tool_allowlist=tool_allowlist,
                )
            if recheck is not None and subject is not None:
                await recheck(work, context=context, invocation=subject)
            if parent_open is not None and not await parent_open(
                work, parent_run_id=context.run.run_id, owner_scope=context.run.owner_scope
            ):
                raise ToolContractChanged(PARENT_NOT_RUNNING)

        return {"admission_guard": guard}

    async def _send_gate(self, request, context, call, delegation, parent_payload):
        """tool.call's send-time gate chain for the frozen delegate invocation.

        ``(None, subject)`` when the child may be admitted; otherwise the
        outcome tool.call would settle the same denial with (nothing admitted).
        """
        raw_subject = request.input_payload.get("subject")
        if not isinstance(raw_subject, dict):
            # Only a frozen invocation keys a delegation stably across attempts.
            return await self._refused(
                request, context, call, "DELEGATION_INVOCATION_REQUIRED"
            ), None
        raw_decision = request.input_payload.get("policy_decision")
        try:
            subject = ToolApprovalSubject.model_validate(raw_subject)
            decision = (
                PolicyDecision.model_validate(raw_decision) if raw_decision is not None else None
            )
        except ValueError:
            return ActivityOutcome.failed(failure_code="DELEGATION_INPUT_INVALID"), None
        if str(subject.invocation_id) != str(delegation.get("invocation_id")):
            return ActivityOutcome.failed(failure_code="DELEGATION_INPUT_INVALID"), None
        if request.input_payload.get("preview_denied") is not None:
            return await self._refused(
                request, context, call, "policy_denied", message="PREVIEW_REQUIRED"
            ), None
        if decision is not None and decision.outcome == "deny":
            return await self._refused(
                request, context, call, "policy_denied", message=decision.reason or POLICY_DENIED
            ), None
        definition = context.run.definition_manifest
        bounded = context_enabled(definition)
        try:
            try:
                contract = await load_contract(
                    self._objects,
                    subject,
                    call=call,
                    request=request,
                    bounded=bounded,
                    **({"read_limit": definition.context_policy.read_bytes} if bounded else {}),
                )
            except ToolContractChanged:
                raise
            except (ValueError, TypeError, KeyError) as error:
                raise ToolContractChanged("invocation_binding_invalid") from error
            await self._tools.authorize_delegation(
                parent_payload,
                context,
                name=call["name"],
                arguments=call["arguments"],
                invocation=subject,
                contract=contract,
                policy_decision=decision,
            )
        except ToolPreparationFailed:
            return ActivityOutcome.failed(failure_code="TOOL_PREPARATION_FAILED"), None
        except ToolInvocationError as error:
            return await self._refused(request, context, call, error.kind, message=str(error)), None
        except ToolContractChanged as error:
            if error.reason == "credential_leak":
                # P4-06, as tool.call: nothing sent, arguments never echoed.
                return ActivityOutcome(
                    status="failed",
                    failure_code="CREDENTIAL_LEAK_BLOCKED",
                    public_data={"status": "not_sent", "tool_name": call["name"]},
                ), subject
            if error.reason in SEND_TIME_DENIALS:
                return await self._refused(
                    request,
                    context,
                    call,
                    "policy_denied",
                    message=SEND_TIME_DENIALS[error.reason],
                ), None
            if error.reason == "policy_drift":
                return _not_sent(call, "POLICY_DRIFT", "policy_drift", subject), subject
            if error.reason.startswith("authorization"):
                return _not_sent(
                    call, "TOOL_AUTHORIZATION_CHANGED", "authorization_changed", subject
                ), subject
            return _not_sent(call, "TOOL_CONTRACT_CHANGED", "contract_changed", subject), subject
        return None, subject

    async def _refused(
        self,
        request,
        context,
        call,
        failure_kind: str,
        *,
        message: str | None = None,
        reason: str | None = None,
    ) -> ActivityOutcome:
        return await self._tool_result(
            request,
            context,
            call,
            {
                "success": False,
                "failure_kind": failure_kind,
                **({"message": message} if message else {}),
                **({"reason": reason} if reason else {}),
            },
            # No child was admitted: the delegation's fraction is released.
            decision_data={"admitted": False},
        )

    async def _tool_result(
        self,
        request: ActivityRequest,
        context: ActivityContext,
        call: dict[str, JsonValue],
        result: dict[str, JsonValue],
        *,
        decision_data: dict[str, JsonValue] | None = None,
    ) -> ActivityOutcome:
        content = json.dumps(result, ensure_ascii=False, sort_keys=True)
        body = {
            "kind": "tool",
            "message": {
                "role": "tool",
                "tool_call_id": call["call_id"],
                "name": call["name"],
                "content": content,
            },
        }
        definition = context.run.definition_manifest
        indexed = definition is not None and any(
            item.activity_type == activity_types.CONTEXT_PREPARE for item in definition.handlers
        )
        result_ref = (
            await self._objects.put_context_result(request.activity_id, body, run=context.run)
            if indexed
            else await self._objects.put_result(
                request.activity_id, body, run_id=context.run.run_id
            )
        )
        child_run_id = result.get("child_run_id")
        data = result.get("data")
        if child_run_id is None and isinstance(data, dict):
            child_run_id = data.get("child_run_id")
        return ActivityOutcome.succeeded(
            result_ref=result_ref,
            result_summary=content[:4096],
            decision_data=decision_data,
            public_data={
                "kind": "tool",
                "tool_call_id": call["call_id"],
                "name": call["name"],
                "arguments": call.get("arguments") or {},
                "status": "completed" if result.get("success") is True else "failed",
                "content": content[:16_384],
                **({"child_run_id": child_run_id} if isinstance(child_run_id, str) else {}),
            },
        )


def backfill_for_child_failure(
    failure_code: str | None,
    child_run_id: UUID,
    *,
    status: RunStatus = RunStatus.FAILED,
) -> dict[str, JsonValue]:
    """The parent's tool result for a failed or cancelled child (typed, never a parent failure).

    A child stopped by its token cap exhausted the budget its delegation gave
    it: ``BUDGET_EXHAUSTED`` (P3-07). Other endings keep ``CHILD_RUN_*``.
    """
    if status == RunStatus.FAILED and failure_code == RUN_TOKEN_CAP_EXCEEDED:
        return {
            "success": False,
            "failure_kind": BUDGET_EXHAUSTED,
            "data": {"child_run_id": str(child_run_id)},
        }
    return {
        "success": False,
        "failure_kind": f"CHILD_RUN_{status.value.upper()}",
        "failure_code": failure_code,
        "child_run_id": str(child_run_id),
    }


def _child_cap(delegation: dict[str, JsonValue], parent_cap: int) -> int | None:
    """The child's frozen token cap; ``None`` when the planner's claim is invalid.

    The bound is the parent's effective cap the planner froze
    (``parent_run_token_cap``, validated by the aggregate), never above the
    policy cap. Requests planned before the cap was frozen fall back to the
    fraction of the parent's policy cap.
    """
    frozen_parent = delegation.get("parent_run_token_cap")
    if type(frozen_parent) is int and frozen_parent >= 1:
        parent_cap = min(parent_cap, frozen_parent)
    raw = delegation.get("run_token_cap")
    if raw is None:
        fraction = delegation.get("budget_fraction")
        if isinstance(fraction, bool) or not isinstance(fraction, int | float):
            return None
        raw = child_token_cap(parent_cap, float(fraction)) if 0 < fraction <= 1 else None
    if type(raw) is not int or not 1 <= raw <= parent_cap:
        return None
    return raw


def _reason_code(error: Exception) -> str:
    """A stable upper-case code an admission error carries, else a generic one."""
    text = str(error)
    return text if re.fullmatch(r"[A-Z][A-Z0-9_]{2,63}", text) else "ADMISSION_INVALID"


def _not_sent(call, failure_code: str, reason: str, subject=None) -> ActivityOutcome:
    """The no-send settlement tool.call uses for the same denial (nothing admitted)."""
    return ActivityOutcome(
        status="failed",
        failure_code=failure_code,
        public_data={
            "status": "not_sent",
            "contract_drift": {
                "reason": reason,
                "tool_name": call["name"],
                "subject_digest": subject.digest if subject is not None else None,
            },
        },
    )


def _names(raw: object, *, limit: int | None) -> tuple[str, ...] | None:
    """A JSON list of non-empty strings (``None`` -> empty); anything else is invalid."""
    if raw is None:
        return ()
    if not isinstance(raw, list | tuple) or (limit is not None and len(raw) > limit):
        return None
    if any(not isinstance(item, str) or not item or len(item) > 255 for item in raw):
        return None
    return tuple(dict.fromkeys(raw))


__all__ = [
    "DELEGATION_SUMMARY_MAX_CHARS",
    "ChildRunActivityHandler",
    "ChildRunOutcome",
    "DelegationReader",
    "backfill_for_child_failure",
]
