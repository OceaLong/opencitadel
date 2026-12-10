"""Pure round-batch decisions for Agent v3 Runs.

Each model turn's tool calls are declared once as a round batch
(``DeclareRoundBatch``); calls then run in parallel under the round scheduler's
concurrency rules, approval-gated calls share one approval batch, and the next
model turn starts only after every call of the round is terminal.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from app.application.execution import activity_types
from app.application.execution.decisions.base import (
    activity_failure_code,
    activity_identity,
    activity_result,
    approval_identity,
    command,
    current_attempt,
    fail_for_activity,
    fail_for_activity_v3,
    lifecycle_command,
    request_activity,
    request_approval,
    result_refs,
    settled_status,
)
from app.application.execution.decisions.context import context_enabled, context_gate
from app.application.execution.decisions.tool_intent import (
    PreviewCycle,
    RenewalStep,
    ToolCall,
    approval_gate,
    input_identity,
    invalid_tool_decision,
    parse_tool_call,
    policy_approval_fields,
    preview_cycle,
    preview_gate,
    resolve_renewal,
    tool_call_input_payload,
    tool_call_public_data,
    tool_renewals,
)
from app.application.execution.loaded_skills import (
    PLAN_GATE_PREPARATORY_TOOLS,
    LoadedSkill,
    accumulate,
    request_field,
)
from app.application.execution.round_scheduler import RoundCall, dispatchable, round_complete
from app.application.execution.tool_exposure import PLAN_REQUIRED, plan_required_applies
from app.domain.execution.commands import JsonValue, RegisteredCommand
from app.domain.execution.context import RunExecutionContext
from app.domain.execution.run import RecordPlanVersionPayload, RunState, delegation_identity
from app.domain.execution.run_budget import (
    DELEGATION_BUDGET_INVALID,
    RUN_TOKEN_CAP_EXCEEDED,
    child_token_cap,
    effective_max_rounds,
    effective_run_token_cap,
    validate_budget_fraction,
)
from app.domain.execution.run_plan import plan_id_for
from app.domain.runtime_policy import AgentExecutionPolicy
from app.domain.services.tools.plan_tool import PLAN_WRITE

_ROUTABLE_ACTIVITY_TYPES = frozenset({activity_types.TOOL_CALL, activity_types.CHILD_RUN_START})
_RENEWABLE_FAILURES = frozenset({"TOOL_CONTRACT_CHANGED", "TOOL_AUTHORIZATION_CHANGED"})
# P3-08: the gated round-0 model turn did not call plan_write.
MODEL_PLAN_REQUIRED = "MODEL_PLAN_REQUIRED"
# Plan tools' declared concurrency group (PLAN_KERNEL_STATE): their calls carry plan_base.
PLAN_GROUP = "plan"


@dataclass(frozen=True)
class _RoundCallSpec:
    call: ToolCall
    activity_type: str
    concurrency_group: str
    effect: str
    # The frozen call contract is recovery-safe (native_safe): only then may a
    # transient tool.call failure retry automatically.
    recovery_safe: bool = False


@dataclass(frozen=True)
class _Resolved:
    """One declared call's current scheduling state.

    ``kind``: ``ready`` (``command`` requests it), ``approval`` (``command``
    requests a single approval), ``blocked`` (an approval is pending or was
    refused), ``declined`` (terminal without execution), ``succeeded``,
    ``failed``, ``unknown`` (non-terminal until settled), ``step`` (a
    sequential intent-renewal ``command`` must run first).
    """

    activity_id: UUID
    spec: _RoundCallSpec
    kind: Literal[
        "ready", "approval", "blocked", "declined", "succeeded", "failed", "unknown", "step"
    ]
    command: RegisteredCommand | None = None
    status: str | None = None
    # Logical Activity key; None once the call runs under a renewed intent,
    # whose replacement identity has no attempts (never auto-retried).
    key: str | None = None


@dataclass(frozen=True)
class _Round:
    state: RunState
    model_id: UUID
    round_index: int
    catalog_fingerprint: str | None
    now: datetime
    timeout: int
    input_ref: str | None
    input_digest: str
    outcomes: Mapping[UUID, dict[str, JsonValue]]
    policy: AgentExecutionPolicy
    # The model turn's catalog: the tools a delegated child may inherit.
    catalog_tools: tuple[str, ...] = ()
    # P3-11: skills loaded in earlier rounds (every request of the round carries them).
    loaded_skills: tuple[LoadedSkill, ...] = ()


@dataclass(frozen=True)
class _RoundComplete:
    """Every call of the round is terminal; ``succeeded`` are its settled successes."""

    succeeded: tuple[UUID, ...]


def next_agent_v3_command(
    state: RunState,
    context: RunExecutionContext,
    *,
    outcomes: Mapping[UUID, dict[str, JsonValue]],
    now: datetime,
) -> RegisteredCommand | None:
    handled, lifecycle = lifecycle_command(state, round_batches=True)
    if handled:
        return lifecycle
    policy = context.policy_snapshot.family_policy
    if policy.kind != "agent":
        raise ValueError("Agent decision requires Agent Run policy")
    agent = policy.agent
    timeout = context.policy_snapshot.common.activity.tool_timeout_seconds
    input_ref, input_digest = input_identity(state)

    if agent.retrieval_mode == "always":
        retrieval_key = "retrieval:0"
        retrieval_attempt = current_attempt(state, retrieval_key)
        retrieval_id = activity_identity(state, retrieval_key, attempt=retrieval_attempt)
        retrieval_status = settled_status(state, retrieval_id)
        if retrieval_status is None:
            requested = request_activity(
                state,
                activity_id=retrieval_id,
                activity_type=activity_types.RETRIEVAL_SEARCH,
                now=now,
                timeout_seconds=timeout,
                input_ref=input_ref,
                input_digest=input_digest,
                input_payload={},
            )
            return _sequential(
                state,
                command(
                    state, "RequestActivity", {**requested.payload, "attempt": retrieval_attempt}
                ),
            )
        if retrieval_status != "succeeded":
            return fail_for_activity_v3(
                state, retrieval_status, activity_id=retrieval_id, key=retrieval_key, policy=agent
            )

    final_answer = context_enabled(context.definition_manifest)
    # A delegated child's ``max_rounds`` narrows the frozen policy (P3-07).
    max_iterations = effective_max_rounds(state.semantic_payload, agent.max_iterations)
    # P3-11: skills loaded by earlier rounds' skill_load calls (trusted kernel state).
    loaded: tuple[LoadedSkill, ...] = ()
    for round_index in range(max_iterations + int(final_answer)):
        allow_tools = round_index < max_iterations
        # P3-08: until a plan is recorded, every tool round exposes only
        # plan_write and read-only tools (a failed plan_write retries next round,
        # still restricted; bounded by max_iterations).
        plan_gate = allow_tools and _plan_required(state, agent, max_iterations)
        model_key = f"model:{round_index}"
        model_attempt = current_attempt(state, model_key)
        model_id = activity_identity(state, model_key, attempt=model_attempt)
        model_status = settled_status(state, model_id)
        if model_status is None:
            if model_id in state.active_activity_ids:
                return None
            # P3-07: no new model call (nor its context.prepare) once the Run's
            # settled usage (its delegation tree's included) exceeds the cap.
            # Usage accrues with each call's own settlement, so the overrun is
            # at most the round in flight.
            if not state.active_activity_ids and state.usage_total > effective_run_token_cap(
                state.semantic_payload, agent.run_token_cap
            ):
                return command(
                    state, "FailRun", {"failure_code": RUN_TOKEN_CAP_EXCEEDED, "retryable": False}
                )
            prepared = context_gate(
                state,
                context,
                outcomes=outcomes,
                round_index=round_index,
                allow_tools=allow_tools,
                now=now,
                retry_policy=agent,
                exposure_override=PLAN_REQUIRED if plan_gate else None,
                loaded_skills=loaded,
            )
            if prepared.pending:
                return _sequential(state, prepared.command)
            requested = request_activity(
                state,
                activity_id=model_id,
                activity_type=activity_types.MODEL_CALL,
                now=now,
                timeout_seconds=timeout,
                input_ref=input_ref,
                input_digest=input_digest,
                input_payload={
                    "allow_tools": allow_tools,
                    **(
                        {"context_ref": prepared.result_ref, "context_digest": prepared.digest}
                        if prepared.result_ref
                        else {"history_refs": result_refs(state)}
                    ),
                    "round": round_index,
                    "parallel_tool_calls": agent.parallel_tool_calls,
                    **({"exposure_override": PLAN_REQUIRED} if plan_gate else {}),
                    **request_field(loaded),
                    # P4-07 (Agent v5, external detector): the round's
                    # safety.classify result; model.call freezes its calls with it.
                    **({"safety": dict(prepared.safety)} if prepared.safety else {}),
                },
            )
            return command(
                state, "RequestActivity", {**requested.payload, "attempt": model_attempt}
            )
        if model_status != "succeeded":
            return fail_for_activity_v3(
                state, model_status, activity_id=model_id, key=model_key, policy=agent
            )
        model_result = activity_result(state, model_id, outcomes=outcomes)
        if model_result is None:
            return command(
                state, "FailRun", {"failure_code": "MODEL_RESULT_MISSING", "retryable": False}
            )
        model_ref, _, decision_data = model_result
        calls = decision_data.get("tool_calls", [])
        if not isinstance(calls, list):
            return invalid_tool_decision(state)
        if plan_gate and _skipped_plan(decision_data, calls):
            # Terminal, never a re-ask: the model ignored the round's only task.
            return command(
                state, "FailRun", {"failure_code": MODEL_PLAN_REQUIRED, "retryable": False}
            )
        if not calls:
            return command(state, "CompleteRun", {"result_ref": model_ref})
        if not allow_tools:
            return invalid_tool_decision(state)
        if not final_answer and round_index + 1 >= max_iterations:
            return command(
                state, "FailRun", {"failure_code": "AGENT_ITERATION_LIMIT", "retryable": False}
            )
        if len(calls) > agent.max_tool_calls_per_round:
            return invalid_tool_decision(state)
        specs: list[_RoundCallSpec] = []
        for raw in calls:
            spec = _round_call(raw)
            if spec is None or (
                spec.call.subject is not None
                and spec.call.subject.originating_activity_id != model_id
            ):
                return invalid_tool_decision(state)
            specs.append(spec)
        if len({spec.call.call_id for spec in specs}) != len(specs):
            return invalid_tool_decision(state)
        catalog = decision_data.get("catalog")
        fingerprint = catalog.get("fingerprint") if isinstance(catalog, dict) else None
        catalog_tools = catalog.get("tool_names") if isinstance(catalog, dict) else None
        current = _Round(
            state=state,
            model_id=model_id,
            round_index=round_index,
            catalog_fingerprint=fingerprint if isinstance(fingerprint, str) else None,
            now=now,
            timeout=timeout,
            input_ref=input_ref,
            input_digest=input_digest,
            outcomes=outcomes,
            policy=agent,
            catalog_tools=tuple(
                name for name in (catalog_tools or ()) if isinstance(name, str) and name
            )
            if isinstance(catalog_tools, list | tuple)
            else (),
            loaded_skills=loaded,
        )
        if not any(item.round_index == round_index for item in state.rounds):
            return _declare(current, specs, parallel_limit=agent.parallel_tool_calls)
        decided = _schedule(current, specs, policy=agent)
        if not isinstance(decided, _RoundComplete):
            return decided
        loaded = _loaded_after(current, decided.succeeded)
        # Before the next round's context.prepare: deferred tools this round's
        # tool_search hits exposed join every later round's catalog. Only the
        # newest declared round (the one just finished) is read; earlier rounds
        # were recorded before their successor started.
        if round_index == max(item.round_index for item in state.rounds):
            # Plan versions first (one per pass, in version order), then exposure.
            plan = _plan_version_command(current, decided.succeeded)
            if plan is not None:
                return plan
            exposure = _exposure_command(current, decided.succeeded)
            if exposure is not None:
                return exposure
    return command(state, "FailRun", {"failure_code": "AGENT_ITERATION_LIMIT", "retryable": False})


def plan_agent_v3(
    state: RunState,
    context: RunExecutionContext,
    outcomes: Mapping[UUID, dict[str, JsonValue]],
    now: datetime,
) -> RegisteredCommand | None:
    """Definition-registry adapter (registry planners are called positionally)."""
    return next_agent_v3_command(state, context, outcomes=outcomes, now=now)


def _plan_required(state: RunState, agent: AgentExecutionPolicy, max_rounds: int) -> bool:
    """``policy.agent.plan_required`` gates every tool round while the Run has no recorded plan.

    Plan versions are recorded only between rounds (``_plan_version_command``),
    so the gate a round's model call was requested under is the one it is
    checked under; once a plan exists no round is gated again.

    The estimated rounds are the Run's round limit (``max_iterations``,
    narrowed for a delegated child); the gate applies above
    ``plan_threshold_rounds``. A retried Run keeps its plan and is not gated.
    """
    return plan_required_applies(agent, max_rounds=max_rounds, plan_head=state.plan_head)


def _skipped_plan(decision_data: Mapping[str, JsonValue], calls: list) -> bool:
    """The gated model turn exposed ``plan_write`` but did not call it.

    The turn's own catalog decides: when ``plan_write`` was not exposed (no
    plan store, a replayed or isolated catalog) the requirement cannot be met
    and is not enforced.
    """
    catalog = decision_data.get("catalog")
    names = catalog.get("tool_names") if isinstance(catalog, dict) else None
    if not isinstance(names, list | tuple) or PLAN_WRITE not in names:
        return False
    called = [raw.get("name") if isinstance(raw, dict) else None for raw in calls]
    if not called:
        return True
    if PLAN_WRITE in called:
        return False
    # P3-11: a round that only prepares (loads a skill, pages context, searches
    # tools) is not a skipped plan; the next round stays gated.
    return not all(name in PLAN_GATE_PREPARATORY_TOOLS for name in called)


def _sequential(state: RunState, requested: RegisteredCommand | None):
    """A sequential step already in flight is idle, never a duplicate request."""
    if (
        requested is not None
        and requested.command_type == "RequestActivity"
        and UUID(str(requested.payload["activity_id"])) in state.active_activity_ids
    ):
        return None
    return requested


def _round_call(raw: JsonValue) -> _RoundCallSpec | None:
    call = parse_tool_call(raw)
    if call is None or not isinstance(raw, dict):
        return None
    activity_type = raw.get("activity_type", activity_types.TOOL_CALL)
    group = raw.get("concurrency_group", "none")
    effect = raw.get("effect", "read_only")
    if activity_type not in _ROUTABLE_ACTIVITY_TYPES:
        return None
    if not isinstance(group, str) or not 1 <= len(group) <= 64:
        return None
    if not isinstance(effect, str) or not effect:
        return None
    return _RoundCallSpec(
        call=call,
        activity_type=activity_type,
        concurrency_group=group,
        effect=effect,
        recovery_safe=raw.get("recovery_safe") is True,
    )


def _single_approval(call: ToolCall) -> bool:
    # Clarification cards (choices / feedback into the call) are never batched.
    return bool(call.approval_choices) or call.approval_feedback_param is not None


def _tool_request(
    current: _Round,
    spec: _RoundCallSpec,
    *,
    activity_id: UUID,
    attempt: int,
    arguments: dict[str, JsonValue],
    subject,
    approval_feedback: str = "",
    preview_denied: bool = False,
    siblings: int = 0,
    sibling_fractions: tuple[float, ...] = (),
    plan_base: dict[str, JsonValue] | None = None,
) -> RegisteredCommand:
    call = spec.call
    input_payload = tool_call_input_payload(
        round_index=current.round_index,
        call=call,
        arguments=arguments,
        catalog_fingerprint=current.catalog_fingerprint,
        approval_feedback=approval_feedback,
        subject=subject,
        preview_denied=preview_denied,
    )
    # P3-11: the round's loaded skills narrow the catalog this call runs against.
    input_payload.update(request_field(current.loaded_skills))
    if spec.concurrency_group == PLAN_GROUP:
        # P3-08: the version this plan call must build on -- the recorded head
        # plus succeeded plan calls earlier in the round (by the declared
        # group, never the tool's name).
        input_payload["plan_base"] = plan_base
    if spec.activity_type == activity_types.CHILD_RUN_START:
        # Routed by the declared activity_type, never by the tool's name.
        input_payload["delegation"] = _delegation_payload(
            current.state,
            activity_id=activity_id,
            invocation_id=subject.invocation_id if subject else None,
            arguments=arguments,
            catalog_tools=current.catalog_tools,
            policy=current.policy,
            siblings=siblings,
            sibling_fractions=sibling_fractions,
        )
    requested = request_activity(
        current.state,
        activity_id=activity_id,
        parent_activity_id=current.model_id,
        invocation_id=subject.invocation_id if subject else None,
        subject_digest=subject.digest if subject else None,
        activity_type=spec.activity_type,
        now=current.now,
        timeout_seconds=current.timeout,
        input_ref=current.input_ref,
        input_digest=current.input_digest,
        input_payload=input_payload,
        public_data=tool_call_public_data(call, arguments),
    )
    return command(
        current.state,
        "RequestActivity",
        {
            **requested.payload,
            "attempt": attempt,
            "round_index": current.round_index,
            "concurrency_group": spec.concurrency_group,
        },
    )


def _delegation_payload(
    state: RunState,
    *,
    activity_id: UUID,
    invocation_id: UUID | None,
    arguments: Mapping[str, JsonValue],
    catalog_tools: tuple[str, ...],
    policy: AgentExecutionPolicy,
    siblings: int,
    sibling_fractions: tuple[float, ...] = (),
) -> dict[str, JsonValue]:
    """The ``delegation`` block of a ``child_run.start`` request (P3-07).

    Identities are deterministic so the aggregate can re-derive them;
    ``active_children`` counts the Run's still-started delegations plus the
    ``siblings`` declared before this call in the same dispatch, which the
    child-Run activity checks against ``max_fanout``.

    Budget: the fraction (argument, else the policy default) must lie in
    (0, 1] and, with the fractions of the Run's started and completed
    delegations and of earlier siblings, sum to at most 1; otherwise the block
    carries ``budget_error`` (no ``DelegationStarted``; the activity answers
    ``DELEGATION_BUDGET_INVALID``). The child's ``run_token_cap`` is that
    fraction of the parent's remaining tokens (effective cap minus
    ``usage_total``: own settled usage plus settled children's trees).
    """
    invocation = invocation_id or activity_id
    delegation_id = delegation_identity(state.run_id, state.retry_generation, invocation)
    raw_depth = state.semantic_payload.get("delegation_depth")
    depth = raw_depth if isinstance(raw_depth, int) and not isinstance(raw_depth, bool) else 0
    others = [item for item in state.delegations if item.delegation_id != delegation_id]
    # An unknown delegation's child may still run: it stays active and its
    # fraction stays reserved. Failed (incl. refused) delegations release theirs.
    active = sum(1 for item in others if item.status in {"started", "unknown"})
    committed = [item.budget_fraction for item in others if item.status != "failed"]
    fraction = validate_budget_fraction(
        arguments.get("budget_fraction"),
        (*committed, *sibling_fractions),
        default=policy.delegation.default_budget_fraction,
    )
    budget: dict[str, JsonValue]
    if isinstance(fraction, str):
        budget = {"budget_fraction": None, "budget_error": fraction}
    else:
        parent_cap = effective_run_token_cap(state.semantic_payload, policy.run_token_cap)
        cap = child_token_cap(parent_cap, fraction, state.usage_total)
        budget = (
            {
                "budget_fraction": fraction,
                "run_token_cap": cap,
                # The child's bounds are this Run's effective ones (M2).
                "parent_run_token_cap": parent_cap,
                "parent_max_rounds": effective_max_rounds(
                    state.semantic_payload, policy.max_iterations
                ),
            }
            if cap > 0
            else {"budget_fraction": None, "budget_error": DELEGATION_BUDGET_INVALID}
        )
    return {
        "delegation_id": str(delegation_id),
        "invocation_id": str(invocation),
        "depth": depth + 1,
        **budget,
        "active_children": active + siblings,
        "parent_tools": list(catalog_tools),
    }


def _preview(current: _Round, call: ToolCall, cycle: PreviewCycle | None = None):
    return preview_gate(
        current.state,
        call,
        outcomes=current.outcomes,
        now=current.now,
        timeout_seconds=current.timeout,
        input_ref=current.input_ref,
        input_digest=current.input_digest,
        parent_activity_id=current.model_id,
        cycle=cycle,
    )


def _declare(current: _Round, specs: list[_RoundCallSpec], *, parallel_limit: int):
    state = current.state
    # Every batched approval call is previewed (one at a time, as a sequential
    # step) before the round is declared, so each item binds its own preview.
    previews = {}
    for index, spec in enumerate(specs):
        if spec.call.requires_approval and not _single_approval(spec.call):
            gate = _preview(current, spec.call)
            if gate.request is not None:
                return _sequential(state, gate.request)
            previews[index] = gate
    requests: list[tuple[_RoundCallSpec, RegisteredCommand]] = []
    approvals: list[dict[str, JsonValue]] = []
    round_calls: list[RoundCall] = []
    delegations = 0
    fractions: tuple[float, ...] = ()
    for index, spec in enumerate(specs):
        call = spec.call
        preview = previews.get(index)
        denied = preview is not None and preview.denied
        if denied:
            # PREVIEW_REQUIRED: runs now as a no-send denial, never approved.
            spec = replace(spec, call=replace(call, requires_approval=False))
            call = spec.call
        subject = preview.subject if preview is not None and not denied else call.subject
        key = f"tool:{current.round_index}:{index}:{call.call_id}"
        attempt = current_attempt(state, key)
        tool_id = activity_identity(state, key, attempt=attempt)
        requests.append(
            (
                spec,
                _tool_request(
                    current,
                    spec,
                    activity_id=tool_id,
                    attempt=attempt,
                    arguments=dict(call.arguments),
                    subject=subject,
                    preview_denied=denied,
                    siblings=delegations,
                    sibling_fractions=fractions,
                    plan_base=_recorded_base(state),
                ),
            )
        )
        if spec.activity_type == activity_types.CHILD_RUN_START:
            delegations += 1
            claimed = requests[-1][1].payload["input_payload"]["delegation"]["budget_fraction"]
            if isinstance(claimed, float):
                fractions = (*fractions, claimed)
        round_calls.append(
            RoundCall(
                activity_id=tool_id,
                invocation_id=call.subject.invocation_id if call.subject else None,
                tool_name=call.name,
                concurrency_group=spec.concurrency_group,
                effect=spec.effect,
                requires_approval=call.requires_approval,
            )
        )
        if call.requires_approval and not _single_approval(call):
            requested = request_approval(
                state,
                activity_id=tool_id,
                approval_id=approval_identity(state, key),
                approval_kind=call.approval_kind,
                risk_summary=call.risk_summary,
                subject_label=call.name,
                subject=subject,
                public_preview=dict(call.arguments) if subject else None,
                **policy_approval_fields(call),
                **((preview.approval_fields or {}) if preview is not None else {}),
            )
            if requested.command_type != "RequestApproval":
                return requested
            approvals.append(requested.payload)
    now_ids = {
        item.activity_id
        for item in dispatchable(
            round_calls,
            active=frozenset(state.active_activity_ids),
            terminal=frozenset(),
            approved=frozenset(),
            parallel_limit=parallel_limit,
        )
    }
    payload: dict[str, JsonValue] = {
        "round_index": current.round_index,
        "originating_activity_id": str(current.model_id),
        "calls": [
            {
                **requested.payload,
                "requires_approval": spec.call.requires_approval,
                "dispatch_now": UUID(str(requested.payload["activity_id"])) in now_ids,
            }
            for spec, requested in requests
        ],
        "approvals": approvals,
    }
    if approvals:
        payload["batch_id"] = str(
            uuid5(
                NAMESPACE_URL,
                f"opencitadel:{state.run_id}:approval-batch:"
                f"{state.retry_generation}:{current.round_index}",
            )
        )
    return command(state, "DeclareRoundBatch", payload)


def _schedule(
    current: _Round,
    specs: list[_RoundCallSpec],
    *,
    policy: AgentExecutionPolicy,
):
    state = current.state
    parallel_limit = policy.parallel_tool_calls
    active = frozenset(state.active_activity_ids)
    resolved: list[_Resolved] = []
    plan_base = _recorded_base(state)
    for index, spec in enumerate(specs):
        item = _resolve(current, index, spec, plan_base=plan_base)
        resolved.append(item)
        if item.kind == "succeeded" and spec.concurrency_group == PLAN_GROUP:
            plan_base = _next_base(current, plan_base, item.activity_id)
    # A call whose contract or authorization changed waits for its intent
    # renewal alone; the round's other calls keep being scheduled.
    renewable = [
        item
        for item in resolved
        if item.kind == "failed"
        and activity_failure_code(state, item.activity_id) in _RENEWABLE_FAILURES
    ]
    for item in resolved:
        if item.kind == "failed" and item not in renewable:
            settled = _fail_call(state, item, policy)
            # An attempt retry runs alongside the in-flight calls; anything
            # else drains the round's in-flight calls before failing the Run.
            if settled is not None and settled.command_type == "RetryActivity":
                return settled
            if active:
                return None
            return settled
    # Known gap: a renewal-prepare step is issued outside the scheduler's serial barrier.
    for item in resolved:
        if item.kind != "step" or item.command is None:
            continue
        if item.command.command_type == "RequestActivity":
            if UUID(str(item.command.payload["activity_id"])) not in active:
                return item.command
        elif not active:
            return item.command
    round_calls = [
        RoundCall(
            activity_id=item.activity_id,
            invocation_id=None,
            tool_name=item.spec.call.name,
            concurrency_group=item.spec.concurrency_group,
            effect=item.spec.effect,
            # Anything not ready to request is gated for the scheduler.
            requires_approval=item.kind != "ready",
        )
        for item in resolved
    ]
    terminal = frozenset(
        item.activity_id for item in resolved if item.kind in {"succeeded", "declined"}
    )
    if round_complete(round_calls, terminal):
        return _RoundComplete(
            succeeded=tuple(item.activity_id for item in resolved if item.kind == "succeeded")
        )
    ready = {item.activity_id: item.command for item in resolved if item.kind == "ready"}
    for call in dispatchable(
        round_calls,
        active=active,
        terminal=terminal,
        approved=frozenset(),
        parallel_limit=parallel_limit,
    ):
        return ready[call.activity_id]
    if active:
        return None
    for item in resolved:
        if item.kind == "approval":
            return item.command
    if renewable:
        # Nothing else can run now: park for the renewal (WaitRun contract/
        # authorization changed) before an approval wait.
        first = renewable[0]
        return fail_for_activity(
            state,
            first.status or "failed",
            activity_id=first.activity_id,
            max_retries=0,
        )
    if state.pending_approvals:
        return command(state, "WaitRun", {"reason": "approval"})
    return None


def _exposure_command(current: _Round, succeeded: tuple[UUID, ...]) -> RegisteredCommand | None:
    """``RecordToolExposure`` for the round's newly hit deferred tools, if any.

    Reads the trusted ``kernel_state`` the catalog adapter attaches to a tool
    result (never a tool name); names already exposed are skipped.
    """
    state = current.state
    known = set(state.exposed_deferred_tools)
    added: set[str] = set()
    for activity_id in succeeded:
        settled = activity_result(state, activity_id, outcomes=current.outcomes)
        kernel_state = settled[2].get("kernel_state") if settled is not None else None
        names = (
            kernel_state.get("exposed_deferred_tools") if isinstance(kernel_state, dict) else None
        )
        if not isinstance(names, list | tuple):
            continue
        added.update(
            name
            for name in names
            if isinstance(name, str) and 0 < len(name) <= 255 and name not in known
        )
    if not added:
        return None
    return command(
        state,
        "RecordToolExposure",
        {"round_index": current.round_index, "tool_names": sorted(added)[:128]},
    )


def _loaded_after(current: _Round, succeeded: tuple[UUID, ...]) -> tuple[LoadedSkill, ...]:
    """The loaded skills after a finished round: its succeeded ``skill_load`` calls added.

    Reads the trusted ``kernel_state.skill_loaded`` the catalog adapter
    attaches (never a tool name), in round order; a skill keeps its first load.
    """
    loaded = current.loaded_skills
    for activity_id in succeeded:
        settled = activity_result(current.state, activity_id, outcomes=current.outcomes)
        loaded = accumulate(loaded, settled[2].get("kernel_state") if settled else None)
    return loaded


def _plan_version(current: _Round, activity_id: UUID) -> RecordPlanVersionPayload | None:
    """A succeeded plan call's stored version, from its trusted kernel state."""
    settled = activity_result(current.state, activity_id, outcomes=current.outcomes)
    kernel_state = settled[2].get("kernel_state") if settled is not None else None
    raw = kernel_state.get("plan_head") if isinstance(kernel_state, dict) else None
    if not isinstance(raw, dict):
        return None
    try:
        produced = RecordPlanVersionPayload.model_validate({**raw, "activity_id": str(activity_id)})
    except ValueError:
        return None
    return produced if produced.plan_id == plan_id_for(current.state.run_id) else None


def _recorded_base(state: RunState) -> dict[str, JsonValue] | None:
    head = state.plan_head
    return {"version": head.version, "digest": head.digest} if head is not None else None


def _next_base(
    current: _Round, base: dict[str, JsonValue] | None, activity_id: UUID
) -> dict[str, JsonValue] | None:
    """``base`` advanced past a succeeded call's version when it follows ``base``."""
    produced = _plan_version(current, activity_id)
    expected = int(base["version"]) + 1 if base is not None else 1
    if produced is None or produced.version != expected:
        return base
    return {"version": produced.version, "digest": produced.digest}


def _plan_version_command(current: _Round, succeeded: tuple[UUID, ...]) -> RegisteredCommand | None:
    """``RecordPlanVersion`` for the next version a round's plan call stored, if any.

    Invariant (source validation and the plan_required gate rely on it): a
    version is recorded only between rounds of a RUNNING Run -- after every
    call of the newest round is terminal and before the next round's
    ``context.prepare`` is requested (the caller returns this command first);
    the aggregate refuses ``RecordPlanVersion`` outside RUNNING. So
    ``plan_head`` never changes between a round's prepare and its model call,
    and a completed Run's head is the version its final model turn saw.

    Reads the trusted ``kernel_state.plan_head`` the catalog adapter attaches
    (never a tool name). One version per pass: the one following the recorded
    head, first by round position. A version built on one that was never
    recorded (an earlier failed plan call) cannot follow the head and is
    skipped; the next round's plan calls build on the recorded head again.
    """
    state = current.state
    head = state.plan_head
    expected = head.version + 1 if head is not None else 1
    for activity_id in succeeded:
        produced = _plan_version(current, activity_id)
        if produced is None or produced.version != expected:
            continue
        return command(state, "RecordPlanVersion", produced.model_dump(mode="json"))
    return None


def _fail_call(state: RunState, item: _Resolved, policy: AgentExecutionPolicy):
    status = item.status or "failed"
    return fail_for_activity_v3(
        state, status, activity_id=item.activity_id, key=item.key, policy=policy, call=item.spec
    )


def _resolve(
    current: _Round,
    index: int,
    spec: _RoundCallSpec,
    *,
    plan_base: dict[str, JsonValue] | None = None,
) -> _Resolved:
    state = current.state
    call = spec.call
    tool_key = f"tool:{current.round_index}:{index}:{call.call_id}"
    attempt = current_attempt(state, tool_key)
    tool_id = activity_identity(state, tool_key, attempt=attempt)
    key: str | None = tool_key
    renewals = tool_renewals(state, tool_id)
    if renewals:
        renewed = resolve_renewal(
            state,
            call,
            tool_key,
            renewals,
            outcomes=current.outcomes,
            now=current.now,
            timeout_seconds=current.timeout,
            input_ref=current.input_ref,
            input_digest=current.input_digest,
        )
        if isinstance(renewed, RenewalStep):
            return _Resolved(renewed.activity_id, spec, "step", command=renewed.command)
        call, tool_id, tool_key = renewed.call, renewed.activity_id, renewed.tool_key
        spec = replace(spec, call=call)
        attempt, key = 0, None
    # P4 decision ⑪: a send that found a changed preview runs again only under
    # the next preview cycle's re-approval (its own key, attempts and identity).
    cycle = preview_cycle(
        state,
        tool_key=tool_key,
        activity_id=tool_id,
        attempt=attempt,
        with_attempts=key is not None,
    )
    if cycle.cycle:
        tool_key, tool_id, attempt = cycle.tool_key, cycle.activity_id, cycle.attempt
        key = tool_key if key is not None else None
    status = settled_status(state, tool_id)
    if status == "succeeded":
        return _Resolved(tool_id, spec, "succeeded", status=status)
    if status == "unknown":
        return _Resolved(tool_id, spec, "unknown", status=status)
    if status is not None:
        return _Resolved(tool_id, spec, "failed", status=status, key=key)
    gate = approval_gate(
        state,
        call,
        tool_key=tool_key,
        activity_id=tool_id,
        stop_on_refusal=True,
        preview=_preview(current, call, cycle),
    )
    if gate.request is not None:
        if gate.approval_id is not None and state.pending_approval(gate.approval_id):
            return _Resolved(tool_id, spec, "blocked")
        if gate.request.command_type == "RequestActivity" and UUID(
            str(gate.request.payload["activity_id"])
        ) in frozenset(state.active_activity_ids):
            # Its tool.preview is in flight.
            return _Resolved(tool_id, spec, "blocked")
        return _Resolved(tool_id, spec, "approval", command=gate.request)
    if gate.verdict == "declined_with_feedback":
        return _Resolved(tool_id, spec, "declined")
    if gate.verdict not in {None, "approved"}:
        # Rejected/expired: the aggregate ends the Run; never execute the call.
        return _Resolved(tool_id, spec, "blocked")
    return _Resolved(
        tool_id,
        spec,
        "ready",
        command=_tool_request(
            current,
            spec,
            activity_id=tool_id,
            attempt=attempt,
            arguments=gate.arguments,
            subject=gate.subject,
            approval_feedback=gate.approval_feedback,
            preview_denied=gate.preview_denied,
            plan_base=plan_base,
        ),
    )


__all__ = ["next_agent_v3_command", "plan_agent_v3"]
