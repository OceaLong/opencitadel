"""The Run's recorded plan as a protected context source (P3-08).

Preparation adds the version ``RunState.plan_head`` names (one row read by
digest, never the version history) as kind ``plan``, ``protected=True``: the
compiler places it right after the platform instructions and never hands it to
compaction, so a summary cannot rewrite it. Source validation recomputes the
same source from the owning Run's recorded head.

The text is a deterministic rendering of the items. It names no plan id and no
digest (both derive from the run id), so the model input stays Run-independent;
the internal ``source_id`` carries them. Plan text is model-authored content
the kernel holds, not external tool output: it is not fenced as untrusted.
"""

from __future__ import annotations

from app.domain.execution.context_models import (
    ContextMessage,
    ContextSource,
    ContextSourceRef,
    context_digest,
)
from app.domain.execution.run_plan import RunPlan
from app.infrastructure.execution.postgres_run_plans import get_plan

PREFIX = "plan:"


def _line(value: str) -> str:
    return " ".join(value.split())


def plan_text(plan: RunPlan) -> str:
    lines = [
        (
            f"Current plan (version {plan.version}; update items with plan_update, "
            "replan with plan_write):"
        )
    ]
    for item in plan.items:
        line = f"- {item.item_id} [{item.status}] {_line(item.title)}"
        if item.depends_on:
            line += f" (after: {', '.join(item.depends_on)})"
        lines.append(line)
        if item.note:
            lines.append(f"  note: {_line(item.note)}")
    return "\n".join(lines)


def plan_source(plan: RunPlan, *, run_id, scope_key: str, epoch: str) -> ContextSource:
    message = ContextMessage(role="user", content=plan_text(plan))
    digest = context_digest([message.model_dump(mode="json")])
    return ContextSource(
        ref=ContextSourceRef(
            source_id=f"{PREFIX}{plan.digest}:{run_id}",
            scope_key=scope_key,
            run_id=run_id,
            kind="plan",
            digest=digest,
            formal_position=0,
            authorization_epoch=epoch,
        ),
        messages=(message,),
        messages_digest=digest,
        protected=True,
    )


async def head_plan_source(session, scope, state, *, scope_key: str, epoch: str):
    """The source of ``state``'s recorded plan head, or None before the first version."""
    head = state.plan_head
    if head is None:
        return None
    plan = await get_plan(session, scope, state.run_id, head.digest)
    if plan is None or plan.head() != head:
        raise ValueError("CONTEXT_SOURCE_UNAVAILABLE")
    return plan_source(plan, run_id=state.run_id, scope_key=scope_key, epoch=epoch)


__all__ = ["PREFIX", "head_plan_source", "plan_source", "plan_text"]
