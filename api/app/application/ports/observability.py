"""Application-facing metric capabilities."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, runtime_checkable

from app.domain.models.patrol import PatrolCheckResult, PatrolFinding, PatrolRun


@dataclass(frozen=True)
class ModelMetricsSnapshot:
    multimodal_request_total: int = 0
    multimodal_fallback_total: int = 0
    multimodal_fallback_by_reason: dict[str, int] = field(default_factory=dict)
    multimodal_image_bytes_total: int = 0
    multimodal_image_count: int = 0
    resilience_events: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class ExecutionMetricsSnapshot:
    inbox_rows: dict[str, int]
    inbox_oldest_age_seconds: dict[str, float]
    outbox_lag_seconds: float
    outbox_redeliveries: int
    timer_lag_seconds: float
    activity_rows: dict[str, int]
    activity_oldest_age_seconds: dict[str, float]
    projector_cursor_lag: dict[str, int]
    effect_rows: dict[str, int] = field(default_factory=dict)
    effect_oldest_age_seconds: dict[str, float] = field(default_factory=dict)
    effect_request_rows: dict[str, int] = field(default_factory=dict)
    effect_query_observations: dict[str, int] = field(default_factory=dict)
    effect_manual_resolutions: dict[str, int] = field(default_factory=dict)
    effect_resolution_unavailable_rows: int = 0
    effect_integrity_conflict_rows: int = 0


@runtime_checkable
class ExecutionMetricsPort(Protocol):
    async def refresh(self, *, now: datetime) -> ExecutionMetricsSnapshot: ...


@runtime_checkable
class ModelMetricsPort(Protocol):
    def snapshot(self) -> ModelMetricsSnapshot: ...

    def record_resilience_event(
        self,
        event: str,
        model_id: str,
        provider: str,
    ) -> None: ...


@runtime_checkable
class GovernanceMetricsPort(Protocol):
    def record_chain_verification(self, result: str) -> None: ...

    def record_remediation_transition(self, status: str) -> None: ...

    def observe_patrol_finalized(
        self,
        run: PatrolRun,
        results: list[PatrolCheckResult],
        findings: list[PatrolFinding],
    ) -> None: ...


@runtime_checkable
class GovernanceCounterSink(Protocol):
    """Receives application-side governance counter increments by metric name."""

    def increment(self, name: str, amount: int, labels: Mapping[str, str]) -> None: ...


_governance_sink: GovernanceCounterSink | None = None


def install_governance_counter_sink(sink: GovernanceCounterSink | None) -> None:
    """Install the process-wide sink (composition root; ``None`` uninstalls)."""
    global _governance_sink
    _governance_sink = sink


class GovernanceCounter:
    """Application-side handle for one governance counter (P4-10).

    Application modules cannot import the Prometheus adapters, so they hold a
    named handle and the composition root installs the sink that owns the
    registered counters and bounds their label values. Until a sink is
    installed (unit tests, scripts) every ``add`` is a no-op. Labels carry
    kinds and surfaces only, never identifiers or secret material.
    """

    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name

    def add(self, amount: int = 1, attributes: Mapping[str, str] | None = None) -> None:
        sink = _governance_sink
        if sink is not None and amount > 0:
            sink.increment(self.name, amount, dict(attributes or {}))
