"""Which thinking request shape a Claude model accepts, and the compatible fallback.

Facts (Anthropic Messages API, current docs):

- Fable / Mythos (all), Opus 4.7 and later, Sonnet 5 and later, Haiku 5.5 accept
  only adaptive thinking; ``{"type": "enabled", "budget_tokens": N}`` is a 400.
- Opus 4.6 and Sonnet 4.6 accept adaptive (recommended) and, deprecated, budget.
- Older models (Haiku 4.5, Sonnet 4.5, Opus 4.5 and earlier, Claude 3.7) accept
  only the budget shape; ``{"type": "adaptive"}`` is a 400. Budget must be at
  least 1024 and below ``max_tokens``.

- Claude 3.x other than 3.7 has no extended thinking: no thinking is sent.

Anything the table cannot place confidently (proxies, aliases, future names,
unparseable versions) is ``unknown`` and sent as configured. A live
thinking-shape 400 is learned per process and overrides the table: once a form
was refused, planning treats the model as ``unknown`` minus the refused forms,
so a wrong table entry can recover instead of silently not thinking.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

ThinkingForm = Literal["adaptive", "budget"]
ThinkingSupport = Literal["adaptive_only", "both", "budget_only", "none", "unknown"]

MIN_THINKING_BUDGET = 1024
DEFAULT_THINKING_BUDGET = 2048

_ALLOWED: dict[ThinkingSupport, frozenset[str]] = {
    "adaptive_only": frozenset({"adaptive"}),
    "both": frozenset({"adaptive", "budget"}),
    "budget_only": frozenset({"budget"}),
    "none": frozenset(),
    "unknown": frozenset({"adaptive", "budget"}),
}

# What may follow a version: nothing, a date snapshot, or a non-numeric suffix.
# A name that fits none of these (``claude-opus-4-123``, ``claude-opus-4.7.1``)
# does not match at all and stays unknown.
_TAIL = r"(?=(?:[-@]\d{8})?(?:$|[@:/_\[]|-[a-z]))"
# claude-opus-4-6, claude-opus-4.7, anthropic.claude-sonnet-5-5,
# anthropic/claude-opus-4.6, claude-haiku-4-5-20251001, claude-opus-4-5@20251101,
# claude-fable-5-2, claude-mythos-preview.
_CURRENT = re.compile(
    r"(?:^|[^a-z0-9])claude-(opus|sonnet|haiku|fable|mythos)"
    r"(?:-(\d)(?:[-.](\d{1,2}))?)?" + _TAIL
)
# Legacy naming: claude-3-7-sonnet-20250219, claude-3-5-haiku-..., claude-3-opus-...
_LEGACY = re.compile(r"(?:^|[^a-z0-9])claude-(\d)(?:[-.](\d{1,2}))?-(opus|sonnet|haiku)" + _TAIL)


def _version_support(version: tuple[int, int]) -> ThinkingSupport:
    if version >= (4, 7):
        return "adaptive_only"
    if version == (4, 6):
        return "both"
    if version >= (4, 0) or version == (3, 7):
        return "budget_only"
    return "none"


def thinking_support(model_name: str) -> ThinkingSupport:
    """The thinking shapes a model accepts, from its name alone."""
    name = (model_name or "").lower()
    match = _CURRENT.search(name)
    if match is not None:
        family, major, minor = match.group(1), match.group(2), match.group(3)
        if family in {"fable", "mythos"}:
            return "adaptive_only"
        if major is None:
            return "unknown"
        return _version_support((int(major), int(minor or 0)))
    match = _LEGACY.search(name)
    if match is not None:
        return _version_support((int(match.group(1)), int(match.group(2) or 0)))
    return "unknown"


def default_thinking_budget(max_tokens: int) -> int | None:
    """A budget that always fits (``1024 <= n < max_tokens``), or None when none does."""
    budget = min(DEFAULT_THINKING_BUDGET, max_tokens - 1)
    return budget if budget >= MIN_THINKING_BUDGET else None


@dataclass(frozen=True)
class ThinkingPlan:
    """The thinking actually sent: a form with its budget, or no thinking at all."""

    form: ThinkingForm | None
    budget_tokens: int | None = None
    # Why the plan differs from the configuration (None when it does not).
    reason: str | None = None

    def param(self) -> dict | None:
        if self.form == "adaptive":
            return {"type": "adaptive"}
        if self.form == "budget":
            return {"type": "enabled", "budget_tokens": self.budget_tokens}
        return None


def plan_thinking(
    configured: ThinkingForm,
    budget_tokens: int | None,
    max_tokens: int,
    *,
    support: ThinkingSupport,
    rejected: frozenset[str] = frozenset(),
) -> ThinkingPlan:
    """The compatible plan for a configured form; never a shape known to be rejected.

    ``rejected`` holds forms the provider refused live for this model; once any
    was refused the table no longer applies (``unknown`` minus ``rejected``).
    The configured form wins when allowed; otherwise the other form. No
    thinking only for a model without thinking, after both forms were refused,
    or when a refused adaptive leaves no fitting budget. Budget never grows:
    a configured budget is kept, a fallback budget is the safe default.
    """
    if support == "none":
        return ThinkingPlan(None, reason="thinking_unsupported")
    allowed = _ALLOWED["unknown" if rejected else support] - rejected
    fits = budget_tokens is not None and MIN_THINKING_BUDGET <= budget_tokens < max_tokens
    if configured == "adaptive":
        if "adaptive" in allowed:
            return ThinkingPlan("adaptive")
        budget = default_thinking_budget(max_tokens) if "budget" in allowed else None
        if budget is not None:
            return ThinkingPlan("budget", budget, reason="adaptive_unsupported")
        if not rejected:
            # The table alone never turns thinking off: try the configured form.
            return ThinkingPlan("adaptive")
        reason = "no_fitting_budget" if "budget" in allowed else "thinking_unsupported"
        return ThinkingPlan(None, reason=reason)
    if "budget" in allowed and fits:
        return ThinkingPlan("budget", budget_tokens)
    if "adaptive" in allowed:
        reason = "budget_unsupported" if "budget" not in allowed else "budget_unfit"
        return ThinkingPlan("adaptive", reason=reason)
    # A budget that does not fit is a value error, never sent; nothing else is allowed.
    reason = "no_fitting_budget" if "budget" in allowed else "thinking_unsupported"
    return ThinkingPlan(None, reason=reason)


def thinking_compatibility(
    model_name: str,
    configured: ThinkingForm | None,
    budget_tokens: int | None,
    max_tokens: int,
) -> dict | None:
    """Settings warning: what an Anthropic call sends instead of the configured form."""
    if configured is None:
        return None
    plan = plan_thinking(
        configured, budget_tokens, max_tokens, support=thinking_support(model_name)
    )
    if plan.reason is None:
        return None
    return {
        "configured_mode": configured,
        "effective_mode": plan.form,
        "effective_budget_tokens": plan.budget_tokens,
        "reason": plan.reason,
    }


__all__ = [
    "DEFAULT_THINKING_BUDGET",
    "MIN_THINKING_BUDGET",
    "ThinkingForm",
    "ThinkingPlan",
    "ThinkingSupport",
    "default_thinking_budget",
    "plan_thinking",
    "thinking_compatibility",
    "thinking_support",
]
