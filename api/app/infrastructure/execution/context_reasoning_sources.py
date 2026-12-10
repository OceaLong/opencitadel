"""The previous model turn's provider reasoning as one protected context source.

Thinking blocks (with signatures) and encrypted reasoning items are opaque
provider state. They continue only the immediately following model request of
the same Run, so the source is derived from formal Run state alone and the
closure validator can recompute it byte for byte.
"""

import hashlib
import json

from app.application.execution import activity_types
from app.application.execution.decisions.base import activity_identity, current_attempt
from app.domain.execution.context_index import OriginalContentIndex
from app.domain.execution.context_models import (
    ContextMessage,
    ContextSource,
    ContextSourceRef,
    context_digest,
)
from app.infrastructure.execution.context_activity_sources import ContextActivitySources

REASONING_PREFIX = "reasoning:"


def _model_activity(state, round_index):
    record = next((item for item in state.rounds if item.round_index == round_index), None)
    if record is not None:
        return record.originating_activity_id
    key = f"model:{round_index}"
    return activity_identity(state, key, attempt=current_attempt(state, key))


async def _allow():
    return None


async def _result_body(objects, storage, identity, result_ref, read_limit):
    body = await objects.load_result_bounded(result_ref, limit=read_limit)
    if "_context_index" in body:
        # A large result is indexed by its answer text; reasoning stays only in
        # the digest-checked original object, read within its recorded size.
        index = OriginalContentIndex.model_validate(body["_context_index"])
        if storage is None or index.activity_id != identity:
            raise ValueError("CONTEXT_SOURCE_IDENTITY_CONFLICT")
        original = await storage.get_bounded_bytes(index.original_ref, index.original_bytes)
        if (
            original.truncated
            or len(original.data) != index.original_bytes
            or hashlib.sha256(original.data).hexdigest() != index.original_digest
        ):
            raise ValueError("CONTEXT_SOURCE_INTEGRITY_INVALID")
        body = json.loads(original.data)
    return body if isinstance(body, dict) else {}


async def reasoning_source(
    objects,
    state,
    *,
    round_index: int,
    scope_key: str,
    epoch: str,
    read_limit: int,
    storage=None,
    before_read=None,
) -> ContextSource | None:
    """Round ``round_index``'s reasoning, bound to its model turn; None when it has none."""
    if type(round_index) is not int or round_index < 0:
        return None
    generation = state.retry_generation
    identity = _model_activity(state, round_index)
    if (identity, activity_types.MODEL_CALL, generation) not in state.requested_activities or (
        identity,
        "succeeded",
        generation,
    ) not in state.settled_activities:
        return None
    turn = await ContextActivitySources(objects, storage).read(
        state,
        identity,
        generation,
        scope_key=scope_key,
        epoch=epoch,
        limit=read_limit,
        before_read=before_read or _allow,
    )
    result_ref = next(
        ref
        for activity, gen, ref, _, _ in state.activity_results
        if activity == identity and gen == generation
    )
    body = await _result_body(objects, storage, identity, result_ref, read_limit)
    blocks = body.get("reasoning")
    if not blocks:
        return None
    try:
        message = ContextMessage(role="assistant", content="", reasoning=tuple(blocks))
    except (TypeError, ValueError) as error:
        raise ValueError("CONTEXT_SOURCE_CONTENT_INVALID") from error
    return ContextSource(
        ref=ContextSourceRef(
            source_id=f"{REASONING_PREFIX}{round_index}:{state.run_id}",
            scope_key=scope_key,
            run_id=state.run_id,
            kind="reasoning",
            digest=context_digest([message.model_dump(mode="json")]),
            formal_position=0,
            authorization_epoch=epoch,
            local_sequence=turn.ref.local_sequence,
        ),
        messages=(message,),
        protected=True,
        round_index=round_index,
        original_closure=(turn.ref,),
    )


async def previous_round_reasoning(
    objects, state, *, current_round: int, read_limit: int, storage=None, **kwargs
) -> ContextSource | None:
    """The reasoning a thinking request continuing ``current_round - 1`` must replay.

    A turn without reasoning is normal (adaptive thinking may produce none):
    it is continued without blocks. Only reasoning the model call recorded but
    that the consuming generation can no longer resolve (its turn was lost to
    a retried generation) fails preparation with a typed code instead of an
    unverifiable provider request.
    """
    source = await reasoning_source(
        objects,
        state,
        round_index=current_round - 1,
        read_limit=read_limit,
        storage=storage,
        **kwargs,
    )
    if source is not None:
        return source
    identity = _model_activity(state, current_round - 1)
    for activity, generation, result_ref, _, _ in state.activity_results:
        if activity != identity or generation == state.retry_generation or not result_ref:
            continue
        body = await _result_body(objects, storage, identity, result_ref, read_limit)
        if body.get("reasoning"):
            raise ValueError("CONTEXT_REASONING_MISSING")
    return None


async def reasoning_ref(
    objects, state, source, *, scope_key, epoch, read_limit, storage, before_read
):
    """Recompute a reasoning handle's ref from the owner's formal state."""
    try:
        _prefix, round_index, run_id = source.source_id.split(":")
        if str(int(round_index)) != round_index or run_id != str(state.run_id):
            raise ValueError
    except ValueError as error:
        raise ValueError("CONTEXT_SOURCE_HANDLE_INVALID") from error
    actual = await reasoning_source(
        objects,
        state,
        round_index=int(round_index),
        scope_key=scope_key,
        epoch=epoch,
        read_limit=read_limit,
        storage=storage,
        before_read=before_read,
    )
    return actual.ref if actual is not None else None


__all__ = ["REASONING_PREFIX", "previous_round_reasoning", "reasoning_ref", "reasoning_source"]
