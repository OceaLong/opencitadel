"""Admin view of the OpenTelemetry export configuration and exporter health."""

from datetime import datetime
from typing import Literal, Protocol
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.composition.types import ApiRuntime
from app.interfaces.auth_dependencies import require_admin
from app.interfaces.schemas import Response
from app.interfaces.service_dependencies import require_api_runtime

router = APIRouter(prefix="/admin", tags=["管理员"])


class _ExporterStatusSource(Protocol):
    enabled: bool
    exported_total: int
    deduped_total: int
    errors_total: int
    last_error: str | None
    last_error_at: datetime | None


class ExporterStatusResponse(BaseModel):
    """Span exporter counters.

    The GenAI span exporter is constructed by the execution kernel (and the
    projection rebuild CLI), not by the API process. ``in_process`` is False
    when the API process holds no exporter; the counters are then zero and mean
    "unknown here", not "healthy" -- read the kernel's metrics for live counts.
    """

    in_process: bool
    enabled: bool
    exported_total: int
    deduped_total: int
    errors_total: int
    last_error: str | None
    last_error_at: datetime | None


class ObservabilityStatus(BaseModel):
    otel_enabled: bool
    exporter_endpoint_host: str
    capture_content: Literal["none", "redacted_preview"]
    exporter: ExporterStatusResponse
    metrics_endpoint_enabled: bool


def get_exporter_status() -> _ExporterStatusSource | None:
    """Exporter status held by the API process; it builds none, so None."""
    return None


def _endpoint_host(endpoint: str) -> str:
    """Host[:port] only -- credentials, path and query never leave the server."""
    if not endpoint:
        return ""
    parts = urlsplit(endpoint if "//" in endpoint else f"//{endpoint}")
    try:
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return ""
    return f"{host}:{port}" if port else host


def _exporter_response(status: _ExporterStatusSource | None) -> ExporterStatusResponse:
    if status is None:
        return ExporterStatusResponse(
            in_process=False,
            enabled=False,
            exported_total=0,
            deduped_total=0,
            errors_total=0,
            last_error=None,
            last_error_at=None,
        )
    return ExporterStatusResponse(
        in_process=True,
        enabled=status.enabled,
        exported_total=status.exported_total,
        deduped_total=status.deduped_total,
        errors_total=status.errors_total,
        last_error=status.last_error,
        last_error_at=status.last_error_at,
    )


@router.get(
    "/observability",
    response_model=Response[ObservabilityStatus],
    dependencies=[Depends(require_admin)],
)
async def get_observability_status(
    runtime: ApiRuntime = Depends(require_api_runtime),
    exporter_status: _ExporterStatusSource | None = Depends(get_exporter_status),
) -> Response[ObservabilityStatus]:
    settings = runtime.settings
    return Response.success(
        data=ObservabilityStatus(
            otel_enabled=settings.otel_enabled,
            exporter_endpoint_host=_endpoint_host(settings.otel_exporter_endpoint),
            capture_content=settings.otel_capture_content,
            exporter=_exporter_response(exporter_status),
            metrics_endpoint_enabled=bool(settings.metrics_token),
        )
    )
