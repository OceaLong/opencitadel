"""``tool.preview``: a read-only dry run of one approval-gated tool intent (P4-04).

Runs before ``RequestApproval`` under the identity ``uuid5(invocation_id,
"preview")``, or ``uuid5(invocation_id, "preview:<n>")`` when a send found a
changed preview and the intent is re-previewed for its re-approval. It never prepares or sends the effect: the catalog applies the
same credential scan and contract binding as a send, then calls the pack's
``preview_<tool>``. The body is sanitized, credential-redacted and stored in
the object store (never inline in events); the outcome carries the bounded
summary and the digest the approval subject binds. Any failure settles failed
-- the planner then marks the card ``preview_unavailable`` or, for a T2 under
``require_preview``, denies with ``PREVIEW_REQUIRED``.
"""

from __future__ import annotations

import json
import logging

from app.application.execution import activity_types
from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.content_sanitization import sanitize_content
from app.application.execution.decisions.context import context_enabled
from app.application.execution.invocation_contracts import load_contract
from app.application.execution.tool_catalog import ExecutionToolCatalog
from app.domain.execution.activity import ActivityContext, ActivityOutcome, ActivityRequest
from app.domain.execution.preview import (
    PREVIEW_BODY_MAX_BYTES,
    PREVIEW_SUMMARY_MAX_CHARS,
    PreviewResult,
    PreviewUnavailable,
    preview_cycle_of,
)
from app.domain.execution.tool_contract import (
    ToolApprovalSubject,
    ToolContractChanged,
    ToolPreparationFailed,
)
from app.domain.models.resource_pin import ResourceUnavailable
from app.domain.services.tools.capability_policy import CapabilityDeniedError
from app.domain.services.tools.credential_patterns import redact_credentials, redact_text
from app.domain.services.tools.errors import ToolInvocationError

logger = logging.getLogger(__name__)

PREVIEW_UNAVAILABLE = "TOOL_PREVIEW_UNAVAILABLE"
_FAILURES = (
    PreviewUnavailable,
    ToolContractChanged,
    ToolPreparationFailed,
    ToolInvocationError,
    CapabilityDeniedError,
    ResourceUnavailable,
    ValueError,
    TypeError,
    KeyError,
    OSError,
    RuntimeError,
    AttributeError,
)


def public_summary(text: str) -> str:
    """Sanitized, credential-redacted and bounded (≤ 2048 chars) preview summary."""
    cleaned = sanitize_content(text)
    redacted, _ = redact_text(cleaned if isinstance(cleaned, str) else "")
    return redacted[:PREVIEW_SUMMARY_MAX_CHARS]


class ToolPreviewActivityHandler:
    activity_type = activity_types.TOOL_PREVIEW
    # Read-only and keyed by the invocation: safe to run again after a crash.
    idempotent = True

    def __init__(self, *, objects: ActivityObjectStore, tools: ExecutionToolCatalog) -> None:
        self._objects = objects
        self._tools = tools

    async def execute(self, request: ActivityRequest, context: ActivityContext) -> ActivityOutcome:
        raw_call = request.input_payload.get("tool_call")
        raw_subject = request.input_payload.get("preview_subject")
        name = raw_call.get("name") if isinstance(raw_call, dict) else None
        try:
            if not isinstance(raw_call, dict) or not isinstance(raw_subject, dict):
                raise PreviewUnavailable("preview_input_invalid")
            arguments = raw_call.get("arguments")
            if not isinstance(name, str) or not isinstance(arguments, dict):
                raise PreviewUnavailable("preview_input_invalid")
            subject = ToolApprovalSubject.model_validate(raw_subject)
            # Cycle 0, or a re-preview after a changed preview (decision ⑪).
            cycle = preview_cycle_of(subject.invocation_id, request.activity_id)
            if cycle is None or cycle != request.input_payload.get("preview_cycle", 0):
                raise PreviewUnavailable("preview_identity_mismatch")
            if request.input_ref is None:
                raise PreviewUnavailable("preview_input_invalid")
            bounded = context_enabled(context.run.definition_manifest)
            read_limit = (
                context.run.definition_manifest.context_policy.read_bytes if bounded else 65536
            )
            load = self._objects.load_input_bounded if bounded else self._objects.load_input
            payload = await load(
                key=request.input_ref,
                expected_digest=request.input_digest,
                **({"limit": read_limit} if bounded else {}),
            )
            contract = await load_contract(
                self._objects,
                subject,
                call=raw_call,
                request=request,
                bounded=bounded,
                read_limit=read_limit,
            )
            body = await self._tools.preview(
                payload,
                context,
                name=name,
                arguments=arguments,
                invocation=subject,
                contract=contract,
            )
            # The digest binds the real dry run; only a sanitized, redacted
            # copy is ever written.
            stored, _ = redact_credentials(sanitize_content(dict(body.body)))
            document = {"kind": "tool_preview", "preview_kind": body.kind, "preview": stored}
            encoded = json.dumps(document, ensure_ascii=False, sort_keys=True).encode()
            if len(encoded) > PREVIEW_BODY_MAX_BYTES:
                raise PreviewUnavailable("preview_too_large")
            body_ref = await self._objects.put_result(
                request.activity_id, document, run_id=context.run.run_id
            )
            result = PreviewResult(
                kind=body.kind,
                summary=public_summary(body.summary),
                body_ref=body_ref,
                digest=body.digest,
            )
        except _FAILURES as error:
            credential = (
                isinstance(error, ToolContractChanged) and error.reason == "credential_leak"
            )
            reason = getattr(error, "reason", type(error).__name__)
            if isinstance(error, PreviewUnavailable):
                logger.info("tool preview unavailable for %s: %s", name, reason)
            else:
                logger.warning(
                    "tool preview failed for %s: %s", name, type(error).__name__, exc_info=True
                )
            return ActivityOutcome(
                status="failed",
                failure_code="CREDENTIAL_LEAK_BLOCKED" if credential else PREVIEW_UNAVAILABLE,
                public_data={"status": "preview_unavailable", "name": name},
            )
        data = {
            "preview_digest": result.digest,
            "kind": result.kind,
            "summary": result.summary,
        }
        # No result_ref: a preview is approval-card material, never a message
        # of the model conversation; the body is reached through ``body_ref``.
        return ActivityOutcome.succeeded(
            result_ref=None,
            result_summary=f"{result.kind} preview of {name}",
            decision_data={**data, "preview": result.model_dump(mode="json")},
            public_data={**data, "invocation_id": str(subject.invocation_id), "name": name},
        )


__all__ = ["PREVIEW_UNAVAILABLE", "ToolPreviewActivityHandler", "public_summary"]
