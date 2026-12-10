"""P5-A15 eval-gate thresholds: fail closed, inclusive rate, private-text-free reports."""

import xml.etree.ElementTree as ET

import pytest
from pydantic import ValidationError

from app.domain.evaluation.gate import (
    EvalGateThresholds,
    GateJudgeScore,
    GateRuleScore,
    GateScores,
    JudgeThresholds,
    evaluate_gate,
    render_junit,
    render_markdown,
)


def _rule(rule_id, status="valid", passed=True, reason=None):
    return GateRuleScore(
        rule_id=rule_id,
        status=status,
        passed=passed if status == "valid" else None,
        reason_code=reason,
    )


def _scores(*rules, judge=(), mismatches=(), provider_calls=0):
    return GateScores(
        rules=rules, judge=judge, mismatches=mismatches, provider_calls=provider_calls
    )


def _thresholds(required=("a", "b"), rate=1.0, judge=None):
    return EvalGateThresholds(required_rules=required, rule_pass_rate_min=rate, judge=judge)


def _judge(**overrides):
    values = {
        "dimension_min_mean": {"accuracy": 3.0},
        "max_regression": {},
        "baseline_path": None,
    }
    values.update(overrides)
    return JudgeThresholds(**values)


def test_required_rule_failure_fails_gate_and_rate_threshold_is_inclusive():
    passing = _scores(_rule("a"), _rule("b"), _rule("c"), _rule("d", passed=False))
    report = evaluate_gate(passing, _thresholds(rate=0.75), judge_available=False)
    assert report.passed is True
    assert report.pass_rate == 0.75
    assert report.required_failures == []
    below = evaluate_gate(passing, _thresholds(rate=0.76), judge_available=False)
    assert below.passed is False
    assert below.required_failures == []
    assert "rule_pass_rate 0.750 < 0.760" in below.threshold_failures
    # Inclusive at a repeating fraction: 2/3 meets 0.6666666666666666.
    thirds = _scores(_rule("a"), _rule("b"), _rule("c", passed=False))
    assert evaluate_gate(thirds, _thresholds(rate=2 / 3), judge_available=False).passed
    failed = _scores(_rule("a"), _rule("b", passed=False), _rule("c"), _rule("d"))
    report = evaluate_gate(failed, _thresholds(rate=0.5), judge_available=False)
    assert report.passed is False
    assert report.required_failures == ["b"]


@pytest.mark.parametrize(
    ("score", "reason"),
    [
        (_rule("b", status="not_evaluable", reason="trajectory_unavailable"), "not_evaluable"),
        (_rule("b", status="error", reason="rule_worker_failed"), "error"),
        (_rule("b", status="missing", reason="score_missing"), "missing"),
    ],
)
def test_required_rule_not_evaluable_error_or_missing_is_a_failure(score, reason):
    report = evaluate_gate(_scores(_rule("a"), score), _thresholds(rate=0.0), judge_available=False)
    assert report.passed is False
    assert report.required_failures == ["b"]
    # rule_pass_rate counts not_evaluable/error/missing as not passed.
    assert report.pass_rate == 0.5
    assert report.rule_passed == 1
    assert report.rule_total == 2
    outcome = next(rule for rule in report.rules if rule.rule_id == "b")
    assert outcome.statuses == {reason: 1}


def test_required_rule_absent_from_scores_fails_and_empty_score_set_fails():
    report = evaluate_gate(_scores(_rule("a")), _thresholds(rate=0.0), judge_available=False)
    assert report.passed is False
    assert report.required_failures == ["b"]
    assert any(rule.rule_id == "b" and rule.total == 0 for rule in report.rules)
    empty = evaluate_gate(_scores(), _thresholds(required=(), rate=0.0), judge_available=False)
    assert empty.passed is False
    assert empty.pass_rate == 0.0
    assert "no rule scores" in empty.threshold_failures


def test_mismatch_or_provider_call_never_passes():
    ok = (_rule("a"), _rule("b"))
    mismatch = {"reason": "cassette_payload_mismatch", "first_divergent_field": "/messages/0"}
    assert not evaluate_gate(
        _scores(*ok, mismatches=(mismatch,)), _thresholds(), judge_available=False
    ).passed
    assert not evaluate_gate(
        _scores(*ok, provider_calls=1), _thresholds(), judge_available=False
    ).passed


def test_judge_thresholds_ignored_without_cassette_and_noted():
    scores = _scores(_rule("a"), _rule("b"), judge=(GateJudgeScore(dimension="accuracy", value=0),))
    thresholds_with_judge = _thresholds(judge=_judge())
    r = evaluate_gate(scores, thresholds_with_judge, judge_available=False)
    assert r.judge_applied is False
    assert "ignored" in r.judge_note
    assert r.judge_note == "judge thresholds ignored: no judge cassette in bundle"
    assert r.passed is True
    no_judge = evaluate_gate(scores, _thresholds(), judge_available=True)
    assert no_judge.judge_applied is False
    assert no_judge.judge_note is None


def test_judge_thresholds_apply_with_cassette_and_fail_closed():
    def judged(*values, status="valid"):
        return _scores(
            _rule("a"),
            _rule("b"),
            judge=tuple(
                GateJudgeScore(dimension="accuracy", value=v, status=status) for v in values
            ),
        )

    thresholds = _thresholds(judge=_judge())
    assert evaluate_gate(judged(3, 3), thresholds, judge_available=True).passed
    low = evaluate_gate(judged(3, 2), thresholds, judge_available=True)
    assert low.judge_applied is True
    assert not low.passed
    assert "judge accuracy mean 2.500 < 3.000" in low.threshold_failures
    # A thresholded dimension without valid scores, or with a non-valid one, fails.
    assert not evaluate_gate(
        _scores(_rule("a"), _rule("b")), thresholds, judge_available=True
    ).passed
    mixed = judged(4, 4)
    mixed = mixed.model_copy(
        update={
            "judge": (
                *mixed.judge,
                GateJudgeScore(dimension="accuracy", value=None, status="error"),
            )
        }
    )
    assert not evaluate_gate(mixed, thresholds, judge_available=True).passed


def test_max_regression_uses_baseline_and_missing_baseline_dimension_fails():
    thresholds = _thresholds(
        judge=_judge(
            dimension_min_mean={}, max_regression={"accuracy": 0.5}, baseline_path="b.json"
        )
    )
    scores = _scores(_rule("a"), _rule("b"), judge=(GateJudgeScore(dimension="accuracy", value=3),))
    assert evaluate_gate(
        scores, thresholds, judge_available=True, baseline={"accuracy": 3.5}
    ).passed
    regressed = evaluate_gate(scores, thresholds, judge_available=True, baseline={"accuracy": 3.6})
    assert not regressed.passed
    assert "judge accuracy regression 0.600 > 0.500" in regressed.threshold_failures
    assert not evaluate_gate(scores, thresholds, judge_available=True, baseline={}).passed
    with pytest.raises(ValueError, match="baseline_required"):
        evaluate_gate(scores, thresholds, judge_available=True, baseline=None)


@pytest.mark.parametrize(
    "payload",
    [
        {"required_rules": ["a"], "rule_pass_rate_min": 1.0, "unknown": 1},
        {"required_rules": ["a"], "rule_pass_rate_min": 1.01},
        {"required_rules": ["a"], "rule_pass_rate_min": -0.1},
        {"required_rules": ["a"], "rule_pass_rate_min": True},
        {"required_rules": ["a"], "rule_pass_rate_min": float("nan")},
        {"required_rules": ["a", "a"], "rule_pass_rate_min": 1.0},
        {"required_rules": [""], "rule_pass_rate_min": 1.0},
        {"required_rules": "a", "rule_pass_rate_min": 1.0},
        {"rule_pass_rate_min": 1.0},
        {
            "required_rules": ["a"],
            "rule_pass_rate_min": 1.0,
            "judge": {"dimension_min_mean": {"x": 5}, "max_regression": {}, "baseline_path": None},
        },
        {
            "required_rules": ["a"],
            "rule_pass_rate_min": 1.0,
            "judge": {
                "dimension_min_mean": {},
                "max_regression": {"x": 0.5},
                "baseline_path": None,
            },
        },
        {
            "required_rules": ["a"],
            "rule_pass_rate_min": 1.0,
            "judge": {"dimension_min_mean": {}, "max_regression": {}, "extra": 1},
        },
    ],
)
def test_invalid_thresholds_are_rejected(payload):
    with pytest.raises(ValidationError):
        EvalGateThresholds.model_validate(payload)


def test_junit_has_one_testcase_per_rule_and_failure_elements():
    scores = _scores(
        _rule("a"),
        _rule("a"),
        _rule("b", passed=False, reason="rule_failed"),
        _rule("c", status="not_evaluable", reason="trajectory_unavailable"),
    )
    report = evaluate_gate(scores, _thresholds(required=("a", "b", "z")), judge_available=False)
    root = ET.fromstring(render_junit(report))
    rules = next(
        suite for suite in root.iter("testsuite") if suite.get("name") == "eval-gate.rules"
    )
    cases = {case.get("name"): case for case in rules.iter("testcase")}
    assert sorted(cases) == ["a", "b", "c", "z"]
    assert cases["a"].find("failure") is None
    for name in ("b", "c", "z"):
        assert cases[name].find("failure") is not None
    assert "trajectory_unavailable" in cases["c"].find("failure").get("message")
    assert rules.get("tests") == "4"
    assert rules.get("failures") == "3"
    thresholds = next(
        suite for suite in root.iter("testsuite") if suite.get("name") == "eval-gate.thresholds"
    )
    assert thresholds.find("testcase/failure") is not None


def test_reports_carry_codes_only_and_mismatch_says_re_record():
    private = "PRIVATE subject output <script> & prompt text"
    scores = _scores(
        _rule("a", status="not_evaluable", reason=private),
        _rule("b"),
        mismatches=(
            {
                "reason": "cassette_payload_mismatch",
                "first_divergent_field": "/messages/1/content",
                "body": private,
            },
        ),
    )
    report = evaluate_gate(scores, _thresholds(), judge_available=False)
    junit, markdown = render_junit(report), render_markdown(report)
    for text in (junit, markdown, report.model_dump_json()):
        assert "PRIVATE" not in text
    ET.fromstring(junit)
    assert "cassette out of date — re-record required" in markdown
    assert "/messages/1/content" in markdown
    assert "cassette_payload_mismatch" in markdown
    assert markdown.splitlines()[0].startswith("# Eval gate: FAIL")
    passed = render_markdown(
        evaluate_gate(_scores(_rule("a"), _rule("b")), _thresholds(), judge_available=False)
    )
    assert passed.splitlines()[0].startswith("# Eval gate: PASS")
    assert "rule_pass_rate 1.000 >= 1.000" in passed


def test_judge_note_is_caller_supplied_when_judge_is_unavailable():
    from app.domain.evaluation.gate import gate_identifier

    scores = _scores(_rule("a"), _rule("b"))
    report = evaluate_gate(
        scores,
        _thresholds(judge=_judge()),
        judge_available=False,
        judge_note="judge thresholds ignored: judge replay not available",
    )
    assert report.judge_applied is False
    assert report.judge_note == "judge thresholds ignored: judge replay not available"
    assert gate_identifier("fact_readback_exact")
    assert not gate_identifier("has space")
