"""Immutable recording metadata and exact, versioned matching; no approximate fallback."""

import hashlib
import json
from copy import deepcopy
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid5

from jsonschema import Draft202012Validator
from pydantic import Field, model_validator

from app.domain.evaluation.dataset import ImmutableModel
from app.domain.execution.context_resources import ContextResourceEvidence
from app.domain.execution.tool_contract import RecordedContract
from app.domain.models.knowledge_citation import KnowledgeCitation
from app.domain.models.resource_pin import ResourceIdentity
from app.domain.services.policy.model import RiskTier

MAX_RECORDING_BYTES = 20 * 1024 * 1024
MAX_RECORDING_SLOTS = 10_000
MAX_RECORDING_TOTAL_BYTES = 200 * 1024 * 1024


def canonical(value) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


def recording_key(
    tool: str,
    contract: str,
    args: dict,
    branch: str,
    ordinal: int,
    *,
    parallel_group: str = "",
    rule_version: int = 1,
) -> str:
    if type(ordinal) is not int or ordinal < 0 or type(rule_version) is not int or rule_version < 1:
        raise ValueError("invalid_recording_identity")
    if not tool or not contract or not branch or not isinstance(args, dict):
        raise ValueError("invalid_recording_identity")
    return hashlib.sha256(
        canonical([rule_version, tool, contract, args, branch, parallel_group, ordinal])
    ).hexdigest()


def validate_typed(value, schema):
    # Remote refs would turn validation into an external operation. Require a self-contained schema.
    def refs(node):
        if isinstance(node, dict):
            for reference in ("$ref", "$dynamicRef", "$recursiveRef"):
                if reference in node and not str(node[reference]).startswith("#"):
                    raise ValueError("external_schema_reference")
            for item in node.values():
                refs(item)
        elif isinstance(node, list):
            for item in node:
                refs(item)

    refs(schema)
    canonical(value)
    Draft202012Validator.check_schema(schema)
    if not Draft202012Validator(schema).is_valid(value):
        raise ValueError("recording_type_invalid")


class MatchRule(ImmutableModel):
    version: Literal[1] = 1
    excluded_fields: tuple[str, ...] = ()

    def normalize(self, arguments: dict, schema: dict) -> dict:
        validate_typed(arguments, schema)
        properties = schema.get("properties", {})
        if len(set(self.excluded_fields)) != len(self.excluded_fields) or any(
            properties.get(name, {}).get("x-recording-nonsemantic") is not True
            for name in self.excluded_fields
        ):
            raise ValueError("semantic_argument_exclusion")
        return {
            key: deepcopy(value)
            for key, value in arguments.items()
            if key not in self.excluded_fields
        }


def sanitize_result(
    result: dict, schema: dict, allowed_fields: tuple[str, ...], replacements: dict
) -> dict:
    properties = schema.get("properties", {})
    if (
        not isinstance(result, dict)
        or not set(allowed_fields) <= properties.keys()
        or not replacements.keys() <= set(allowed_fields)
    ):
        raise ValueError("invalid_recording_fields")
    value = {key: deepcopy(item) for key, item in result.items() if key in allowed_fields}
    value.update(deepcopy(replacements))
    validate_typed(value, schema)
    if len(canonical(value)) > MAX_RECORDING_BYTES:
        raise ValueError("recording_result_too_large")
    return value


class RecordingSelection(ImmutableModel):
    tool: str = Field(min_length=1)
    allowed_fields: tuple[str, ...]
    replacements: dict = Field(default_factory=dict)
    argument_replacements: dict = Field(default_factory=dict)
    rule: MatchRule = Field(default_factory=MatchRule)


class RecordingJob(ImmutableModel):
    id: UUID
    source_run_id: UUID
    revision: int = 1
    status: Literal["queued", "running", "ready", "failed"] = "queued"
    result_version: UUID | None = None
    error: str | None = None
    created_at: datetime | None = None


class RecordingCitationEvidence(ImmutableModel):
    source_at: str = Field(min_length=1)
    output_content_id: UUID
    output_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    citations: tuple[KnowledgeCitation, ...] = Field(max_length=1000)


class RecordedPolicyDecision(ImmutableModel):
    """Policy tier decided when the slot was recorded (manifest schema v2)."""

    tier: RiskTier
    policy_revision_digest: str = Field(min_length=1)


class RecordingSlot(ImmutableModel):
    id: UUID
    tool: str
    contract_digest: str
    match_key: str
    rule: MatchRule
    branch: str
    parallel_group: str = ""
    ordinal: int = Field(ge=0)
    source_step_id: str | None = None
    source_parent_step_id: str | None = None
    object_id: UUID
    result_digest: str
    result_bytes: int = Field(gt=0, le=MAX_RECORDING_BYTES)
    simulated_effect: bool
    citation_evidence: RecordingCitationEvidence | None = None
    resource_evidence: ContextResourceEvidence | None = None
    # Only valid on schema_version 2 manifests; None means "not recorded" (v1).
    policy_decision: RecordedPolicyDecision | None = None


class RecordingManifest(ImmutableModel):
    id: UUID
    job_id: UUID
    source_run_id: UUID
    revision: int = 1
    schema_version: Literal[1, 2] = 1
    catalog_fingerprint: str
    contracts: tuple[RecordedContract, ...]
    slots: tuple[RecordingSlot, ...]
    pins: tuple[ResourceIdentity, ...]
    # Content-addressed run evidence bound with this recording (absent on older manifests).
    trajectory_id: UUID | None = None
    trajectory_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    cassette_id: UUID | None = None
    cassette_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def unique_slots(self):
        if (
            len(self.slots) > MAX_RECORDING_SLOTS
            or len({s.match_key for s in self.slots}) != len(self.slots)
            or len({c.name for c in self.contracts}) != len(self.contracts)
        ):
            raise ValueError("ambiguous_recording_manifest")
        contracts = {c.digest for c in self.contracts}
        if any(s.contract_digest not in contracts for s in self.slots):
            raise ValueError("recording_contract_missing")
        if (self.trajectory_id is None) != (self.trajectory_digest is None) or (
            self.cassette_id is None
        ) != (self.cassette_digest is None):
            raise ValueError("recording_evidence_unpaired")
        if self.schema_version == 1 and any(s.policy_decision is not None for s in self.slots):
            raise ValueError("recording_policy_decision_requires_v2")
        if self.schema_version == 2 and any(s.policy_decision is None for s in self.slots):
            raise ValueError("recording_policy_decision_missing")
        return self


class RecordedToolResult(ImmutableModel):
    result_ref: str
    simulated_effect: bool
    recording_revision: int


class ReplayCoverage(ImmutableModel):
    total: int
    consumed: int
    unused: int
    mismatches: int
    # Coverage is execution validity evidence, never a quality score.
    quality_eligible: bool


# --- code_execute callbacks (P3-09) ------------------------------------------
# Each callback a code_execute script made is one ``sub_invocations`` entry of
# that tool result. Recording and replay align them on
# (code_invocation_id, ordinal): ``parallel_group`` is the code invocation id
# and ``ordinal`` the sandbox's per-execution sequence number.
CODE_SUB_INVOCATION_FIELDS = frozenset(
    {
        "ordinal",
        "invocation_id",
        "tool_name",
        "contract_digest",
        "args_digest",
        "result_digest",
        "duration_ms",
        "status",
    }
)


class CodeSubInvocation(ImmutableModel):
    """One executed callback of a code_execute script (digests only)."""

    ordinal: int = Field(ge=0)
    invocation_id: UUID
    tool_name: str = Field(min_length=1, max_length=128)
    contract_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    args_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    result_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    duration_ms: int = Field(ge=0)
    status: Literal["succeeded", "failed"]


def code_callback_invocation_id(code_invocation_id: UUID, ordinal: int) -> UUID:
    return uuid5(code_invocation_id, f"callback:{ordinal}")


def code_callback_slot(code_invocation_id: UUID, ordinal: int) -> dict:
    """Recording-slot identity of one callback: ``RecordingSlot`` branch/group/ordinal."""
    if type(ordinal) is not int or ordinal < 0:
        raise ValueError("invalid_recording_identity")
    return {"branch": "root", "parallel_group": str(code_invocation_id), "ordinal": ordinal}


def code_execute_result_schema() -> dict:
    """Recording schema of a code_execute result: the ToolResult plus ``sub_invocations``."""
    from app.domain.models.tool_result import ToolResult

    schema = ToolResult.model_json_schema()
    schema["properties"] = {
        **schema.get("properties", {}),
        "sub_invocations": {"type": "array", "items": {"type": "object"}},
    }
    return schema


def delegate_result_schema() -> dict:
    """Recording schema of an ``agent_delegate`` result (decision 13).

    The child-Run activity's typed tool result: the ToolResult fields plus the
    child's fenced summary, artifact refs and identity, and the typed failure
    fields, so replay serves exactly what the source Run's model saw.
    """
    from app.domain.models.tool_result import ToolResult

    schema = ToolResult.model_json_schema()
    schema["properties"] = {
        **schema.get("properties", {}),
        "summary": {"type": "string"},
        "artifact_refs": {"type": "array", "items": {"type": "string"}},
        # The child's citations are its own result values, not KnowledgeCitation rows.
        "citations": {"type": "array"},
        "child_run_id": {"type": "string"},
        "failure_code": {"type": ["string", "null"]},
        "reason": {"type": "string"},
    }
    return schema


def validate_code_sub_invocations(recorded) -> list[CodeSubInvocation]:
    """Well-formed digest records with unique ordinals (raises TypeError/ValueError)."""
    if not isinstance(recorded, list):
        raise TypeError("code_sub_invocations_invalid")
    entries = []
    for item in recorded:
        if not isinstance(item, dict) or set(item) != CODE_SUB_INVOCATION_FIELDS:
            raise ValueError("code_sub_invocations_invalid")
        entries.append(CodeSubInvocation.model_validate(item))
    if len({entry.ordinal for entry in entries}) != len(entries):
        raise ValueError("code_sub_invocations_invalid")
    return entries


def align_code_sub_invocations(recorded, code_invocation_id: UUID) -> list[dict]:
    """Re-key recorded callbacks onto the replaying code invocation.

    Replay never runs the script: the recorded entries are served as they
    were, each bound to ``(code_invocation_id, ordinal)`` of the current call.
    Ordinals need not be contiguous (a refused or injected spool entry
    consumes no recorded entry, or one the script did not intend); they must be
    unique, and every entry must be a well-formed digest record.
    """
    aligned = [
        {
            **entry.model_dump(mode="json"),
            "invocation_id": str(code_callback_invocation_id(code_invocation_id, entry.ordinal)),
        }
        for entry in validate_code_sub_invocations(recorded)
    ]
    return sorted(aligned, key=lambda entry: entry["ordinal"])
