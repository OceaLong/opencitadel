"""Kernel side of the sandbox ``/api/callbacks`` data plane (code_execute, P3-09).

Shared by the Docker and Kubernetes drivers. Transport failures and refused
calls become failed ``ToolResult``s with a stable ``data["error_code"]`` (the
sandbox's own code, or ``CALLBACK_TRANSPORT_FAILED``), so the callback bridge
never sees a driver exception.
"""

from __future__ import annotations

import logging
from urllib.parse import quote

import httpx

from app.domain.models.tool_result import ToolResult

logger = logging.getLogger(__name__)

EXECUTION_HEADER = "X-OpenCitadel-Execution-Id"
TOKEN_HEADER = "X-OpenCitadel-Callback-Token"
TRANSPORT_FAILED = "CALLBACK_TRANSPORT_FAILED"
# The sandbox long-poll waits at most 25 s; the request must outlive it.
CALLBACK_HTTP_TIMEOUT_S = 40.0


def _headers(execution_id: str, callback_token: str) -> dict[str, str]:
    return {EXECUTION_HEADER: execution_id, TOKEN_HEADER: callback_token}


async def _call(client: httpx.AsyncClient, method: str, url: str, **kwargs) -> ToolResult:
    try:
        response = await client.request(method, url, timeout=CALLBACK_HTTP_TIMEOUT_S, **kwargs)
        body = response.json()
    except (httpx.HTTPError, ValueError) as error:
        logger.warning("sandbox callback %s failed: %s", method, type(error).__name__)
        return ToolResult(
            success=False,
            message="sandbox callback transport failed",
            data={"error_code": TRANSPORT_FAILED},
        )
    if not isinstance(body, dict):
        return ToolResult(
            success=False, message="invalid sandbox response", data={"error_code": TRANSPORT_FAILED}
        )
    code = body.get("code")
    data = body.get("data")
    if not isinstance(code, int) or code >= 300 or response.status_code >= 300:
        error_code = data.get("error_code") if isinstance(data, dict) else None
        return ToolResult(
            success=False,
            message=str(body.get("msg") or "sandbox callback refused"),
            data={"error_code": error_code or f"HTTP_{response.status_code}"},
        )
    return ToolResult(success=True, message=str(body.get("msg") or ""), data=data)


async def open_callbacks(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    execution_id: str,
    callback_token: str,
    allowed_callbacks: list[str],
    max_calls: int,
    max_in_flight: int,
    ttl_s: int,
) -> ToolResult:
    return await _call(
        client,
        "POST",
        f"{base_url}/api/callbacks/sessions",
        json={
            "execution_id": execution_id,
            "callback_token": callback_token,
            "allowed_callbacks": list(allowed_callbacks),
            "max_calls": max_calls,
            "max_in_flight": max_in_flight,
            "ttl_s": ttl_s,
        },
    )


async def poll_callbacks(
    client: httpx.AsyncClient,
    base_url: str,
    wait_s: int,
    *,
    execution_id: str,
    callback_token: str,
    redeliver: bool = False,
) -> ToolResult:
    return await _call(
        client,
        "GET",
        f"{base_url}/api/callbacks/pending",
        params={"wait_s": wait_s, "redeliver": "true" if redeliver else "false"},
        headers=_headers(execution_id, callback_token),
    )


async def put_callback_result(
    client: httpx.AsyncClient,
    base_url: str,
    callback_id: str,
    result: dict,
    *,
    execution_id: str,
    callback_token: str,
) -> ToolResult:
    return await _call(
        client,
        "POST",
        f"{base_url}/api/callbacks/{quote(callback_id, safe='')}/result",
        json={"result": result},
        headers=_headers(execution_id, callback_token),
    )


async def clear_callbacks(
    client: httpx.AsyncClient, base_url: str, *, execution_id: str, callback_token: str
) -> ToolResult:
    return await _call(
        client,
        "DELETE",
        f"{base_url}/api/callbacks",
        headers=_headers(execution_id, callback_token),
    )


__all__ = [
    "CALLBACK_HTTP_TIMEOUT_S",
    "TRANSPORT_FAILED",
    "clear_callbacks",
    "open_callbacks",
    "poll_callbacks",
    "put_callback_result",
]
