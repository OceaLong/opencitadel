"""OTLP configuration surface: .env.reference, Compose and Helm must agree on the keys."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[4]
HELM = shutil.which("helm")
KEYS = {
    "OTEL_ENABLED",
    "OTEL_SERVICE_NAME",
    "OTEL_EXPORTER_ENDPOINT",
    "OTEL_CAPTURE_CONTENT",
    "OTEL_REEXPORT_ON_REBUILD",
}


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _dotenv_comments(relative: str) -> set[str]:
    """Option names in a reference file, whether commented out or active."""
    return set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", _read(relative), flags=re.MULTILINE))


def test_env_reference_documents_all_otel_keys():
    documented = _dotenv_comments("deploy/config/.env.reference")
    assert documented >= KEYS | {"OTEL_TRACE_URL_TEMPLATE"}


def test_compose_passes_otel_keys_and_gates_collector_behind_profile():
    compose = yaml.safe_load(_read("docker-compose.yml"))
    assert set(compose["services"]["opencitadel-api"]["environment"]) >= KEYS
    collector = compose["services"]["opencitadel-otel-collector"]
    assert collector["profiles"] == ["observability"]
    assert collector["image"] == "otel/opentelemetry-collector-contrib:0.123.0"
    assert collector["ports"] == ["127.0.0.1:4317:4317"]
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in _read("docker-compose.yml")


def test_collector_config_receives_otlp_grpc_and_writes_file():
    config = yaml.safe_load(_read("deploy/config/otel-collector.yaml"))
    assert config["receivers"]["otlp"]["protocols"]["grpc"]["endpoint"] == "0.0.0.0:4317"
    assert config["exporters"]["file"]["path"] == "/var/otel/traces.jsonl"
    assert "debug" in config["exporters"]
    assert set(config["service"]["pipelines"]["traces"]["exporters"]) == {"debug", "file"}


@pytest.mark.skipif(HELM is None, reason="helm is not installed")
def test_helm_renders_otel_env_from_observability_values(tmp_path):
    values = tmp_path / "values.json"
    values.write_text(
        json.dumps(
            {
                "publicUrl": "https://citadel.example.test",
                "observability": {
                    "otel": {"enabled": True, "exporterEndpoint": "http://collector:4317"}
                },
            }
        )
    )
    completed = subprocess.run(
        [HELM, "template", "oc", str(ROOT / "deploy/helm/opencitadel"), "--values", str(values)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    for key in KEYS | {"OTEL_TRACE_URL_TEMPLATE"}:
        assert f"name: {key}" in completed.stdout, key
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in completed.stdout


@pytest.mark.skipif(HELM is None, reason="helm is not installed")
def test_helm_rejects_unknown_capture_content(tmp_path):
    values = tmp_path / "values.json"
    values.write_text(
        json.dumps(
            {
                "publicUrl": "https://citadel.example.test",
                "observability": {"otel": {"captureContent": "everything"}},
            }
        )
    )
    completed = subprocess.run(
        [HELM, "template", "oc", str(ROOT / "deploy/helm/opencitadel"), "--values", str(values)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode != 0
