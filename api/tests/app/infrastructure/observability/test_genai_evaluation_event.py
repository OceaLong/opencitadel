"""P5-A06: gen_ai.evaluation.result log events are derived, private-text-free, never fatal."""

from uuid import uuid4

import pytest
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

from app.domain.execution.trace_identity import span_id_for, trace_id_for
from app.infrastructure.observability.genai_events import emit_evaluation_result


@pytest.fixture
def sink():
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    return provider, exporter


def test_evaluation_result_event_carries_dimension_score_and_source(sink):
    provider, exporter = sink
    root, subject, batch = uuid4(), uuid4(), uuid4()
    emit_evaluation_result(
        root_run_id=root,
        subject_run_id=subject,
        name="trajectory_no_effect_without_approval",
        score=1.0,
        label="rule_passed",
        source="rule",
        rubric_dimension=None,
        batch_id=batch,
        logger_provider=provider,
    )
    rec = exporter.get_finished_logs()[0].log_record
    attrs = rec.attributes
    assert attrs["event.name"] == "gen_ai.evaluation.result"
    assert attrs["gen_ai.evaluation.name"] == "trajectory_no_effect_without_approval"
    assert attrs["gen_ai.evaluation.score.value"] == 1.0
    assert attrs["gen_ai.evaluation.score.label"] == "rule_passed"
    assert attrs["opencitadel.evaluation.source"] == "rule"
    assert "opencitadel.evaluation.rubric_dimension" not in attrs
    assert attrs["opencitadel.evaluation.batch_id"] == str(batch)
    assert rec.trace_id == int(trace_id_for(root), 16)
    assert rec.span_id == int(span_id_for("run", str(subject)), 16)
    assert rec.body is None
    assert set(attrs) <= {
        "event.name",
        "gen_ai.evaluation.name",
        "gen_ai.evaluation.score.value",
        "gen_ai.evaluation.score.label",
        "opencitadel.evaluation.source",
        "opencitadel.evaluation.rubric_dimension",
        "opencitadel.evaluation.batch_id",
    }


def test_model_score_carries_rubric_dimension_and_missing_score_is_omitted(sink):
    provider, exporter = sink
    r = uuid4()
    emit_evaluation_result(
        root_run_id=r,
        subject_run_id=r,
        name="accuracy",
        score=None,
        label="error",
        source="model",
        rubric_dimension="accuracy",
        batch_id=uuid4(),
        logger_provider=provider,
    )
    attrs = exporter.get_finished_logs()[0].log_record.attributes
    assert attrs["opencitadel.evaluation.rubric_dimension"] == "accuracy"
    assert "gen_ai.evaluation.score.value" not in attrs


def test_disabled_provider_is_a_noop(sink, monkeypatch):
    from core import otel

    _, exporter = sink  # an isolated provider that must stay untouched
    monkeypatch.setattr(otel, "_logger_provider", None)
    r = uuid4()
    emit_evaluation_result(
        root_run_id=r,
        subject_run_id=r,
        name="x",
        score=1.0,
        label=None,
        source="human",
        rubric_dimension="x",
        batch_id=uuid4(),
    )
    assert exporter.get_finished_logs() == ()


def test_exporter_failure_is_swallowed_and_logged_with_fixed_reason(caplog):
    class Broken:
        def get_logger(self, *_a, **_k):
            raise RuntimeError("secret endpoint detail")

    r = uuid4()
    emit_evaluation_result(
        root_run_id=r,
        subject_run_id=r,
        name="x",
        score=0.0,
        label=None,
        source="rule",
        rubric_dimension=None,
        batch_id=uuid4(),
        logger_provider=Broken(),
    )
    assert "evaluation_event_emit_failed" in caplog.text
    assert "secret endpoint detail" not in caplog.text


def test_setup_disabled_installs_no_log_provider(monkeypatch):
    from core import otel
    from core.config import DeploymentSettings

    monkeypatch.setattr(otel, "_initialized", False)
    monkeypatch.setattr(otel, "_logger_provider", None)
    otel.setup_observability(settings=DeploymentSettings(otel_enabled=False))
    assert otel.logger_provider() is None
