"""Run-independent, model-visible names for context sources.

Internal source ids embed run ids, Activity ids (uuid5 of the run id and the
retry generation), formal event ids, file ids and stream versions. None of
those may reach a model: a replayed Run (another database, scope or user, or a
later retry generation) must send the same request bytes. A handle is derived
only from logical facts of the Run that owns the source:

- an Activity: a round's call by its declared round and position
  (``tool:1.0``, a renewal ``tool:1.0/renewal:0``; also a declined call that
  was never requested, and a call routed as a child Run), any other by its
  kind and completion ordinal in its generation (``retrieval:0``,
  ``model:2``, ``summary:0``), with ``retry-<k>/`` for an earlier generation;
  a round placeholder is named by its call;
- the current task, the platform instructions, the Run's recorded plan (one
  per manifest: the head version), a loaded skill by its position in the
  Run's frozen skill catalog (``skill:<n>``), a source the delegating
  parent handed over by its position (``delegated:<n>``), a collection message by its
  ordinal in the input, an attachment by its ordinal in the input, a formal
  history question or answer, a checkpoint by its summary Activity;
- provider reasoning by its round; an effect ledger note by the number of
  Activities settled when it was produced; an earlier Run's full ledger by
  its rank among that Run's ledgers in the table;
- for a source of an earlier Run of the same conversation, that Run's turn
  in the conversation (``turn:<n>/``) before the Run-local name.

Handles are presentation only: manifests, permits and validation keep the
internal ids, and read_source resolves a handle through the manifest's own
table, so a handle can never name a source outside that manifest.
"""

import re
from uuid import UUID

from app.application.execution import activity_types
from app.domain.execution.context_models import HANDLE_PATTERN, ContextHandle
from app.domain.execution.run import preview_reapproval_chain

_ALIASES = {
    activity_types.MODEL_CALL: "model",
    activity_types.TOOL_CALL: "tool",
    activity_types.RETRIEVAL_SEARCH: "retrieval",
    activity_types.CONTEXT_COMPACT: "summary",
}
_FIXED = {
    "platform": "platform",
    "input": "task",
    "judge-platform": "judge-platform",
    "judge": "judge",
    "plan": "plan",
}


def _invalid():
    return ValueError("CONTEXT_SOURCE_HANDLE_INVALID")


def _round_call(state, activity_id):
    """``tool:<round>.<position>`` of a call a round declared, or of its renewal.

    Resolved from the round record alone, whatever Activity kind routes the
    call (a tool, a child Run) and whether or not it was ever requested (a
    declined call has only its placeholder). RunState keeps the rounds of its
    current generation only (``RunRetried`` resets them).
    """
    generation = getattr(state, "retry_generation", 0)
    for record in getattr(state, "rounds", ()):
        for position, declared in enumerate(record.call_order):
            name = f"tool:{record.round_index}.{position}"
            if declared == activity_id:
                return name
            renewals = [
                item.replacement_activity_id
                for item in getattr(state, "tool_intent_refreshes", ())
                if item.root_activity_id == declared and item.generation == generation
            ]
            if activity_id in renewals:
                return f"{name}/renewal:{renewals.index(activity_id)}"
            # A send re-approved after a changed preview (decision ⑪):
            # ``<call>/preview:<n>`` (after a renewal ``.../renewal:<i>/preview:<n>``).
            for base, prefix in (
                (declared, name),
                *((item, f"{name}/renewal:{index}") for index, item in enumerate(renewals)),
            ):
                chain = _reapproval_chain(state, base)
                if activity_id in chain[1:]:
                    return f"{prefix}/preview:{chain.index(activity_id)}"
    return None


def _reapproval_chain(state, activity_id):
    if not getattr(state, "approval_supersessions", ()):
        return (activity_id,)
    return preview_reapproval_chain(state, activity_id)


def activity_handle(state, activity_id, generation=None):
    """A round's call by its declared position, else ``<kind>:<n>``.

    ``n`` counts this kind's results in completion order within the
    generation: model turns, retrievals and summaries settle one at a time, so
    the order is the Run's logical order. (Requested Activities are kept sorted
    by id, which derives from the run id, so request order is not available.)
    An Activity of an earlier retry generation, whose rounds RunState no
    longer holds, is prefixed ``retry-<k>/`` with ``k`` generations ago, so
    names stay unique across generations without naming a generation itself.
    """
    if state is None:
        raise _invalid()
    current = getattr(state, "retry_generation", generation or 0)
    if generation is None or generation == current:
        declared = _round_call(state, activity_id)
        if declared is not None:
            return declared
    found = next(
        (
            (kind, gen)
            for identity, kind, gen in state.requested_activities
            if identity == activity_id and (generation is None or gen == generation)
        ),
        None,
    )
    if found is None:
        raise _invalid()
    kind, generation = found
    kinds = {
        identity: value for identity, value, gen in state.requested_activities if gen == generation
    }
    completed = list(
        dict.fromkeys(
            identity
            for identity, gen, *_rest in state.activity_results
            if gen == generation and kinds.get(identity) == kind
        )
    )
    if activity_id not in completed:
        raise _invalid()
    alias = _ALIASES.get(kind, kind.replace(".", "-"))
    name = f"{alias}:{completed.index(activity_id)}"
    return name if generation >= current else f"retry-{current - generation}/{name}"


def _uuid(value):
    try:
        return UUID(value)
    except (ValueError, AttributeError, TypeError) as error:
        raise _invalid() from error


def _ordinal(value):
    if not re.fullmatch(r"[0-9]{1,9}", value or ""):
        raise _invalid()
    return int(value)


def local_handle(state, ref, *, files=()):
    """The handle of ``ref`` within the Run ``state`` describes, without a turn prefix."""
    prefix, _, rest = ref.source_id.partition(":")
    parts = rest.split(":")
    if prefix in _FIXED:
        return _FIXED[prefix]
    if prefix in {"activity", "round", "summary"} and len(parts) == 2:
        return activity_handle(state, _uuid(parts[0]), _ordinal(parts[1]))
    if prefix == "checkpoint" and len(parts) == 2:
        return "checkpoint/" + activity_handle(state, _uuid(parts[1]))
    if prefix == "skill" and len(parts) == 4:
        # A loaded skill by its position in the Run's frozen catalog (P3-11).
        return f"skill:{_ordinal(parts[0])}"
    if prefix == "delegated" and len(parts) == 2:
        # A source the delegating parent handed over, by its position (P3-07).
        return f"delegated:{_ordinal(parts[0])}"
    if prefix == "reasoning" and len(parts) == 2:
        return f"reasoning:{_ordinal(parts[0])}"
    if prefix == "effects-note":
        return f"effects:{getattr(ref, 'local_sequence', 0)}"
    if prefix == "effects":
        return "effects"
    if prefix == "collection" and len(parts) == 2:
        return f"history:{_ordinal(parts[1])}"
    if prefix == "attachment":
        file_id = rest.partition(":")[2]
        if file_id not in files:
            raise _invalid()
        return f"attachment:{list(files).index(file_id)}"
    if prefix == "formal" and ref.kind in {"user", "assistant"}:
        # The turn's formal question and answer; its ``input`` is the ``task``.
        return "question" if ref.kind == "user" else "answer"
    raise _invalid()


class ContextHandles:
    """Handles for one consuming Run; earlier Runs are named by conversation turn.

    Turns are numbered in the order the caller first meets each earlier Run
    while walking the conversation's formal history oldest first, so the same
    conversation yields the same numbers in every Run that reads it.
    """

    def __init__(self, state, *, files=()):
        self.current = state.run_id
        self.states = {state.run_id: state}
        self.files = {state.run_id: tuple(files)}
        self.turns = {}

    def turn(self, run_id):
        if run_id != self.current and run_id not in self.turns:
            self.turns[run_id] = len(self.turns)

    def bind(self, state, *, files=None):
        self.states.setdefault(state.run_id, state)
        if files is not None:
            self.files[state.run_id] = tuple(files)

    def handle(self, ref):
        """``ref``: a source ref, or a formal descriptor (no local sequence)."""
        local = local_handle(self.states.get(ref.run_id), ref, files=self.files.get(ref.run_id, ()))
        if ref.run_id == self.current:
            return local
        self.turn(ref.run_id)
        return f"turn:{self.turns[ref.run_id]}/{local}"

    def table(self, refs):
        """One ``ContextHandle`` per distinct source id; ambiguous names fail closed.

        A Run's full ledgers (``effects:{run}:{version}``) at several formal
        versions are told apart by rank, oldest first: a stream version counts
        that Run's events, which concurrency may interleave differently.
        """
        unique = {}
        for ref in refs:
            unique.setdefault(ref.source_id, ref)
        ledgers = {}
        for ref in unique.values():
            if ref.source_id.startswith("effects:"):
                ledgers.setdefault(ref.run_id, []).append(ref)
        ranks = {
            ref.source_id: rank
            for items in ledgers.values()
            for rank, ref in enumerate(
                sorted(items, key=lambda item: _ordinal(item.source_id.rsplit(":", 1)[-1]))
            )
        }
        by_id = {}
        for source_id, ref in unique.items():
            by_id[source_id] = self.handle(ref)
            if source_id in ranks:
                by_id[source_id] += f":{ranks[source_id]}"
        if len(set(by_id.values())) != len(by_id) or any(
            not re.fullmatch(HANDLE_PATTERN, value) for value in by_id.values()
        ):
            raise ValueError("CONTEXT_SOURCE_IDENTITY_CONFLICT")
        return tuple(
            ContextHandle(source_id=source_id, handle=value)
            for source_id, value in sorted(by_id.items())
        )
