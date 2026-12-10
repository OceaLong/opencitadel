import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.infrastructure.observability import genai_exporter as module
from app.infrastructure.observability.genai_exporter import GenAISpanExporter
from app.infrastructure.observability.genai_spans import DerivedSpan
from core.config import DeploymentSettings

TRACE = "0123456789abcdef0123456789abcdef"


def _spans(n: int = 3) -> list[DerivedSpan]:
    t0 = datetime(2026, 11, 2, tzinfo=UTC)
    return [
        DerivedSpan(
            name=f"span-{i}",
            trace_id=TRACE,
            span_id=f"{i + 1:016x}",
            parent_span_id=None if i == 0 else f"{1:016x}",
            start=t0,
            end=t0 + timedelta(seconds=1),
            attributes={"gen_ai.operation.name": "chat", "tags": ["a"]},
            status="error" if i == 2 else "ok",
            links=(),
        )
        for i in range(n)
    ]


class _RaisingExporter:
    def export(self, spans):
        raise ConnectionError("endpoint unreachable")

    def shutdown(self):
        pass

    def force_flush(self, timeout_millis=30000):
        return True


class _SleepingExporter:
    def __init__(self, seconds: float) -> None:
        self.seconds = seconds

    def export(self, spans):
        time.sleep(self.seconds)
        return SpanExportResult.SUCCESS

    def shutdown(self):
        pass

    def force_flush(self, timeout_millis=30000):
        return True


def _settings(**kw) -> DeploymentSettings:
    return DeploymentSettings(otel_enabled=True, **kw)


def _flush(exporter: GenAISpanExporter) -> None:
    exporter.flush()


def test_export_writes_spans_with_explicit_context_and_dedupes():
    sink = InMemorySpanExporter()
    exporter = GenAISpanExporter(settings=_settings(), exporter=sink)
    spans = _spans()
    assert exporter.export(spans) == 3
    assert exporter.export(spans) == 0
    _flush(exporter)
    status = exporter.status()
    assert (status.exported_total, status.deduped_total) == (3, 3)
    finished = sink.get_finished_spans()
    assert len(finished) == 3
    assert {s.context.trace_id for s in finished} == {int(TRACE, 16)}
    child = next(s for s in finished if s.name == "span-1")
    assert child.context.span_id == 2
    assert child.parent.span_id == 1
    assert child.context.trace_flags.sampled
    assert not child.context.is_remote
    assert next(s for s in finished if s.name == "span-2").status.status_code.name == "ERROR"


def test_force_reexports():
    sink = InMemorySpanExporter()
    exporter = GenAISpanExporter(settings=_settings(), exporter=sink)
    spans = _spans()
    exporter.export(spans)
    assert exporter.export(spans, force=True) == 3
    _flush(exporter)
    assert exporter.status().exported_total == 6


def test_dedupe_capacity_evicts_oldest():
    exporter = GenAISpanExporter(
        settings=_settings(), exporter=InMemorySpanExporter(), dedupe_capacity=2
    )
    spans = _spans()
    exporter.export(spans)
    assert exporter.export(spans[:1]) == 1  # first span was evicted


def test_public_record_failure_counts_errors_and_prometheus():
    exporter = GenAISpanExporter(settings=_settings(), exporter=InMemorySpanExporter())
    before = module.EXPORT_ERRORS._value.get()
    exporter.record_failure("derive ValueError: boom", count=2)
    exporter.record_failure("ignored", count=0)
    status = exporter.status()
    assert status.errors_total == 2
    assert status.last_error == "derive ValueError: boom"
    assert status.last_error_at is not None
    assert module.EXPORT_ERRORS._value.get() - before == 2


def test_unreachable_endpoint_counts_error_and_does_not_raise():
    exporter = GenAISpanExporter(
        settings=_settings(otel_exporter_endpoint="http://127.0.0.1:9"),
        exporter=_RaisingExporter(),
    )
    before = module.EXPORT_ERRORS._value.get()
    assert exporter.export(_spans()) == 3
    assert exporter.flush(2000)
    status = exporter.status()
    assert status.errors_total >= 1
    assert status.last_error
    assert status.last_error_at
    assert module.EXPORT_ERRORS._value.get() > before


def test_slow_exporter_never_blocks_projector_pass():
    exporter = GenAISpanExporter(settings=_settings(), exporter=_SleepingExporter(seconds=30))
    t0 = time.monotonic()
    assert exporter.export(_spans()) == 3
    assert time.monotonic() - t0 < 0.05
    assert exporter.flush(250) is False
    t0 = time.monotonic()
    assert exporter.flush(250) is False  # pending flush is not stacked
    assert time.monotonic() - t0 < 0.05


def test_queue_overflow_drops_are_counted():
    gate = threading.Event()

    class _Blocking(_SleepingExporter):
        def export(self, spans):
            gate.wait(5)
            return SpanExportResult.SUCCESS

    exporter = GenAISpanExporter(settings=_settings(), exporter=_Blocking(0), queue_size=2)
    spans = _spans(3) + [replace(_spans(1)[0], span_id=f"{i + 100:016x}") for i in range(10)]
    before = module.EXPORT_ERRORS._value.get()
    queued = exporter.export(spans)
    gate.set()
    status = exporter.status()
    assert status.errors_total >= 1
    assert queued + status.errors_total >= len(spans)
    assert module.EXPORT_ERRORS._value.get() - before == status.errors_total


def test_disabled_settings_export_nothing():
    sink = InMemorySpanExporter()
    exporter = GenAISpanExporter(settings=DeploymentSettings(otel_enabled=False), exporter=sink)
    assert exporter.export(_spans()) == 0
    assert sink.get_finished_spans() == ()
    assert exporter.status().enabled is False


def test_workspace_resource_attribute_is_hashed():
    sink = InMemorySpanExporter()
    exporter = GenAISpanExporter(settings=_settings(), exporter=sink)
    exporter.export(_spans(1), scope_key="team:acme")
    _flush(exporter)
    attrs = sink.get_finished_spans()[0].resource.attributes
    value = attrs["opencitadel.workspace.hash"]
    assert len(value) == 16
    assert "team:" not in value
    assert "team:acme" not in str(attrs)
