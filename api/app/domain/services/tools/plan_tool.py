"""``plan_write`` / ``plan_update`` (spec ``plan.write`` / ``plan.update``, P3-08).

Function names cannot contain dots, so the spec names are registered as
``plan_write`` / ``plan_update`` (like ``tool_search``). Both only change the
Run's own plan (``PLAN_KERNEL_STATE``: approval-free, serial ``plan`` group).
Every version is stored content-addressed before the result returns; the new
head travels as trusted kernel state (``kernel_state``), which the catalog
adapter attaches and the v3 planner turns into ``RecordPlanVersion``.

The model sees the plan it authored (its own content, not tool output, so it
is not fenced as untrusted), without the Run-specific plan id or digest.

Base version: exactly the ``plan_base`` the v3 planner put in the tool-call
input -- the recorded head plus the versions of succeeded plan calls earlier in
the same round (plan calls of one round run serially). A base the store does
not hold, or older than the recorded head, is refused (``PLAN_BASE_MISMATCH``);
a version stored by a call that then failed is never built on. Without the
planner's round/base the call fails closed (``ToolPreparationFailed``).
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.domain.execution.run_plan import (
    PLAN_MAX_ITEMS,
    PlanHead,
    RunPlan,
    RunPlanStore,
    new_plan,
    update_item,
)
from app.domain.execution.tool_contract import ToolPreparationFailed
from app.domain.models.scope import OwnerScope
from app.domain.models.tool_result import ToolResult
from app.domain.services.tools.base import BaseTool, tool
from app.domain.services.tools.capability_policy import PLAN_KERNEL_STATE
from app.domain.services.tools.errors import ToolInvocationError

PLAN_PACK = "plan"
PLAN_WRITE = "plan_write"
PLAN_UPDATE = "plan_update"
# Catalog payload key tool.call fills from the planner's tool-call input
# (``round`` and ``plan_base``) for plan calls.
PLAN_CALL_INPUT = "_plan_call"
_STATUSES = ["pending", "in_progress", "done", "blocked", "skipped"]
# The arguments each tool accepts; anything else is refused, never dropped.
_ARGUMENTS = {
    PLAN_WRITE: frozenset({"items"}),
    PLAN_UPDATE: frozenset({"item_id", "status", "note"}),
}


def _mismatch(reason: str) -> ToolInvocationError:
    return ToolInvocationError(f"PLAN_BASE_MISMATCH: {reason}", kind="execution_failed")


def _invalid(error: Exception) -> ToolInvocationError:
    """A model-correctable failed result: the plan code plus the first invalid field."""
    if isinstance(error, ValidationError):
        first = error.errors()[0]
        reason = str(first.get("ctx", {}).get("error", "")) or str(first.get("msg", ""))
        code = reason if reason.startswith("PLAN_") else "PLAN_INVALID"
        where = ".".join(str(part) for part in first.get("loc", ()))
        detail = reason if code == "PLAN_INVALID" else ""
        message = ": ".join(part for part in (code, where, detail) if part)
        return ToolInvocationError(message, kind="invalid_arguments")
    return ToolInvocationError(str(error), kind="invalid_arguments")


class _PlanBase(BaseModel):
    """The version the planner expects this call to build on (``plan_base``)."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    version: int = Field(ge=1)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def _call_input(raw: object) -> tuple[int, _PlanBase | None] | None:
    """(round, expected base) from the planner's tool-call input, or None if unusable."""
    if not isinstance(raw, dict) or "plan_base" not in raw:
        return None
    round_index = raw.get("round")
    if type(round_index) is not int or round_index < 0:
        return None
    base = raw["plan_base"]
    if base is None:
        return round_index, None
    try:
        return round_index, _PlanBase.model_validate(base)
    except ValidationError:
        return None


class PlanTool(BaseTool):
    name = PLAN_PACK

    def __init__(
        self,
        *,
        store: RunPlanStore,
        scope: OwnerScope,
        run_id: UUID,
        committed: PlanHead | None,
        call_input: object,
        activity_id: UUID | None,
    ) -> None:
        super().__init__()
        self._store = store
        self._scope = scope
        self._run_id = run_id
        self._committed = committed
        self._call = _call_input(call_input)
        self._activity_id = activity_id
        self._produced: RunPlan | None = None

    async def invoke(self, tool_name: str, **kwargs) -> ToolResult:
        allowed = _ARGUMENTS.get(tool_name)
        if allowed is not None:
            extra = sorted(set(kwargs) - allowed)
            if extra:
                code = (
                    "PLAN_ITEM_IMMUTABLE" if tool_name == PLAN_UPDATE else "PLAN_ARGUMENT_UNKNOWN"
                )
                raise ToolInvocationError(f"{code}: {', '.join(extra)}", kind="invalid_arguments")
        return await super().invoke(tool_name, **kwargs)

    def _prepared(self) -> tuple[int, _PlanBase | None, UUID]:
        # Fail closed: without the planner's round and expected base (or an
        # Activity identity) no version is built (TOOL_PREPARATION_FAILED).
        if self._call is None or self._activity_id is None:
            raise ToolPreparationFailed("plan_call_input_unavailable")
        return (*self._call, self._activity_id)

    async def _base(self, expected: _PlanBase | None) -> RunPlan | None:
        committed = self._committed
        if expected is None:
            if committed is not None:
                raise _mismatch("the recorded plan is missing from the expected base")
            return None
        if committed is not None and expected.version < committed.version:
            raise _mismatch("the expected base is older than the recorded plan")
        plan = await self._store.get(self._scope, self._run_id, expected.digest)
        if plan is None or plan.version != expected.version:
            raise _mismatch("the expected base version is not stored")
        return plan

    async def _produce(self, build) -> RunPlan:
        round_index, expected, activity_id = self._prepared()
        # A re-run of the same Activity returns the version it already stored.
        plan = await self._store.for_activity(self._scope, self._run_id, activity_id)
        if plan is None:
            plan = build(await self._base(expected), round_index)
            await self._store.put(self._scope, self._run_id, plan, activity_id=activity_id)
        self._produced = plan
        return plan

    @tool(
        name=PLAN_WRITE,
        description=(
            "Write the plan for this task: the first version, or a replan that replaces "
            "the current items (a new version; earlier versions are kept). Use plan_update "
            "to change one item's status."
        ),
        parameters={
            "items": {
                "type": "array",
                "minItems": 1,
                "maxItems": PLAN_MAX_ITEMS,
                "description": "Ordered plan steps.",
                "items": {
                    "type": "object",
                    "properties": {
                        "item_id": {"type": "string", "minLength": 1, "maxLength": 64},
                        "title": {"type": "string", "minLength": 1, "maxLength": 200},
                        "status": {"type": "string", "enum": _STATUSES},
                        "note": {"type": "string", "maxLength": 1000},
                        "depends_on": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "item_ids this step waits for.",
                        },
                    },
                    "required": ["item_id", "title"],
                },
            },
        },
        required=["items"],
        policy=PLAN_KERNEL_STATE,
    )
    async def plan_write(self, items: list[dict[str, Any]]) -> ToolResult[dict]:
        def build(previous, round_index):
            try:
                return new_plan(self._run_id, items, round_index=round_index, previous=previous)
            except ValueError as error:
                raise _invalid(error) from error

        plan = await self._produce(build)
        return ToolResult(success=True, data=plan.model_view())

    @tool(
        name=PLAN_UPDATE,
        description=(
            "Update one plan item's status (and optionally its note). Titles, ids and "
            "dependencies do not change here; replan with plan_write instead."
        ),
        parameters={
            "item_id": {"type": "string", "minLength": 1, "maxLength": 64},
            "status": {"type": "string", "enum": _STATUSES},
            "note": {"type": "string", "maxLength": 1000},
        },
        required=["item_id", "status"],
        policy=PLAN_KERNEL_STATE,
    )
    async def plan_update(
        self, item_id: str, status: str, note: str | None = None
    ) -> ToolResult[dict]:
        def build(previous, round_index):
            if previous is None:
                raise ToolInvocationError("PLAN_NOT_FOUND: write a plan first", kind="not_found")
            try:
                return update_item(previous, item_id, status, note, round_index=round_index)
            except ValueError as error:
                raise _invalid(error) from error

        plan = await self._produce(build)
        if not any(item.item_id == item_id for item in plan.items):
            raise ToolInvocationError("PLAN_ITEM_NOT_FOUND", kind="invalid_arguments")
        # Only the new version and the changed item: the full plan stays bounded
        # to plan_write results (and, from Task 24, the protected plan source).
        return ToolResult(success=True, data=plan.item_view(item_id))

    def kernel_state(self, tool_name: str, result: ToolResult | None) -> dict[str, Any] | None:
        """Kernel state for the trusted adapter: the plan version this call stored."""
        if tool_name not in {PLAN_WRITE, PLAN_UPDATE} or self._produced is None:
            return None
        if result is None or result.success is not True:
            return None
        return {"plan_head": self._produced.head().model_dump(mode="json")}


__all__ = ["PLAN_CALL_INPUT", "PLAN_PACK", "PLAN_UPDATE", "PLAN_WRITE", "PlanTool"]
