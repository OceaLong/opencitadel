"""Prometheus metrics for governance observability.

Defensive try-import style mirroring ``admission_metrics.py``: when
``prometheus_client`` is unavailable every metric object is ``None`` and the
``record_*``/``observe_*`` functions become silent no-ops so callers never
need to guard on availability themselves.
"""

from __future__ import annotations

from collections.abc import Mapping
from itertools import product
from typing import get_args

from app.domain.execution.context_models import SourceKind
from app.domain.services.tools.credential_patterns import CREDENTIAL_PATTERNS
from app.domain.services.tools.secret_scanner import SECRET_PATTERNS

try:
    from prometheus_client import Counter, Histogram
except ImportError:
    Counter = None  # type: ignore
    Histogram = None  # type: ignore

if Counter is not None:
    GOVERNANCE_APPROVAL_DECISION_SECONDS = Histogram(
        "governance_approval_decision_seconds",
        "Time from formal approval request to decision",
        buckets=(1.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0, 900.0),
    )
    GOVERNANCE_POLICY_DENIALS = Counter(
        "governance_policy_denials_total",
        "Tool calls denied by capability policy, by enforcement layer",
        ["layer", "tool"],
    )
    GOVERNANCE_TOOL_EXECUTIONS = Counter(
        "governance_tool_executions_total",
        "Governed tool call executions, by outcome status",
        ["tool", "status"],
    )
    GOVERNANCE_TOOL_EXECUTION_SECONDS = Histogram(
        "governance_tool_execution_seconds",
        "Governed tool call execution latency",
        ["tool"],
        buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0),
    )
    GOVERNANCE_REMEDIATION_TRANSITIONS = Counter(
        "governance_remediation_transitions_total",
        "Ops Patrol remediation state transitions",
        ["to_status"],
    )
    GOVERNANCE_AUDIT_CHAIN_VERIFICATIONS = Counter(
        "governance_audit_chain_verifications_total",
        "Audit hash-chain verification runs, by result",
        ["result"],
    )
    # Phase-4 governance plane (P4-10). Label values are normalised against
    # the closed sets below; anything else is counted as "other".
    POLICY_DECISIONS = Counter(
        "policy_decisions_total",
        "Frozen tool-call policy evaluations (PolicyEvaluated), by tier and outcome",
        ["tier", "outcome"],
    )
    POLICY_DRIFT = Counter(
        "policy_drift_total",
        "Approved or frozen calls not sent because send-time evaluation drifted (POLICY_DRIFT)",
    )
    APPROVAL_ESCALATIONS = Counter(
        "approval_escalations_total",
        "Pending approvals that reached an escalation level (ApprovalEscalated)",
        ["level"],
    )
    CREDENTIAL_LEAK_BLOCKED = Counter(
        "credential_leak_blocked_total",
        "Sends and tool calls refused because arguments matched a credential pattern",
        ["surface", "kind"],
    )
    SECRET_REDACTIONS = Counter(
        "secret_redactions_total",
        "Secret spans redacted from tool results before they entered a model context",
        ["source_kind", "kind"],
    )
    CREDENTIAL_REDACTIONS = Counter(
        "credential_redactions_total",
        "Credential spans redacted from activity outputs and progress before writing",
        ["surface", "kind"],
    )
    INJECTION_CLASSIFIER_FALLBACKS = Counter(
        "injection_classifier_fallbacks_total",
        "safety.classify results that fell back to the heuristic score "
        "(classifier unset, timed out, refused, unavailable or answered invalidly)",
        ["reason"],
    )
    EVIDENCE_ANCHOR_UNAVAILABLE = Counter(
        "evidence_anchor_unavailable_total",
        "Evidence exports that requested an anchor and were marked anchor_unavailable",
        ["kind"],
    )
else:
    GOVERNANCE_APPROVAL_DECISION_SECONDS = None
    GOVERNANCE_POLICY_DENIALS = None
    GOVERNANCE_TOOL_EXECUTIONS = None
    GOVERNANCE_TOOL_EXECUTION_SECONDS = None
    GOVERNANCE_REMEDIATION_TRANSITIONS = None
    GOVERNANCE_AUDIT_CHAIN_VERIFICATIONS = None
    POLICY_DECISIONS = None
    POLICY_DRIFT = None
    APPROVAL_ESCALATIONS = None
    CREDENTIAL_LEAK_BLOCKED = None
    SECRET_REDACTIONS = None
    CREDENTIAL_REDACTIONS = None
    INJECTION_CLASSIFIER_FALLBACKS = None
    EVIDENCE_ANCHOR_UNAVAILABLE = None

OTHER = "other"
_SECRET_KINDS = frozenset(
    [kind for kind, _ in CREDENTIAL_PATTERNS] + [kind for kind, _ in SECRET_PATTERNS] + ["unknown"]
)
# Closed label-value sets: a value outside its set is recorded as "other", so
# no caller can grow a series per identifier, tool name or matched text.
LABEL_VALUES: dict[str, dict[str, frozenset[str]]] = {
    "policy_decisions_total": {
        "tier": frozenset({"T0", "T1", "T2", "T3", "unknown"}),
        "outcome": frozenset({"allow", "require_approval", "deny", "unknown"}),
    },
    "policy_drift_total": {},
    "approval_escalations_total": {
        "level": frozenset({"approver_group", "team_owner", "webhook"}),
    },
    "credential_leak_blocked_total": {
        "surface": frozenset(
            {"tool_arguments", "model_tool_call", "remediation_arguments", "mcp_send"}
        ),
        "kind": _SECRET_KINDS,
    },
    "secret_redactions_total": {
        "source_kind": frozenset(get_args(SourceKind)),
        "kind": _SECRET_KINDS,
    },
    "credential_redactions_total": {
        "surface": frozenset(
            {"activity_public_data", "activity_result_summary", "activity_progress"}
        ),
        "kind": _SECRET_KINDS,
    },
    "injection_classifier_fallbacks_total": {
        "reason": frozenset(
            {
                "classifier_unconfigured",
                "external_timeout",
                "external_refused",
                "external_unavailable",
                "external_invalid",
            }
        ),
    },
    "evidence_anchor_unavailable_total": {
        "kind": frozenset({"rfc3161", "transparency_log", "none"}),
    },
}
_COUNTERS = {
    "policy_decisions_total": POLICY_DECISIONS,
    "policy_drift_total": POLICY_DRIFT,
    "approval_escalations_total": APPROVAL_ESCALATIONS,
    "credential_leak_blocked_total": CREDENTIAL_LEAK_BLOCKED,
    "secret_redactions_total": SECRET_REDACTIONS,
    "credential_redactions_total": CREDENTIAL_REDACTIONS,
    "injection_classifier_fallbacks_total": INJECTION_CLASSIFIER_FALLBACKS,
    "evidence_anchor_unavailable_total": EVIDENCE_ANCHOR_UNAVAILABLE,
}
_TIER_OUTCOMES = {"T0": "allow", "T1": "require_approval", "T2": "require_approval", "T3": "deny"}
# Labelled counters that alerts use with increase(): every allowed label
# combination (plus "other") is created at zero at import, so the first event
# is an increase from 0 instead of a new series that increase() cannot see.
ALERTED_COUNTERS = (
    "credential_leak_blocked_total",
    "evidence_anchor_unavailable_total",
)


def _preinitialize(names: tuple[str, ...]) -> None:
    for name in names:
        counter = _COUNTERS.get(name)
        if counter is None:
            continue
        labels = LABEL_VALUES[name]
        for values in product(*(sorted(allowed | {OTHER}) for allowed in labels.values())):
            counter.labels(**dict(zip(labels, values, strict=True)))


def bounded_labels(name: str, labels: Mapping[str, str]) -> dict[str, str]:
    """Every declared label of ``name``, each value inside its closed set."""
    allowed = LABEL_VALUES[name]
    return {
        label: value if (value := str(labels.get(label, "unknown"))) in values else OTHER
        for label, values in allowed.items()
    }


def record_governance_counter(
    name: str, amount: int = 1, labels: Mapping[str, str] | None = None
) -> None:
    """Increment a phase-4 governance counter by name (unknown names are ignored)."""
    counter = _COUNTERS.get(name)
    if counter is None or amount <= 0:
        return
    bounded = bounded_labels(name, labels or {})
    (counter.labels(**bounded) if bounded else counter).inc(amount)


def record_policy_evaluated(tier: str) -> None:
    """One ``PolicyEvaluated``: the tier decides the outcome (T0 allow, T3 deny)."""
    record_governance_counter(
        "policy_decisions_total",
        labels={"tier": tier, "outcome": _TIER_OUTCOMES.get(tier, "unknown")},
    )


def record_policy_drift() -> None:
    record_governance_counter("policy_drift_total")


def record_approval_escalation(level: str) -> None:
    record_governance_counter("approval_escalations_total", labels={"level": level})


def observe_approval_decision_seconds(seconds: float) -> None:
    if GOVERNANCE_APPROVAL_DECISION_SECONDS is not None and seconds >= 0:
        GOVERNANCE_APPROVAL_DECISION_SECONDS.observe(seconds)


def record_policy_denial(layer: str, tool: str) -> None:
    """layer: assembly|exposure|execution"""
    if GOVERNANCE_POLICY_DENIALS is not None:
        GOVERNANCE_POLICY_DENIALS.labels(layer=layer, tool=tool).inc()


def record_tool_execution(
    tool: str,
    status: str,
    seconds: float | None,
) -> None:
    """status: ok|error|denied"""
    if GOVERNANCE_TOOL_EXECUTIONS is not None:
        GOVERNANCE_TOOL_EXECUTIONS.labels(tool=tool, status=status).inc()
    if GOVERNANCE_TOOL_EXECUTION_SECONDS is not None and seconds is not None and seconds >= 0:
        GOVERNANCE_TOOL_EXECUTION_SECONDS.labels(tool=tool).observe(seconds)


def record_remediation_transition(to_status: str) -> None:
    """to_status: proposed|executing|executed|verified|failed|cancelled"""
    if GOVERNANCE_REMEDIATION_TRANSITIONS is not None:
        GOVERNANCE_REMEDIATION_TRANSITIONS.labels(to_status=to_status).inc()


def record_chain_verification(result: str) -> None:
    """result: intact|broken"""
    if GOVERNANCE_AUDIT_CHAIN_VERIFICATIONS is not None:
        GOVERNANCE_AUDIT_CHAIN_VERIFICATIONS.labels(result=result).inc()


_preinitialize(ALERTED_COUNTERS)
