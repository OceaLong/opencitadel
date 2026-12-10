"""Model-family thinking table and the compatible plan (never a known-rejected shape)."""

import pytest

from app.domain.models.thinking_compat import (
    ThinkingPlan,
    default_thinking_budget,
    plan_thinking,
    thinking_compatibility,
    thinking_support,
)


@pytest.mark.parametrize(
    ("name", "support"),
    [
        ("claude-opus-5-5", "adaptive_only"),
        ("claude-opus-5", "adaptive_only"),
        ("claude-opus-4-8", "adaptive_only"),
        ("claude-opus-4-7", "adaptive_only"),
        ("claude-sonnet-5-5", "adaptive_only"),
        ("claude-sonnet-5", "adaptive_only"),
        ("claude-haiku-5-5", "adaptive_only"),
        ("claude-fable-5-2", "adaptive_only"),
        ("claude-mythos-preview", "adaptive_only"),
        ("anthropic.claude-opus-5-5", "adaptive_only"),
        ("us.anthropic.claude-sonnet-5-5", "adaptive_only"),
        ("claude-opus-4-6", "both"),
        ("claude-sonnet-4-6", "both"),
        ("claude-haiku-4-5-20251001", "budget_only"),
        ("claude-sonnet-4-5-20250929", "budget_only"),
        ("claude-opus-4-1", "budget_only"),
        ("claude-opus-4-20250514", "budget_only"),
        ("claude-3-7-sonnet-20250219", "budget_only"),
        ("claude-opus-4-5@20251101", "budget_only"),
        ("claude-opus-4.7", "adaptive_only"),
        ("anthropic/claude-opus-4.6", "both"),
        ("openrouter/anthropic/claude-sonnet-4.5", "budget_only"),
        ("claude-opus-4-6:thinking", "both"),
        ("anthropic.claude-3-7-sonnet-20250219-v1:0", "budget_only"),
        ("claude-3-7-sonnet-latest", "budget_only"),
        ("claude-3-5-sonnet-20241022", "none"),
        ("claude-3-opus-20240229", "none"),
        ("claude-3-haiku", "none"),
        ("claude-sonnet-3-5", "none"),
        # Not parseable with confidence: unknown, sent as configured.
        ("claude-opus-4-123", "unknown"),
        ("claude-opus-4.7.1", "unknown"),
        ("claude-opus-47", "unknown"),
        ("myclaude-opus-4-6", "unknown"),
        ("my-proxy-model", "unknown"),
        ("claude-sonnet", "unknown"),
        ("", "unknown"),
    ],
)
def test_thinking_support_table(name, support):
    assert thinking_support(name) == support


def test_default_budget_always_fits_or_is_none():
    assert default_thinking_budget(8192) == 2048
    assert default_thinking_budget(1500) == 1499
    assert default_thinking_budget(1025) == 1024
    assert default_thinking_budget(1024) is None


@pytest.mark.parametrize(
    ("configured", "budget", "max_tokens", "support", "rejected", "expected"),
    [
        # Configured shape accepted: sent unchanged.
        ("adaptive", None, 8192, "adaptive_only", frozenset(), ThinkingPlan("adaptive")),
        ("budget", 4096, 8192, "both", frozenset(), ThinkingPlan("budget", 4096)),
        ("budget", 4096, 8192, "unknown", frozenset(), ThinkingPlan("budget", 4096)),
        # Budget on an adaptive-only model: adaptive, budget dropped (max_tokens unchanged).
        (
            "budget",
            4096,
            8192,
            "adaptive_only",
            frozenset(),
            ThinkingPlan("adaptive", reason="budget_unsupported"),
        ),
        # Adaptive on a budget-only model: the safe default budget, never larger.
        (
            "adaptive",
            None,
            8192,
            "budget_only",
            frozenset(),
            ThinkingPlan("budget", 2048, reason="adaptive_unsupported"),
        ),
        (
            "adaptive",
            None,
            1024,
            "budget_only",
            frozenset(),
            # The table alone never turns thinking off: the configured form is tried.
            ThinkingPlan("adaptive"),
        ),
        (
            "adaptive",
            None,
            1024,
            "budget_only",
            frozenset({"adaptive"}),
            ThinkingPlan(None, reason="no_fitting_budget"),
        ),
        # A budget that no longer fits is never enlarged.
        (
            "budget",
            4096,
            4096,
            "both",
            frozenset(),
            ThinkingPlan("adaptive", reason="budget_unfit"),
        ),
        (
            "budget",
            4096,
            4096,
            "budget_only",
            frozenset(),
            ThinkingPlan(None, reason="no_fitting_budget"),
        ),
        # Learned rejections narrow what the table allows.
        (
            "budget",
            4096,
            8192,
            "unknown",
            frozenset({"budget"}),
            ThinkingPlan("adaptive", reason="budget_unsupported"),
        ),
        (
            "adaptive",
            None,
            8192,
            "unknown",
            frozenset({"adaptive"}),
            ThinkingPlan("budget", 2048, reason="adaptive_unsupported"),
        ),
        (
            "adaptive",
            None,
            8192,
            "adaptive_only",
            frozenset({"adaptive"}),
            # A live refusal overrides a wrong table entry: the other form is tried.
            ThinkingPlan("budget", 2048, reason="adaptive_unsupported"),
        ),
        (
            "budget",
            4096,
            8192,
            "adaptive_only",
            frozenset({"adaptive"}),
            ThinkingPlan("budget", 4096),
        ),
        (
            "budget",
            4096,
            8192,
            "budget_only",
            frozenset({"budget"}),
            ThinkingPlan("adaptive", reason="budget_unsupported"),
        ),
        # No thinking only after both forms were refused live, or without thinking support.
        (
            "budget",
            4096,
            8192,
            "unknown",
            frozenset({"adaptive", "budget"}),
            ThinkingPlan(None, reason="thinking_unsupported"),
        ),
        (
            "adaptive",
            None,
            8192,
            "none",
            frozenset(),
            ThinkingPlan(None, reason="thinking_unsupported"),
        ),
    ],
)
def test_plan_thinking(configured, budget, max_tokens, support, rejected, expected):
    assert (
        plan_thinking(configured, budget, max_tokens, support=support, rejected=rejected)
        == expected
    )


def test_plan_param_shapes():
    assert ThinkingPlan("adaptive").param() == {"type": "adaptive"}
    assert ThinkingPlan("budget", 2048).param() == {"type": "enabled", "budget_tokens": 2048}
    assert ThinkingPlan(None).param() is None


def test_settings_warning_only_when_the_shape_changes():
    assert thinking_compatibility("claude-opus-5-5", "budget", 4096, 8192) == {
        "configured_mode": "budget",
        "effective_mode": "adaptive",
        "effective_budget_tokens": None,
        "reason": "budget_unsupported",
    }
    assert thinking_compatibility("claude-haiku-4-5", "adaptive", None, 8192) == {
        "configured_mode": "adaptive",
        "effective_mode": "budget",
        "effective_budget_tokens": 2048,
        "reason": "adaptive_unsupported",
    }
    assert thinking_compatibility("claude-opus-5-5", "adaptive", None, 8192) is None
    assert thinking_compatibility("claude-sonnet-4-6", "budget", 2048, 8192) is None
    assert thinking_compatibility("my-proxy-model", "budget", 2048, 8192) is None
    assert thinking_compatibility("claude-opus-5-5", None, None, 8192) is None
    assert thinking_compatibility("claude-3-5-sonnet", "adaptive", None, 8192) == {
        "configured_mode": "adaptive",
        "effective_mode": None,
        "effective_budget_tokens": None,
        "reason": "thinking_unsupported",
    }
