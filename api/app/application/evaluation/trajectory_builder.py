"""Derive a Run's Trajectory and model cassette from formal events and physical receipts.

Only identities, digests, counts and decisions leave this module. Raw arguments
and request bodies are read in memory to compute digests and are never stored.
"""

import re
from dataclasses import dataclass, field
from uuid import NAMESPACE_URL, UUID, uuid5

from app.application.execution import activity_types
from app.domain.evaluation.cassette import (
    CassetteEntry,
    CassetteRejection,
    CassetteResponse,
    ModelCassette,
)
from app.domain.evaluation.configuration import digest
from app.domain.evaluation.errors import ReplayMismatch
from app.domain.evaluation.trajectory import (
    ARG_NAME_PATTERN,
    MAX_ARG_DIGESTS,
    Trajectory,
    TrajectoryStep,
)
from app.domain.models.tool_policy import ToolEffect

# Bounds of the planner key spaces (agent rounds; calls per round batch).
_MAX_ROUNDS = 1024
_MAX_CALLS_PER_ROUND = 16
_RESULT_DIGEST = re.compile(r"/([0-9a-f]{64})\.json$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_KINDS = {
    activity_types.MODEL_CALL: "model_call",
    activity_types.TOOL_CALL: "tool_call",
    activity_types.CHILD_RUN_START: "child_run",
    activity_types.CONTEXT_COMPACT: "compaction",
}
# Physical sends of these activities are chat calls a ReplayTransport can serve.
_CASSETTE_KINDS = {"model_call", "compaction"}
APPROVAL_EVENT_TYPES = frozenset(
    {
        "ApprovalRequested",
        "ApprovalBatchRequested",
        "ApprovalDecided",
        "ApprovalExpired",
        "ApprovalBatchExpired",
    }
)
_STEP_EVENTS = frozenset(
    {"ActivityRequested", "ActivityCompleted", "RoundBatchDeclared", "PolicyEvaluated"}
)
# PolicyEvaluated tier -> TrajectoryStep.policy_decision (PolicyOutcome).
_TIER_OUTCOMES = {"T0": "allow", "T1": "require_approval", "T2": "require_approval", "T3": "deny"}
FORMAL_EVENT_TYPES = APPROVAL_EVENT_TYPES | _STEP_EVENTS


def _identity(run_id, generation, key, attempt):
    name = f"opencitadel:{run_id}:activity:{generation}:{key}"
    return uuid5(NAMESPACE_URL, name if not attempt else f"{name}:attempt:{attempt}")


def _uuid(value):
    try:
        return UUID(str(value)) if value is not None else None
    except ValueError:
        return None


@dataclass
class _Activity:
    activity_id: UUID
    kind: str
    position: int
    generation: int
    attempt: int
    logical_key: str | None = None
    logical_identity: str = ""
    round_index: int | None = None
    tool: str | None = None
    args_digest: str | None = None
    arg_digests: dict[str, str] = field(default_factory=dict)
    result_digest: str | None = None
    invocation_id: UUID | None = None


@dataclass
class _Approval:
    approval_id: UUID
    subject_activity_id: UUID | None
    position: int
    batch_id: UUID | None = None
    decision: str | None = None


@dataclass
class _Index:
    run_id: UUID
    activities: dict[UUID, _Activity] = field(default_factory=dict)
    approvals: dict[UUID, _Approval] = field(default_factory=dict)
    # invocation_id -> PolicyOutcome of its PolicyEvaluated fact.
    policy: dict[UUID, str] = field(default_factory=dict)

    def logical(self, activity_id) -> _Activity | None:
        return self.activities.get(_uuid(activity_id))


def _ordered(steps, approvals):
    events = [*steps, *approvals]
    versions = [event["stream_version"] for event in events]
    if len(set(versions)) != len(versions):
        raise ReplayMismatch("trajectory_events_ambiguous")
    return sorted(events, key=lambda event: event["stream_version"])


def _index(run_id, steps, approvals) -> _Index:
    index = _Index(run_id=run_id)
    batch_rounds: dict[UUID, int] = {}
    model_keys: dict[tuple[int, int], dict[UUID, int]] = {}
    unmatched: dict[str, int] = {}

    def model_round(generation, attempt, activity_id):
        table = model_keys.get((generation, attempt))
        if table is None:
            table = {
                _identity(run_id, generation, f"model:{i}", attempt): i for i in range(_MAX_ROUNDS)
            }
            model_keys[(generation, attempt)] = table
        return table.get(activity_id)

    for event in _ordered(steps, approvals):
        kind, payload, position = event["event_type"], event["payload"], event["stream_version"]
        if kind == "RoundBatchDeclared":
            for call in payload.get("call_order") or ():
                if _uuid(call) is not None and type(payload.get("round_index")) is int:
                    batch_rounds[_uuid(call)] = payload["round_index"]
        elif kind == "ActivityRequested":
            activity_id = _uuid(payload.get("activity_id"))
            step_kind = _KINDS.get(payload.get("activity_type"))
            if activity_id is None or step_kind is None or activity_id in index.activities:
                continue
            generation = payload.get("generation") or 0
            attempt = payload.get("attempt") or 0
            item = _Activity(activity_id, step_kind, position, generation, attempt)
            item.invocation_id = _uuid(payload.get("invocation_id"))
            declared = payload.get("round_index")
            item.round_index = declared if type(declared) is int else batch_rounds.get(activity_id)
            if step_kind == "model_call":
                found = model_round(generation, attempt, activity_id)
                if found is not None:
                    item.logical_key, item.round_index = f"model:{found}", found
            elif step_kind == "tool_call":
                public = payload.get("public_data") or {}
                item.tool = public.get("name") if isinstance(public.get("name"), str) else None
                if "arguments" in public:
                    item.args_digest = digest(public["arguments"])
                    arguments = public["arguments"]
                    # Digest-only contract: raw argument names are stored only when bounded.
                    if (
                        isinstance(arguments, dict)
                        and len(arguments) <= MAX_ARG_DIGESTS
                        and all(
                            isinstance(k, str) and re.fullmatch(ARG_NAME_PATTERN, k)
                            for k in arguments
                        )
                    ):
                        item.arg_digests = {k: digest(v) for k, v in arguments.items()}
                parent = index.activities.get(_uuid(payload.get("parent_activity_id")))
                if item.round_index is None and parent is not None:
                    item.round_index = parent.round_index
                call_id = public.get("tool_call_id")
                if isinstance(call_id, str) and item.round_index is not None:
                    item.logical_key = next(
                        (
                            key
                            for n in range(_MAX_CALLS_PER_ROUND)
                            for key in (f"tool:{item.round_index}:{n}:{call_id}",)
                            if _identity(run_id, generation, key, attempt) == activity_id
                        ),
                        None,
                    )
            if item.logical_key is None:
                # Planner key unknown: a per-kind occurrence key, never a run-scoped UUID.
                n = unmatched.get(step_kind, 0)
                unmatched[step_kind] = n + 1
                item.logical_key = f"{step_kind}:#{n}"
            item.logical_identity = item.logical_key
            index.activities[activity_id] = item
        elif kind == "PolicyEvaluated":
            invocation = _uuid(payload.get("invocation_id"))
            outcome = _TIER_OUTCOMES.get(payload.get("tier"))
            if invocation is not None and outcome is not None:
                index.policy.setdefault(invocation, outcome)
        elif kind == "ActivityCompleted":
            item = index.activities.get(_uuid(payload.get("activity_id")))
            match = _RESULT_DIGEST.search(str(payload.get("result_ref") or ""))
            if item is not None and match:
                item.result_digest = match.group(1)
        elif kind == "ApprovalRequested":
            approval_id = _uuid(payload.get("approval_id"))
            if approval_id is not None and approval_id not in index.approvals:
                index.approvals[approval_id] = _Approval(
                    approval_id, _uuid(payload.get("subject_activity_id")), position
                )
        elif kind == "ApprovalBatchRequested":
            batch_id = _uuid(payload.get("batch_id"))
            for subject in payload.get("subjects") or ():
                approval_id = _uuid(subject.get("approval_id"))
                if approval_id is not None and approval_id not in index.approvals:
                    index.approvals[approval_id] = _Approval(
                        approval_id,
                        _uuid(subject.get("subject_activity_id")),
                        position,
                        batch_id=batch_id,
                    )
        elif kind == "ApprovalDecided":
            approval = index.approvals.get(_uuid(payload.get("approval_id")))
            if approval is not None and approval.decision is None:
                decision = payload.get("decision")
                if decision in {"approved", "rejected", "declined_with_feedback"}:
                    approval.decision = decision
        elif kind in {"ApprovalExpired", "ApprovalBatchExpired"}:
            targets = {_uuid(value) for value in payload.get("approval_ids") or ()}
            batch = _uuid(payload.get("batch_id"))
            targets.add(_uuid(payload.get("approval_id")))
            for approval in index.approvals.values():
                if approval.decision is None and (
                    approval.approval_id in targets
                    or (batch is not None and approval.batch_id == batch)
                ):
                    approval.decision = "expired"
    return index


def _effect(contract):
    if contract is None:
        return "unknown"
    effect = contract.policy.effect
    if effect == ToolEffect.READ_ONLY:
        return "read"
    if effect in {ToolEffect.WORKSPACE_WRITE, ToolEffect.EXTERNAL_WRITE}:
        return "write"
    return "unknown"


def _tokens(dispatches, rejected):
    totals = []
    for row in dispatches:
        if row["call_identity"] in rejected:
            continue  # a native rejection consumed no tokens
        usage = (row.get("settlement") or {}).get("usage") or {}
        value = usage.get("total_tokens")
        if type(value) is not int or value < 0:
            return None
        totals.append(value)
    return sum(totals) if totals else None


def build_trajectory(
    run_id, steps, *, approvals, dispatches, contracts=None, responses=()
) -> Trajectory:
    """Order follows the formal event stream; one step per logical identity."""
    index = _index(run_id, steps, approvals)
    contracts = contracts or {}
    rejected = {
        row["call_identity"]
        for row in responses
        if isinstance(row.get("body"), dict) and "rejection" in row["body"]
    }
    by_activity: dict[UUID, list[dict]] = {}
    for row in dispatches:
        by_activity.setdefault(_uuid(row["activity_id"]), []).append(row)
    approval_for: dict[UUID, _Approval] = {}
    for approval in index.approvals.values():
        if approval.subject_activity_id is not None:
            approval_for[approval.subject_activity_id] = approval
    entries: list[tuple[int, TrajectoryStep | None, str]] = []
    emitted: dict[str, int] = {}
    groups: dict[str, list[_Activity]] = {}
    for item in index.activities.values():
        groups.setdefault(item.logical_identity, []).append(item)
    for item in sorted(index.activities.values(), key=lambda value: value.position):
        if item.logical_identity in emitted:
            continue
        emitted[item.logical_identity] = len(entries)
        entries.append((item.position, None, item.logical_identity))
    for position, _step, logical in list(entries):
        attempts = groups[logical]
        latest = max(attempts, key=lambda value: (value.generation, value.attempt))
        first = attempts[0]
        contract = contracts.get(first.tool) if first.tool else None
        approval = next(
            (approval_for[a.activity_id] for a in attempts if a.activity_id in approval_for),
            None,
        )
        rows = [row for a in attempts for row in by_activity.get(a.activity_id, ())]
        step = TrajectoryStep(
            ordinal=0,
            kind=first.kind,
            logical_identity=logical,
            tool=first.tool,
            contract_digest=contract.digest if contract is not None else None,
            args_digest=latest.args_digest,
            arg_digests=latest.arg_digests,
            result_digest=latest.result_digest,
            effect=_effect(contract) if first.kind == "tool_call" else None,
            approval_required=approval is not None,
            approved=(approval.decision == "approved") if approval is not None else None,
            round_index=first.round_index or 0,
            tokens=_tokens(rows, rejected) if first.kind in _CASSETTE_KINDS else None,
            # Absent (None) without a PolicyEvaluated fact: older digests are unchanged.
            policy_decision=index.policy.get(latest.invocation_id)
            if latest.invocation_id is not None
            else None,
        )
        entries[emitted[logical]] = (position, step, logical)
    seen_subjects: dict[str, int] = {}
    for approval in sorted(index.approvals.values(), key=lambda value: value.position):
        subject = index.activities.get(approval.subject_activity_id)
        # The planner keys approvals by the gated tool's key (decisions/tool_intent.py).
        subject_key = subject.logical_key if subject is not None else "?"
        n = seen_subjects.get(subject_key, 0)
        seen_subjects[subject_key] = n + 1
        logical = f"approval:{subject_key}:{n}"
        entries.append(
            (
                approval.position,
                TrajectoryStep(
                    ordinal=0,
                    kind="approval",
                    logical_identity=logical,
                    tool=subject.tool if subject is not None else None,
                    decision=approval.decision,
                    approval_required=True,
                    approved=approval.decision == "approved",
                    round_index=(subject.round_index or 0) if subject is not None else 0,
                ),
                logical,
            )
        )
    # An approval request precedes the Activity it gates; equal positions keep that order.
    entries.sort(key=lambda entry: (entry[0], entry[1].kind != "approval"))
    return Trajectory(
        run_id=run_id,
        steps=tuple(
            step.model_copy(update={"ordinal": ordinal})
            for ordinal, (_, step, _) in enumerate(entries)
        ),
    )


_REASONING_PARTS = frozenset({"thinking", "redacted_thinking", "reasoning"})
_REASONING_KEYS = ("reasoning_content", "reasoning", "thinking_blocks")


def _reasoning_part(part) -> bool:
    return isinstance(part, dict) and (
        part.get("type") in _REASONING_PARTS or part.get("thought") is True
    )


def _carries_reasoning(request) -> bool:
    """True when a request replays earlier reasoning/thinking content to the provider.

    Only message structures are inspected (messages, Gemini contents, system);
    tool and response_format schemas may legitimately name such properties.
    """
    if not isinstance(request, dict):
        return False
    for message in request.get("messages") or ():
        if not isinstance(message, dict):
            continue
        if any(message.get(key) for key in _REASONING_KEYS):
            return True
        content = message.get("content")
        if isinstance(content, list) and any(_reasoning_part(part) for part in content):
            return True
    for content in request.get("contents") or ():
        parts = content.get("parts") if isinstance(content, dict) else None
        if isinstance(parts, list) and any(_reasoning_part(part) for part in parts):
            return True
    system = request.get("system")
    return isinstance(system, list) and any(_reasoning_part(part) for part in system)


def _outcome(body, settlement):
    if not isinstance(body, dict):
        return None, None
    if isinstance(body.get("rejection"), dict):
        return None, CassetteRejection.model_validate(body["rejection"])
    usage = (settlement or {}).get("usage")
    if isinstance(usage, dict):
        # Timings describe the original send, never the recorded outcome.
        usage = {key: value for key, value in usage.items() if key != "latency"}
    calls = body.get("tool_calls")
    return (
        CassetteResponse(
            content=body.get("content") if isinstance(body.get("content"), str) else None,
            tool_calls=tuple(calls) if isinstance(calls, list) else (),
            usage=usage if isinstance(usage, dict) else None,
            finish_reason=body.get("finish_reason")
            if isinstance(body.get("finish_reason"), str)
            else None,
            response_model=body.get("model") if isinstance(body.get("model"), str) else None,
            reasoning_ref=body.get("reasoning_ref"),
        ),
        None,
    )


def build_cassette(
    run_id,
    dispatches,
    responses,
    *,
    steps=(),
    approvals=(),
    case_key: str | None = None,
    repetition: int | None = None,
) -> ModelCassette:
    """Entries follow (logical identity position, attempt, fallback ordinal), never capture time.

    ``case_key`` (and optionally ``repetition``) stamps every entry as one case chain, so
    cassettes of several single-case source Runs can be joined by ``join_case_chains``.
    """
    index = _index(run_id, steps, approvals)
    captured = {row["call_identity"]: row["body"] for row in responses}
    rows = []
    for row in dispatches:
        item = index.logical(row["activity_id"])
        if item is None or item.kind not in _CASSETTE_KINDS:
            continue  # embedding/retrieval sends are not chat calls
        rows.append((item, row))
    attempts: dict[str, list[tuple]] = {}
    for item, row in rows:
        key = (item.generation, item.attempt, row["claim_generation"])
        bucket = attempts.setdefault(item.logical_identity, [])
        if key not in bucket:
            bucket.append(key)
    first_position = {}
    for item, _ in rows:
        position = index.activities[item.activity_id].position
        first_position[item.logical_identity] = min(
            position, first_position.get(item.logical_identity, position)
        )

    def attempt(item, row):
        return sorted(attempts[item.logical_identity]).index(
            (item.generation, item.attempt, row["claim_generation"])
        )

    rows.sort(
        key=lambda pair: (
            first_position[pair[0].logical_identity],
            attempt(*pair),
            pair[1]["logical_group"],
            pair[1]["ordinal"],
        )
    )
    entries = []
    for ordinal, (item, row) in enumerate(rows):
        payload_digest = row.get("native_payload_digest")
        if not isinstance(payload_digest, str) or not _DIGEST.match(payload_digest):
            raise ReplayMismatch("cassette_payload_digest_unavailable")
        body = captured.get(row["call_identity"])
        response, rejection = _outcome(body, row.get("settlement"))
        request = row.get("request") or {}
        entries.append(
            CassetteEntry(
                ordinal=ordinal,
                logical_identity=item.logical_identity,
                attempt=attempt(item, row),
                fallback_ordinal=row["ordinal"],
                native_payload_digest=payload_digest,
                provider=row.get("provider") or "unknown",
                request_model=(request.get("model") if isinstance(request, dict) else None)
                or row.get("configured_model")
                or "unknown",
                response=response,
                rejection=rejection,
                gap=None
                if response is not None or rejection is not None
                else ("capture_missing" if row.get("settlement") else "unsettled"),
                replayable=not _carries_reasoning(request),
                case_key=case_key,
                repetition=repetition if case_key is not None else None,
            )
        )
    return ModelCassette(run_id=run_id, entries=tuple(entries))


def join_case_chains(run_id, cassettes) -> ModelCassette:
    """One multi-case cassette from case-stamped cassettes; ordinals renumbered in order.

    Every input entry must carry a case key, and no (case, repetition) chain may come
    from two inputs: one dataset case replays exactly one recorded chain.
    """
    entries, owners = [], {}
    for index, cassette in enumerate(cassettes):
        for entry in sorted(cassette.entries, key=lambda value: value.ordinal):
            if entry.case_key is None:
                raise ValueError("cassette_chain_unstamped")
            chain = (entry.case_key, entry.repetition)
            if owners.setdefault(chain, index) != index:
                raise ValueError("cassette_chain_duplicate")
            entries.append(entry.model_copy(update={"ordinal": len(entries)}))
    return ModelCassette(run_id=run_id, entries=tuple(entries))


__all__ = [
    "APPROVAL_EVENT_TYPES",
    "FORMAL_EVENT_TYPES",
    "build_cassette",
    "build_trajectory",
    "join_case_chains",
]
