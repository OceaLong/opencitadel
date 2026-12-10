"""Build verified execution context from formal Run state."""

from __future__ import annotations

from typing import Protocol
from uuid import UUID

from pydantic import ValidationError

from app.domain.execution.context import RunExecutionContext
from app.domain.execution.run import RunState, validated_run_policy_snapshot
from app.domain.models.scope import OwnerScope
from app.domain.runtime_policy.errors import RuntimePolicyIntegrityError

_INVALID_CONTEXT = "POLICY_SNAPSHOT_INVALID"


class RunContextUnavailableError(Exception):
    """The Run context is temporarily missing (projection rebuild in flight).

    Raised by a context source when the Run projection row is absent *because*
    the scope's formal projection is being rebuilt (K4-1/P2-14). The activity
    worker treats it as a transient fault and defers the claim with backoff
    instead of settling the activity as permanently failed. Defined at the
    application layer so the infrastructure source can raise it and the worker
    can match on it without either importing the other's internals.
    """


class RunContextSource(Protocol):
    async def load(self, run_id: UUID) -> RunExecutionContext: ...


def _ancestor_run_ids(state: RunState) -> tuple[UUID, ...]:
    """Root-first ancestors: the admission-frozen chain plus the parent (P3-07)."""
    frozen = state.semantic_payload.get("ancestor_run_ids")
    chain = [UUID(str(item)) for item in frozen] if isinstance(frozen, list | tuple) else []
    if state.parent_run_id is not None:
        chain.append(state.parent_run_id)
    return tuple(dict.fromkeys(item for item in chain if item != state.run_id))


def run_execution_context(state: RunState) -> RunExecutionContext:
    """Fail closed unless state contains one complete admitted Run identity."""
    try:
        if state.family is None or state.correlation_id is None:
            raise ValueError("Run is not created")
        if (state.owner_user_id is None) == (state.team_id is None):
            raise ValueError("Run owner scope is invalid")
        snapshot = validated_run_policy_snapshot(state)
        owner_scope = (
            OwnerScope.personal(state.owner_user_id)
            if state.owner_user_id is not None
            else OwnerScope.team("execution-kernel", state.team_id or "")
        )
        return RunExecutionContext(
            run_id=state.run_id,
            family=state.family,
            definition_pin=state.definition_pin,
            definition_manifest=state.definition_manifest,
            owner_scope=owner_scope,
            policy_snapshot=snapshot,
            correlation_id=state.correlation_id,
            source_entity_type=state.source_entity_type,
            source_entity_id=state.source_entity_id,
            exposed_deferred_tools=state.exposed_deferred_tools,
            ancestor_run_ids=_ancestor_run_ids(state),
            plan_head=state.plan_head,
        )
    except (RuntimePolicyIntegrityError, ValidationError, ValueError) as exc:
        raise RuntimePolicyIntegrityError(_INVALID_CONTEXT) from exc


__all__ = ["RunContextSource", "RunContextUnavailableError", "run_execution_context"]
