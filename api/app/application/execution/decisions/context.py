"""Pure prepare → compact → prepare (→ safety.classify) gate before a pinned model round."""

import re
from collections.abc import Mapping
from dataclasses import dataclass

from app.application.execution import activity_types
from app.application.execution.decisions.base import (
    activity_failure_code,
    activity_identity,
    activity_result,
    command,
    current_attempt,
    fail_for_activity,
    fail_for_activity_v3,
    request_activity,
    settled_status,
)
from app.application.execution.loaded_skills import request_field
from app.domain.execution.context_summary import ContextCompactBinding, summary_activity_key
from app.domain.execution.definition import DefinitionUnavailable


@dataclass(frozen=True)
class ContextGate:
    pending: bool
    command: object = None
    result_ref: str | None = None
    digest: str | None = None
    # P4-07: the round's safety.classify result, handed to model.call as is.
    safety: Mapping | None = None


_TEXTS_DIGEST = re.compile(r"[0-9a-f]{64}")


def context_enabled(manifest):
    return manifest is not None and any(
        item.activity_type == activity_types.CONTEXT_PREPARE for item in manifest.handlers
    )


def context_gate(
    state,
    context,
    *,
    outcomes,
    round_index,
    allow_tools,
    now,
    retry_policy=None,
    exposure_override=None,
    loaded_skills=(),
):
    """``retry_policy`` (the Agent policy) enables activity-level retry of prepare.

    Without it a failed prepare settles the Run as before. ``exposure_override``
    (P3-08 ``plan_required``) rides on the prepare input so the manifest's
    tools are the ones the round's model call sees; absent, the input is
    unchanged. ``loaded_skills`` (P3-11, the skills earlier rounds loaded)
    rides on it the same way, only when non-empty.
    """
    manifest = context.definition_manifest
    if not context_enabled(manifest):
        return ContextGate(pending=False)
    if manifest.context_policy is None:
        raise DefinitionUnavailable("definition requires a frozen context policy")
    limit = manifest.context_policy.compactions_per_round
    timeout = context.policy_snapshot.common.activity.tool_timeout_seconds
    used = 0
    for cycle in range(limit + 1):
        prepare_key = f"context:prepare:{round_index}:{cycle}"
        attempt = current_attempt(state, prepare_key)
        prepare_id = activity_identity(state, prepare_key, attempt=attempt)
        status = settled_status(state, prepare_id)
        if status is None:
            requested = request_activity(
                state,
                activity_id=prepare_id,
                activity_type=activity_types.CONTEXT_PREPARE,
                now=now,
                timeout_seconds=timeout,
                input_ref=state.semantic_payload["input_ref"],
                input_digest=state.semantic_payload["input_digest"],
                input_payload={
                    "round": round_index,
                    "cycle": cycle,
                    "allow_tools": allow_tools,
                    **({"exposure_override": exposure_override} if exposure_override else {}),
                    **request_field(loaded_skills),
                },
            )
            if attempt:
                requested = command(
                    state, "RequestActivity", {**requested.payload, "attempt": attempt}
                )
            return ContextGate(pending=True, command=requested)
        if status != "succeeded":
            return ContextGate(
                pending=True,
                command=fail_for_activity(state, status, activity_id=prepare_id, max_retries=0)
                if retry_policy is None
                else fail_for_activity_v3(
                    state,
                    status,
                    activity_id=prepare_id,
                    key=prepare_key,
                    policy=retry_policy,
                ),
            )
        result = activity_result(state, prepare_id, outcomes=outcomes)
        if result is None or result[0] is None:
            return _failed(state, "CONTEXT_PREPARATION_RESULT_MISSING")
        ref, _, data = result
        digest = data.get("context_digest")
        if not isinstance(digest, str) or len(digest) != 64:
            return _failed(state, "CONTEXT_PREPARATION_RESULT_INVALID")
        if data.get("context_status") == "ready":
            return _classified(
                state,
                context,
                outcomes=outcomes,
                ref=ref,
                digest=digest,
                texts_digest=data.get("safety_texts_digest"),
                now=now,
                timeout=timeout,
            )
        chunks = data.get("compaction_chunks")
        if (
            data.get("context_status") != "needs_compaction"
            or not isinstance(chunks, list)
            or not chunks
        ):
            return _failed(state, "CONTEXT_PREPARATION_RESULT_INVALID")
        used += len(chunks)
        if used > limit:
            return _failed(state, "CONTEXT_COMPACTION_LIMIT")
        for chunk in chunks:
            try:
                binding = ContextCompactBinding(
                    prepare_activity_id=prepare_id,
                    prepare_ref=ref,
                    compaction_digest=digest,
                    chunk_digest=chunk["digest"],
                    ordinal=chunk["ordinal"],
                    round_index=round_index,
                )
            except (ValueError, TypeError, KeyError):
                return _failed(state, "CONTEXT_PREPARATION_RESULT_INVALID")
            identity = activity_identity(state, summary_activity_key(binding))
            compact_status = settled_status(state, identity)
            if compact_status is None:
                return ContextGate(
                    pending=True,
                    command=request_activity(
                        state,
                        activity_id=identity,
                        activity_type=activity_types.CONTEXT_COMPACT,
                        now=now,
                        timeout_seconds=timeout,
                        input_ref=state.semantic_payload["input_ref"],
                        input_digest=state.semantic_payload["input_digest"],
                        input_payload=binding.model_dump(mode="json"),
                    ),
                )
            if compact_status != "succeeded":
                return ContextGate(
                    pending=True,
                    command=fail_for_activity(
                        state, compact_status, activity_id=identity, max_retries=0
                    ),
                )
    return _failed(state, "CONTEXT_COMPACTION_LIMIT")


def _classified(state, context, *, outcomes, ref, digest, texts_digest, now, timeout):
    """The ready context, after ``safety.classify`` when the Run asks for it (P4-07).

    Only a definition declaring ``safety.classify`` (Agent v5) under a frozen
    ``injection_detector == "external"`` classifies, and only a context whose
    prepare reported untrusted text (``safety_texts_digest``). The Activity is
    keyed by that digest: a later round with the same untrusted text reuses
    the settled result instead of calling out again. Fail open: a failed or
    timed-out classification proceeds without a score (the heuristic one
    applies), except a replay mismatch, which fails the Run like any other.
    """
    ready = ContextGate(pending=False, result_ref=ref, digest=digest)
    manifest = context.definition_manifest
    if (
        not isinstance(texts_digest, str)
        or not _TEXTS_DIGEST.fullmatch(texts_digest)
        or context.policy_snapshot.common.safety.injection_detector != "external"
        or not any(
            item.activity_type == activity_types.SAFETY_CLASSIFY for item in manifest.handlers
        )
    ):
        return ready
    identity = activity_identity(state, f"context:safety:{texts_digest}")
    status = settled_status(state, identity)
    if status is None:
        if identity in state.active_activity_ids:
            return ContextGate(pending=True)
        return ContextGate(
            pending=True,
            command=request_activity(
                state,
                activity_id=identity,
                activity_type=activity_types.SAFETY_CLASSIFY,
                now=now,
                timeout_seconds=timeout,
                input_ref=state.semantic_payload["input_ref"],
                input_digest=state.semantic_payload["input_digest"],
                input_payload={
                    "context_ref": ref,
                    "context_digest": digest,
                    "texts_digest": texts_digest,
                },
            ),
        )
    if status == "unknown":
        return ContextGate(pending=True)
    if status != "succeeded":
        if activity_failure_code(state, identity) == "REPLAY_MISMATCH":
            return ContextGate(
                pending=True,
                command=fail_for_activity(state, status, activity_id=identity, max_retries=0),
            )
        return ready
    result = activity_result(state, identity, outcomes=outcomes)
    safety = result[2].get("safety") if result is not None else None
    if not isinstance(safety, Mapping):
        return ready
    return ContextGate(pending=False, result_ref=ref, digest=digest, safety=dict(safety))


def _failed(state, code):
    return ContextGate(
        pending=True, command=command(state, "FailRun", {"failure_code": code, "retryable": False})
    )
