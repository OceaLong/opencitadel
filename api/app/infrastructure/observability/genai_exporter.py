"""Export derived GenAI spans through the OpenTelemetry SDK, never blocking the projector.

Spans are rebuilt as ``ReadableSpan`` values with explicit, deterministic
trace/span IDs (the SDK tracer would generate random ones) and queued on a
``BatchSpanProcessor`` whose worker thread delivers them. ``export`` only
queues and returns immediately. Task 4 calls ``flush()`` once per projector
pass via ``asyncio.to_thread``, outside the DB transaction; ``flush`` runs the
blocking SDK flush on a daemon helper thread and waits at most ``timeout_ms``.
``export_timeout_millis=5000`` is passed to the processor but the installed SDK
(1.42.1) stores it without using it, so a hung sink is not bounded by it.

Failures are counted, never raised: the projector's transaction must not depend
on a collector being reachable. Spans the SDK drops because its queue is full
count as errors too. Dedupe happens when a span is queued, so a span whose
delivery later fails (or is dropped) is not retried unless ``force=True``.
"""

import hashlib
import logging
import threading
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Link, SpanContext, SpanKind, TraceFlags
from opentelemetry.trace.status import Status, StatusCode

from app.infrastructure.observability.genai_spans import DerivedSpan
from core.config import DeploymentSettings

try:
    from prometheus_client import Counter
except ImportError:  # pragma: no cover
    Counter = None  # type: ignore

logger = logging.getLogger(__name__)

_FLUSH_BUDGET_MS = 250
_MAX_QUEUE_SIZE = 8192
_EXPORT_TIMEOUT_MS = 5000
_MAX_RESOURCES = 1024

if Counter is not None:
    EXPORT_ERRORS = Counter(
        "execution_otel_export_errors_total",
        "GenAI span export batches that failed",
    )
    SPANS_EXPORTED = Counter(
        "execution_otel_spans_exported_total",
        "GenAI spans delivered to the OTel exporter",
    )
else:  # pragma: no cover
    EXPORT_ERRORS = SPANS_EXPORTED = None


@dataclass(frozen=True)
class ExporterStatus:
    """Exporter counters.

    ``exported_total`` counts spans the wrapped sink accepted. With the kernel's
    shared tracer-provider sink that means "handed to the provider's span
    processor", not "acknowledged by the collector".
    """

    enabled: bool
    exported_total: int
    deduped_total: int
    errors_total: int
    last_error: str | None
    last_error_at: datetime | None


class _CountingExporter(SpanExporter):
    """Wraps the real exporter on the worker thread; records outcomes, swallows errors."""

    def __init__(self, inner: SpanExporter, owner: "GenAISpanExporter") -> None:
        self._inner = inner
        self._owner = owner

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        try:
            result = self._inner.export(spans)
        except Exception as exc:  # noqa: BLE001 - exporter plugins raise arbitrary errors
            self._owner._record_failure(f"{type(exc).__name__}: {exc}")
            return SpanExportResult.FAILURE
        if result == SpanExportResult.SUCCESS:
            self._owner._record_success(len(spans))
        else:
            self._owner._record_failure("exporter returned FAILURE")
        return result

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis)


class GenAISpanExporter:
    def __init__(
        self,
        *,
        settings: DeploymentSettings,
        exporter: SpanExporter | None = None,
        dedupe_capacity: int = 100_000,
        queue_size: int = _MAX_QUEUE_SIZE,
    ) -> None:
        self._settings = settings
        self._capacity = max(1, dedupe_capacity)
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._resources: OrderedDict[str, Resource] = OrderedDict()
        self._lock = threading.Lock()
        self._flusher: threading.Thread | None = None
        self._exported = 0
        self._deduped = 0
        self._errors = 0
        self._last_error: str | None = None
        self._last_error_at: datetime | None = None
        self._processor: BatchSpanProcessor | None = None
        if settings.otel_enabled:
            sink = exporter if exporter is not None else self._default_sink(settings)
            if sink is not None:
                self._processor = BatchSpanProcessor(
                    _CountingExporter(sink, self),
                    max_queue_size=queue_size,
                    max_export_batch_size=min(512, queue_size),
                    export_timeout_millis=_EXPORT_TIMEOUT_MS,
                )

    @staticmethod
    def _default_sink(settings: DeploymentSettings) -> SpanExporter | None:
        if not settings.otel_exporter_endpoint:
            return None
        try:
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

            return OTLPSpanExporter(endpoint=settings.otel_exporter_endpoint)
        except ImportError:
            logger.warning("OTLP exporter not installed; GenAI span export disabled")
            return None

    def export(
        self,
        spans: Sequence[DerivedSpan],
        *,
        force: bool = False,
        scope_key: str | None = None,
    ) -> int:
        """Queue spans without waiting; return how many were queued (dedupe-skipped and dropped excluded).

        ``scope_key`` is hashed into the ``opencitadel.workspace.hash`` resource
        attribute; the plaintext never leaves the process.
        """
        processor = self._processor
        if processor is None:
            return 0
        try:
            return self._export(processor, spans, force, scope_key)
        except Exception as exc:  # noqa: BLE001 - export must never fail the projector pass
            self._record_failure(f"{type(exc).__name__}: {exc}")
            return 0

    def _export(
        self,
        processor: BatchSpanProcessor,
        spans: Sequence[DerivedSpan],
        force: bool,
        scope_key: str | None,
    ) -> int:
        fresh: list[DerivedSpan] = []
        with self._lock:
            for span in spans:
                if not force and span.span_id in self._seen:
                    self._seen.move_to_end(span.span_id)
                    self._deduped += 1
                    continue
                self._seen[span.span_id] = None
                self._seen.move_to_end(span.span_id)
                while len(self._seen) > self._capacity:
                    self._seen.popitem(last=False)
                fresh.append(span)
        if not fresh:
            return 0
        resource = self._resource_for(scope_key)
        queued = 0
        for span in fresh:
            if self._queue_full(processor):
                self._record_failure("span queue full; span dropped")
            else:
                queued += 1
            processor.on_end(_to_readable(span, resource))
        return queued

    @staticmethod
    def _queue_full(processor: BatchSpanProcessor) -> bool:
        # SDK 1.42.1 drops silently (log warning only) when its queue is full.
        inner = getattr(processor, "_batch_processor", None)
        queue = getattr(inner, "_queue", None)
        limit = getattr(inner, "_max_queue_size", None)
        return queue is not None and limit is not None and len(queue) >= limit

    def _flush_pending(self) -> bool:
        # SDK force_flush is blocking and ignores its timeout; a flush still running
        # means the sink is slow, so later flushes do not stack up threads.
        with self._lock:
            return self._flusher is not None and self._flusher.is_alive()

    def flush(self, timeout_ms: int = _FLUSH_BUDGET_MS) -> bool:
        """Deliver queued spans; True when the flush completed within ``timeout_ms``."""
        processor = self._processor
        if processor is None:
            return True
        if self._flush_pending():
            return False
        flusher = threading.Thread(
            target=self._flush_quietly, args=(processor,), name="genai-span-flush", daemon=True
        )
        with self._lock:
            self._flusher = flusher
        flusher.start()
        flusher.join(timeout_ms / 1000)
        return not flusher.is_alive()

    def _flush_quietly(self, processor: BatchSpanProcessor) -> None:
        try:
            processor.force_flush()
        except Exception as exc:  # noqa: BLE001 - flush must not escape the helper thread
            self._record_failure(f"{type(exc).__name__}: {exc}")

    def shutdown(self) -> None:
        if self._processor is not None:
            self._processor.shutdown()

    def status(self) -> ExporterStatus:
        with self._lock:
            return ExporterStatus(
                enabled=self._processor is not None,
                exported_total=self._exported,
                deduped_total=self._deduped,
                errors_total=self._errors,
                last_error=self._last_error,
                last_error_at=self._last_error_at,
            )

    def _resource_for(self, scope_key: str | None) -> Resource:
        key = hashlib.sha256(scope_key.encode()).hexdigest()[:16] if scope_key else ""
        with self._lock:
            cached = self._resources.get(key)
            if cached is not None:
                return cached
            attrs = {"service.name": self._settings.otel_service_name}
            if key:
                attrs["opencitadel.workspace.hash"] = key
            resource = Resource.create(attrs)
            self._resources[key] = resource
            while len(self._resources) > _MAX_RESOURCES:
                self._resources.popitem(last=False)
            return resource

    def _record_success(self, count: int) -> None:
        with self._lock:
            self._exported += count
        if SPANS_EXPORTED is not None:
            SPANS_EXPORTED.inc(count)

    def record_failure(self, reason: str, count: int = 1) -> None:
        """Count ``count`` GenAI span failures observed outside the exporter.

        Callers (the formal projector's span derivation) share ``errors_total``
        and ``execution_otel_export_errors_total`` with export failures.
        """
        if count <= 0:
            return
        with self._lock:
            self._errors += count
            self._last_error = reason[:500]
            self._last_error_at = datetime.now(UTC)
        if EXPORT_ERRORS is not None:
            EXPORT_ERRORS.inc(count)
        logger.warning("GenAI span export failed: %s", reason)

    def _record_failure(self, message: str) -> None:
        self.record_failure(message)


def _context(trace_id: str, span_id: str) -> SpanContext:
    return SpanContext(
        trace_id=int(trace_id, 16),
        span_id=int(span_id, 16),
        is_remote=False,
        trace_flags=TraceFlags(TraceFlags.SAMPLED),
    )


def _ns(value: datetime) -> int:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return int(value.timestamp() * 1_000_000_000)


def _to_readable(span: DerivedSpan, resource: Resource) -> ReadableSpan:
    status = {
        "ok": Status(StatusCode.OK),
        "error": Status(StatusCode.ERROR),
    }.get(span.status, Status(StatusCode.UNSET))
    is_chat = span.attributes.get("gen_ai.operation.name") == "chat"
    return ReadableSpan(
        name=span.name,
        context=_context(span.trace_id, span.span_id),
        parent=_context(span.trace_id, span.parent_span_id) if span.parent_span_id else None,
        resource=resource,
        attributes=dict(span.attributes),
        links=[Link(_context(trace_id, span_id)) for trace_id, span_id in span.links],
        kind=SpanKind.CLIENT if is_chat else SpanKind.INTERNAL,
        status=status,
        start_time=_ns(span.start),
        end_time=_ns(span.end),
    )
