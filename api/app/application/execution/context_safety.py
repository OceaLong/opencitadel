"""Secret redaction and injection annotations for model contexts (P4-07).

Applied to a context's untrusted text before it is compiled: tool results
(``tool`` role messages of protocol units, and every message of a ``tool``
source such as an Ask lookup excerpt of a tool result) and retrieved evidence
(knowledge, memory). Under the Run's frozen ``policy.safety``:

- ``secret_scan``: secret spans are replaced in the model-visible message
  (``scan_and_redact``). The formal result object and its digest
  (``ref.digest``) are untouched; only the source's rendered message and its
  ``messages_digest`` change. A replay redacts the recorded raw result again
  the same way, so recording and replay agree.
- ``injection_detector`` ``heuristic``/``external``: the fixed heuristic
  signals become the source's ``ContextSafetyAnnotation`` and the manifest's
  ``source_safety``; text is never changed by them. Under ``external`` an
  Agent v5 Run also classifies the untrusted text (``safety.classify``)
  and ``context_assessment`` turns a high external score into the one-tier
  raise.

A source without findings is returned unchanged (no annotation), so every
context without secrets or signals keeps its exact manifest digest. Counts
only (kind, number) are recorded: no secret value reaches logs or metrics.
"""

from __future__ import annotations

import logging
from collections import OrderedDict, defaultdict
from collections.abc import Iterable, Mapping

from app.application.execution.activity_types import SAFETY_CLASSIFY
from app.application.execution.policy_evaluation import SafetyAssessment
from app.application.ports.observability import GovernanceCounter
from app.domain.execution.context_models import (
    ContextSafetyAnnotation,
    ContextSource,
    context_digest,
)
from app.domain.runtime_policy.execution import SafetyExecutionPolicy
from app.domain.services.policy.model import SAFETY_BUMP_THRESHOLD
from app.domain.services.tools.injection_heuristics import (
    INJECTION_SIGNALS,
    SIGNAL_WEIGHT,
    suspicion_score,
)
from app.domain.services.tools.secret_scanner import scan_and_redact

logger = logging.getLogger(__name__)
# Sources whose every message is untrusted text (``tool``: e.g. a lookup excerpt).
_UNTRUSTED_KINDS = frozenset({"tool", "knowledge", "memory"})
_SECRET_REDACTIONS = GovernanceCounter("secret_redactions_total")
# Every model round re-prepares the whole Run context; a result is counted the
# first time this process redacts it (by source identity and content digest).
# The dedupe is per process (bounded LRU, plus the scan cache below): after a
# restart, or in another worker process, the same result is counted again, so
# ``secret_redactions_total`` can over-count; read it as a rate, not a total
# of distinct secrets.
_COUNTED: OrderedDict[tuple[str, str], None] = OrderedDict()
_COUNTED_LIMIT = 4096
# Scan results by (source id, digests, kind class, policy switches); see
# annotate_source. Only a source with redactions holds text (its redacted
# messages); the cache is bounded by entries and by the characters it holds.
_ANNOTATIONS: OrderedDict[tuple, tuple] = OrderedDict()
_ANNOTATIONS_LIMIT = 1024
_ANNOTATIONS_MAX_CHARS = 32 * 1024 * 1024
_annotation_chars = 0
DEFAULT_SAFETY = SafetyExecutionPolicy()


_WARNED_REVISIONS: OrderedDict[tuple[str, str], None] = OrderedDict()
_WARNED_LIMIT = 1024


def warn_external_detector_not_classified(
    policy: SafetyExecutionPolicy, revision: object, pin: object, manifest: object
) -> None:
    """Warn once per (policy revision, definition): ``external`` without ``safety.classify``.

    Agent definition v5 declares ``safety.classify``; a Run admitted on an
    older definition (an installation whose admission head was never moved
    past v4, an Ask Run) never classifies, so under ``external`` it runs
    with the heuristic score only (no tier raise). Never logs the endpoint.
    """
    if policy.injection_detector != "external":
        return
    handlers = getattr(manifest, "handlers", None) or ()
    if any(getattr(item, "activity_type", None) == SAFETY_CLASSIFY for item in handlers):
        return
    key = (str(revision), str(getattr(pin, "manifest_digest", None)))
    if key in _WARNED_REVISIONS:
        return
    _WARNED_REVISIONS[key] = None
    while len(_WARNED_REVISIONS) > _WARNED_LIMIT:
        _WARNED_REVISIONS.popitem(last=False)
    logger.warning(
        "execution policy revision %s sets safety.injection_detector=external, but the "
        "admitted definition %s does not declare safety.classify (Agent v5); this Run "
        "uses the heuristic score only (no tier raise)",
        key[0],
        f"{getattr(pin, 'family', None)} v{getattr(pin, 'definition_version', None)}"
        if pin is not None
        else "(unpinned)",
    )


def run_safety_policy(context) -> SafetyExecutionPolicy:
    """The Run's frozen safety policy; defaults for contexts without a snapshot."""
    snapshot = getattr(getattr(context, "run", None), "policy_snapshot", None)
    policy = getattr(getattr(snapshot, "common", None), "safety", None)
    return policy if isinstance(policy, SafetyExecutionPolicy) else DEFAULT_SAFETY


def record_secret_redactions(key: tuple[str, str], source_kind: str, kinds: Iterable[str]) -> None:
    """Add each redacted span to ``secret_redactions_total`` once per result (kind labels only)."""
    if key in _COUNTED:
        _COUNTED.move_to_end(key)
        return
    _COUNTED[key] = None
    while len(_COUNTED) > _COUNTED_LIMIT:
        _COUNTED.popitem(last=False)
    totals: dict[str, int] = defaultdict(int)
    for kind in kinds:
        totals[kind] += 1
    for kind, count in sorted(totals.items()):
        _SECRET_REDACTIONS.add(count, {"source_kind": source_kind, "kind": kind})


def _ordered(signals: set[str]) -> tuple[str, ...]:
    return tuple(name for name in INJECTION_SIGNALS if name in signals)


def guard_text(text: str, policy: SafetyExecutionPolicy) -> tuple[str, tuple[str, ...], set[str]]:
    """``(model-visible text, redacted kinds, heuristic signals)`` for one untrusted text."""
    kinds: tuple[str, ...] = ()
    if policy.secret_scan:
        result = scan_and_redact(text)
        text, kinds = result.text, tuple(hit.kind for hit in result.hits)
    signals = set(suspicion_score(text).signals) if policy.injection_detector != "off" else set()
    return text, kinds, signals


def annotate_source(source: ContextSource, policy: SafetyExecutionPolicy) -> ContextSource:
    """``source`` with its untrusted text redacted and annotated; unchanged without findings."""
    if source.safety is not None:
        return source
    untrusted = source.ref.kind in _UNTRUSTED_KINDS
    # Every round re-prepares the whole Run context: a source with the same
    # identity, content digest, kind and policy has the same result.
    key = (
        source.ref.source_id,
        source.ref.digest,
        source.messages_digest or source.ref.digest,
        untrusted,
        policy.secret_scan,
        policy.injection_detector != "off",
    )
    cached = _ANNOTATIONS.get(key)
    if cached is None:
        cached = _scan_source(source, policy, untrusted)
        _remember(key, cached)
    else:
        _ANNOTATIONS.move_to_end(key)
    redacted, annotation, _chars = cached
    if annotation is None:
        return source
    values = {name: getattr(source, name) for name in type(source).model_fields}
    values["safety"] = annotation
    if redacted is not None:
        values.update(
            messages=redacted,
            messages_digest=context_digest(
                [message.model_dump(mode="json") for message in redacted]
            ),
        )
    return ContextSource.model_validate(values)


def _remember(key, value) -> None:
    global _annotation_chars
    _ANNOTATIONS[key] = value
    _annotation_chars += value[2]
    while _ANNOTATIONS and (
        len(_ANNOTATIONS) > _ANNOTATIONS_LIMIT or _annotation_chars > _ANNOTATIONS_MAX_CHARS
    ):
        _key, evicted = _ANNOTATIONS.popitem(last=False)
        _annotation_chars -= evicted[2]


def _scan_source(source, policy, untrusted):
    """``(redacted messages or None, annotation or None, characters held)``.

    Messages are kept only when something was redacted; otherwise the
    source's own messages are reused. Records the metric.
    """
    messages = list(source.messages)
    kinds: list[str] = []
    signals: set[str] = set()
    for index, message in enumerate(messages):
        if message.role != "tool" and not untrusted:
            continue
        text, redacted, found = guard_text(message.content, policy)
        signals |= found
        if redacted:
            kinds.extend(redacted)
            messages[index] = message.model_copy(update={"content": text})
    if not kinds and not signals:
        return None, None, 0
    if kinds:
        record_secret_redactions(
            (source.ref.source_id, source.ref.digest),
            source.ref.kind if untrusted else "tool",
            kinds,
        )
    annotation = ContextSafetyAnnotation(
        suspicion_score=min(1.0, SIGNAL_WEIGHT * len(signals)),
        signals=_ordered(signals),
        redactions=len(kinds),
    )
    if not kinds:
        return None, annotation, 0
    return tuple(messages), annotation, sum(len(message.content) for message in messages)


def annotate_sources(
    sources: Iterable[ContextSource], policy: SafetyExecutionPolicy
) -> tuple[ContextSource, ...]:
    return tuple(annotate_source(source, policy) for source in sources)


def guard_history(
    history: list[dict], policy: SafetyExecutionPolicy, *, keys: Iterable[object] = ()
) -> tuple[list[dict], float | None]:
    """Legacy (unprepared) model input: tool messages redacted; the heuristic score."""
    keys = list(keys)
    guarded, signals = [], set()
    for index, message in enumerate(history):
        content = message.get("content")
        if message.get("role") != "tool" or not isinstance(content, str):
            guarded.append(message)
            continue
        text, redacted, found = guard_text(content, policy)
        signals |= found
        if redacted:
            key = str(keys[index]) if index < len(keys) else f"history:{index}"
            record_secret_redactions((key, context_digest(content)), "tool", redacted)
            message = {**message, "content": text}
        guarded.append(message)
    return guarded, min(1.0, SIGNAL_WEIGHT * len(signals)) if signals else None


def manifest_suspicion(manifest) -> float | None:
    """Highest heuristic score among a manifest's annotated sources (None: no signal)."""
    score = max((item.suspicion_score for item in manifest.source_safety), default=0.0)
    return score or None


def context_assessment(
    policy: SafetyExecutionPolicy,
    *,
    heuristic: float | None,
    classification: object = None,
) -> SafetyAssessment | None:
    """The suspicion a model round's tool calls are evaluated with.

    ``classification`` is the ``safety.classify`` result the planner handed to
    ``model.call`` (``{"suspicion_score", "source"}``). Only an ``external``
    score under the ``external`` detector can request the one-tier bump; a
    fallback (``source == "heuristic"``) or the heuristic detector only
    records the score in the policy request.
    """
    if policy.injection_detector == "off":
        return None
    score, bump = heuristic, False
    if (
        policy.injection_detector == "external"
        and isinstance(classification, Mapping)
        and classification.get("source") == "external"
    ):
        value = classification.get("suspicion_score")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1:
            score = float(value) or None
            bump = value >= SAFETY_BUMP_THRESHOLD
    if score is None and not bump:
        return None
    return SafetyAssessment(score=score, bump=bump)


__all__ = [
    "annotate_source",
    "annotate_sources",
    "context_assessment",
    "guard_history",
    "guard_text",
    "manifest_suspicion",
    "record_secret_redactions",
    "run_safety_policy",
    "warn_external_detector_not_classified",
]
