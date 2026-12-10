"""The evidence package ``execution/`` directory (P4-08).

For every Run of a session the collector writes, in a deterministic order:

- ``execution/runs/{run_id}/events.json``: the Run's formal public event feed
  (projector-shaped public halves), reduced to structural fields. Free text
  (messages, tool arguments/results, questions, notes, feedback) is dropped and
  named in ``omitted_fields``; at most ``MAX_EVENTS_PER_RUN`` events per Run,
  ``truncated`` marks a cut.
- ``execution/invocations/{invocation_id}.json``: per tool invocation the
  effect contract/arguments/target/result digests, the PolicyEvaluated tier and
  policy revision digest, matched policy ids, approval decisions, preview
  digests and the digests of its captured (sanitized) input/output bodies.
- ``execution/model_calls/{activity_id}.json``: usage and payload digests.
- with ``include_content``: ``execution/content/{content_digest}.json``, the
  captured body after ``sanitize_content`` and a per-string secret pass
  (``scan_and_redact`` + ``scrub_secret_patterns`` on every decoded string,
  JSON-in-string decoded first so a secret after a JSON quote is still seen).
  Bodies are added until ``max_content_bytes`` would be exceeded; the rest are
  referenced only and listed in ``content_omitted``.

Private references (object-store keys, provider locators, decision payloads,
receipt evidence references) never leave the kernel; only their digests do.
Every source read is bound to the session's owner scope, on top of RLS.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from app.application.execution import activity_types
from app.application.execution.content_sanitization import sanitize_content
from app.domain.execution.run import RunState
from app.domain.models.scope import OwnerScope
from app.domain.services.tools.secret_scanner import scan_and_redact
from app.domain.utils.audit_redaction import scrub_secret_patterns

EXECUTION_EVIDENCE_SCHEMA_VERSION = 1
MAX_EVENTS_PER_RUN = 5000
_TEXT_LIMIT = 256
_JSON_DECODE_LIMIT = 64
_UNESCAPE_PASSES = 4
_JSON_ESCAPE = re.compile(r'\\(["\\])')

# Structural keys of the projector-shaped public feed (see
# PostgresFormalProjector._public_shape); everything else is free text.
_EVENT_FIELDS = frozenset(
    {
        "event_id",
        "created_at",
        "schema_version",
        "visibility",
        "channel",
        "persist",
        "status",
        "reason",
        "error",
        "code",
        "retryable",
        "approval_id",
        "ask_id",
        "kind",
        "approval_kind",
        "tool_call_id",
        "name",
        "function",
        "role",
        "subject_activity_id",
        "tool_name",
        "decision",
        "options",
        "payload",
    }
)


@dataclass(frozen=True)
class EvidenceContentRef:
    """A captured public content body of one activity phase (no body)."""

    content_id: str
    run_id: str
    activity_id: str
    phase: str
    content_digest: str
    byte_length: int
    redacted: bool


@dataclass(frozen=True)
class EvidenceRunRecords:
    """Owner-scoped projection rows of one Run (all API-readable, RLS-bound)."""

    state: dict[str, Any] | None
    activities: tuple[dict[str, Any], ...]
    approvals: tuple[dict[str, Any], ...]
    usage: tuple[dict[str, Any], ...]
    content_refs: tuple[EvidenceContentRef, ...]


class ExecutionEvidenceSourcePort(Protocol):
    async def run_records(self, *, run_id: str, owner_scope: OwnerScope) -> EvidenceRunRecords: ...

    async def public_events(
        self, *, run_id: str, owner_scope: OwnerScope, limit: int
    ) -> tuple[dict[str, Any], ...]: ...

    async def content_body(
        self, *, ref: EvidenceContentRef, owner_scope: OwnerScope
    ) -> str | None: ...


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _redact_once(value: str) -> str:
    # sanitize_content on a string: quoted credential keys, private object
    # references and the free-text secret patterns (via safe_text).
    return scrub_secret_patterns(scan_and_redact(sanitize_content(value)).text)


def redact_text(value: str) -> str:
    """One string with every secret span redacted.

    Escaped JSON inside text (``{\\"password\\": \\"v\\"}`` in a log line)
    hides key/value structure from the patterns, so a variant with ``\\"``
    unescaped is scanned too; when it yields a redaction, that variant is kept.
    """
    out = _redact_once(value)
    candidate = out
    # Each pass removes one real JSON escaping level (``\\\\`` and ``\\"``
    # together, left to right), so 3-level escaped JSON needs 3 passes.
    for _ in range(_UNESCAPE_PASSES):
        if '\\"' not in candidate:
            break
        unescaped = _JSON_ESCAPE.sub(r"\1", candidate)
        cleaned = _redact_once(unescaped)
        if cleaned != unescaped:
            out = cleaned
        candidate = cleaned
    return out


def _decode_json_text(value: str) -> Any:
    """A JSON container or JSON string literal encoded in ``value``, else ``None``."""
    if not value.lstrip().startswith(("{", "[", '"')):
        return None
    try:
        decoded = json.loads(value)
    except (ValueError, RecursionError):
        return None
    return decoded if isinstance(decoded, (dict, list, str)) else None


def _redact_strings(value: Any, depth: int = 0) -> Any:
    """Every string and key redacted on its decoded value.

    JSON containers and JSON string literals inside strings (escaped or
    double-encoded JSON) are decoded first, up to ``_JSON_DECODE_LIMIT`` levels.
    Keys are redacted too; keys that collide after redaction are all kept,
    later ones suffixed ``#2``, ``#3`` ... in sorted original-key order.
    """
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        # Next suffix per redacted name: linear even when many keys collide.
        next_index: dict[str, int] = {}
        for key in sorted(value, key=str):
            clean = redact_text(str(key))
            name = clean
            if name in result:
                index = next_index.get(clean, 2)
                name = f"{clean}#{index}"
                while name in result:
                    index += 1
                    name = f"{clean}#{index}"
                next_index[clean] = index + 1
            result[name] = _redact_strings(value[key], depth + 1)
        return result
    if isinstance(value, list):
        return [_redact_strings(item, depth + 1) for item in value]
    if isinstance(value, str):
        decoded = _decode_json_text(value) if depth < _JSON_DECODE_LIMIT else None
        if decoded is not None:
            value = json.dumps(
                _redact_strings(decoded, depth + 1), ensure_ascii=False, sort_keys=True
            )
        return redact_text(value)
    return value


def _short(value: Any) -> Any:
    """Redacted first, then truncated: a cut never splits a secret out of view."""
    if isinstance(value, str):
        return redact_text(value)[:_TEXT_LIMIT]
    if value is None or type(value) in (bool, int, float):
        return value
    return None


def _public_event_payload(payload: dict[str, Any], prefix: str = "") -> tuple[dict, list[str]]:
    kept: dict[str, Any] = {}
    omitted: list[str] = []
    for key, value in payload.items():
        name = f"{prefix}{key}"
        if key not in _EVENT_FIELDS:
            omitted.append(name)
        elif key == "payload" and isinstance(value, dict) and not prefix:
            nested, nested_omitted = _public_event_payload(value, prefix="payload.")
            kept[key] = nested
            omitted.extend(nested_omitted)
        elif isinstance(value, list) and all(isinstance(item, str) for item in value):
            kept[key] = [_short(item) for item in value]
        elif value is None or isinstance(value, (str, bool, int, float)):
            kept[key] = _short(value)
        else:
            omitted.append(name)
    return kept, omitted


def _sorted_unique(items) -> list:
    return sorted(set(items))


class ExecutionEvidenceCollector:
    def __init__(self, source: ExecutionEvidenceSourcePort, *, max_content_bytes: int) -> None:
        if max_content_bytes < 0:
            raise ValueError("max_content_bytes must not be negative")
        self._source = source
        self._max_content_bytes = max_content_bytes

    async def write(
        self,
        add: Callable[[str, bytes], None],
        *,
        run_ids: Sequence[str],
        owner_scope: OwnerScope,
        include_content: bool,
    ) -> dict[str, Any]:
        """Write every ``execution/`` file through ``add``; return the manifest section."""
        runs_summary: list[dict[str, Any]] = []
        content_refs: list[EvidenceContentRef] = []
        for run_id in run_ids:
            records = await self._source.run_records(run_id=run_id, owner_scope=owner_scope)
            events = await self._source.public_events(
                run_id=run_id, owner_scope=owner_scope, limit=MAX_EVENTS_PER_RUN + 1
            )
            truncated = len(events) > MAX_EVENTS_PER_RUN
            events = events[:MAX_EVENTS_PER_RUN]
            add(
                f"execution/runs/{run_id}/events.json", self._events_file(run_id, events, truncated)
            )
            for name, data in self._invocation_files(run_id, records):
                add(name, data)
            for name, data in self._model_call_files(run_id, records):
                add(name, data)
            runs_summary.append(
                {"run_id": run_id, "event_count": len(events), "events_truncated": truncated}
            )
            content_refs.extend(
                sorted(
                    records.content_refs,
                    key=lambda ref: (ref.activity_id, ref.phase, ref.content_digest),
                )
            )
        section: dict[str, Any] = {
            "schema_version": EXECUTION_EVIDENCE_SCHEMA_VERSION,
            "include_content": include_content,
            "runs": runs_summary,
            "content_truncated": False,
            "content_bytes": 0,
            "content_max_bytes": self._max_content_bytes,
            "content_omitted": [],
        }
        if include_content:
            await self._write_content(add, content_refs, owner_scope, section)
        return section

    @staticmethod
    def _events_file(run_id: str, events, truncated: bool) -> bytes:
        rows = []
        for event in events:
            payload = event.get("payload")
            kept, omitted = _public_event_payload(payload if isinstance(payload, dict) else {})
            rows.append(
                {
                    "position": event.get("position"),
                    "event_id": str(event.get("event_id")),
                    "event_type": _short(event.get("event_type")),
                    "stream_version": event.get("stream_version"),
                    "occurred_at": event.get("occurred_at"),
                    "payload": kept,
                    "omitted_fields": sorted(_short(name) for name in omitted),
                }
            )
        return canonical_bytes(
            {
                "schema_version": EXECUTION_EVIDENCE_SCHEMA_VERSION,
                "run_id": run_id,
                "event_limit": MAX_EVENTS_PER_RUN,
                "truncated": truncated,
                "events": rows,
            }
        )

    @staticmethod
    def _content_ref_rows(refs, *, with_activity: bool) -> list[dict[str, Any]]:
        rows = [
            {
                **({"activity_id": ref.activity_id} if with_activity else {}),
                "phase": ref.phase,
                "content_digest": ref.content_digest,
                "byte_length": ref.byte_length,
                "redacted": ref.redacted,
            }
            for ref in refs
        ]
        return sorted(rows, key=lambda row: json.dumps(row, sort_keys=True))

    def _invocation_files(self, run_id: str, records: EvidenceRunRecords):
        state = RunState.model_validate(records.state) if records.state is not None else None
        activities_by_invocation: dict[str, list[dict]] = defaultdict(list)
        invocation_of_activity: dict[str, str] = {}
        for activity in records.activities:
            invocation = activity.get("invocation_id")
            if invocation:
                activities_by_invocation[str(invocation)].append(activity)
                invocation_of_activity[str(activity["activity_id"])] = str(invocation)
        approvals_by_invocation: dict[str, list[dict]] = defaultdict(list)
        for approval in records.approvals:
            invocation = approval.get("invocation_id") or invocation_of_activity.get(
                str(approval.get("subject_activity_id"))
            )
            if invocation:
                approvals_by_invocation[str(invocation)].append(approval)
        policy: dict[str, list[dict]] = defaultdict(list)
        previews: dict[str, list[str]] = defaultdict(list)
        effects: dict[str, list[dict]] = defaultdict(list)
        approval_subjects: dict[str, str] = {}
        activity_subjects: dict[str, list[dict]] = defaultdict(list)
        decision_digests: dict[str, list[dict]] = defaultdict(list)
        if state is not None:
            for invocation, tier, revision in state.policy_evaluations:
                policy[str(invocation)].append({"tier": tier, "policy_revision_digest": revision})
            for invocation, digest in state.previews:
                previews[str(invocation)].append(digest)
            for effect in state.effect_operations:
                effects[str(effect.spec.invocation_id)].append(self._effect_row(effect))
            for approval_id, _activity, digest in state.approval_subjects:
                approval_subjects[str(approval_id)] = digest
            for activity_id, generation, digest in state.activity_subjects:
                activity_subjects[str(activity_id)].append(
                    {"generation": generation, "subject_digest": digest}
                )
            for activity_id, generation, _ref, _summary, digest in state.activity_results:
                if digest is not None:
                    decision_digests[str(activity_id)].append(
                        {"generation": generation, "decision_digest": digest}
                    )
        refs_by_activity: dict[str, list[EvidenceContentRef]] = defaultdict(list)
        for ref in records.content_refs:
            refs_by_activity[ref.activity_id].append(ref)
        invocations = sorted(
            set(activities_by_invocation)
            | set(approvals_by_invocation)
            | set(policy)
            | set(previews)
            | set(effects)
        )
        for invocation in invocations:
            activities = sorted(
                activities_by_invocation.get(invocation, []),
                key=lambda row: str(row["activity_id"]),
            )
            refs = [
                ref
                for activity in activities
                for ref in refs_by_activity[str(activity["activity_id"])]
            ]
            document = {
                "schema_version": EXECUTION_EVIDENCE_SCHEMA_VERSION,
                "invocation_id": invocation,
                "run_id": run_id,
                "activities": [
                    {
                        **self._activity_row(activity),
                        "subject_digests": sorted(
                            activity_subjects.get(str(activity["activity_id"]), []),
                            key=lambda row: (row["generation"], row["subject_digest"]),
                        ),
                        "decision_digests": sorted(
                            decision_digests.get(str(activity["activity_id"]), []),
                            key=lambda row: (row["generation"], row["decision_digest"]),
                        ),
                    }
                    for activity in activities
                ],
                "policy_evaluations": sorted(
                    policy.get(invocation, []),
                    key=lambda row: (row["policy_revision_digest"], row["tier"]),
                ),
                "preview_digests": _sorted_unique(previews.get(invocation, [])),
                "approvals": sorted(
                    (
                        self._approval_row(row, approval_subjects)
                        for row in approvals_by_invocation.get(invocation, [])
                    ),
                    key=lambda row: (str(row["requested_at"]), row["approval_id"]),
                ),
                "effects": sorted(effects.get(invocation, []), key=lambda row: row["operation_id"]),
                "content_refs": self._content_ref_rows(refs, with_activity=True),
            }
            yield f"execution/invocations/{invocation}.json", canonical_bytes(document)

    def _model_call_files(self, run_id: str, records: EvidenceRunRecords):
        usage_by_activity: dict[str, list[dict]] = defaultdict(list)
        for row in records.usage:
            if row.get("activity_id"):
                usage_by_activity[str(row["activity_id"])].append(row)
        activities = {
            str(row["activity_id"]): row
            for row in records.activities
            if row.get("activity_type") == activity_types.MODEL_CALL
        }
        refs_by_activity: dict[str, list[EvidenceContentRef]] = defaultdict(list)
        for ref in records.content_refs:
            refs_by_activity[ref.activity_id].append(ref)
        for activity_id in sorted(set(activities) | set(usage_by_activity)):
            activity = activities.get(activity_id)
            document = {
                "schema_version": EXECUTION_EVIDENCE_SCHEMA_VERSION,
                "activity_id": activity_id,
                "run_id": run_id,
                "activity": self._activity_row(activity) if activity is not None else None,
                "usage": sorted(
                    (self._usage_row(row) for row in usage_by_activity.get(activity_id, [])),
                    key=lambda row: json.dumps(row, sort_keys=True),
                ),
                "payload_digests": self._content_ref_rows(
                    refs_by_activity.get(activity_id, []), with_activity=False
                ),
            }
            yield f"execution/model_calls/{activity_id}.json", canonical_bytes(document)

    async def _write_content(
        self,
        add: Callable[[str, bytes], None],
        refs: list[EvidenceContentRef],
        owner_scope: OwnerScope,
        section: dict[str, Any],
    ) -> None:
        seen: set[str] = set()
        total = 0
        omitted: list[dict[str, str]] = []
        for ref in refs:
            if ref.content_digest in seen:
                continue
            seen.add(ref.content_digest)
            remaining = self._max_content_bytes - total
            # The stored size bounds the read: an oversized body is never loaded.
            if ref.byte_length > remaining:
                omitted.append({"content_digest": ref.content_digest, "reason": "max_bytes"})
                continue
            body = await self._source.content_body(ref=ref, owner_scope=owner_scope)
            if body is None:
                omitted.append({"content_digest": ref.content_digest, "reason": "unavailable"})
                continue
            # CPU-bound scanning off the event loop.
            data = await asyncio.to_thread(self._content_file, ref, body)
            if data is None:
                omitted.append({"content_digest": ref.content_digest, "reason": "unreadable"})
                continue
            if len(data) > remaining:
                omitted.append({"content_digest": ref.content_digest, "reason": "max_bytes"})
                continue
            add(f"execution/content/{ref.content_digest}.json", data)
            total += len(data)
        section["content_bytes"] = total
        section["content_omitted"] = omitted
        section["content_truncated"] = any(item["reason"] == "max_bytes" for item in omitted)

    @staticmethod
    def _content_file(ref: EvidenceContentRef, body: str) -> bytes | None:
        try:
            try:
                value = json.loads(body)
            except (ValueError, RecursionError):
                value = body
            clean = _redact_strings(sanitize_content(value))
        except Exception:  # noqa: BLE001 - an unreadable body is referenced only
            return None
        return canonical_bytes(
            {
                "schema_version": EXECUTION_EVIDENCE_SCHEMA_VERSION,
                "content_digest": ref.content_digest,
                "run_id": ref.run_id,
                "activity_id": ref.activity_id,
                "phase": ref.phase,
                "source_redacted": ref.redacted,
                "body": clean,
            }
        )

    @staticmethod
    def _activity_row(activity: dict[str, Any]) -> dict[str, Any]:
        return {
            "activity_id": str(activity["activity_id"]),
            "activity_type": _short(activity.get("activity_type")),
            "status": _short(activity.get("status")),
            "attempt": activity.get("attempt"),
            "failure_code": _short(activity.get("failure_code")),
        }

    @staticmethod
    def _approval_row(row: dict[str, Any], subjects: dict[str, str]) -> dict[str, Any]:
        approval_id = str(row["approval_id"])
        approvers = row.get("quorum_approvers")
        policies = row.get("matched_policy_ids")
        return {
            "approval_id": approval_id,
            "approval_kind": _short(row.get("approval_kind")),
            "status": _short(row.get("status")),
            "decision": _short(row.get("decision")),
            "decided_by_user_id": _short(row.get("decided_by_user_id")),
            "requested_at": _short(row.get("requested_at")),
            "decided_at": _short(row.get("decided_at")),
            "tier": _short(row.get("tier")),
            "self_approval_permitted": row.get("self_approval_permitted"),
            "quorum_required": row.get("quorum_required"),
            "quorum_approvers": [_short(item) for item in approvers] if approvers else [],
            "matched_policy_ids": sorted(_short(item) for item in policies) if policies else [],
            "preview_status": _short(row.get("preview_status")),
            "subject_digest": subjects.get(approval_id),
        }

    @staticmethod
    def _effect_row(effect) -> dict[str, Any]:
        spec = effect.spec
        receipt = effect.latest_receipt
        return {
            "operation_id": str(spec.operation_id),
            "activity_id": str(spec.activity_id),
            "generation": spec.generation,
            "provider_identity": _short(spec.provider_identity),
            "capability": spec.capability.value,
            "contract_digest": spec.contract_digest,
            "arguments_digest": spec.arguments_digest,
            "target_digest": spec.target_digest,
            "state": effect.state,
            "result_digest": receipt.result_digest if receipt is not None else None,
            "receipt": (
                {
                    "state": receipt.state,
                    "source": receipt.source,
                    "evidence_sha256": receipt.evidence.sha256,
                    "observed_at": receipt.observed_at.isoformat(),
                }
                if receipt is not None
                else None
            ),
            "integrity_conflict": effect.integrity_conflict,
            "abandoned": effect.abandoned,
        }

    @staticmethod
    def _usage_row(row: dict[str, Any]) -> dict[str, Any]:
        cost = row.get("cost_usd")
        return {
            "call_identity": _short(row.get("call_identity")),
            "purpose": _short(row.get("purpose")),
            "model_revision": _short(row.get("model_revision")),
            "input_tokens": row.get("input_tokens"),
            "output_tokens": row.get("output_tokens"),
            "cache_read_tokens": row.get("cache_read_tokens"),
            "cache_write_tokens": row.get("cache_write_tokens"),
            "price_revision": _short(row.get("price_revision")),
            "cost_usd": str(cost) if cost is not None else None,
            "replayed": row.get("replayed"),
            "queue_wait_ms": row.get("queue_wait_ms"),
            "ttft_ms": row.get("ttft_ms"),
            "stream_ms": row.get("stream_ms"),
            "total_ms": row.get("total_ms"),
            "occurred_at": _short(row.get("occurred_at")),
        }


__all__ = [
    "EXECUTION_EVIDENCE_SCHEMA_VERSION",
    "MAX_EVENTS_PER_RUN",
    "EvidenceContentRef",
    "EvidenceRunRecords",
    "ExecutionEvidenceCollector",
    "ExecutionEvidenceSourcePort",
    "canonical_bytes",
    "redact_text",
]
