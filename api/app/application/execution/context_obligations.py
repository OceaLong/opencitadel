"""External effect identities and receipts survive compaction deterministically."""

from app.application.execution.context_handles import activity_handle
from app.domain.execution.context_models import (
    ContextMessage,
    ContextSource,
    ContextSourceRef,
    context_digest,
)
from app.domain.execution.serialization import canonical_json_bytes

EFFECT_NOTE_PREFIX = "effects-note:"


def _ledger(state):
    """Every external operation of one Run as formal facts, by logical name.

    Operation, invocation, receipt and Activity ids all derive from the run id
    (and the result ref from the Activity id), and a retry generation is a
    Run's own counter, so the model sees an operation by its Activity's handle
    and its ordinal among that handle's operations, how many generations ago
    it was prepared, and its receipts by count. The connector id is a
    deployment record; the contract digest already binds it.
    """
    facts, seen = {}, {}
    for index, value in enumerate(state.effect_operations):
        spec = value.spec
        try:
            activity = activity_handle(state, spec.activity_id, spec.generation)
        except ValueError:
            # An operation whose Activity neither belongs to a round nor has a
            # result yet is named by its place in the Run's operation list.
            activity = f"operation:{index}"
        ordinal = seen.get(activity, 0)
        seen[activity] = ordinal + 1
        name = f"{activity}#{ordinal}"
        facts[name] = {
            "operation": name,
            "activity": activity,
            "generations_ago": state.retry_generation - spec.generation,
            "provider_identity": spec.provider_identity,
            "provider_locator": {
                key: item for key, item in spec.provider_locator.items() if key != "connector_id"
            },
            "contract_digest": spec.contract_digest,
            "arguments_digest": spec.arguments_digest,
            "target_digest": spec.target_digest,
            "state": value.state,
            "revision": value.revision,
            "receipts": len(value.receipt_ids),
            "result_available": value.result_ref is not None,
            "awaiting_result": value.awaiting_result,
            "abandoned": value.abandoned,
            "integrity_conflict": value.integrity_conflict,
        }
    return facts


def effect_obligations(state, *, scope_key, epoch):
    """An earlier Run's complete ledger at one formal version (a history source)."""
    if not state.effect_operations:
        return None
    ledger = _ledger(state)
    facts = [ledger[key] for key in sorted(ledger)]
    message = ContextMessage(
        role="user",
        content="Formal external operation ledger; cancellation or abandonment does not prove non-application. Reconcile pending/unknown operations before any retry.\n"
        + canonical_json_bytes(facts).decode(),
    )
    digest = context_digest([message.model_dump(mode="json")])
    return ContextSource(
        ref=ContextSourceRef(
            source_id=f"effects:{state.run_id}:{state.stream_version}",
            scope_key=scope_key,
            run_id=state.run_id,
            kind="tool",
            digest=digest,
            formal_position=0,
            authorization_epoch=epoch,
        ),
        messages=(message,),
        messages_digest=digest,
        protected=True,
    )


def effect_note(state, previous, *, scope_key, epoch):
    """The current Run's ledger change at ``state.stream_version``; None if unchanged.

    Append-only: it carries only the operations whose facts differ from the
    ``previous`` note's version (all of them for the first note) and sits after
    every Activity settled at that version, so an earlier note is never rewritten
    and nothing already sent to a model moves.
    """
    before = _ledger(previous) if previous is not None else {}
    ledger = _ledger(state)
    changed = [ledger[key] for key in sorted(ledger) if before.get(key) != ledger[key]]
    if not changed:
        return None
    message = ContextMessage(
        role="user",
        content="Formal external operation ledger update (operations changed since the previous update); cancellation or abandonment does not prove non-application. Reconcile pending/unknown operations before any retry.\n"
        + canonical_json_bytes(changed).decode(),
    )
    digest = context_digest([message.model_dump(mode="json")])
    since = previous.stream_version if previous is not None else 0
    return ContextSource(
        ref=ContextSourceRef(
            source_id=f"{EFFECT_NOTE_PREFIX}{state.run_id}:{state.stream_version}:{since}",
            scope_key=scope_key,
            run_id=state.run_id,
            kind="tool",
            digest=digest,
            formal_position=0,
            local_sequence=len(state.activity_results) + 1,
            authorization_epoch=epoch,
        ),
        messages=(message,),
        messages_digest=digest,
        protected=True,
    )
