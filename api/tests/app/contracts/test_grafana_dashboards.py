"""Grafana dashboards shipped with the Helm chart: validity, packaging, metric names."""

from __future__ import annotations

import importlib
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from prometheus_client import REGISTRY

for _module in ("execution_metrics", "genai_exporter", "governance_metrics", "llm_metrics"):
    importlib.import_module(f"app.infrastructure.observability.{_module}")

ROOT = Path(__file__).resolve().parents[4]
CHART = ROOT / "deploy/helm/opencitadel"
FILES = sorted((CHART / "files/grafana").glob("*.json"))
HELM = shutil.which("helm")
_PROMQL_WORDS = {
    "sum", "avg", "min", "max", "count", "by", "without", "on", "ignoring", "and", "or", "unless", "group_left", "group_right", "le",
}  # fmt: skip


def _exported_names() -> frozenset[str]:
    """Exact names a scrape exposes. Derived from collector type, because labelled
    metrics with no children yet have no samples to read."""
    names: set[str] = set()
    for family in REGISTRY.collect():
        if family.type == "counter":
            names.add(family.name + "_total")
        elif family.type == "histogram":
            names.update(family.name + suffix for suffix in ("_bucket", "_sum", "_count"))
        elif family.type == "gauge":
            names.add(family.name)
    return frozenset(names)


EXPORTED = _exported_names()


def _exprs(doc: dict):
    for panel in doc["panels"]:
        for target in panel.get("targets", []):
            yield target["expr"]


def _metric_names(expr: str) -> set[str]:
    expr = re.sub(r"\{[^}]*\}", "", expr)
    expr = re.sub(r'"[^"]*"', "", expr)
    expr = re.sub(r"\[[^\]]*\]", "", expr)
    names = set()
    for match in re.finditer(r"[a-zA-Z_][a-zA-Z0-9_]*(?!\w)(\s*\()?", expr):
        if match.group(1) or match.group(0).strip() in _PROMQL_WORDS:
            continue
        names.add(match.group(0).strip())
    # drop number-like / duration leftovers and aggregation labels after `by (...)`
    expr_labels = set(re.findall(r"\b(?:by|without)\s*\(([^)]*)\)", expr))
    for group in expr_labels:
        names -= {label.strip() for label in group.split(",")}
    return names


def _check_usage(expr: str, name: str) -> None:
    """Counters/histogram series are only meaningful through rate()/increase()."""
    if name.endswith(("_total", "_bucket")):
        assert re.search(rf"\b(?:rate|increase)\(\s*{name}\b", expr), (expr, name)
    if "histogram_quantile(" in expr:
        assert name.endswith("_bucket"), (expr, name)


def test_three_dashboards_are_valid_and_reference_registered_metrics():
    assert [f.name for f in FILES] == [
        "governance.json",
        "kernel-health.json",
        "model-usage-cost.json",
    ]
    uids = set()
    for f in FILES:
        doc = json.loads(f.read_text())
        assert doc["schemaVersion"] >= 36
        assert doc["panels"]
        uids.add(doc["uid"])
        seen = set()
        for expr in _exprs(doc):
            names = _metric_names(expr)
            assert names, (f.name, expr)
            for name in names:
                assert name in EXPORTED, (f.name, name)
                _check_usage(expr, name)
            seen |= names
        assert seen
    assert uids == {
        "opencitadel-kernel-health",
        "opencitadel-model-usage-cost",
        "opencitadel-governance",
    }


def test_required_metrics_are_present_in_dashboards():
    text = {f.name: "\n".join(_exprs(json.loads(f.read_text()))) for f in FILES}
    for needle in (
        "execution_otel_export_errors_total",
        "execution_projector_cursor_lag",
        "execution_lane_duration_seconds_bucket",
    ):
        assert needle in text["kernel-health.json"]
    for needle in (
        "llm_tokens_total",
        "execution_model_ttft_seconds_bucket",
        "execution_stream_result_mismatch_total",
    ):
        assert needle in text["model-usage-cost.json"]
    for needle in (
        "governance_approval_decision_seconds_bucket",
        'execution_effect_rows{state="unknown"}',
        'execution_policy_decisions_total{decision="deny"}',
        "execution_round_parallelism_bucket",
    ):
        assert needle in text["governance.json"]


def _render(tmp_path: Path, enabled: bool, labels: dict | None = None):
    values = {
        "publicUrl": "https://citadel.example.test",
        "monitoring": {"grafanaDashboards": {"enabled": enabled, "labels": labels or {}}},
    }
    path = tmp_path / "values.json"
    path.write_text(json.dumps(values))
    done = subprocess.run(
        [
            HELM,
            "template",
            "citadel",
            str(CHART),
            "--namespace",
            "team-citadel",
            "--values",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return [d for d in yaml.safe_load_all(done.stdout) if d]


@pytest.mark.skipif(HELM is None, reason="helm is not installed")
def test_helm_renders_dashboards_only_when_enabled(tmp_path):
    def configmaps(docs):
        return [
            d
            for d in docs
            if d["kind"] == "ConfigMap" and "grafana-dashboards" in d["metadata"]["name"]
        ]

    assert configmaps(_render(tmp_path, False)) == []
    [cm] = configmaps(_render(tmp_path, True, {"team": "sre"}))
    assert cm["metadata"]["labels"]["grafana_dashboard"] == "1"
    assert cm["metadata"]["labels"]["team"] == "sre"
    assert set(cm["data"]) == {"governance.json", "kernel-health.json", "model-usage-cost.json"}
    for key, body in cm["data"].items():
        assert json.loads(body) == json.loads((CHART / "files/grafana" / key).read_text())
