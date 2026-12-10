"""Read-only external injection classification of a prepared context (P4-07).

``safety.classify`` (declared by Agent definition v5) runs between a ready
``context.prepare`` and ``model.call`` when the Run's frozen
``policy.safety.injection_detector`` is ``external`` and the prepared context
carries untrusted text (tool results, retrieved evidence). The context gate
keys it by the digest of that text (``classification_digest``), so a round
whose untrusted text is unchanged reuses the earlier result instead of
calling out again. It sends the text -- secret-redacted again here whatever
``secret_scan`` says, bounded, newest first -- to
``policy.safety.external_endpoint`` and returns
``{"safety": {"suspicion_score", "source"}}`` for the planner to hand to
``model.call``. The score can only raise the tier of that round's tool calls
by one (``safety_floor``; never to T2 under the built-in baseline tiers).

Fail open, never deny, never fail the Run: an unset classifier port, an SSRF
refusal, a timeout, a transport or HTTP error and an invalid answer all fall
back to the manifest's heuristic score with ``source == "heuristic"`` and a
``fallback`` reason; operational fallbacks are logged (error class only) and
counted in ``injection_classifier_fallbacks_total{reason}``.

Recording and replay: the result is also written as the Activity's result
object (``{"kind": "safety_classification", ...}``) so an evaluation
recording captures it. A replayed Run is served the recorded result for the
same text digest and never calls out; a replay of a recording without
classification results, and every other evaluation Run, takes the heuristic
fallback.

Nothing it reads or receives is written to logs or public data except the
score, the source and a fallback reason; the endpoint is never logged.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from app.application.execution import activity_types
from app.application.execution.context_safety import manifest_suspicion, run_safety_policy
from app.application.ports.injection_classifier import (
    InjectionClassifierPort,
    InjectionClassifierUnavailable,
)
from app.application.ports.observability import GovernanceCounter
from app.domain.evaluation.errors import ReplayMismatch
from app.domain.execution.activity import ActivityOutcome
from app.domain.execution.context_models import ContextCompilation, context_digest
from app.domain.services.tools.secret_scanner import scan_and_redact

logger = logging.getLogger(__name__)

SAFETY_CLASSIFY = activity_types.SAFETY_CLASSIFY
RESULT_KIND = "safety_classification"
# Bounds of what one classification sends.
MAX_CLASSIFY_TEXTS = 64
MAX_CLASSIFY_TEXT_CHARS = 16_384
MAX_CLASSIFY_TOTAL_CHARS = 65_536
_EVIDENCE_PREFIXES = ("Evidence (knowledge;", "Evidence (memory;")
_FALLBACKS = GovernanceCounter("injection_classifier_fallbacks_total")
# Fallbacks that mean the configured classifier was not used as intended.
_COUNTED_FALLBACKS = frozenset(
    {
        "classifier_unconfigured",
        "external_timeout",
        "external_refused",
        "external_unavailable",
        "external_invalid",
    }
)
_UNAVAILABLE_REASONS = {
    "timeout": "external_timeout",
    "refused": "external_refused",
    "transport": "external_unavailable",
    "http_status": "external_unavailable",
    "answer": "external_invalid",
}


def _untrusted(message) -> bool:
    return message.role == "tool" or (
        message.role == "user" and message.content.startswith(_EVIDENCE_PREFIXES)
    )


def classify_texts(manifest) -> list[str]:
    """The manifest's untrusted text, redacted and bounded, in context order.

    Evidence messages are recognised by the compiler's rendered label
    (``Evidence (knowledge; ...`` / ``Evidence (memory; ...``); this prefix
    match is coupled to ``context_compiler._messages`` and must change with
    it. A Run user prompt that starts with the same words is also sent
    (redacted) -- harmless for a read-only classifier. When the bounds cut,
    the newest text is kept (a new tool result is what a round must judge).
    """
    texts: list[str] = []
    total = 0
    for message in reversed(manifest.messages):
        if len(texts) >= MAX_CLASSIFY_TEXTS or total >= MAX_CLASSIFY_TOTAL_CHARS:
            break
        if not _untrusted(message):
            continue
        text = scan_and_redact(message.content).text[:MAX_CLASSIFY_TEXT_CHARS]
        text = text[: MAX_CLASSIFY_TOTAL_CHARS - total]
        if not text:
            continue
        texts.append(text)
        total += len(text)
    texts.reverse()
    return texts


def classification_digest(manifest) -> str | None:
    """Digest of what ``safety.classify`` would send for ``manifest`` (None: nothing)."""
    texts = classify_texts(manifest)
    return context_digest(texts) if texts else None


def _outcome(score: float, source: str, reason: str | None = None) -> dict:
    safety: dict = {"suspicion_score": round(score, 4), "source": source}
    if reason is not None:
        safety["fallback"] = reason
    return safety


def _fallback(score: float, reason: str) -> dict:
    if reason in _COUNTED_FALLBACKS:
        _FALLBACKS.add(1, {"reason": reason})
    return _outcome(score, "heuristic", reason)


def _recorded(value: object) -> dict | None:
    """A recorded classification result, re-validated (never trusted as is)."""
    safety = value.get("safety") if isinstance(value, Mapping) else None
    if not isinstance(safety, Mapping) or set(safety) - {"suspicion_score", "source", "fallback"}:
        return None
    score, source = safety.get("suspicion_score"), safety.get("source")
    if (
        isinstance(score, bool)
        or not isinstance(score, (int, float))
        or not 0 <= score <= 1
        or source not in {"external", "heuristic"}
        or not isinstance(safety.get("fallback", ""), str)
    ):
        return None
    return dict(safety)


class SafetyClassifyActivityHandler:
    activity_type = SAFETY_CLASSIFY
    # Read-only: re-sending the same redacted text has no effect anywhere.
    idempotent = True

    def __init__(
        self,
        *,
        objects,
        classifier: InjectionClassifierPort | None = None,
        replay=None,
    ) -> None:
        self._objects = objects
        self._classifier = classifier
        self._replay = replay

    async def execute(self, request, context) -> ActivityOutcome:
        ref = request.input_payload.get("context_ref")
        expected = request.input_payload.get("context_digest")
        if not isinstance(ref, str) or not isinstance(expected, str):
            return ActivityOutcome.failed(failure_code="ACTIVITY_INPUT_MISSING")
        body = await self._objects.load_context_document(ref)
        manifest = ContextCompilation.model_validate(body.get("compilation")).manifest
        if body.get("kind") != "context_prepare" or manifest is None or manifest.digest != expected:
            return ActivityOutcome.failed(failure_code="CONTEXT_MANIFEST_MISMATCH")
        texts = classify_texts(manifest)
        digest = context_digest(texts) if texts else None
        requested = request.input_payload.get("texts_digest")
        if requested is not None and requested != digest:
            return ActivityOutcome.failed(failure_code="CONTEXT_MANIFEST_MISMATCH")
        try:
            safety = await self._classify(request, context, manifest, texts, digest)
        except ReplayMismatch:
            return ActivityOutcome.failed(failure_code=ReplayMismatch.code)
        result: dict = {"kind": RESULT_KIND, "safety": safety}
        if digest is not None:
            result["texts_digest"] = digest
        result_ref = await self._objects.put_result(
            request.activity_id, result, run_id=context.run.run_id
        )
        return ActivityOutcome.succeeded(
            result_ref=result_ref,
            result_summary=f"{safety['source']}:{safety['suspicion_score']}",
            decision_data={"safety": safety},
            public_data={"kind": "safety", "safety": safety},
        )

    async def _classify(self, request, context, manifest, texts, digest) -> dict:
        heuristic = manifest_suspicion(manifest) or 0.0
        policy = run_safety_policy(context)
        if policy.injection_detector != "external" or policy.external_endpoint is None:
            return _outcome(heuristic, "heuristic", "detector_not_external")
        if self._replay is not None and await self._replay.active(context):
            # Served from the recording; never a live call.
            recorded = (
                await self._replay.safety(request, context, texts_digest=digest)
                if digest is not None
                else None
            )
            if recorded is None:
                return _outcome(heuristic, "heuristic", "replay_unrecorded")
            safety = _recorded(recorded)
            if safety is None:
                raise ReplayMismatch("safety_recording_invalid")
            return safety
        if (context.run.source_entity_type or "").startswith("evaluation"):
            return _outcome(heuristic, "heuristic", "evaluation_run")
        if self._classifier is None:
            return _fallback(heuristic, "classifier_unconfigured")
        if not texts:
            return _outcome(0.0, "external")
        try:
            score = await self._classifier.classify(policy.external_endpoint, texts)
        except InjectionClassifierUnavailable as error:
            reason = _UNAVAILABLE_REASONS.get(error.reason, "external_unavailable")
            logger.warning(
                "injection classifier unavailable for run %s (%s): %s; using the heuristic score",
                context.run.run_id,
                reason,
                error,
            )
            return _fallback(heuristic, reason)
        except Exception as error:  # noqa: BLE001 - fail open to the heuristic, never deny
            logger.warning(
                "injection classifier failed for run %s: %s; using the heuristic score",
                context.run.run_id,
                type(error).__name__,
            )
            return _fallback(heuristic, "external_unavailable")
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not 0 <= score <= 1:
            logger.warning(
                "injection classifier returned an invalid score for run %s; "
                "using the heuristic score",
                context.run.run_id,
            )
            return _fallback(heuristic, "external_invalid")
        return _outcome(float(score), "external")


__all__ = [
    "MAX_CLASSIFY_TEXTS",
    "MAX_CLASSIFY_TEXT_CHARS",
    "MAX_CLASSIFY_TOTAL_CHARS",
    "RESULT_KIND",
    "SAFETY_CLASSIFY",
    "InjectionClassifierPort",
    "SafetyClassifyActivityHandler",
    "classification_digest",
    "classify_texts",
]
