"""Evaluation gate: versioned thresholds evaluated over replay_full scores, fail closed.

Only identifiers, counts, scores and fixed reason codes reach a report. Subject
outputs, prompts and free-text reasons never do: any reason that is not a code is
replaced, and a replay mismatch keeps only its reason, JSON Pointer and digests.
"""

import math
import re
from collections.abc import Mapping
from fractions import Fraction
from typing import Literal
from xml.sax.saxutils import quoteattr

from pydantic import (
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    field_validator,
    model_validator,
)

from app.domain.evaluation.dataset import ImmutableModel

JUDGE_IGNORED_NOTE = "judge thresholds ignored: no judge cassette in bundle"
MISMATCH_ADVICE = "cassette out of date — re-record required"
UNSPECIFIED_REASON = "unspecified"

_CODE = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,63}")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_POINTER = re.compile(r"(/[A-Za-z0-9_.~-]{0,64}){0,32}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_MAX_SCORE = 4

Score = StrictFloat | StrictInt


def _code(value) -> str:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else UNSPECIFIED_REASON


def _finite(value: float, low: float, high: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError("threshold_out_of_range")
    return float(value)


def gate_identifier(value: str) -> bool:
    """Rule ids and dimension names reported by the gate: short code-like identifiers."""
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _identifier(value: str) -> str:
    if not _IDENTIFIER.fullmatch(value):
        raise ValueError("invalid_gate_identifier")
    return value


class JudgeThresholds(ImmutableModel):
    """Mean per rubric dimension (0-4) and allowed drop against a recorded baseline."""

    dimension_min_mean: dict[str, Score]
    max_regression: dict[str, Score]
    baseline_path: str | None = Field(default=None, min_length=1, max_length=1024)

    @field_validator("dimension_min_mean", "max_regression")
    @classmethod
    def _bounded(cls, values):
        return {_identifier(key): _finite(value, 0, _MAX_SCORE) for key, value in values.items()}

    @model_validator(mode="after")
    def _baseline(self):
        if self.max_regression and self.baseline_path is None:
            raise ValueError("max_regression_requires_baseline_path")
        return self


class EvalGateThresholds(ImmutableModel):
    required_rules: tuple[str, ...]
    rule_pass_rate_min: Score = Field(ge=0, le=1)
    judge: JudgeThresholds | None = None

    @field_validator("required_rules")
    @classmethod
    def _unique(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("duplicate_required_rule")
        return tuple(_identifier(rule) for rule in value)

    @field_validator("rule_pass_rate_min")
    @classmethod
    def _rate(cls, value):
        return _finite(value, 0, 1)


class GateRuleScore(ImmutableModel):
    """One rule on one subject Run. ``missing`` means no score row exists (fail closed)."""

    rule_id: str = Field(min_length=1, max_length=255)
    status: Literal["valid", "not_evaluable", "error", "missing"]
    passed: StrictBool | None = None
    reason_code: str | None = None

    @field_validator("reason_code")
    @classmethod
    def _reason(cls, value):
        return None if value is None else _code(value)

    @model_validator(mode="after")
    def _outcome(self):
        if (self.status == "valid") != (self.passed is not None):
            raise ValueError("gate_rule_outcome_inconsistent")
        return self

    @property
    def ok(self) -> bool:
        return self.status == "valid" and self.passed is True


class GateJudgeScore(ImmutableModel):
    dimension: str = Field(min_length=1, max_length=255)
    value: StrictInt | None = Field(default=None, ge=0, le=_MAX_SCORE)
    status: Literal["valid", "not_evaluable", "error", "missing"] = "valid"

    @model_validator(mode="after")
    def _outcome(self):
        if (self.status == "valid") != (self.value is not None):
            raise ValueError("gate_judge_outcome_inconsistent")
        return self


def _mismatch(value) -> dict:
    value = value if isinstance(value, Mapping) else {}
    pointer = value.get("first_divergent_field")
    result = {
        "reason": _code(value.get("reason")),
        "first_divergent_field": pointer
        if isinstance(pointer, str) and _POINTER.fullmatch(pointer)
        else None,
    }
    for key in ("expected_digest", "actual_digest"):
        digest = value.get(key)
        if isinstance(digest, str) and _DIGEST.fullmatch(digest):
            result[key] = digest
    return result


class GateScores(ImmutableModel):
    rules: tuple[GateRuleScore, ...] = ()
    judge: tuple[GateJudgeScore, ...] = ()
    mismatches: tuple[dict, ...] = ()
    provider_calls: int = Field(default=0, ge=0)

    @field_validator("mismatches")
    @classmethod
    def _sanitized(cls, value):
        return tuple(_mismatch(item) for item in value)


class RuleOutcome(ImmutableModel):
    rule_id: str
    required: bool
    total: int
    passed: int
    statuses: dict[str, int]
    reasons: dict[str, int]

    @property
    def failed(self) -> bool:
        return self.total == 0 or self.passed != self.total


class DimensionOutcome(ImmutableModel):
    dimension: str
    count: int
    invalid: int
    mean: float | None
    min_mean: float | None = None
    baseline: float | None = None
    max_regression: float | None = None
    failures: tuple[str, ...] = ()


class GateReport(ImmutableModel):
    passed: bool
    required_failures: list[str]
    pass_rate: float
    judge_applied: bool
    judge_note: str | None
    mismatches: list[dict]
    provider_calls: int
    rule_passed: int = 0
    rule_total: int = 0
    rule_pass_rate_min: float = 1.0
    rules: tuple[RuleOutcome, ...] = ()
    judge: tuple[DimensionOutcome, ...] = ()
    threshold_failures: tuple[str, ...] = ()


def _rule_outcomes(scores: GateScores, required: tuple[str, ...]) -> list[RuleOutcome]:
    ordered = list(dict.fromkeys((*required, *(score.rule_id for score in scores.rules))))
    outcomes = []
    for rule_id in ordered:
        own = [score for score in scores.rules if score.rule_id == rule_id]
        statuses, reasons = {}, {}
        for score in own:
            key = score.status if score.status != "valid" else ("passed" if score.ok else "failed")
            statuses[key] = statuses.get(key, 0) + 1
            if not score.ok:
                reason = score.reason_code or UNSPECIFIED_REASON
                reasons[reason] = reasons.get(reason, 0) + 1
        outcomes.append(
            RuleOutcome(
                rule_id=rule_id,
                required=rule_id in required,
                total=len(own),
                passed=sum(score.ok for score in own),
                statuses=statuses,
                reasons=reasons,
            )
        )
    return outcomes


def _dimension(dimension, scores, judge: JudgeThresholds, baseline) -> DimensionOutcome:
    own = [score for score in scores.judge if score.dimension == dimension]
    values = [score.value for score in own if score.status == "valid"]
    invalid = len(own) - len(values)
    mean = sum(values) / len(values) if values else None
    failures = []
    if mean is None:
        failures.append(f"judge {dimension} has no valid scores")
    if invalid:
        failures.append(f"judge {dimension} has {invalid} scores that are not valid")
    min_mean = judge.dimension_min_mean.get(dimension)
    if mean is not None and min_mean is not None and mean < min_mean:
        failures.append(f"judge {dimension} mean {mean:.3f} < {min_mean:.3f}")
    max_regression = judge.max_regression.get(dimension)
    reference = None
    if max_regression is not None:
        reference = baseline.get(dimension) if baseline is not None else None
        if not isinstance(reference, int | float) or isinstance(reference, bool):
            failures.append(f"judge {dimension} has no baseline")
            reference = None
        elif mean is not None and reference - mean > max_regression:
            failures.append(
                f"judge {dimension} regression {reference - mean:.3f} > {max_regression:.3f}"
            )
    return DimensionOutcome(
        dimension=dimension,
        count=len(own),
        invalid=invalid,
        mean=mean,
        min_mean=min_mean,
        baseline=reference,
        max_regression=max_regression,
        failures=tuple(failures),
    )


def evaluate_gate(
    scores: GateScores,
    thresholds: EvalGateThresholds,
    *,
    judge_available: bool,
    judge_note: str = JUDGE_IGNORED_NOTE,
    baseline: Mapping[str, float] | None = None,
) -> GateReport:
    """Pass only when every check passes; anything unknown, missing or erroneous fails.

    ``pass_rate`` = passed rule scores / all rule scores, where not_evaluable, error
    and missing count as not passed. The threshold is inclusive (``>=``), compared
    exactly (the threshold as written in decimal, never a rounded float).
    """
    required = thresholds.required_rules
    rules = _rule_outcomes(scores, required)
    total = len(scores.rules)
    passed = sum(score.ok for score in scores.rules)
    rate = Fraction(passed, total) if total else Fraction(0)
    minimum = Fraction(str(thresholds.rule_pass_rate_min))
    failures = []
    if scores.mismatches:
        failures.append(f"replay mismatches {len(scores.mismatches)}")
    if scores.provider_calls != 0:
        failures.append(f"provider calls {scores.provider_calls} != 0")
    if total == 0:
        failures.append("no rule scores")
    elif rate < minimum:
        failures.append(
            f"rule_pass_rate {float(rate):.3f} < {float(thresholds.rule_pass_rate_min):.3f}"
        )
    required_failures = [rule.rule_id for rule in rules if rule.required and rule.failed]
    judge_applied, note, dimensions = False, None, []
    if thresholds.judge is not None:
        if not judge_available:
            note = judge_note
        else:
            judge = thresholds.judge
            if judge.max_regression and baseline is None:
                raise ValueError("baseline_required")
            judge_applied = True
            names = dict.fromkeys((*judge.dimension_min_mean, *judge.max_regression))
            dimensions = [_dimension(name, scores, judge, baseline) for name in names]
            failures.extend(failure for item in dimensions for failure in item.failures)
    return GateReport(
        passed=not failures and not required_failures,
        required_failures=required_failures,
        pass_rate=float(rate),
        judge_applied=judge_applied,
        judge_note=note,
        mismatches=list(scores.mismatches),
        provider_calls=scores.provider_calls,
        rule_passed=passed,
        rule_total=total,
        rule_pass_rate_min=float(thresholds.rule_pass_rate_min),
        rules=tuple(rules),
        judge=tuple(dimensions),
        threshold_failures=tuple(failures),
    )


def _rate_met(report: GateReport) -> bool:
    if not report.rule_total:
        return False
    rate = Fraction(report.rule_passed, report.rule_total)
    return rate >= Fraction(str(report.rule_pass_rate_min))


def _rate_line(report: GateReport) -> str:
    operator = ">=" if _rate_met(report) else "<"
    return f"rule_pass_rate {report.pass_rate:.3f} {operator} {report.rule_pass_rate_min:.3f}"


def _counts(values: Mapping[str, int]) -> str:
    return ", ".join(f"{key}={value}" for key, value in sorted(values.items())) or "none"


def _rule_message(rule: RuleOutcome) -> str:
    if rule.total == 0:
        return "no scores for this rule (missing)"
    return f"{rule.passed}/{rule.total} passed; statuses: {_counts(rule.statuses)}; reasons: {_counts(rule.reasons)}"


def render_junit(report: GateReport) -> str:
    """One testcase per rule (suite ``eval-gate.rules``) plus one per gate check."""

    def case(classname, name, failure):
        head = f"    <testcase classname={quoteattr(classname)} name={quoteattr(name)}"
        if failure is None:
            return head + "/>"
        return f'{head}>\n      <failure message={quoteattr(failure)} type="threshold"/>\n    </testcase>'

    rule_cases = [
        case(
            "eval-gate.rules.required" if rule.required else "eval-gate.rules",
            rule.rule_id,
            _rule_message(rule) if rule.failed else None,
        )
        for rule in report.rules
    ]
    checks = [
        case(
            "eval-gate.thresholds",
            "rule_pass_rate",
            None if _rate_met(report) else _rate_line(report),
        ),
        case(
            "eval-gate.thresholds",
            "replay",
            None
            if not report.mismatches and report.provider_calls == 0
            else f"{len(report.mismatches)} replay mismatches ({MISMATCH_ADVICE}); "
            f"provider calls {report.provider_calls}",
        ),
    ]
    checks.extend(
        case("eval-gate.judge", item.dimension, "; ".join(item.failures) or None)
        for item in report.judge
    )
    suites = []
    for name, cases in (("eval-gate.rules", rule_cases), ("eval-gate.thresholds", checks)):
        failed = sum("<failure" in item for item in cases)
        suites.append(
            f'  <testsuite name="{name}" tests="{len(cases)}" failures="{failed}" errors="0">\n'
            + "\n".join(cases)
            + "\n  </testsuite>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<testsuites name="eval-gate">\n'
        + "\n".join(suites)
        + "\n</testsuites>\n"
    )


def render_markdown(report: GateReport) -> str:
    lines = [
        f"# Eval gate: {'PASS' if report.passed else 'FAIL'}",
        "",
        (
            f"- {_rate_line(report)} ({report.rule_passed}/{report.rule_total} rule scores"
            " passed; not_evaluable, error and missing count as not passed)"
        ),
        f"- provider calls: {report.provider_calls}",
        f"- replay mismatches: {len(report.mismatches)}",
    ]
    if report.judge_note:
        lines.append(f"- {report.judge_note}")
    if report.mismatches:
        lines += ["", "## Replay mismatches", ""]
        for item in report.mismatches:
            field = item.get("first_divergent_field") or "unavailable"
            lines.append(
                f"- {MISMATCH_ADVICE}: reason `{item['reason']}`, first_divergent_field `{field}`"
            )
    lines += ["", "## Rules", "", "| rule | required | passed | statuses | reasons |"]
    lines.append("| --- | --- | --- | --- | --- |")
    for rule in report.rules:
        lines.append(
            f"| `{rule.rule_id}` | {'yes' if rule.required else 'no'} | {rule.passed}/{rule.total}"
            f" | {_counts(rule.statuses)} | {_counts(rule.reasons)} |"
        )
    if report.required_failures:
        lines += [
            "",
            "Required rules failed: " + ", ".join(f"`{r}`" for r in report.required_failures),
        ]
    if report.judge:
        lines += ["", "## Judge", "", "| dimension | mean | min mean | baseline | invalid |"]
        lines.append("| --- | --- | --- | --- | --- |")

        def number(value):
            return "-" if value is None else f"{value:.3f}"

        for item in report.judge:
            lines.append(
                f"| `{item.dimension}` | {number(item.mean)} | {number(item.min_mean)}"
                f" | {number(item.baseline)} | {item.invalid} |"
            )
    if report.threshold_failures:
        lines += ["", "## Failures", ""] + [f"- {failure}" for failure in report.threshold_failures]
    return "\n".join(lines) + "\n"


__all__ = [
    "JUDGE_IGNORED_NOTE",
    "MISMATCH_ADVICE",
    "DimensionOutcome",
    "EvalGateThresholds",
    "GateJudgeScore",
    "GateReport",
    "GateRuleScore",
    "GateScores",
    "JudgeThresholds",
    "RuleOutcome",
    "evaluate_gate",
    "gate_identifier",
    "render_junit",
    "render_markdown",
]
