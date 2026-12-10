"""Allowlisted source facts shared by committed live projection and playback."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import TypeAdapter

from app.application.dto.execution_view import (
    ApprovalIntentPreview,
    ApprovalQuorumView,
    ArtifactReference,
    CitationReference,
    Completeness,
    ConfigurationSummary,
    ContentReference,
    ContextSummaryView,
    RunView,
    SourceReference,
    StageLatency,
    UsageTokens,
)
from app.application.execution import activity_types
from app.domain.execution.events import StoredEvent, _reject_public_secrets
from app.domain.utils.audit_redaction import scrub_secret_patterns


def attempt_key(activity_id: str, generation: int, claim_generation: int) -> str:
    if (
        not activity_id
        or type(generation) is not int
        or generation < 0
        or type(claim_generation) is not int
        or claim_generation < 1
    ):
        raise ValueError("invalid attempt identity")
    return str(
        uuid5(
            NAMESPACE_URL, f"opencitadel:view-attempt:{activity_id}:{generation}:{claim_generation}"
        )
    )


def request_key(activity_id: str) -> str:
    return f"activity:{activity_id}:unknown"


def safe_text(value: object, limit: int = 1024) -> str | None:
    if not isinstance(value, str):
        return None
    # Public display text is never an object reference or presigned capability.
    value = re.sub(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://\S+", "[reference omitted]", value)
    value = re.sub(
        r"-----BEGIN .*?PRIVATE KEY-----.*?(?:-----END .*?PRIVATE KEY-----|$)",
        "[redacted]",
        value,
        flags=re.DOTALL,
    )
    return scrub_secret_patterns(value)[:limit]


@dataclass(frozen=True)
class ProjectionFact:
    formal_position: int
    progress_position: int
    observed_at: datetime | None
    kind: Literal["run", "step", "approval", "artifact", "message"]
    entity_id: str
    patch: dict
    source_kind: Literal["formal", "progress"]

    def playback_patch(self) -> dict:
        """Explicit entity adapter; ordering comes from the persisted journal cut."""
        return {
            "kind": self.kind,
            "id": self.entity_id,
            "patch": sanitize_patch(self.kind, self.patch),
        }


# Public projection keys never contain "token" (the secret-bearing key guard);
# the public DTO field ``tokens`` is stored as ``usage_counts`` and renamed only
# when a view model is assembled.
STORED_TOKENS_KEY = "usage_counts"


_FIELDS = {
    "run": {
        "status",
        "wait_reason",
        "family",
        "admitted_at",
        "terminal_at",
        "source",
        "purpose",
        "configuration",
        "usage",
        "execution_mode",
        "completeness",
    },
    "step": {
        "activity_id",
        "attempt_id",
        "logical_step_id",
        "invocation_id",
        "parent_step_id",
        "relationship",
        "status",
        "kind",
        "tool_name",
        "contract_drift",
        "context",
        "started_at",
        "ended_at",
        "duration_ms",
        "business_outcome",
        "end_reason",
        "removed",
        "replacement_step_id",
        "completeness",
        "progress",
        "phase",
        "progress_status",
        "public_summary",
        "artifact_refs",
        "citation_refs",
        "input_ref",
        "output_ref",
        "latency",
        STORED_TOKENS_KEY,
    },
    "approval": {
        "approval_id",
        "subject_activity_id",
        "approval_kind",
        "decision",
        "status",
        "subject_digest",
        "public_preview",
        "batch_id",
        # Phase 4: policy tier and T2 quorum progress ({approvals, required}).
        "tier",
        "quorum_progress",
    },
    "message": {"role", "public_summary", "step_id", "progress", "phase", "progress_status"},
    "artifact": {"artifact_id", "version", "availability"},
}


def _rename_group(group, source, target):
    if not isinstance(group, dict):
        return group
    renamed = {target if key == source else key: value for key, value in group.items()}
    for nested in ("groups", "by_model"):
        if isinstance(renamed.get(nested), dict):
            renamed[nested] = {
                name: _rename_group(item, source, target) for name, item in renamed[nested].items()
            }
    return renamed


def usage_to_public(usage):
    """Stored usage summary → ``RunView.usage`` field names."""
    if not isinstance(usage, dict):
        return usage
    return {
        purpose: _rename_group(group, STORED_TOKENS_KEY, "tokens")
        for purpose, group in usage.items()
    }


def usage_to_stored(usage):
    if not isinstance(usage, dict):
        return usage
    return {
        purpose: _rename_group(group, "tokens", STORED_TOKENS_KEY)
        for purpose, group in usage.items()
    }


def step_to_public(raw_step: dict) -> dict:
    """Stored step payload → ``StepView`` field names."""
    if STORED_TOKENS_KEY not in raw_step:
        return raw_step
    step = {k: v for k, v in raw_step.items() if k != STORED_TOKENS_KEY}
    step["tokens"] = raw_step[STORED_TOKENS_KEY]
    return step


def sanitize_patch(kind: str, patch: dict) -> dict:
    if kind not in _FIELDS or set(patch) - _FIELDS[kind]:
        raise ValueError("unapproved projection fields")
    _reject_public_secrets(patch)
    result = dict(patch)
    for key, value in patch.items():
        if key == "public_preview" and value is not None:
            from app.application.execution.content_sanitization import sanitize_content

            preview = ApprovalIntentPreview.model_validate(value)
            clean = sanitize_content(preview.arguments_json)
            result[key] = {
                "arguments_json": clean,
                "redacted": preview.redacted or clean != preview.arguments_json,
            }
        elif key == "contract_drift" and value is not None:
            from app.application.dto.execution_view import ToolContractDriftView

            drift = ToolContractDriftView.model_validate(value)
            result[key] = drift.model_copy(
                update={"tool_name": safe_text(drift.tool_name, 255)}
            ).model_dump(mode="json")
        elif key == "context" and value is not None:
            result[key] = ContextSummaryView.model_validate(value).model_dump(mode="json")
        elif key == "source" and value is not None:
            result[key] = {
                k: safe_text(v) if isinstance(v, str) else v
                for k, v in SourceReference.model_validate(value).model_dump(mode="json").items()
            }
        elif key == "configuration" and value is not None:
            result[key] = {
                k: safe_text(v) if isinstance(v, str) else v
                for k, v in ConfigurationSummary.model_validate(value)
                .model_dump(mode="json")
                .items()
            }
        elif key == "usage":
            adapter = TypeAdapter(RunView.model_fields["usage"].annotation)
            result[key] = usage_to_stored(
                adapter.dump_python(adapter.validate_python(usage_to_public(value)), mode="json")
            )
        elif key == "latency" and value is not None:
            result[key] = StageLatency.model_validate(value).model_dump(mode="json")
        elif key == STORED_TOKENS_KEY and value is not None:
            result[key] = UsageTokens.model_validate(value).model_dump(mode="json")
        elif key == "execution_mode":
            result[key] = TypeAdapter(
                RunView.model_fields["execution_mode"].annotation
            ).validate_python(value)
        elif key == "completeness":
            result[key] = Completeness.model_validate(value).model_dump(mode="json")
        elif key == "quorum_progress" and value is not None:
            result[key] = ApprovalQuorumView.model_validate(value).model_dump(mode="json")
        elif key in ("input_ref", "output_ref") and value is not None:
            result[key] = ContentReference.model_validate(value).model_dump(mode="json")
        elif key == "citation_refs" and value is not None:
            result[key] = [
                CitationReference.model_validate(ref).model_dump(mode="json") for ref in value
            ]
        elif key == "artifact_refs" and value is not None:
            result[key] = [
                ArtifactReference.model_validate(ref).model_dump(mode="json") for ref in value
            ]
        elif isinstance(value, (dict, list)):
            raise ValueError("unapproved nested projection data")
        elif isinstance(value, str):
            result[key] = safe_text(value)
    return result


def to_view_fact(event: StoredEvent) -> ProjectionFact | None:
    p, name = event.public_payload, event.event_type
    if event.stream_type != "run":
        return None
    kind, entity, patch = "run", event.stream_id, {}
    if name.startswith("Activity"):
        statuses = {
            "ActivityRequested": "queued",
            "ActivityCallStarted": "running",
            "ActivityCompleted": "completed",
            "ActivityFailed": "failed",
            "ActivityOutcomeUnknown": "unknown",
            "ActivityCancelled": "cancelled",
        }
        if name not in statuses:
            return None
        kind = "step"
        activity = str(UUID(str(p["activity_id"])))
        generation, claim = p.get("generation"), p.get("claim_generation")
        attempt = (
            attempt_key(activity, generation, claim)
            if claim is not None and generation is not None
            else None
        )
        entity = attempt or request_key(activity)
        patch = {
            "activity_id": activity,
            "attempt_id": attempt,
            "logical_step_id": f"activity:{activity}",
            "invocation_id": str(UUID(str(p["invocation_id"]))) if p.get("invocation_id") else None,
            "parent_step_id": None,
            "relationship": "unknown",
            "status": statuses[name],
        }
        data = p.get("public_data") or {}
        name_value = safe_text(data.get("tool_name", data.get("name")), 255)
        if name_value:
            patch["tool_name"] = name_value
        if data.get("contract_drift") is not None:
            patch["contract_drift"] = data["contract_drift"]
        if data.get("kind") == "context" and data.get("context") is not None:
            patch["context"] = data["context"]
        if name == "ActivityRequested":
            stage = {
                activity_types.CONTEXT_PREPARE: "prepare",
                activity_types.CONTEXT_COMPACT: "compact",
            }.get(p.get("activity_type"))
            if stage is not None:
                patch["context"] = {"stage": stage}
            patch.update(
                kind={
                    activity_types.MODEL_CALL: "model",
                    activity_types.TOOL_CALL: "tool",
                    activity_types.TOOL_INTENT_REFRESH: "tool",
                    "model": "model",
                    "tool": "tool",
                }.get(p.get("activity_type"), "activity"),
                started_at=None,
            )
        elif name == "ActivityCallStarted":
            patch["started_at"] = event.occurred_at.isoformat()
        else:
            patch["ended_at"] = event.occurred_at.isoformat()
            outcome = data.get("success")
            patch["business_outcome"] = (
                ("success" if outcome else "failure")
                if isinstance(outcome, bool)
                else (
                    {"completed": "success", "failed": "failure"}.get(data.get("status"))
                    if data.get("kind") == "tool"
                    else None
                )
            )
            if p.get("failure_code"):
                patch["end_reason"] = safe_text(p["failure_code"], 128)
    elif name in _APPROVAL_BATCH_EVENTS:
        # A batch names several approvals; to_view_facts emits one fact each.
        return None
    elif name in {
        "ApprovalEscalated",
        "ApprovalExtended",
        "ApprovalTimerDeferred",
        "ApprovalSuperseded",
    }:
        # Notices only (Phase 4; a deferred timer, P3 final review I3): the
        # approval keeps its waiting status. A superseded approval (changed
        # preview, decision ⑪) stays decided; its re-approval is a new one.
        return None
    elif name.startswith("Approval"):
        kind, entity = "approval", str(UUID(str(p["approval_id"])))
        patch = {
            "approval_id": entity,
            "status": {
                "ApprovalRequested": "waiting",
                "ApprovalQuorumProgress": "waiting",
                "ApprovalDecided": "decided",
                "ApprovalExpired": "expired",
            }[name],
        }
        for key in ("subject_activity_id", "approval_kind", "decision"):
            if key in p:
                patch[key] = safe_text(p[key], 128)
        if name == "ApprovalRequested":
            patch["subject_digest"] = p.get("subject_digest")
            patch["public_preview"] = p.get("public_preview") or None
            if p.get("tier"):
                patch["tier"] = safe_text(p["tier"], 8)
        if name == "ApprovalQuorumProgress":
            patch["quorum_progress"] = _quorum_progress(p)
        if p.get("batch_id"):
            patch["batch_id"] = str(UUID(str(p["batch_id"])))
    elif name.startswith("Run"):
        statuses = {
            "RunCreated": "queued",
            "RunStarted": "running",
            "RunWaiting": "waiting",
            "RunResumed": "running",
            "RunCompleted": "completed",
            "RunFailed": "failed",
            "RunCancelled": "cancelled",
            "RunAttemptFailed": "waiting",
            "RunRetried": "queued",
        }
        if name not in statuses:
            return None
        patch = {
            "status": statuses[name],
            "wait_reason": safe_text(p.get("reason"), 128)
            if name == "RunWaiting"
            else "retry"
            if name == "RunAttemptFailed"
            else None,
        }
        if name == "RunCreated":
            patch.update(family=p["family"], admitted_at=event.occurred_at.isoformat())
            if p.get("source_entity_type") and p.get("source_entity_id"):
                patch["source"] = {
                    "entity_type": safe_text(p["source_entity_type"], 64),
                    "entity_id": safe_text(p["source_entity_id"], 255),
                }
                # Evaluation admission pins the suite mode in its formal source
                # type. Keep that immutable mode in live and fixed-cut playback.
                mode = {
                    "evaluation_recorded_case": "recorded",
                    "evaluation_isolated_case": "isolated",
                }.get(p["source_entity_type"])
                if mode is not None:
                    patch["execution_mode"] = mode
        if name in ("RunCompleted", "RunFailed", "RunCancelled"):
            patch["terminal_at"] = event.occurred_at.isoformat()
    else:
        return None
    return ProjectionFact(event.position, 0, None, kind, entity, patch, "formal")


_APPROVAL_BATCH_EVENTS = frozenset({"ApprovalBatchRequested", "ApprovalBatchExpired"})


def _quorum_progress(payload: dict) -> dict[str, int]:
    """Counted approvals of a T2 against its quorum (approver ids stay off the view)."""
    return {"approvals": int(payload["approvals"]), "required": int(payload["required"])}


def _approval_batch_facts(event: StoredEvent) -> tuple[ProjectionFact, ...]:
    """One approval fact per batch item, shaped like the single-approval facts."""
    p = event.public_payload
    batch_id = str(UUID(str(p["batch_id"])))
    if event.event_type == "ApprovalBatchRequested":
        patches = [
            {
                "approval_id": str(UUID(str(item["approval_id"]))),
                "batch_id": batch_id,
                "status": "waiting",
                "subject_activity_id": safe_text(item["subject_activity_id"], 128),
                "approval_kind": safe_text(item["approval_kind"], 128),
                "subject_digest": item.get("subject_digest"),
                "public_preview": item.get("public_preview") or None,
                **({"tier": safe_text(item["tier"], 8)} if item.get("tier") else {}),
            }
            for item in p["subjects"]
        ]
    else:
        patches = [
            {"approval_id": str(UUID(str(approval_id))), "batch_id": batch_id, "status": "expired"}
            for approval_id in p["approval_ids"]
        ]
    return tuple(
        ProjectionFact(event.position, 0, None, "approval", patch["approval_id"], patch, "formal")
        for patch in patches
    )


def to_view_facts(event: StoredEvent) -> tuple[ProjectionFact, ...]:
    if event.stream_type == "run" and event.event_type in _APPROVAL_BATCH_EVENTS:
        return _approval_batch_facts(event)
    fact = to_view_fact(event)
    facts = [fact] if fact else []
    data = event.public_payload.get("public_data") or {}
    if event.event_type == "ActivityCompleted" and data.get("kind") == "message":
        facts.append(
            ProjectionFact(
                event.position,
                0,
                None,
                "message",
                str(event.event_id),
                {
                    "role": data.get("role")
                    if data.get("role") in ("assistant", "user", "system")
                    else "assistant",
                    "public_summary": safe_text(data.get("message")),
                    "step_id": fact.entity_id,
                },
                "formal",
            )
        )
    return tuple(facts)
