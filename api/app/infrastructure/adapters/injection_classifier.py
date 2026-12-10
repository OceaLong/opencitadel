"""External prompt-injection classifier: one bounded POST to an untrusted URL (P4-07)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

import httpx

from app.application.ports.crypto import OutboundNetworkPolicy
from app.application.ports.injection_classifier import InjectionClassifierUnavailable
from app.infrastructure.security.outbound_http import create_ssrf_safe_async_client

# Wall-clock budget of one whole classification (DNS, connect, send, answer).
INJECTION_CLASSIFIER_TOTAL_SECONDS = 10.0
INJECTION_CLASSIFIER_OPERATION_SECONDS = 5.0
# The answer is ``{"score": <number in [0, 1]>}``; anything longer is refused.
MAX_CLASSIFIER_RESPONSE_BYTES = 8192


class _AnswerTooLarge(Exception):
    pass


class SsrfSafeInjectionClassifier:
    """POST ``{"texts": [...]}`` through the SSRF-safe client and read ``score``.

    Same guard as the approval escalation webhook: DNS-pinned validated
    targets only (private, loopback, link-local and metadata addresses
    refused), no redirects, one deadline for the whole call, a bounded
    response body. Every failure is an ``InjectionClassifierUnavailable``
    (a ``RuntimeError``) with a closed ``reason`` and a message naming only
    the error class or status, never the URL (it may carry a credential).
    The caller sends only secret-redacted text.
    """

    def __init__(
        self,
        *,
        outbound_policy: OutboundNetworkPolicy | None = None,
        total_seconds: float = INJECTION_CLASSIFIER_TOTAL_SECONDS,
        operation_seconds: float = INJECTION_CLASSIFIER_OPERATION_SECONDS,
        client_factory: Callable[..., httpx.AsyncClient] = create_ssrf_safe_async_client,
    ) -> None:
        if not 0 < operation_seconds <= total_seconds:
            raise ValueError("classifier timeouts must satisfy 0 < operation <= total")
        self._outbound_policy = outbound_policy
        self._total = total_seconds
        self._operation = operation_seconds
        self._client_factory = client_factory

    async def classify(self, url: str, texts: list[str]) -> float:
        body = json.dumps({"texts": texts}, ensure_ascii=False).encode("utf-8")
        try:
            async with asyncio.timeout(self._total):
                async with self._client_factory(
                    timeout=httpx.Timeout(self._operation),
                    outbound_policy=self._outbound_policy,
                    follow_redirects=False,
                ) as client:
                    async with client.stream(
                        "POST", url, content=body, headers={"Content-Type": "application/json"}
                    ) as response:
                        status = response.status_code
                        data = bytearray()
                        if 200 <= status < 300:
                            async for chunk in response.aiter_bytes():
                                data.extend(chunk)
                                if len(data) > MAX_CLASSIFIER_RESPONSE_BYTES:
                                    raise _AnswerTooLarge
        except TimeoutError:
            # The whole-call deadline (asyncio.timeout) or a socket timeout.
            raise InjectionClassifierUnavailable(
                "timeout", "injection classifier failed: TimeoutError"
            ) from None
        except httpx.TimeoutException as error:
            raise InjectionClassifierUnavailable(
                "timeout", f"injection classifier failed: {type(error).__name__}"
            ) from None
        except _AnswerTooLarge:
            raise InjectionClassifierUnavailable(
                "answer", "injection classifier answer is too large"
            ) from None
        except ValueError as error:
            # OutboundURLRejected (SSRF refusal) is a ValueError.
            raise InjectionClassifierUnavailable(
                "refused", f"injection classifier failed: {type(error).__name__}"
            ) from None
        except (httpx.HTTPError, OSError) as error:
            # httpx errors echo the URL: only the class name is kept.
            raise InjectionClassifierUnavailable(
                "transport", f"injection classifier failed: {type(error).__name__}"
            ) from None
        if not 200 <= status < 300:
            # A 3xx is a failure too: redirects are never followed.
            raise InjectionClassifierUnavailable(
                "http_status", f"injection classifier answered HTTP {status}"
            )
        try:
            score = json.loads(bytes(data)).get("score")
        except (ValueError, AttributeError):
            raise InjectionClassifierUnavailable(
                "answer", "injection classifier answer is not a JSON object"
            ) from None
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not 0 <= score <= 1:
            raise InjectionClassifierUnavailable(
                "answer", "injection classifier score is not a number in [0, 1]"
            )
        return float(score)


__all__ = [
    "INJECTION_CLASSIFIER_OPERATION_SECONDS",
    "INJECTION_CLASSIFIER_TOTAL_SECONDS",
    "MAX_CLASSIFIER_RESPONSE_BYTES",
    "SsrfSafeInjectionClassifier",
]
