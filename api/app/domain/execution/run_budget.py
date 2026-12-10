"""Run-level token cap and child-Run budget fractions (P3-07).

A Run's token usage is accrued by ``RunUsageAccrued`` (the only source of
``RunState.usage_total``) when an activity settles: a model call charges its
provider-reported total (prompt incl. cache reads/writes plus completion incl.
reasoning), or a conservative estimate when the provider reported none; a
child Run charges its ``usage_total`` (its whole delegation tree). Retries
never reset it. Usage settles with the call itself, so the v3 planner, which
stops requesting model calls once usage exceeds the effective cap, overruns
it by at most the round in flight; a call is never cut mid-stream. A
delegated child's cap is a fraction of what its parent has left; the
fractions a Run commits (started, completed or unknown delegations; refusals
release theirs) sum to at most 1.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

RUN_TOKEN_CAP_EXCEEDED = "RUN_TOKEN_CAP_EXCEEDED"
DELEGATION_BUDGET_INVALID = "DELEGATION_BUDGET_INVALID"
BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
# A delegation refused before any child was admitted: its fraction is released.
DELEGATION_REFUSED = "DELEGATION_REFUSED"
# Float sums of decimal fractions (0.6 + 0.3 + 0.1) must not read as > 1.
_FRACTION_EPSILON = 1e-9


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def effective_run_token_cap(semantic_payload: Mapping[str, object], policy_cap: int) -> int:
    """The Run's cap: a delegated child's frozen ``run_token_cap``, never above policy."""
    frozen = _count(semantic_payload.get("run_token_cap"))
    return policy_cap if frozen is None else min(frozen, policy_cap)


def effective_max_rounds(semantic_payload: Mapping[str, object], policy_rounds: int) -> int:
    """The Run's model rounds: a delegated child's ``max_rounds``, never above policy."""
    frozen = _count(semantic_payload.get("max_rounds"))
    return policy_rounds if not frozen else min(frozen, policy_rounds)


def child_token_cap(parent_cap: int, fraction: float, parent_used: int = 0) -> int:
    """A child's cap: ``fraction`` of the parent's remaining tokens (rounded down)."""
    return int(max(0, parent_cap - parent_used) * fraction)


def validate_budget_fraction(
    requested: object, committed: Iterable[float], *, default: float
) -> float | str:
    """The delegation's fraction, or ``DELEGATION_BUDGET_INVALID``.

    ``requested`` absent means the policy default. A fraction outside (0, 1],
    or one that would take the Run's handed-out fractions (``committed``:
    started and completed delegations) above 1, is invalid.
    """
    if requested is None:
        fraction = default
    elif isinstance(requested, bool) or not isinstance(requested, int | float):
        return DELEGATION_BUDGET_INVALID
    else:
        fraction = float(requested)
    if not 0 < fraction <= 1:
        return DELEGATION_BUDGET_INVALID
    if fraction + sum(committed) > 1 + _FRACTION_EPSILON:
        return DELEGATION_BUDGET_INVALID
    return fraction


__all__ = [
    "BUDGET_EXHAUSTED",
    "DELEGATION_BUDGET_INVALID",
    "DELEGATION_REFUSED",
    "RUN_TOKEN_CAP_EXCEEDED",
    "child_token_cap",
    "effective_max_rounds",
    "effective_run_token_cap",
    "validate_budget_fraction",
]
