"""Port of the external prompt-injection classifier (P4-07)."""

from __future__ import annotations

from typing import Literal, Protocol

InjectionClassifierFailure = Literal["timeout", "refused", "transport", "http_status", "answer"]


class InjectionClassifierUnavailable(RuntimeError):
    """The classifier gave no usable score; the caller falls back to the heuristic.

    ``reason`` is a closed label (metrics, fallback reason). The message names
    only the error class or HTTP status, never the URL (it may carry a
    credential) and never the texts.
    """

    def __init__(self, reason: InjectionClassifierFailure, message: str) -> None:
        self.reason: InjectionClassifierFailure = reason
        super().__init__(message)


class InjectionClassifierPort(Protocol):
    """POST texts to an untrusted classifier; return its score in ``[0, 1]``.

    Implementations refuse private/loopback/metadata targets and redirects,
    bound the whole call by one deadline and the response size, and raise
    ``InjectionClassifierUnavailable`` on every failure.
    """

    async def classify(self, url: str, texts: list[str]) -> float: ...


__all__ = [
    "InjectionClassifierFailure",
    "InjectionClassifierPort",
    "InjectionClassifierUnavailable",
]
