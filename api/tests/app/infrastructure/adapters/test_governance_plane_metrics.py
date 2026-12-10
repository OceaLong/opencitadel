"""Phase-4 governance counters (P4-10): registered names, bounded labels, wiring."""

from __future__ import annotations

from itertools import product
from types import SimpleNamespace

import pytest
from prometheus_client import REGISTRY

from app.application.ports import observability
from app.application.ports.observability import GovernanceCounter, install_governance_counter_sink
from app.application.services.credential_proxy import record_credential_leak_blocked
from app.infrastructure.adapters.reporting_ports import PrometheusGovernanceMetricsAdapter
from app.infrastructure.execution.postgres_formal_projector import _MetricsPass
from app.infrastructure.observability import governance_metrics
from tests.app.application.services.test_evidence_anchor import FakeAnchor, Recorder, _service

GOVERNANCE_COUNTERS = {
    "policy_decisions_total": ("tier", "outcome"),
    "policy_drift_total": (),
    "approval_escalations_total": ("level",),
    "credential_leak_blocked_total": ("surface", "kind"),
    "secret_redactions_total": ("source_kind", "kind"),
    "credential_redactions_total": ("surface", "kind"),
    "evidence_anchor_unavailable_total": ("kind",),
    "injection_classifier_fallbacks_total": ("reason",),
    "sandbox_chromium_sandbox_fallback_total": ("reason",),
}
SECRET = "AKIAABCDEFGHIJKLMNOP"
RUN_ID = "7f1d2c9e-0b5a-4c1e-9d55-2f6c0a1b3e44"


@pytest.fixture
def metric():
    """Registry readers: ``metric.value(name, **labels)`` and ``metric.family(name)``."""

    def value(name: str, **labels: str) -> float:
        return REGISTRY.get_sample_value(name, labels) or 0.0

    def family(name: str):
        base = name.removesuffix("_total")
        (found,) = [m for m in REGISTRY.collect() if m.name == base]
        return found

    return SimpleNamespace(value=value, family=family)


@pytest.fixture
def anchored_export():
    """Build an evidence export whose anchor adapter fails or succeeds."""

    async def export(*, error: Exception | None) -> None:
        service, _keyring = await _service(FakeAnchor(error=error), Recorder())
        await service.build_session_evidence_package("session-1", anchor=True)

    return export


@pytest.fixture
def sink():
    adapter = PrometheusGovernanceMetricsAdapter()
    previous = observability._governance_sink
    install_governance_counter_sink(adapter)
    yield adapter
    install_governance_counter_sink(previous)


def test_metric_names_registered_and_labels_bounded(sink, metric):
    for name, labels in GOVERNANCE_COUNTERS.items():
        family = metric.family(name)
        assert family.type == "counter", name
        if name != "sandbox_chromium_sandbox_fallback_total":
            assert tuple(governance_metrics.LABEL_VALUES[name]) == labels, name

    # Identifiers, tool names and secret material never become label values.
    for name, labels in governance_metrics.LABEL_VALUES.items():
        hostile = dict(zip(labels, (RUN_ID, SECRET), strict=False))
        bounded = governance_metrics.bounded_labels(name, hostile)
        assert set(bounded) == set(labels)
        assert all(value == governance_metrics.OTHER for value in bounded.values()), name

    before = metric.value("credential_leak_blocked_total", surface="other", kind="other")
    sink.increment("credential_leak_blocked_total", 1, {"surface": RUN_ID, "kind": SECRET})
    assert (
        metric.value("credential_leak_blocked_total", surface="other", kind="other") == before + 1
    )
    for family_name in GOVERNANCE_COUNTERS:
        for sample in metric.family(family_name).samples:
            assert RUN_ID not in sample.labels.values()
            assert SECRET not in sample.labels.values()


def test_unknown_counter_name_and_non_positive_amounts_are_ignored(sink, metric):
    before = metric.value("policy_drift_total")
    sink.increment("no_such_metric_total", 1, {})
    sink.increment("policy_drift_total", 0, {})
    GovernanceCounter("policy_drift_total").add(-1)
    assert metric.value("policy_drift_total") == before


def test_application_counter_is_noop_without_sink_and_records_with_sink(sink, metric):
    labels = {"surface": "tool_arguments", "kind": "aws_access_key_id"}
    before = metric.value("credential_leak_blocked_total", **labels)

    install_governance_counter_sink(None)
    record_credential_leak_blocked("tool_arguments", ("aws_access_key_id",))
    assert metric.value("credential_leak_blocked_total", **labels) == before

    install_governance_counter_sink(sink)
    record_credential_leak_blocked("tool_arguments", ("aws_access_key_id",))
    assert metric.value("credential_leak_blocked_total", **labels) == before + 1


def test_projector_counts_policy_tiers_escalations_and_drift_once_per_flush(metric):
    def event(event_type: str, **payload):
        return SimpleNamespace(event_type=event_type, public_payload=payload)

    t3 = {"tier": "T3", "outcome": "deny"}
    t1 = {"tier": "T1", "outcome": "require_approval"}
    owner = {"level": "team_owner"}
    before = (
        metric.value("policy_decisions_total", **t3),
        metric.value("policy_decisions_total", **t1),
        metric.value("approval_escalations_total", **owner),
        metric.value("policy_drift_total"),
    )
    metrics_pass = _MetricsPass()
    for item in (
        event("PolicyEvaluated", invocation_id=RUN_ID, tier="T3"),
        event("PolicyEvaluated", invocation_id=RUN_ID, tier="T1"),
        event("ApprovalEscalated", approval_id=RUN_ID, level="team_owner"),
        event("ActivityFailed", failure_code="POLICY_DRIFT"),
        event("ActivityFailed", failure_code="TOOL_PREVIEW_CHANGED"),
    ):
        metrics_pass.observe(item)
    # Nothing is counted until the pass commits and flushes.
    assert metric.value("policy_drift_total") == before[3]

    metrics_pass.flush()

    assert metric.value("policy_decisions_total", **t3) == before[0] + 1
    assert metric.value("policy_decisions_total", **t1) == before[1] + 1
    assert metric.value("approval_escalations_total", **owner) == before[2] + 1
    assert metric.value("policy_drift_total") == before[3] + 1


async def test_failed_anchor_increments_evidence_anchor_unavailable(sink, metric, anchored_export):
    before = metric.value("evidence_anchor_unavailable_total", kind="transparency_log")

    await anchored_export(error=RuntimeError("log offline"))
    assert metric.value("evidence_anchor_unavailable_total", kind="transparency_log") == before + 1

    await anchored_export(error=None)
    assert metric.value("evidence_anchor_unavailable_total", kind="transparency_log") == before + 1


def test_alerted_counters_expose_every_allowed_series_at_zero_before_any_event(metric):
    """increase() only sees a series that existed before its first event."""
    assert governance_metrics.ALERTED_COUNTERS == (
        "credential_leak_blocked_total",
        "evidence_anchor_unavailable_total",
    )
    for name in governance_metrics.ALERTED_COUNTERS:
        labels = governance_metrics.LABEL_VALUES[name]
        exposed = {
            tuple(sample.labels[label] for label in labels)
            for sample in metric.family(name).samples
            if sample.name == name
        }
        expected = set(
            product(*(sorted(values | {governance_metrics.OTHER}) for values in labels.values()))
        )
        assert expected <= exposed, name
    # Exposed (as 0 unless a test recorded one): not just the type line.
    assert (
        REGISTRY.get_sample_value("evidence_anchor_unavailable_total", {"kind": "rfc3161"})
        is not None
    )
    assert (
        REGISTRY.get_sample_value(
            "credential_leak_blocked_total", {"surface": "mcp_send", "kind": "pem_private_key"}
        )
        is not None
    )
