"""OpenTelemetry and Prometheus observability setup."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from core.config import DeploymentSettings

logger = logging.getLogger(__name__)
_initialized = False
_tracer_provider = None
_logger_provider = None


def setup_observability(
    app=None,
    *,
    settings: DeploymentSettings,
) -> None:
    global _initialized, _tracer_provider, _logger_provider
    if _initialized:
        return
    if not settings.otel_enabled:
        logger.info("OpenTelemetry disabled")
        _initialized = True
        return

    try:
        from opentelemetry import metrics, trace
        from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        logger.warning("OpenTelemetry packages not installed; skipping observability setup")
        _initialized = True
        return

    resource = Resource.create(
        {
            "service.name": settings.otel_service_name,
            "service.version": "1.0.0",
        }
    )
    tracer_provider = TracerProvider(resource=resource)
    if settings.otel_exporter_endpoint:
        tracer_provider.add_span_processor(
            BatchSpanProcessor(
                OTLPSpanExporter(endpoint=settings.otel_exporter_endpoint),
                max_queue_size=8192,
                # stored by SDK 1.42.1 but not enforced; kept for forward compatibility
                export_timeout_millis=5000,
            )
        )
    trace.set_tracer_provider(tracer_provider)
    _tracer_provider = tracer_provider

    if settings.otel_exporter_endpoint:
        # Evaluation result events: queued by the batch processor, delivered off-thread.
        try:
            from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
            from opentelemetry.sdk._logs import LoggerProvider
            from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

            log_provider = LoggerProvider(resource=resource)
            log_provider.add_log_record_processor(
                BatchLogRecordProcessor(
                    OTLPLogExporter(endpoint=settings.otel_exporter_endpoint),
                    max_queue_size=8192,
                )
            )
            _logger_provider = log_provider
        except ImportError:
            logger.warning("OpenTelemetry log packages not installed; evaluation events disabled")

    reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=settings.otel_exporter_endpoint)
        if settings.otel_exporter_endpoint
        else OTLPMetricExporter()
    )
    metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader]))

    if app is not None:
        try:
            from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

            FastAPIInstrumentor.instrument_app(app)
        except ImportError:
            pass

    _initialized = True
    logger.info("OpenTelemetry initialized: service=%s", settings.otel_service_name)


def tracer_provider():
    """Return the provider installed by ``setup_observability`` (None when disabled)."""
    return _tracer_provider


def logger_provider():
    """Return the log provider installed by ``setup_observability`` (None when disabled)."""
    return _logger_provider


def get_tracer(name: str = "opencitadel"):
    try:
        from opentelemetry import trace

        return trace.get_tracer(name)
    except ImportError:
        return _NoOpTracer()


class _NoOpSpan:
    """Span stand-in for when OpenTelemetry is not installed.

    Mirrors the OpenTelemetry API's ``NonRecordingSpan`` surface so callers can
    do ``with tracer.start_as_current_span(...) as span: span.set_attribute(...)``
    without guarding for ``None``. Every method is a no-op. When OTel *is*
    installed but tracing is disabled, ``trace.get_tracer`` already returns a
    real tracer whose spans expose the same no-op surface, so both paths agree.
    """

    def set_attribute(self, *args: object, **kwargs: object) -> None:
        return None

    def set_attributes(self, *args: object, **kwargs: object) -> None:
        return None

    def record_exception(self, *args: object, **kwargs: object) -> None:
        return None

    def set_status(self, *args: object, **kwargs: object) -> None:
        return None

    def add_event(self, *args: object, **kwargs: object) -> None:
        return None

    def end(self, *args: object, **kwargs: object) -> None:
        return None


class _NoOpTracer:
    @contextmanager
    def start_as_current_span(self, name: str, **kwargs: object) -> Iterator[_NoOpSpan]:
        yield _NoOpSpan()
