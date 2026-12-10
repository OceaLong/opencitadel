"""Pure derivation of OpenTelemetry GenAI spans from formal kernel events.

The projector feeds each formal event (plus the evolved ``RunState`` and a few
facts it has projected) through :class:`GenAISpanDeriver`; the deriver returns
plain :class:`DerivedSpan` values with deterministic trace/span IDs. No OTel SDK
import and no I/O happen here: exporting is the exporter's job.

Span attributes carry only identities, digests, counts, model/tool names and
reason codes. Prompt, argument and result text never enters an attribute; with
``capture_content="redacted_preview"`` an execute_tool span additionally carries
a sanitized preview bounded to 1 KiB.
"""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from app.application.execution import activity_types
from app.application.execution.content_sanitization import sanitize_content
from app.domain.execution.events import StoredEvent
from app.domain.execution.run import RunState
from app.domain.execution.trace_identity import span_id_for, trace_id_for
from app.domain.models.resource_pin import ResourceUnavailable

AttributeValue = str | int | bool | list[str]
CaptureContent = Literal["none", "redacted_preview"]

PREVIEW_LIMIT_BYTES = 1024

_RUN_TERMINAL = {
    "RunCompleted": "ok",
    "RunFailed": "error",
    "RunCancelled": "error",
}
_ACTIVITY_TERMINAL = {
    "ActivityCompleted": "ok",
    "ActivityFailed": "error",
    "ActivityOutcomeUnknown": "error",
    "ActivityCancelled": "error",
}
_TOOL_ACTIVITY_TYPES = frozenset({activity_types.TOOL_CALL, activity_types.CHILD_RUN_START})
# contract pack -> gen_ai.tool.type; any other pack is an in-process tool.
_PACK_TOOL_TYPES = {"mcp": "mcp", "a2a": "a2a"}
# `code` is reserved for the phase-3 code execution tool, identified by name.
_CODE_TOOL_NAME = "code.execute"


@dataclass(frozen=True)
class DerivedSpan:
    name: str
    trace_id: str
    span_id: str
    parent_span_id: str | None
    start: datetime
    end: datetime
    attributes: dict[str, AttributeValue]
    status: Literal["ok", "error", "unset"]
    links: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class DispatchFact:
    """One physical model call, assembled by the projector from dispatch/settlement rows."""

    call_identity: str
    activity_id: UUID
    activity_type: str
    provider: str
    request_model: str
    response_model: str | None
    usage: dict
    finish_reasons: list[str]
    manifest_digest: str | None
    reserved: bool
    ttft_ms: int | None
    created_at: datetime
    settled_at: datetime
    compaction_ordinal: int | None


class GenAISpanDeriver:
    def __init__(self, *, capture_content: CaptureContent = "none") -> None:
        if capture_content not in ("none", "redacted_preview"):
            raise ValueError(f"unsupported capture_content: {capture_content!r}")
        self._capture_content = capture_content

    def derive(
        self,
        event: StoredEvent,
        state: RunState,
        *,
        root_run_id: UUID,
        activity_started_at: datetime | None = None,
        approval_requested_at: datetime | None = None,
        dispatch: DispatchFact | None = None,
        parent_activity_id: UUID | None = None,
        invocation_id: UUID | None = None,
        tool_pack: str | None = None,
        parent_state: RunState | None = None,
    ) -> list[DerivedSpan]:
        """Return the spans the event closes (zero or one).

        ``activity_started_at`` is the caller-supplied span start: the Run's
        creation time (``tracker.created_at``) for Run terminal events, the
        ``ActivityCallStarted`` time for activity terminal events. Missing
        starts collapse to ``event.occurred_at``. ``parent_activity_id`` (child
        Runs), ``invocation_id`` and ``tool_pack`` (tool activities) are facts
        the projector holds but neither the terminal event nor ``RunState``
        carries; when absent the deriver falls back to what the state proves.
        Callers passing none of the three get ``native`` tool type and, for a
        child Run, a parent of the parent Run's span instead of its activity.
        ``parent_state`` (child Run terminal events) is the parent Run's state:
        when it holds a ``DelegationRecord`` for this child, the child's
        ``invoke_agent`` parents to that delegation's invocation span, the same
        span the delegating ``child_run.start`` execute_tool span uses.
        """
        trace_id = trace_id_for(root_run_id)
        run_span_id = span_id_for("run", str(state.run_id))
        event_type = event.event_type
        if event_type in _RUN_TERMINAL:
            span = self._invoke_agent(
                event,
                state,
                trace_id=trace_id,
                span_id=run_span_id,
                start=activity_started_at,
                parent_activity_id=parent_activity_id,
                parent_state=parent_state,
            )
        elif event_type in _ACTIVITY_TERMINAL:
            span = self._execute_tool(
                event,
                state,
                trace_id=trace_id,
                parent_span_id=run_span_id,
                start=activity_started_at,
                invocation_id=invocation_id,
                tool_pack=tool_pack,
            )
        elif event_type == "ModelUsageRecorded":
            span = self._chat(
                event, trace_id=trace_id, parent_span_id=run_span_id, dispatch=dispatch
            )
        elif event_type in ("ApprovalDecided", "ApprovalExpired"):
            span = self._approval_wait(
                event,
                trace_id=trace_id,
                parent_span_id=run_span_id,
                start=approval_requested_at,
            )
        else:
            span = None
        return [span] if span is not None else []

    def _invoke_agent(
        self,
        event: StoredEvent,
        state: RunState,
        *,
        trace_id: str,
        span_id: str,
        start: datetime | None,
        parent_activity_id: UUID | None,
        parent_state: RunState | None,
    ) -> DerivedSpan:
        family = state.family.value if state.family is not None else "unknown"
        parent_activity_id = parent_activity_id or getattr(state, "parent_activity_id", None)
        delegation = (
            next(
                (item for item in parent_state.delegations if item.child_run_id == state.run_id),
                None,
            )
            if parent_state is not None and parent_state.run_id == state.parent_run_id
            else None
        )
        if state.parent_run_id is None:
            parent_span_id = None
        elif delegation is not None:
            # Same identity _execute_tool gives the delegating child_run.start span.
            parent_span_id = span_id_for("invocation", str(delegation.invocation_id))
        elif parent_activity_id is not None:
            parent_span_id = span_id_for("activity", str(parent_activity_id))
        else:
            # A child Run whose delegating activity is unknown still parents to
            # the parent Run rather than becoming a second root in the trace.
            parent_span_id = span_id_for("run", str(state.parent_run_id))
        attributes: dict[str, AttributeValue] = {
            "gen_ai.operation.name": "invoke_agent",
            "opencitadel.run.id": str(state.run_id),
            "opencitadel.run.parent_id": str(state.parent_run_id) if state.parent_run_id else "",
            "opencitadel.run.purpose": _run_purpose(state),
        }
        pin = state.definition_pin
        if pin is not None:
            attributes["gen_ai.agent.id"] = pin.manifest_digest
            attributes["gen_ai.agent.name"] = f"{pin.family.value}.v{pin.definition_version}"
        else:
            attributes["gen_ai.agent.name"] = family
        if state.source_entity_type == "session" and state.source_entity_id:
            attributes["gen_ai.conversation.id"] = state.source_entity_id
        failure_code = event.public_payload.get("failure_code")
        if event.event_type == "RunFailed" and isinstance(failure_code, str):
            attributes["error.type"] = failure_code
        elif event.event_type == "RunCancelled":
            attributes["error.type"] = "cancelled"
        return DerivedSpan(
            name=f"invoke_agent {family}",
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=parent_span_id,
            start=start or event.occurred_at,
            end=event.occurred_at,
            attributes=attributes,
            status=_RUN_TERMINAL[event.event_type],
            links=(),
        )

    def _execute_tool(
        self,
        event: StoredEvent,
        state: RunState,
        *,
        trace_id: str,
        parent_span_id: str,
        start: datetime | None,
        invocation_id: UUID | None,
        tool_pack: str | None,
    ) -> DerivedSpan | None:
        activity_id = _uuid(event.public_payload.get("activity_id"))
        if activity_id is None:
            return None
        activity_type = next(
            (kind for item, kind, _ in state.requested_activities if item == activity_id),
            None,
        )
        if activity_type not in _TOOL_ACTIVITY_TYPES:
            return None
        effect = next(
            (
                item
                for item in reversed(state.effect_operations)
                if item.spec.activity_id == activity_id
            ),
            None,
        )
        invocation = invocation_id or _uuid(event.public_payload.get("invocation_id"))
        if invocation is None and effect is not None:
            invocation = effect.spec.invocation_id
        if invocation is None:
            invocation = next(
                (
                    item.invocation_id
                    for item in state.delegations
                    if item.activity_id == activity_id
                ),
                None,
            )
        pack = tool_pack or (effect.spec.provider_identity if effect is not None else None)
        public_data = event.public_payload.get("public_data")
        public_data = public_data if isinstance(public_data, dict) else {}
        tool_name = _tool_name(public_data) if activity_type == activity_types.TOOL_CALL else None
        tool_name = tool_name or activity_type
        call_id = str(invocation) if invocation is not None else str(activity_id)
        attributes: dict[str, AttributeValue] = {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": tool_name,
            "gen_ai.tool.call.id": call_id,
            "gen_ai.tool.type": "code"
            if tool_name == _CODE_TOOL_NAME
            else _PACK_TOOL_TYPES.get(pack or "", "native"),
        }
        if effect is not None:
            attributes["opencitadel.effect"] = effect.spec.capability.value
            attributes["opencitadel.effect.state"] = effect.state
        _phase_four_fields(attributes, public_data)
        status = _ACTIVITY_TERMINAL[event.event_type]
        failure_code = event.public_payload.get("failure_code")
        if status == "error" and isinstance(failure_code, str):
            attributes["error.type"] = failure_code
        elif public_data.get("status") == "failed":
            status = "error"
            attributes["error.type"] = "tool_failed"
        if self._capture_content == "redacted_preview":
            preview = _redacted_preview(public_data)
            if preview:
                attributes["opencitadel.content.preview"] = preview
        span_id = (
            span_id_for("invocation", str(invocation))
            if invocation is not None
            else span_id_for("activity", str(activity_id))
        )
        return DerivedSpan(
            name=f"execute_tool {tool_name}",
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=parent_span_id,
            start=start or event.occurred_at,
            end=event.occurred_at,
            attributes=attributes,
            status=status,
            links=(),
        )

    def _chat(
        self,
        event: StoredEvent,
        *,
        trace_id: str,
        parent_span_id: str,
        dispatch: DispatchFact | None,
    ) -> DerivedSpan | None:
        if dispatch is None or event.internal_payload.get("phase") != "settlement":
            return None
        if str(event.internal_payload.get("call_identity")) != str(dispatch.call_identity):
            return None
        attributes: dict[str, AttributeValue] = {
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": dispatch.provider,
            "gen_ai.request.model": dispatch.request_model,
            "gen_ai.response.finish_reasons": [str(item) for item in dispatch.finish_reasons],
            "opencitadel.budget.reserved": bool(dispatch.reserved),
        }
        if dispatch.response_model:
            attributes["gen_ai.response.model"] = dispatch.response_model
        # Unknown usage stays absent (never 0), matching the ledger's unknown semantics.
        for attribute, keys in (
            ("gen_ai.usage.input_tokens", ("input_tokens", "prompt_tokens")),
            ("gen_ai.usage.output_tokens", ("output_tokens", "completion_tokens")),
            ("gen_ai.usage.cache_read_input_tokens", ("cache_read_input_tokens", "cached_tokens")),
        ):
            value = next((dispatch.usage.get(key) for key in keys if key in dispatch.usage), None)
            if type(value) is int and value >= 0:
                attributes[attribute] = value
        if dispatch.manifest_digest:
            attributes["opencitadel.context.manifest_digest"] = dispatch.manifest_digest
        if dispatch.ttft_ms is not None:
            attributes["opencitadel.stream.ttft_ms"] = int(dispatch.ttft_ms)
        if dispatch.activity_type == activity_types.CONTEXT_COMPACT:
            name = "compact"
            if dispatch.compaction_ordinal is not None:
                attributes["opencitadel.compaction.ordinal"] = int(dispatch.compaction_ordinal)
        else:
            name = f"chat {dispatch.request_model}"
        return DerivedSpan(
            name=name,
            trace_id=trace_id,
            span_id=span_id_for("dispatch", str(dispatch.call_identity)),
            parent_span_id=parent_span_id,
            start=dispatch.created_at,
            end=dispatch.settled_at,
            attributes=attributes,
            status="ok",
            links=(),
        )

    def _approval_wait(
        self,
        event: StoredEvent,
        *,
        trace_id: str,
        parent_span_id: str,
        start: datetime | None,
    ) -> DerivedSpan | None:
        approval_id = _uuid(event.public_payload.get("approval_id"))
        if approval_id is None:
            return None
        decision = (
            "expired"
            if event.event_type == "ApprovalExpired"
            else str(event.public_payload.get("decision") or "unknown")
        )
        batch_id = _uuid(event.public_payload.get("batch_id")) or approval_id
        attributes: dict[str, AttributeValue] = {
            # Until phase-3 approval batches land the batch is the approval itself.
            "opencitadel.approval.batch_id": str(batch_id),
            "opencitadel.approval.decision": decision,
        }
        # Unknown request time leaves the wait unknown (absent), never 0.
        if start is not None:
            attributes["opencitadel.approval.wait_ms"] = max(
                0, int((event.occurred_at - start).total_seconds() * 1000)
            )
        else:
            start = event.occurred_at
        _phase_four_fields(attributes, event.public_payload)
        return DerivedSpan(
            name="approval.wait",
            trace_id=trace_id,
            span_id=span_id_for("approval", str(approval_id)),
            parent_span_id=parent_span_id,
            start=start,
            end=event.occurred_at,
            attributes=attributes,
            status="ok" if event.event_type == "ApprovalDecided" else "unset",
            links=(),
        )


def _uuid(value: object) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str) and value:
        try:
            return UUID(value)
        except ValueError:
            return None
    return None


def _tool_name(public_data: dict) -> str | None:
    name = public_data.get("name")
    if isinstance(name, str) and name:
        return name
    drift = public_data.get("contract_drift")
    if isinstance(drift, dict) and isinstance(drift.get("tool_name"), str):
        return drift["tool_name"] or None
    return None


def _run_purpose(state: RunState) -> str:
    """Infer ``opencitadel.run.purpose`` from ``source_entity_type``.

    Inference, not the admitted purpose: that lives in the private run input.
    ``evaluation_judge`` -> evaluation_judge, other ``evaluation_*`` ->
    evaluation_subject, anything else -> production. Replace with the real
    purpose once ``RunState`` exposes it.
    """
    source = state.source_entity_type or ""
    if source == "evaluation_judge":
        return "evaluation_judge"
    if source.startswith("evaluation_"):
        return "evaluation_subject"
    return "production"


def _phase_four_fields(attributes: dict[str, AttributeValue], payload: dict) -> None:
    """Copy phase-4 policy facts only when the payload actually carries them."""
    tier = payload.get("tier")
    decision = payload.get("policy_decision")
    if isinstance(decision, dict):
        tier = tier if isinstance(tier, str) else decision.get("tier")
        decision = decision.get("decision")
    if isinstance(tier, str) and tier:
        attributes["opencitadel.approval.tier"] = tier
    if isinstance(decision, str) and decision:
        attributes["opencitadel.policy.decision"] = decision


def _redacted_preview(public_data: dict) -> str:
    material = {key: public_data[key] for key in ("arguments", "content") if key in public_data}
    if not material:
        return ""
    try:
        cleaned = sanitize_content(material)
    except ResourceUnavailable:
        return ""
    encoded = json.dumps(cleaned, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return encoded.encode()[:PREVIEW_LIMIT_BYTES].decode(errors="ignore")


__all__ = [
    "PREVIEW_LIMIT_BYTES",
    "DerivedSpan",
    "DispatchFact",
    "GenAISpanDeriver",
]
