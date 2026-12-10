"""Pure scheduling rules for one declared round batch (no I/O, deterministic)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

SERIAL_GROUPS = frozenset({"filesystem", "shell", "browser", "plan"})
SERIAL_EFFECTS = frozenset({"external_write", "interactive"})


@dataclass(frozen=True)
class RoundCall:
    activity_id: UUID
    invocation_id: UUID | None
    tool_name: str
    concurrency_group: str
    effect: str
    requires_approval: bool


def dispatchable(
    calls: Sequence[RoundCall],
    *,
    active: frozenset[UUID],
    terminal: frozenset[UUID],
    approved: frozenset[UUID],
    parallel_limit: int,
) -> tuple[RoundCall, ...]:
    """Return the calls that may be requested now, in declaration order.

    A non-terminal serial-effect call is a barrier: nothing declared after it
    is released until it is terminal.
    """
    result: list[RoundCall] = []
    blocked_groups: set[str] = set()
    all_prior_terminal = True
    for call in calls:
        aid = call.activity_id
        if aid in terminal:
            continue
        is_serial_effect = call.effect in SERIAL_EFFECTS
        if is_serial_effect:
            if (
                all_prior_terminal
                and not active
                and aid not in active
                and (not call.requires_approval or aid in approved)
                and parallel_limit >= 1
            ):
                return (call,)
            break
        group_blocked = (
            call.concurrency_group in SERIAL_GROUPS and call.concurrency_group in blocked_groups
        )
        if call.concurrency_group in SERIAL_GROUPS:
            blocked_groups.add(call.concurrency_group)
        all_prior_terminal = False
        if aid in active or group_blocked:
            continue
        if call.requires_approval and aid not in approved:
            continue
        if len(active) + len(result) >= parallel_limit:
            continue
        result.append(call)
    return tuple(result)


def round_complete(calls: Sequence[RoundCall], terminal: frozenset[UUID]) -> bool:
    return all(call.activity_id in terminal for call in calls)
