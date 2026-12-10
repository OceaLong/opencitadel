"""``execution_tool_exposure``: the tools each Run exposed, rebuilt from formal events (P3-06).

Writes (formal projector, kernel role): a context preparation's public
``exposure`` adds the round's core tools; ``ToolExposureChanged`` adds the
``tool_search`` hits. One row per (Run, tool), the first round wins, so a
replay or rebuild of the same events is a no-op.

Reads (execution view, API role, tenant RLS): the projected rows plus the
newest exposure plan, which the activity projection keeps on the context
preparation that published it (reason and unexposed deferred catalog).
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.execution import activity_types
from app.domain.execution.events import StoredEvent
from app.infrastructure.execution.models import (
    ExecutionActivityProjectionORM,
    ExecutionToolExposureORM,
)

_MAX_TOOL_NAME = 255


def public_exposure(event: StoredEvent) -> dict[str, Any] | None:
    """The exposure plan a completed context preparation published, if any."""
    if event.event_type != "ActivityCompleted":
        return None
    data = event.public_payload.get("public_data")
    exposure = data.get("exposure") if isinstance(data, dict) else None
    return exposure if isinstance(exposure, dict) else None


def _exposed(event: StoredEvent) -> tuple[str, int, list[str]] | None:
    if event.event_type == "ToolExposureChanged":
        payload = event.public_payload
        return "search", int(payload["round_index"]), list(payload["tool_names"])
    exposure = public_exposure(event)
    if exposure is None:
        return None
    current = exposure.get("round")
    names = exposure.get("core")
    return (
        "core",
        current if type(current) is int and current >= 0 else 0,
        list(names) if isinstance(names, list) else [],
    )


async def project_tool_exposure(session: AsyncSession, event: StoredEvent, run_id: UUID) -> None:
    exposed = _exposed(event)
    if exposed is None:
        return
    source, round_index, names = exposed
    rows = [
        {
            "run_id": run_id,
            "tool_name": name,
            "round_index": round_index,
            "source": source,
            "recorded_at": event.occurred_at,
            "owner_user_id": event.owner_user_id,
            "team_id": event.team_id,
        }
        for name in dict.fromkeys(names)
        if isinstance(name, str) and 0 < len(name) <= _MAX_TOOL_NAME
    ]
    if not rows:
        return
    await session.execute(
        pg_insert(ExecutionToolExposureORM)
        .values(rows)
        .on_conflict_do_nothing(index_elements=["run_id", "tool_name"])
    )


async def read_tool_exposure(session: AsyncSession, run_id: UUID) -> dict[str, Any]:
    """``{"rows": [(tool_name, source, round_index)], "plan": newest plan or None}``."""
    rows = (
        await session.execute(
            select(
                ExecutionToolExposureORM.tool_name,
                ExecutionToolExposureORM.source,
                ExecutionToolExposureORM.round_index,
            )
            .where(ExecutionToolExposureORM.run_id == run_id)
            .order_by(ExecutionToolExposureORM.round_index, ExecutionToolExposureORM.tool_name)
        )
    ).all()
    plan = await session.scalar(
        select(ExecutionActivityProjectionORM.state["exposure"])
        .where(
            ExecutionActivityProjectionORM.run_id == run_id,
            ExecutionActivityProjectionORM.activity_type == activity_types.CONTEXT_PREPARE,
            ExecutionActivityProjectionORM.status == "succeeded",
            ExecutionActivityProjectionORM.state.has_key("exposure"),
        )
        .order_by(ExecutionActivityProjectionORM.last_event_position.desc())
        .limit(1)
    )
    return {
        "rows": [(row.tool_name, row.source, row.round_index) for row in rows],
        "plan": plan if isinstance(plan, dict) else None,
    }


__all__ = ["project_tool_exposure", "public_exposure", "read_tool_exposure"]
