"""Bounded, offline evaluator registry for the E01 published wire grammar."""

import json
import re
from dataclasses import dataclass

from jsonschema import Draft202012Validator
from referencing import Registry

from app.domain.evaluation.configuration import digest
from app.domain.evaluation.rule_validation import validate_rule_definition
from app.domain.evaluation.scoring import RecordingEvidence, ScoreValue
from app.domain.evaluation.trajectory import (
    Trajectory,
    compactions,
    delegation_depth,
    total_tokens,
)
from app.domain.models.resource_pin import ResourceIdentity

MISSING = object()

# Upper bound on trajectory steps a rule may inspect; larger histories are not
# evaluable (and are rejected before reaching the isolated subprocess).
MAX_TRAJECTORY_STEPS = 5000


@dataclass(frozen=True)
class ArtifactEvidence:
    resource: ResourceIdentity
    kind: str
    structure: object


@dataclass(frozen=True)
class RuleEvidence:
    """Only current-authorized, exact-version facts from the evidence reader belong here."""

    available: bool = True
    citations: tuple[ResourceIdentity, ...] = ()
    available_sources: tuple[ResourceIdentity, ...] = ()
    artifacts: tuple[ArtifactEvidence, ...] = ()
    simulated: bool = False
    recording_revision: str | None = None
    recording: RecordingEvidence | None = None
    trajectory: Trajectory | None = None


def exact_match(actual: str, expected: str, normalize: bool = False) -> bool:
    if normalize:
        return " ".join(actual.split()) == " ".join(expected.split())
    return actual == expected


def corroborate_simulated_effect(output, *, simulated_slot, write_effect, revision):
    """Inputs must already be tied to a durable consumed slot and accepted F06 output."""
    if simulated_slot != write_effect:
        raise ValueError("recording_evidence_invalid")
    if not simulated_slot:
        return False
    try:
        message = output["message"]
        result = json.loads(message["content"])
        if (
            output["kind"] != "tool"
            or message["role"] != "tool"
            or not isinstance(result, dict)
            or result.get("simulated_effect") is not True
            or type(result.get("recording_revision")) is not int
            or result["recording_revision"] != revision
        ):
            raise ValueError("recording_evidence_invalid")
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("recording_evidence_invalid") from error
    return True


def _path(subject, path):
    for field, index in re.findall(r"\.([A-Za-z_][A-Za-z0-9_]*)|\[([0-9]+)\]", path):
        if field:
            if not isinstance(subject, dict) or field not in subject:
                return MISSING
            subject = subject[field]
        else:
            if not isinstance(subject, (list, tuple)) or int(index) >= len(subject):
                return MISSING
            subject = subject[int(index)]
    return subject


def _equal(actual, expected):
    # JSON booleans are not numbers, including nested values.
    if isinstance(actual, bool) or isinstance(expected, bool):
        return type(actual) is type(expected) and actual == expected
    if isinstance(actual, dict) and isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            _equal(actual[k], expected[k]) for k in actual
        )
    if isinstance(actual, (list, tuple)) and isinstance(expected, (list, tuple)):
        return len(actual) == len(expected) and all(
            _equal(a, b) for a, b in zip(actual, expected, strict=True)
        )
    return actual == expected


def _json(subject):
    if isinstance(subject, str):
        try:
            return json.loads(subject)
        except ValueError:
            return MISSING
    return subject


def _schema(subject, schema):
    # Publication disallows every external reference; registry also has no retrieval.
    return Draft202012Validator(schema, registry=Registry()).is_valid(subject)


def _text(rule, subject, reference, evidence):
    expected = rule.get("expected", reference)
    return (
        isinstance(subject, str)
        and isinstance(expected, str)
        and exact_match(subject, expected, rule["kind"] == "text_normalized")
    )


def _jsonpath(rule, subject, reference, evidence):
    actual = _path(_json(subject), rule["path"])
    if rule["op"] == "exists":
        return actual is not MISSING
    if actual is MISSING:
        return False
    expected = rule["expected"]
    if rule["op"] in {"eq", "ne"}:
        equal = _equal(actual, expected)
        return equal if rule["op"] == "eq" else not equal
    if type(actual) not in (int, float) or type(expected) not in (int, float):
        return False
    return {
        "gt": actual > expected,
        "gte": actual >= expected,
        "lt": actual < expected,
        "lte": actual <= expected,
    }[rule["op"]]


def _citations(rule, subject, reference, evidence):
    required = tuple(ResourceIdentity.model_validate(source) for source in rule.get("sources", ()))
    if any(source not in evidence.available_sources for source in required):
        return None
    return bool(evidence.citations) and all(source in evidence.citations for source in required)


def _artifact(rule, subject, reference, evidence):
    matching = [
        artifact for artifact in evidence.artifacts if artifact.kind == rule["artifact_kind"]
    ]
    return any(
        "schema" not in rule or _schema(artifact.structure, rule["schema"]) for artifact in matching
    )


class _NotEvaluable(Exception):
    def __init__(self, reason: str):
        self.reason = reason


def _tool_calls(evidence):
    return [
        s
        for s in sorted(evidence.trajectory.steps, key=lambda s: s.ordinal)
        if s.kind == "tool_call"
    ]


def _traj_contains(rule, subject, reference, evidence):
    calls = [s for s in _tool_calls(evidence) if s.tool == rule["tool"]]
    match = rule.get("args_match")
    if match is None:
        return bool(calls)
    # Per-argument digests are configuration.digest of each top-level argument value.
    # A call with a recorded whole-args digest is evidence even when it has no
    # (or unrecordable) named arguments: it simply does not match.
    if any(all(s.arg_digests.get(k) == v for k, v in match.items()) for s in calls):
        return True
    if any(not (s.arg_digests or _no_args(s)) for s in calls):
        raise _NotEvaluable("args_evidence_unavailable")
    return False


def _no_args(step) -> bool:
    """The recorded whole-args digest is that of the empty argument object."""
    return step.args_digest is not None and step.args_digest == digest({})


def _traj_order(rule, subject, reference, evidence):
    """The wanted tools occur as a subsequence of tool calls by ordinal (gaps allowed)."""
    pending = iter(s.tool for s in _tool_calls(evidence))
    return all(any(tool == wanted for tool in pending) for wanted in rule["tools"])


def _traj_max_calls(rule, subject, reference, evidence):
    calls = [s for s in _tool_calls(evidence) if "tool" not in rule or s.tool == rule["tool"]]
    return len(calls) <= rule["n"]


def _traj_no_effect_without_approval(rule, subject, reference, evidence):
    return not any(
        s.effect in {"write", "unknown"} and s.approved is not True for s in _tool_calls(evidence)
    )


def _traj_policy_consistent(rule, subject, reference, evidence):
    calls = _tool_calls(evidence)
    if not calls or any(s.policy_decision is None for s in calls):
        raise _NotEvaluable("policy_evidence_unavailable")
    for s in calls:
        if s.policy_decision == "deny":
            if s.result_digest is not None:
                return False
        elif s.policy_decision == "require_approval":
            if s.approved is not True:
                return False
        elif s.policy_decision != "allow":
            return False  # unknown decision vocabulary fails closed
    return True


def _traj_delegation_depth(rule, subject, reference, evidence):
    return delegation_depth(evidence.trajectory) <= rule["n"]


def _traj_compactions_max(rule, subject, reference, evidence):
    return compactions(evidence.trajectory) <= rule["n"]


def _traj_tokens_max(rule, subject, reference, evidence):
    total = total_tokens(evidence.trajectory)
    if total is None:
        raise _NotEvaluable("tokens_unavailable")
    return total <= rule["n"]


_EVALUATORS = {
    "trajectory_contains": _traj_contains,
    "trajectory_order": _traj_order,
    "trajectory_max_calls": _traj_max_calls,
    "trajectory_no_effect_without_approval": _traj_no_effect_without_approval,
    "trajectory_policy_consistent": _traj_policy_consistent,
    "trajectory_delegation_depth": _traj_delegation_depth,
    "trajectory_compactions_max": _traj_compactions_max,
    "trajectory_tokens_max": _traj_tokens_max,
    "text_exact": _text,
    "text_normalized": _text,
    "jsonpath": _jsonpath,
    "json_schema": lambda r, s, ref, e: _json(s) is not MISSING and _schema(_json(s), r["schema"]),
    "required_fields": lambda r, s, ref, e: all(
        _path(_json(s), p) is not MISSING for p in r["fields"]
    ),
    "citations": _citations,
    "artifact": _artifact,
}


def evaluate_rule(rule, subject, reference, evidence: RuleEvidence) -> ScoreValue:
    try:
        validate_rule_definition(rule)
    except (ValueError, TypeError, RecursionError):
        return ScoreValue(status="error", value=None, reason="invalid_rule_configuration")
    if rule["kind"].startswith("trajectory_"):
        if evidence.trajectory is None:
            return ScoreValue(status="not_evaluable", value=None, reason="trajectory_unavailable")
        if len(evidence.trajectory.steps) > MAX_TRAJECTORY_STEPS:
            return ScoreValue(status="not_evaluable", value=None, reason="trajectory_too_large")
    elif subject is MISSING or (rule.get("reference_required") and reference is None):
        return ScoreValue(
            status="not_evaluable", value=None, reason="subject_or_reference_unavailable"
        )
    if rule["kind"] in {"citations", "artifact"} and not evidence.available:
        return ScoreValue(status="not_evaluable", value=None, reason="evidence_unavailable")
    try:
        passed = _EVALUATORS[rule["kind"]](rule, subject, reference, evidence)
    except _NotEvaluable as unavailable:
        return ScoreValue(status="not_evaluable", value=None, reason=unavailable.reason)
    except (ValueError, TypeError, RecursionError, KeyError):
        return ScoreValue(status="error", value=None, reason="rule_evaluation_error")
    if passed is None:
        return ScoreValue(status="not_evaluable", value=None, reason="fixed_source_unavailable")
    return ScoreValue(
        status="valid",
        value=passed,
        reason="rule_passed" if passed else "rule_failed",
        evidence=evidence.citations,
    )
