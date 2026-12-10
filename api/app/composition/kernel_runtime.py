"""Assemble one ExecutionKernelRuntime from its persistence and wake-up ports.

Composition-root construction moved out of ``infrastructure/adapters`` (D14/
P2-13): infrastructure modules provide adapters, but only the composition layer
may know the complete kernel wiring (and import the ``app.execution_kernel``
process module).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from socket import gethostname

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from redis.asyncio import Redis
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.application.execution.activity_registry import ActivityRegistry
from app.application.execution.activity_worker import (
    DEFAULT_ACTIVITY_MAX_CONCURRENCY,
    ActivityWorker,
)
from app.application.execution.decision_worker import DecisionWorker
from app.application.execution.inbox_worker import InboxWorker
from app.application.execution.outbox_dispatcher import OutboxDispatcher
from app.application.execution.run_service import RunService
from app.application.execution.timer_dispatcher import TimerDispatcher
from app.composition.outbound_policy import outbound_network_policy
from app.domain.execution.definition import SchemaCompatibility
from app.domain.execution.run import RunAggregate
from app.domain.models.authorization import AuthorizationContext
from app.execution_kernel import ExecutionKernelRuntime
from app.infrastructure.adapters.approval_escalation_webhook import (
    ESCALATION_WEBHOOK_TOTAL_SECONDS,
    SsrfSafeEscalationWebhook,
)
from app.infrastructure.adapters.execution_ports import (
    SqlAlchemyExecutionMetricsAdapter,
    SqlAlchemyOutboxStore,
    SqlAlchemyTimerDispatcher,
)
from app.infrastructure.adapters.redis_capabilities import (
    RedisNotificationPublisher,
    RedisWakeupAdapter,
)
from app.infrastructure.execution.postgres_activity_store import (
    DEFAULT_MAX_CLAIM_ATTEMPTS as DEFAULT_ACTIVITY_MAX_CLAIM_ATTEMPTS,
)
from app.infrastructure.execution.postgres_activity_store import PostgresActivityStore
from app.infrastructure.execution.postgres_approval_audit import PostgresApprovalAuditDelivery
from app.infrastructure.execution.postgres_delegations import PostgresDelegationCascade
from app.infrastructure.execution.postgres_formal_projector import (
    PostgresApprovalNotifier,
    PostgresFormalProjector,
)
from app.infrastructure.execution.postgres_inbox import (
    DEFAULT_MAX_CLAIM_ATTEMPTS as DEFAULT_INBOX_MAX_CLAIM_ATTEMPTS,
)
from app.infrastructure.execution.postgres_inbox import PostgresInbox
from app.infrastructure.execution.postgres_inbox_source import PostgresInboxSource
from app.infrastructure.execution.postgres_owner_scope_source import PostgresOwnerScopeSource
from app.infrastructure.execution.postgres_progress_sink import PostgresActivityProgressSink
from app.infrastructure.execution.postgres_run_context_source import PostgresRunContextSource
from app.infrastructure.execution.postgres_run_decision_source import PostgresRunDecisionSource
from app.infrastructure.execution.root_run_resolver import PostgresRootRunResolver
from app.infrastructure.execution.sqlalchemy_orchestrator import (
    SqlAlchemyExecutionOrchestrator,
)
from app.infrastructure.observability.execution_metrics import record_activity_lease_event
from app.infrastructure.observability.genai_exporter import GenAISpanExporter
from app.infrastructure.observability.genai_spans import GenAISpanDeriver
from core.config import DeploymentSettings
from core.otel import tracer_provider


class _TracerProviderSink(SpanExporter):
    """Hand GenAI spans to the process tracer provider's span processors.

    One OTLP channel per process (phase-5 ruling): instead of the exporter
    opening its own gRPC connection, derived spans join the batch processor
    that ``core.otel.setup_observability`` installed for in-process spans.
    The provider is shared, so shutting this sink down leaves it running.
    """

    def __init__(self, provider) -> None:
        self._provider = provider

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        # TracerProvider exposes no public fan-out; its composite processor is
        # the object every SDK span is ended through.
        processor = getattr(self._provider, "_active_span_processor", None)
        if processor is None:
            return SpanExportResult.FAILURE
        for span in spans:
            processor.on_end(span)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._provider.force_flush(timeout_millis)


def build_genai_span_projection(
    settings: DeploymentSettings | None,
) -> tuple[GenAISpanExporter | None, GenAISpanDeriver]:
    """Exporter + deriver for the formal projector; no exporter when OTel is off.

    ``settings`` is the process entry point's single ``DeploymentSettings``.
    ``tracer_provider()`` is only set once ``setup_observability`` ran with
    ``OTEL_ENABLED=true``; without settings or a provider nothing is exported.
    """
    provider = tracer_provider()
    if settings is None or provider is None:
        return None, GenAISpanDeriver()
    return (
        GenAISpanExporter(settings=settings, exporter=_TracerProviderSink(provider)),
        GenAISpanDeriver(capture_content=settings.otel_capture_content),
    )


def open_activity_lease_sessions(
    database_uri: str,
    *,
    signing_secret: str,
    activity_max_concurrency: int,
    pool_recycle_seconds: int = -1,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    """A dedicated pool for the activity worker's claim/heartbeat/defer statements.

    Handler transactions use the process pool and may each hold a connection
    for as long as their work runs (a long session's closure validation runs
    for seconds). A lease heartbeat queued behind them in that pool times out
    (claim_ttl / 6) and the lease goes unconfirmed. One connection per
    concurrent claim plus one for claiming keeps the lease path independent;
    it adds at most ``activity_max_concurrency + 1`` connections per kernel
    process.
    """
    engine = create_async_engine(
        database_uri,
        pool_size=activity_max_concurrency + 1,
        max_overflow=0,
        pool_timeout=10,
        pool_pre_ping=True,
        # Same recycle interval as the process pool (-1: never).
        pool_recycle=pool_recycle_seconds,
        hide_parameters=True,
    )
    return engine, async_sessionmaker(
        engine,
        autoflush=False,
        info={"database_authorization_signing_secret": signing_secret},
    )


def build_execution_kernel_runtime(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    redis: Redis,
    authorization: AuthorizationContext,
    activity_registry: ActivityRegistry,
    worker_id: str | None = None,
    lease_session_factory: async_sessionmaker[AsyncSession] | None = None,
    activity_max_concurrency: int = DEFAULT_ACTIVITY_MAX_CONCURRENCY,
    activity_max_claim_attempts: int = DEFAULT_ACTIVITY_MAX_CLAIM_ATTEMPTS,
    inbox_max_claim_attempts: int = DEFAULT_INBOX_MAX_CLAIM_ATTEMPTS,
    approval_ttl_minutes=None,
    content_writer=None,
    evaluation_execution=None,
    progress_sink_wrapper=None,
    effect_store=None,
    definitions=None,
    span_projection: tuple[GenAISpanExporter | None, GenAISpanDeriver] | None = None,
    settings: DeploymentSettings | None = None,
) -> ExecutionKernelRuntime:
    from app.infrastructure.execution.postgres_activity_timeout import PostgresActivityTimeoutGuard

    command_handler = SqlAlchemyExecutionOrchestrator(
        activity_timeout=PostgresActivityTimeoutGuard(activity_registry),
        evaluation_execution=evaluation_execution,
        session_factory=session_factory,
        aggregates={"run": RunAggregate()},
        authorization=authorization,
        inbox_factory=lambda session: PostgresInbox(
            session,
            max_claim_attempts=inbox_max_claim_attempts,
        ),
    )
    if effect_store is not None:
        effect_store.bind_orchestrator(command_handler)
    run_service = RunService(orchestrator=command_handler)
    approval_notifier = PostgresApprovalNotifier(
        session_factory=session_factory,
        authorization=authorization,
        publisher=RedisNotificationPublisher(redis),
    )
    progress_sink = PostgresActivityProgressSink(
        session_factory=session_factory,
        authorization=authorization,
    )
    if progress_sink_wrapper is not None:
        progress_sink = progress_sink_wrapper(progress_sink)
    if definitions is not None:
        definitions.validate_handlers(activity_registry)
    span_exporter, span_deriver = (
        span_projection if span_projection is not None else build_genai_span_projection(settings)
    )
    supported_definitions = (
        frozenset(value.digest for value in definitions.manifests)
        if definitions is not None
        else None
    )
    supported_handlers = (
        frozenset(
            (value.digest, item.activity_type, item.handler_version)
            for value in definitions.manifests
            for item in value.handlers
        )
        if definitions is not None
        else None
    )
    supported_schemas = None
    if definitions is not None:
        declared = {
            schema for manifest in definitions.manifests for schema in manifest.command_schemas
        }
        # Cancellation is an aggregate command, independent of planner presence.
        cancel_version = RunAggregate().command_registry.latest_version("CancelRun")
        declared.add(
            SchemaCompatibility(
                name="CancelRun", minimum=1, maximum=cancel_version, write_version=cancel_version
            )
        )
        supported_schemas = tuple(
            sorted(declared, key=lambda schema: (schema.name, schema.minimum, schema.maximum))
        )
    return ExecutionKernelRuntime(
        command_handler=command_handler,
        inbox_worker=InboxWorker(
            source=PostgresInboxSource(
                session_factory=session_factory,
                authorization=authorization,
                supported_schemas=supported_schemas,
            ),
            handler=command_handler,
        ),
        activity_worker=ActivityWorker(
            lease_observer=record_activity_lease_event,
            root_run_resolver=PostgresRootRunResolver(
                session_factory=session_factory,
                authorization=authorization,
            ),
            execution_gate=evaluation_execution,
            content_writer=content_writer,
            # Claims and lease heartbeats never queue behind handler transactions.
            store=PostgresActivityStore(
                session_factory=lease_session_factory or session_factory,
                authorization=authorization,
                max_claim_attempts=activity_max_claim_attempts,
                supported_implementations=supported_handlers,
            ),
            run_contexts=PostgresRunContextSource(
                session_factory=session_factory,
                authorization=authorization,
            ),
            run_service=run_service,
            registry=activity_registry,
            definitions=definitions,
            worker_id=worker_id or f"{gethostname()}:execution-kernel",
            max_concurrency=activity_max_concurrency,
            # The application worker classifies these as transient infrastructure
            # faults (defer + backoff) rather than activity failures; the
            # SQLAlchemy driver family is contributed here at the wiring seam.
            infrastructure_errors=(SQLAlchemyError, OSError, TimeoutError),
            progress_sink=progress_sink,
        ),
        decision_worker=DecisionWorker(
            source=PostgresRunDecisionSource(
                session_factory=session_factory,
                authorization=authorization,
                supported_definitions=supported_definitions,
            ),
            run_service=run_service,
            definitions=definitions,
            approval_ttl_minutes=approval_ttl_minutes,
        ),
        outbox_dispatcher=OutboxDispatcher(
            store=SqlAlchemyOutboxStore(
                session_factory=session_factory,
                authorization=authorization,
            ),
            publisher=RedisWakeupAdapter(redis),
            # Approval notices are outbox rows since K4-2: the projector writes
            # them transactionally, this dispatcher delivers (and redelivers)
            # them through the durable notifier. Escalations (Phase 4) ride the
            # same outbox: in-app through the same notifier, the webhook level
            # through the SSRF-safe client under the deployment outbound policy.
            approval_notifier=approval_notifier,
            escalation_notifier=approval_notifier,
            # 30 s claim TTL (dispatcher default) - 5 s margin leaves 25 s; one
            # webhook attempt is capped at 10 s by both the dispatcher and the
            # adapter, so it ends while this worker still owns the claim.
            escalation_webhook_timeout=timedelta(seconds=ESCALATION_WEBHOOK_TOTAL_SECONDS),
            escalation_webhook=SsrfSafeEscalationWebhook(
                outbound_policy=outbound_network_policy(settings) if settings is not None else None,
            ),
            approval_link_base=settings.frontend_base_url if settings is not None else "",
            # Approval decisions write their audit entry into an outbox row in
            # the decision transaction (P4-A08); this delivers it into the
            # signed audit chain, at most once per row.
            approval_audit=(
                PostgresApprovalAuditDelivery(
                    session_factory=session_factory,
                    authorization=authorization,
                    signing_key=settings.audit_signing_key,
                    signing_key_id=settings.audit_signing_key_id,
                )
                if settings is not None
                else None
            ),
            # A cancelled parent cancels its delegated children (and revokes
            # their grants); a revoked parent grant revokes theirs (P3-07).
            delegation_cascade=PostgresDelegationCascade(
                session_factory=session_factory,
                authorization=authorization,
            ),
            delivery_errors=(OSError, RuntimeError, ValueError, SQLAlchemyError),
        ),
        timer_dispatcher=TimerDispatcher(
            dispatcher=SqlAlchemyTimerDispatcher(
                session_factory=session_factory,
                authorization=authorization,
            )
        ),
        projector=PostgresFormalProjector(
            session_factory=session_factory,
            authorization=authorization,
            span_exporter=span_exporter,
            span_deriver=span_deriver,
        ),
        owner_scopes=PostgresOwnerScopeSource(
            session_factory=session_factory,
            authorization=authorization,
        ),
        metrics=SqlAlchemyExecutionMetricsAdapter(
            session_factory=session_factory,
            authorization=authorization,
        ),
        activity_registry=activity_registry,
    )


__all__ = ["build_execution_kernel_runtime", "build_genai_span_projection"]
