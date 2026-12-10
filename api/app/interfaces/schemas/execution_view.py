"""Public execution read contracts. Private receipts are never serialized here."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.application.dto.execution_view import CitationReference, StepView
from app.interfaces.schemas.base import Response


class ExecutionReadError(BaseModel):
    code: Literal[
        "invalid_argument",
        "permission_denied",
        "not_found",
        "revision_conflict",
        "resource_unavailable",
        "projection_rebuilding",
    ]


class ArtifactProvenanceResponse(BaseModel):
    citation_refs: list[CitationReference] = Field(default_factory=list)
    production_order: int | None = Field(
        default=None,
        description="Run-local journal observation order; comparable only within producer_run_id, never a cursor",
    )
    production_observed_at: datetime | None = Field(
        default=None,
        description="Persisted observation time of the confirmed production event, not current artifact update time",
    )
    artifact_id: str
    version: int
    producer_run_id: UUID | None
    producer_step_ids: tuple[str, ...]
    activity_id: UUID | None
    attempt_id: str | None
    invocation_id: UUID | None
    produced_event_id: UUID | None
    binding_status: Literal["pending", "bound", "unavailable"]
    evidence_kind: Literal["direct", "derived", "unknown"]
    availability: Literal["available", "unavailable", "pending", "unknown"]


READ_RESPONSES = {
    status: {
        "model": Response[ExecutionReadError],
        "description": description,
    }
    # A typed 4XX family prevents FastAPI adding its unreachable default 422
    # validation envelope; ExecutionReadRoute maps validation failures to 400.
    for status, description in {
        "4XX": "Execution read client error (validation uses 400)",
        400: "invalid_argument",
        403: "permission_denied",
        404: "not_found",
        409: "revision_conflict or resource_unavailable",
        503: "projection_rebuilding",
    }.items()
}


class ToolCatalogEntry(BaseModel):
    name: str
    description: str = Field(
        description="One line, sanitized; empty when the catalog had more than 40 tools"
    )


class ToolPackCount(BaseModel):
    pack: str
    count: int


class RunToolsResponse(BaseModel):
    """The tools a Run exposed to its model (P3-06), current projection, not an as-of cut."""

    core: list[str]
    deferred_hit: list[str] = Field(description="tool_search hits, in exposure order")
    deferred_catalog: list[ToolCatalogEntry] = Field(
        description="Deferred tools not exposed yet (newest plan minus later hits)"
    )
    deferred_by_pack: list[ToolPackCount] = Field(
        description="Deferred tools not exposed at the newest plan, counted by tool pack"
    )
    deferred_total: int = Field(description="Deferred tools not exposed at the newest plan")
    truncated: int = Field(description="Names cut from the lists to bound the published plan")
    reason: Literal["full", "budget", "threshold", "plan_required", "unrecorded"]


DelegationStatus = Literal["started", "completed", "failed", "unknown"]


class RunDelegation(BaseModel):
    """One delegation of a parent Run and its child Run (P3-07). No token counts."""

    delegation_id: UUID
    root_run_id: UUID
    parent_run_id: UUID
    child_run_id: UUID
    invocation_id: UUID
    brief: str = Field(description="The delegate call's brief, sanitized")
    budget_fraction: float = Field(description="Share of the parent's remaining token budget")
    status: DelegationStatus
    child_status: str | None = Field(
        description="The child Run's projected status; null before it is projected or "
        "when the delegation was refused before admission"
    )
    started_at: datetime
    finished_at: datetime | None
    failure_code: str | None
    replayed: bool = Field(
        default=False,
        description="Served from an evaluation recording; no child Run exists to open",
    )


class RunDelegationsResponse(BaseModel):
    items: list[RunDelegation]


PlanItemStatus = Literal["pending", "in_progress", "done", "blocked", "skipped"]


class RunPlanItem(BaseModel):
    """One item of the recorded plan; model-authored text, sanitized."""

    item_id: str
    title: str
    status: PlanItemStatus
    note: str | None
    depends_on: list[str]


class RunPlanChange(BaseModel):
    item_id: str
    title: str
    status: PlanItemStatus


class RunPlanVersion(BaseModel):
    """One recorded plan version (``PlanVersionProduced``)."""

    version: int
    digest: str
    round_index: int = Field(description="The round whose plan call produced this version")
    recorded_at: datetime
    kind: Literal["write", "update"] = Field(
        description="write: first version or replan; update: one item's status/note"
    )
    changes: list[RunPlanChange] = Field(
        description="Items added, or whose status or note changed, in this version"
    )


class RunPlanResponse(BaseModel):
    """The Run's recorded plan head and version timeline (P3-08), current projection."""

    plan_id: UUID | None = Field(description="Null before the Run recorded a plan")
    version: int = Field(description="The recorded head version; 0 without a plan")
    items: list[RunPlanItem]
    history: list[RunPlanVersion] = Field(description="Recorded versions, oldest first")
    truncated: int = Field(description="Older versions omitted from history")


class StepDetailResponse(StepView):
    at: str
