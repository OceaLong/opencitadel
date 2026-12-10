"""Parent → child cascades of delegated Runs (P3-07).

A cancelled parent cancels every child it delegated that may still run
(``started``, or ``unknown``: its activity outcome is unknown and the child
holds the facts), and withdraws each such child's grant first. A revoked
parent grant revokes the same children's grants. Children cascade to their own
children when their cancellation / revocation is applied, so the whole tree
follows the root.

The formal projector derives the cascades from the parent's events and writes
them as outbox rows in its projection transaction (a rebuild never re-sends);
the outbox dispatcher delivers each row at least once through
:class:`DelegationCascadePort`. Command identities are deterministic, so a
redelivery is absorbed by the command inbox.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import cache
from typing import Literal, Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from app.domain.execution.commands import RegisteredCommand
from app.domain.execution.events import StoredEvent
from app.domain.execution.run import RunAggregate, RunState

logger = logging.getLogger(__name__)

# Outbox destination of a parent → child cascade row.
DELEGATION_CASCADE_DESTINATION = "run.delegation_cascade"
# CancelRun reason and grant revocation reasons of a cascade.
PARENT_CANCELLED = "parent_cancelled"
PARENT_REVOKED = "parent_revoked"
# A cancelled Run's own grant (the same reason AgentService.stop_session uses).
RUN_CANCELLED = "run_cancelled"
# Delegations whose child may still run: started, or settled unknown.
CASCADING_DELEGATION_STATUSES = frozenset({"started", "unknown"})

CascadeAction = Literal["cancel", "revoke"]


@cache
def _cancel_version() -> int:
    return RunAggregate().command_registry.latest_version("CancelRun")


def _unsettled_children(state: RunState, event: StoredEvent) -> tuple[UUID, ...]:
    if event.stream_type != "run" or event.stream_id != str(state.run_id):
        return ()
    return tuple(
        item.child_run_id
        for item in state.delegations
        if item.status in CASCADING_DELEGATION_STATUSES
    )


def cascade_cancellations(state: RunState, event: StoredEvent) -> tuple[RegisteredCommand, ...]:
    """``CancelRun(parent_cancelled)`` for each child a ``RunCancelled`` parent leaves running.

    ``state`` is the parent's state after ``event``; ``RunCancelled`` keeps the
    delegations as they were (its delegating activity is cancelled, never
    settled), so every ``started`` / ``unknown`` one still names its child.
    """
    if event.event_type != "RunCancelled":
        return ()
    return tuple(
        RegisteredCommand(
            command_id=uuid5(
                NAMESPACE_URL, f"opencitadel:cascade-cancel:{event.event_id}:{child_run_id}"
            ),
            command_type="CancelRun",
            command_schema_version=_cancel_version(),
            run_id=child_run_id,
            expected_stream_version=None,
            payload={"reason": PARENT_CANCELLED},
        )
        for child_run_id in _unsettled_children(state, event)
    )


def cascade_revocations(state: RunState, event: StoredEvent) -> tuple[UUID, ...]:
    """Children whose grant a parent's ``GrantRevoked`` withdraws too."""
    if event.event_type != "GrantRevoked":
        return ()
    return _unsettled_children(state, event)


@dataclass(frozen=True)
class DelegationCascade:
    """One child's cascade as persisted in its outbox row."""

    action: CascadeAction
    parent_run_id: UUID
    child_run_id: UUID
    # Grant revocation reason (``parent_cancelled`` / ``parent_revoked``).
    reason: str
    owner_user_id: str | None
    team_id: str | None
    correlation_id: UUID
    # The child's CancelRun (``cancel`` only).
    command: RegisteredCommand | None = None


def cascade_outbox_rows(state: RunState, event: StoredEvent) -> tuple[tuple[str, dict], ...]:
    """``(dedupe_key, payload)`` outbox rows for the cascades ``event`` causes."""
    scope = {"owner_user_id": event.owner_user_id, "team_id": event.team_id}
    common = {
        "parent_run_id": str(state.run_id),
        "correlation_id": str(event.correlation_id),
        **scope,
    }
    rows: list[tuple[str, dict]] = [
        (
            f"{DELEGATION_CASCADE_DESTINATION}:{command.command_id}",
            {
                **common,
                "action": "cancel",
                "child_run_id": str(command.run_id),
                "reason": PARENT_CANCELLED,
                "command": command.model_dump(mode="json"),
            },
        )
        for command in cascade_cancellations(state, event)
    ]
    revocations = [(child, PARENT_REVOKED) for child in cascade_revocations(state, event)]
    if event.event_type == "RunCancelled" and event.stream_id == str(state.run_id):
        # Every cancelled Run's own grant too, whatever path cancelled it: the
        # delegate admission guard then refuses a child still being admitted.
        revocations.append((state.run_id, RUN_CANCELLED))
    for target_run_id, reason in revocations:
        identity = uuid5(
            NAMESPACE_URL, f"opencitadel:cascade-revoke:{event.event_id}:{target_run_id}"
        )
        rows.append(
            (
                f"{DELEGATION_CASCADE_DESTINATION}:{identity}",
                {
                    **common,
                    "action": "revoke",
                    "child_run_id": str(target_run_id),
                    "reason": reason,
                },
            )
        )
    return tuple(rows)


def decode_cascade(payload: object) -> DelegationCascade:
    """Rebuild a cascade from its row; a bad row is a ``ValueError`` (retried, then parked)."""
    if not isinstance(payload, dict):
        raise ValueError("delegation cascade row is missing its payload")  # noqa: TRY004
    try:
        action = payload["action"]
        if action not in {"cancel", "revoke"}:
            raise ValueError("unknown action")
        command = (
            RegisteredCommand.model_validate(payload["command"]) if action == "cancel" else None
        )
        child_run_id = UUID(str(payload["child_run_id"]))
        if command is not None and (
            command.command_type != "CancelRun" or command.run_id != child_run_id
        ):
            raise ValueError("command does not cancel the child")
        owner_user_id = payload.get("owner_user_id") or None
        team_id = payload.get("team_id") or None
        if (owner_user_id is None) == (team_id is None):
            raise ValueError("invalid scope")
        return DelegationCascade(
            action=action,
            parent_run_id=UUID(str(payload["parent_run_id"])),
            child_run_id=child_run_id,
            reason=str(payload["reason"]),
            owner_user_id=owner_user_id,
            team_id=team_id,
            correlation_id=UUID(str(payload["correlation_id"])),
            command=command,
        )
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError(f"invalid delegation cascade payload: {type(error).__name__}") from None


class DelegationCascadePort(Protocol):
    async def revoke_child_grant(self, cascade: DelegationCascade) -> bool:
        """Revoke the child's live grant and record ``RevokeGrant`` (False: none live)."""
        ...

    async def submit_cancel(self, cascade: DelegationCascade) -> None:
        """Write the child's ``CancelRun`` to the command inbox."""
        ...


async def deliver_cascade(port: DelegationCascadePort, cascade: DelegationCascade) -> None:
    """Deliver one cascade row.

    ``cancel``: the child's authority is withdrawn first (from then on none of
    its approved calls sends). A failed revocation never delays the
    cancellation, as in ``AgentService.stop_session``: the CancelRun goes out
    now and the row then fails, so the outbox retries it until the grant is
    revoked (or none is live); the redelivered CancelRun dedupes in the inbox.
    ``revoke``: a failure propagates, so the outbox retries the row with backoff.
    """
    if cascade.action == "revoke":
        await port.revoke_child_grant(cascade)
        return
    try:
        await port.revoke_child_grant(cascade)
    except Exception as error:
        logger.warning(
            "child grant revocation failed before cascading cancel child=%s parent=%s",
            cascade.child_run_id,
            cascade.parent_run_id,
            exc_info=True,
        )
        await port.submit_cancel(cascade)
        raise RuntimeError("child grant revocation pending; cascade row retried") from error
    await port.submit_cancel(cascade)


__all__ = [
    "CASCADING_DELEGATION_STATUSES",
    "DELEGATION_CASCADE_DESTINATION",
    "PARENT_CANCELLED",
    "PARENT_REVOKED",
    "RUN_CANCELLED",
    "DelegationCascade",
    "DelegationCascadePort",
    "cascade_cancellations",
    "cascade_outbox_rows",
    "cascade_revocations",
    "decode_cascade",
    "deliver_cascade",
]
