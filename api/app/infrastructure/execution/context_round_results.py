"""Round tool results in declared ``call_order``, one typed result per tool call.

A v3 round's calls complete in any order and some never run (declined by the
reviewer) or end without a result (failed, outcome unknown). The model's next
input still needs exactly one tool result per call of its previous turn, in the
order the turn declared them. Placeholders are derived only from formal Run
state, so the closure validator can recompute them byte for byte.
"""

import json

from app.application.execution import activity_types
from app.application.execution.context_evidence import ActivityContextEvidence
from app.domain.execution.context_models import ContextMessage, ContextSourceRef, context_digest
from app.domain.execution.run import preview_reapproval_chain
from app.infrastructure.execution.context_activity_sources import ContextActivitySources

PLACEHOLDER_PREFIX = "round:"

_DECLINED = "declined_with_feedback"
_DECLINED_DEFAULT = "The reviewer declined this tool call; it was not executed."
_FAILED_MESSAGE = "The tool call failed; no result is available."
_UNKNOWN_MESSAGE = (
    "The external outcome of this tool call is unknown; do not assume it succeeded or failed."
)


def round_record(state, round_index):
    record = next((item for item in state.rounds if item.round_index == round_index), None)
    if record is None:
        raise ValueError("CONTEXT_SOURCE_UNAVAILABLE")
    return record


def _renewed_activity(state, activity_id):
    renewals = [
        item
        for item in state.tool_intent_refreshes
        if item.root_activity_id == activity_id and item.generation == state.retry_generation
    ]
    return renewals[-1].replacement_activity_id if renewals else activity_id


def _reapproval_chain(state, activity_id):
    """The call's sends after changed previews (decision ⑪), ``activity_id`` first."""
    if not getattr(state, "approval_supersessions", ()):
        return (activity_id,)
    return preview_reapproval_chain(state, activity_id)


def effective_activity(state, activity_id):
    """The declared call's current send.

    An intent renewal replaces the declared call with its latest replacement;
    a send whose preview changed is replaced by the re-approved send of the
    same invocation (decision ⑪), whose result the model sees.
    """
    return _reapproval_chain(state, _renewed_activity(state, activity_id))[-1]


def round_tool_activities(state):
    """Every declared call of every round, its renewal and its re-approved sends."""
    values = set()
    for record in state.rounds:
        for activity in record.call_order:
            values.add(activity)
            values.update(_reapproval_chain(state, activity))
            values.update(_reapproval_chain(state, _renewed_activity(state, activity)))
    return frozenset(values)


def previous_round_batch_digest(state, current_round):
    """The batch digest of the round whose results feed ``current_round``'s model turn."""
    if not isinstance(current_round, int) or isinstance(current_round, bool):
        return None
    return next(
        (item.batch_digest for item in state.rounds if item.round_index == current_round - 1),
        None,
    )


def _status(state, activity_id):
    return next(
        (
            status
            for identity, status, generation in state.settled_activities
            if identity == activity_id and generation == state.retry_generation
        ),
        None,
    )


def _failure_code(state, activity_id):
    return next(
        (
            code
            for identity, generation, code in state.activity_failure_codes
            if identity == activity_id and generation == state.retry_generation
        ),
        None,
    )


def _declined_feedback(state, subjects):
    approvals = [
        approval for approval, subject, _ in state.approval_subjects if subject in subjects
    ]
    decisions = {
        approval: (decision, feedback)
        for approval, decision, feedback in state.approval_decisions
        if approval in approvals
    }
    declined = [
        decisions[item][1] for item in approvals if decisions.get(item, ("",))[0] == _DECLINED
    ]
    return declined[-1] if declined else None


def placeholder_body(state, declared, effective):
    """The typed stand-in result for a call that has no tool result, else None."""
    status = _status(state, effective)
    if status == "succeeded":
        return None
    if status in {"failed", "cancelled"}:
        return {
            "success": False,
            "failure_kind": "TOOL_FAILED",
            "failure_code": _failure_code(state, effective) or "TOOL_FAILED",
            "message": _FAILED_MESSAGE,
        }
    if status == "unknown":
        return {
            "success": False,
            "failure_kind": "EXTERNAL_OUTCOME_UNKNOWN",
            "failure_code": _failure_code(state, effective) or "EXTERNAL_OUTCOME_UNKNOWN",
            "message": _UNKNOWN_MESSAGE,
        }
    feedback = _declined_feedback(state, {declared, effective})
    if status is None and feedback is not None:
        return {
            "success": False,
            "failure_kind": "TOOL_DECLINED",
            "message": feedback or _DECLINED_DEFAULT,
        }
    # Not yet terminal: a round's results are only read once the round is done.
    raise ValueError("CONTEXT_SOURCE_UNAVAILABLE")


def _placeholder(state, effective, tool_call_id, body, *, scope_key, epoch):
    message = ContextMessage(
        role="tool",
        tool_call_id=tool_call_id,
        content=json.dumps(body, ensure_ascii=False, sort_keys=True),
    )
    return ActivityContextEvidence(
        ref=ContextSourceRef(
            source_id=f"{PLACEHOLDER_PREFIX}{effective}:{state.retry_generation}",
            scope_key=scope_key,
            run_id=state.run_id,
            kind="tool",
            digest=context_digest([message.model_dump(mode="json")]),
            formal_position=0,
            authorization_epoch=epoch,
        ),
        message=message,
    )


async def _allow():
    return None


async def round_result_sources(
    objects,
    state,
    *,
    round_index: int,
    scope_key: str,
    epoch: str,
    read_limit: int,
    storage=None,
    before_read=None,
) -> tuple[ActivityContextEvidence, ...]:
    """One kind ``tool`` evidence item per declared call, in ``call_order``.

    Items are tool-role evidence, not standalone sources: a tool result is only
    a valid compiler source inside its assistant call's protocol unit, which
    ``protocol_sources`` assembles from these and the originating model turn.
    """
    record = round_record(state, round_index)
    before_read = before_read or _allow
    reader = ContextActivitySources(objects, storage)
    generation = state.retry_generation
    turn = await reader.read(
        state,
        record.originating_activity_id,
        generation,
        scope_key=scope_key,
        epoch=epoch,
        limit=read_limit,
        before_read=before_read,
    )
    if turn.message.role != "assistant":
        raise ValueError("CONTEXT_SOURCE_PROTOCOL_INVALID")
    call_ids = [call["id"] for call in turn.message.tool_calls]
    if len(call_ids) != len(record.call_order):
        raise ValueError("CONTEXT_SOURCE_PROTOCOL_INVALID")
    values = []
    for declared, tool_call_id in zip(record.call_order, call_ids, strict=True):
        effective = effective_activity(state, declared)
        body = placeholder_body(state, declared, effective)
        if body is not None:
            values.append(
                _placeholder(state, effective, tool_call_id, body, scope_key=scope_key, epoch=epoch)
            )
            continue
        kind = next(
            (
                kind
                for identity, kind, gen in state.requested_activities
                if identity == effective and gen == generation
            ),
            None,
        )
        # A delegation (child_run.start) settles as the delegate call's tool message.
        if kind not in {activity_types.TOOL_CALL, activity_types.CHILD_RUN_START}:
            raise ValueError("CONTEXT_SOURCE_KIND_UNSUPPORTED")
        item = await reader.read(
            state,
            effective,
            generation,
            scope_key=scope_key,
            epoch=epoch,
            limit=read_limit,
            before_read=before_read,
        )
        if item.message.tool_call_id != tool_call_id:
            raise ValueError("CONTEXT_SOURCE_PROTOCOL_INVALID")
        values.append(item)
    return tuple(values)


async def placeholder_ref(
    objects, state, source, *, scope_key, epoch, read_limit, storage, before_read
):
    """Recompute a placeholder's ref from formal state; None if it is not one."""
    try:
        _prefix, identity, generation = source.source_id.split(":")
    except ValueError as error:
        raise ValueError("CONTEXT_SOURCE_HANDLE_INVALID") from error
    if generation != str(state.retry_generation):
        raise ValueError("CONTEXT_SOURCE_UNAVAILABLE")
    for record in state.rounds:
        if any(str(effective_activity(state, item)) == identity for item in record.call_order):
            values = await round_result_sources(
                objects,
                state,
                round_index=record.round_index,
                scope_key=scope_key,
                epoch=epoch,
                read_limit=read_limit,
                storage=storage,
                before_read=before_read,
            )
            return next((item.ref for item in values if item.ref == source), None)
    return None


__all__ = [
    "PLACEHOLDER_PREFIX",
    "placeholder_ref",
    "previous_round_batch_digest",
    "round_result_sources",
    "round_tool_activities",
]
