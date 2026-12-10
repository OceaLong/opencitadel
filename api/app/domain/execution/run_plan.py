"""``RunPlan``: the Run's content-addressed structured plan (P3-08).

``plan_write`` creates the first version or replans (a new version; earlier
versions stay readable by digest); ``plan_update`` changes only one item's
``status`` / ``note``. Every version is immutable and addressed by ``digest``;
``RunState.plan_head`` names the version the kernel recorded
(``PlanVersionProduced``).
"""

from __future__ import annotations

import hashlib
from typing import Annotated, Literal, Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.execution.serialization import canonical_json_bytes
from app.domain.models.scope import OwnerScope

PlanItemStatus = Literal["pending", "in_progress", "done", "blocked", "skipped"]
PLAN_MAX_ITEMS = 64

_ItemId = Annotated[str, Field(min_length=1, max_length=64)]


class _Immutable(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PlanItem(_Immutable):
    item_id: _ItemId
    title: str = Field(min_length=1, max_length=200)
    status: PlanItemStatus = "pending"
    note: str | None = Field(None, max_length=1000)
    depends_on: tuple[_ItemId, ...] = Field(default=(), max_length=PLAN_MAX_ITEMS)


class PlanHead(_Immutable):
    """The recorded plan version (``RunState.plan_head``)."""

    plan_id: UUID
    version: int
    digest: str
    created_from_round: int


def plan_digest(
    plan_id: UUID, version: int, items: tuple[PlanItem, ...], created_from_round: int
) -> str:
    return hashlib.sha256(
        canonical_json_bytes(
            {
                "plan_id": plan_id,
                "version": version,
                "items": items,
                "created_from_round": created_from_round,
            }
        )
    ).hexdigest()


class RunPlan(_Immutable):
    plan_id: UUID
    version: int = Field(ge=1)
    items: tuple[PlanItem, ...] = Field(min_length=1, max_length=PLAN_MAX_ITEMS)
    created_from_round: int = Field(ge=0)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _consistent(self) -> RunPlan:
        ids = [item.item_id for item in self.items]
        if len(set(ids)) != len(ids):
            raise ValueError("PLAN_ITEM_DUPLICATE")
        known = set(ids)
        for item in self.items:
            if item.item_id in item.depends_on or any(
                dependency not in known for dependency in item.depends_on
            ):
                raise ValueError("PLAN_DEPENDENCY_UNKNOWN")
        if self.digest != plan_digest(
            self.plan_id, self.version, self.items, self.created_from_round
        ):
            raise ValueError("PLAN_DIGEST_MISMATCH")
        return self

    def head(self) -> PlanHead:
        return PlanHead(
            plan_id=self.plan_id,
            version=self.version,
            digest=self.digest,
            created_from_round=self.created_from_round,
        )

    def model_view(self) -> dict:
        """What the model sees: Run-independent (no plan id, no digest)."""
        return {
            "version": self.version,
            "created_from_round": self.created_from_round,
            "items": [item.model_dump(mode="json") for item in self.items],
        }

    def item_view(self, item_id: str) -> dict:
        """``plan_update``'s result: the new version and the one changed item."""
        item = next(item for item in self.items if item.item_id == item_id)
        return {"version": self.version, "item": item.model_dump(mode="json")}


def plan_id_for(run_id: UUID) -> UUID:
    return uuid5(NAMESPACE_URL, f"opencitadel:{run_id}:plan")


def _build(
    plan_id: UUID, version: int, items: tuple[PlanItem, ...], created_from_round: int
) -> RunPlan:
    return RunPlan(
        plan_id=plan_id,
        version=version,
        items=items,
        created_from_round=created_from_round,
        digest=plan_digest(plan_id, version, items, created_from_round),
    )


def new_plan(
    run_id: UUID,
    items,
    *,
    round_index: int,
    previous: RunPlan | None,
) -> RunPlan:
    """The first version, or a replan of ``previous`` (version + 1, same plan id)."""
    parsed = tuple(
        item if isinstance(item, PlanItem) else PlanItem.model_validate(item) for item in items
    )
    return _build(
        plan_id_for(run_id),
        previous.version + 1 if previous is not None else 1,
        parsed,
        round_index,
    )


def update_item(
    plan: RunPlan,
    item_id: str,
    status: PlanItemStatus,
    note: str | None = None,
    *,
    round_index: int,
    **changes,
) -> RunPlan:
    """One item's ``status`` (and ``note``, kept when ``None``) as a new version.

    Any other field (``changes``) is immutable here: replanning is ``new_plan``.
    """
    if changes:
        raise ValueError("PLAN_ITEM_IMMUTABLE")
    if not any(item.item_id == item_id for item in plan.items):
        raise ValueError("PLAN_ITEM_NOT_FOUND")
    items = tuple(
        PlanItem.model_validate(
            {
                **item.model_dump(),
                "status": status,
                "note": note if note is not None else item.note,
            }
        )
        if item.item_id == item_id
        else item
        for item in plan.items
    )
    return _build(plan.plan_id, plan.version + 1, items, round_index)


class RunPlanStore(Protocol):
    """Content-addressed plan versions of one Run (a repeated ``put`` is a no-op).

    ``activity_id`` is the plan call that stored the version; a re-run of that
    call (same Activity) gets the stored version back from ``for_activity``.
    """

    async def put(
        self, scope: OwnerScope, run_id: UUID, plan: RunPlan, *, activity_id: UUID
    ) -> None: ...

    async def for_activity(
        self, scope: OwnerScope, run_id: UUID, activity_id: UUID
    ) -> RunPlan | None: ...

    async def get(self, scope: OwnerScope, run_id: UUID, digest: str) -> RunPlan | None: ...

    async def head(self, scope: OwnerScope, run_id: UUID) -> RunPlan | None: ...


__all__ = [
    "PLAN_MAX_ITEMS",
    "PlanHead",
    "PlanItem",
    "PlanItemStatus",
    "RunPlan",
    "RunPlanStore",
    "new_plan",
    "plan_digest",
    "plan_id_for",
    "update_item",
]
