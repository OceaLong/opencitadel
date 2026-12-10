"""Approval escalation webhook: one bounded POST to an untrusted external URL."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx

from app.application.ports.crypto import OutboundNetworkPolicy
from app.infrastructure.security.outbound_http import create_ssrf_safe_async_client

# Wall-clock budget of one whole delivery attempt (DNS, connect, send, response
# head). It must stay well below the outbox claim TTL (30 s by default) so a
# slow receiver can never outlive the claim and trigger a duplicate POST; the
# dispatcher additionally caps it by the claim time still left.
ESCALATION_WEBHOOK_TOTAL_SECONDS = 10.0
# Per-operation httpx limits inside that budget.
ESCALATION_WEBHOOK_OPERATION_SECONDS = 5.0


class SsrfSafeEscalationWebhook:
    """POST through the SSRF-safe client: DNS-pinned, validated targets only.

    Private, loopback, link-local and metadata addresses (and ports outside
    the outbound policy) are refused at connect time; redirects are never
    followed and a 3xx counts as a failure, so a redirect cannot lead into a
    refused target. The whole attempt runs under one wall-clock deadline and
    the response body is never read (status only, the stream is closed at
    once), so a slow-drip or endless body cannot hold the send or grow memory.
    Every failure surfaces as ``RuntimeError`` naming only the error class or
    status -- never the URL, which may carry a credential.
    """

    def __init__(
        self,
        *,
        outbound_policy: OutboundNetworkPolicy | None = None,
        total_seconds: float = ESCALATION_WEBHOOK_TOTAL_SECONDS,
        operation_seconds: float = ESCALATION_WEBHOOK_OPERATION_SECONDS,
        client_factory: Callable[..., httpx.AsyncClient] = create_ssrf_safe_async_client,
    ) -> None:
        if not 0 < operation_seconds <= total_seconds:
            raise ValueError("webhook timeouts must satisfy 0 < operation <= total")
        self._outbound_policy = outbound_policy
        self._total = total_seconds
        self._operation = operation_seconds
        self._client_factory = client_factory

    @property
    def total_seconds(self) -> float:
        return self._total

    async def post(self, url: str, payload: dict[str, Any], *, idempotency_key: str) -> None:
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        headers = {"Content-Type": "application/json", "Idempotency-Key": idempotency_key}
        try:
            async with asyncio.timeout(self._total):
                async with self._client_factory(
                    timeout=httpx.Timeout(self._operation),
                    outbound_policy=self._outbound_policy,
                    follow_redirects=False,
                ) as client:
                    async with client.stream(
                        "POST", url, content=body, headers=headers
                    ) as response:
                        status = response.status_code
        except (httpx.HTTPError, OSError, ValueError) as error:
            # TimeoutError is an OSError; OutboundURLRejected is a ValueError;
            # httpx errors echo the URL.
            raise RuntimeError(
                f"approval escalation webhook failed: {type(error).__name__}"
            ) from None
        if not 200 <= status < 300:
            raise RuntimeError(f"approval escalation webhook answered HTTP {status}")


__all__ = [
    "ESCALATION_WEBHOOK_OPERATION_SECONDS",
    "ESCALATION_WEBHOOK_TOTAL_SECONDS",
    "SsrfSafeEscalationWebhook",
]
