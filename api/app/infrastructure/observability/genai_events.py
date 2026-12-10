"""Derived ``gen_ai.evaluation.result`` log events.

An observation of a score that is already durable: it carries no rubric text,
subject output or judge rationale, only identifiers, the numeric score and
labels. Emission queues on the batch log processor (no network I/O here) and
never raises: a failure is logged with a fixed reason code.
"""

import logging
from typing import Literal
from uuid import UUID

from app.domain.execution.trace_identity import span_id_for, trace_id_for

logger = logging.getLogger(__name__)

EVENT_NAME = "gen_ai.evaluation.result"
_LOGGER_NAME = "opencitadel.evaluation"


def emit_evaluation_result(
    *,
    root_run_id: UUID,
    subject_run_id: UUID,
    name: str,
    score: float | None,
    label: str | None,
    source: Literal["rule", "model", "human"],
    rubric_dimension: str | None,
    batch_id: UUID,
    logger_provider=None,
) -> None:
    try:
        provider = logger_provider
        if provider is None:
            from core.otel import logger_provider as installed

            provider = installed()
        if provider is None:
            return
        from opentelemetry._logs import LogRecord, SeverityNumber
        from opentelemetry.trace import TraceFlags

        attributes: dict[str, str | float] = {
            "event.name": EVENT_NAME,
            "gen_ai.evaluation.name": name,
            "opencitadel.evaluation.source": source,
            "opencitadel.evaluation.batch_id": str(batch_id),
        }
        if score is not None:
            attributes["gen_ai.evaluation.score.value"] = float(score)
        if label is not None:
            attributes["gen_ai.evaluation.score.label"] = label
        if rubric_dimension is not None:
            attributes["opencitadel.evaluation.rubric_dimension"] = rubric_dimension
        provider.get_logger(_LOGGER_NAME).emit(
            LogRecord(
                event_name=EVENT_NAME,
                severity_number=SeverityNumber.INFO,
                severity_text="INFO",
                trace_id=int(trace_id_for(root_run_id), 16),
                span_id=int(span_id_for("run", str(subject_run_id)), 16),
                trace_flags=TraceFlags(TraceFlags.SAMPLED),
                attributes=attributes,
            )
        )
    except Exception:  # noqa: BLE001 - a derived observation never fails the score
        logger.warning("evaluation_event_emit_failed")
