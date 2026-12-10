"""Run trajectory value objects: identities and digests only, never raw prompt/args/result text."""

import re
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_serializer

from app.domain.evaluation.configuration import digest
from app.domain.evaluation.dataset import ImmutableModel

ARG_NAME_PATTERN = r"[A-Za-z_][A-Za-z0-9_.-]{0,127}"
MAX_ARG_DIGESTS = 64


class TrajectoryStep(ImmutableModel):
    ordinal: int = Field(ge=0)
    kind: Literal["model_call", "tool_call", "approval", "child_run", "compaction"]
    logical_identity: str = Field(min_length=1)
    tool: str | None = None
    contract_digest: str | None = None
    args_digest: str | None = None
    # Digest (configuration.digest) of each top-level argument value; omitted when empty.
    arg_digests: dict[str, str] = Field(default_factory=dict)
    result_digest: str | None = None
    decision: Literal["approved", "rejected", "declined_with_feedback", "expired"] | None = None
    effect: Literal["read", "write", "unknown"] | None = None
    approval_required: bool = False
    approved: bool | None = None
    round_index: int = Field(ge=0)
    parent_delegation_id: str | None = None
    tokens: int | None = Field(default=None, ge=0)
    policy_decision: str | None = None  # optional; filled once PolicyEvaluated exists

    @field_validator("arg_digests")
    @classmethod
    def _bounded_arg_digests(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > MAX_ARG_DIGESTS or any(
            not re.fullmatch(ARG_NAME_PATTERN, k) or not re.fullmatch(r"[0-9a-f]{64}", v)
            for k, v in value.items()
        ):
            raise ValueError("invalid_arg_digests")
        return value

    @model_serializer(mode="wrap")
    def _omit_empty_arg_digests(self, handler):
        data = handler(self)
        if not data.get("arg_digests"):
            data.pop("arg_digests", None)
        return data


class Trajectory(ImmutableModel):
    schema_version: Literal[1] = 1
    run_id: UUID
    steps: tuple[TrajectoryStep, ...]


class TrajectoryRecorded(ImmutableModel):
    """Evaluation-side audit fact (AuditLog action); never a formal execution event."""

    job_id: UUID
    run_id: UUID
    trajectory_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    cassette_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    step_count: int = Field(ge=0)
    entry_count: int = Field(ge=0)


def trajectory_digest(t: Trajectory) -> str:
    # Run-independent: the same logical history in two Runs has one digest.
    return digest(t.model_dump(mode="json", exclude={"run_id"}))


def redacted_summary(t: Trajectory, *, max_steps: int = 200) -> list[dict]:
    def short(value: str | None) -> str | None:
        return value[:16] if value else None

    return [
        {
            "kind": s.kind,
            "tool": s.tool,
            "args_digest": short(s.args_digest),
            "result_digest": short(s.result_digest),
            "decision": s.decision,
            "round_index": s.round_index,
        }
        for s in t.steps[:max_steps]
    ]


def delegation_depth(t: Trajectory) -> int:
    parents = {s.logical_identity: s.parent_delegation_id for s in t.steps if s.kind == "child_run"}

    def depth(delegation_id: str | None) -> int:
        seen: set[str] = set()
        n = 0
        while delegation_id is not None and delegation_id not in seen:
            seen.add(delegation_id)
            n += 1
            delegation_id = parents.get(delegation_id)
        return n

    return max((depth(s.parent_delegation_id) for s in t.steps), default=0)


def compactions(t: Trajectory) -> int:
    return sum(1 for s in t.steps if s.kind == "compaction")


def total_tokens(t: Trajectory) -> int | None:
    values = [s.tokens for s in t.steps if s.tokens is not None]
    return sum(values) if values else None
