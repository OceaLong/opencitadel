"""Publish the deployment-global egress mode to the sandbox egress proxy.

The rendered Squid include is written to a store the proxy reads: a file on a
volume shared with the proxy (Compose) or a ConfigMap mounted into the proxy
Pod (Kubernetes). The proxy entrypoint polls that directory and reconfigures
Squid only when the content changed and parses cleanly.

The stored file starts with a header naming the policy mode and the Runtime
Policy head version it was rendered from. A publisher never replaces content
rendered from a newer head version (an API replica starting with a stale read
cannot roll the proxy back) and never rewrites identical directives.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from app.domain.runtime_policy import OperationsPolicy

logger = logging.getLogger(__name__)

_HEADER_PREFIX = "# opencitadel-egress-policy "
_HEADER = re.compile(r"^# opencitadel-egress-policy mode=(denylist|allowlist) version=(\d{1,18})$")


class EgressConfConflictError(RuntimeError):
    """The stored configuration changed between read and write."""


@dataclass(frozen=True, slots=True)
class EgressConfSnapshot:
    content: str | None
    # Store-specific optimistic-concurrency token (ConfigMap object); opaque here.
    token: Any = None


class EgressConfStore(Protocol):
    async def read(self) -> EgressConfSnapshot: ...

    async def write(self, content: str, *, snapshot: EgressConfSnapshot) -> None:
        """Replace the content atomically; raise ``EgressConfConflictError``
        when the store changed since ``snapshot`` was read."""


class EgressConfRenderer(Protocol):
    def __call__(self, *, mode: str, allowlist: tuple[str, ...]) -> str: ...


class EgressPublishOutcome(StrEnum):
    WRITTEN = "written"
    UNCHANGED = "unchanged"
    STALE = "stale"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class EgressPublishResult:
    outcome: EgressPublishOutcome
    mode: str
    previous_mode: str | None
    domain_count: int
    error: str | None = None
    # Policy head version recorded in the stored content before this publish.
    stored_version: int | None = None

    @property
    def mode_changed(self) -> bool:
        return self.previous_mode is not None and self.previous_mode != self.mode


def _parse_header(content: str | None) -> tuple[str | None, int | None, str | None]:
    """(mode, version, body) of stored content; body excludes the header line."""
    if content is None:
        return None, None, None
    first, _, rest = content.partition("\n")
    match = _HEADER.fullmatch(first)
    if match is None:
        return None, None, content
    return match.group(1), int(match.group(2)), rest


class EgressPolicyPublisher:
    def __init__(
        self,
        *,
        store: EgressConfStore,
        render: EgressConfRenderer | Callable[..., str],
        max_attempts: int = 2,
    ) -> None:
        self._store = store
        self._render = render
        self._max_attempts = max_attempts
        self._lock = asyncio.Lock()

    async def publish(
        self,
        policy: OperationsPolicy,
        *,
        version: int,
        overwrite_version: int | None = None,
    ) -> EgressPublishResult:
        """Render ``policy`` and store it; never raises for store failures.

        Content rendered from a higher head version is not replaced (STALE)
        unless ``overwrite_version`` equals that stored version (compare and
        swap): the caller decides, from the database head, that this exact
        stored version is left over from a rolled-back database; a newer
        publish that lands in between is never clobbered.
        """
        mode = policy.egress_proxy.mode
        allowlist = policy.source_access.url_allowlist if mode == "allowlist" else ()
        domain_count = len(allowlist)
        try:
            body = self._render(mode=mode, allowlist=allowlist)
        except ValueError as exc:
            logger.error("egress allowlist rendering rejected the policy: %s", exc)
            return EgressPublishResult(
                EgressPublishOutcome.FAILED, mode, None, domain_count, type(exc).__name__
            )
        content = f"{_HEADER_PREFIX}mode={mode} version={version}\n{body}"
        async with self._lock:
            previous_mode: str | None = None
            stored_version: int | None = None
            for _attempt in range(self._max_attempts):
                try:
                    snapshot = await self._store.read()
                    previous_mode, stored_version, stored_body = _parse_header(snapshot.content)
                    if stored_body == body:
                        return EgressPublishResult(
                            EgressPublishOutcome.UNCHANGED,
                            mode,
                            previous_mode,
                            domain_count,
                            stored_version=stored_version,
                        )
                    if (
                        stored_version is not None
                        and stored_version > version
                        and stored_version != overwrite_version
                    ):
                        return EgressPublishResult(
                            EgressPublishOutcome.STALE,
                            mode,
                            previous_mode,
                            domain_count,
                            stored_version=stored_version,
                        )
                    await self._store.write(content, snapshot=snapshot)
                except EgressConfConflictError:
                    continue
                except Exception as exc:
                    # Reported to the caller (and audited); never fatal.
                    logger.exception(
                        "egress allowlist publication failed (%s); the proxy keeps its "
                        "previous configuration",
                        type(exc).__name__,
                    )
                    return EgressPublishResult(
                        EgressPublishOutcome.FAILED,
                        mode,
                        previous_mode,
                        domain_count,
                        type(exc).__name__,
                        stored_version=stored_version,
                    )
                logger.info(
                    "egress proxy policy published: mode=%s version=%s domains=%s",
                    mode,
                    version,
                    domain_count,
                )
                return EgressPublishResult(
                    EgressPublishOutcome.WRITTEN,
                    mode,
                    previous_mode,
                    domain_count,
                    stored_version=stored_version,
                )
            logger.error("egress allowlist publication kept conflicting; giving up")
            return EgressPublishResult(
                EgressPublishOutcome.FAILED,
                mode,
                previous_mode,
                domain_count,
                EgressConfConflictError.__name__,
            )


__all__ = [
    "EgressConfConflictError",
    "EgressConfRenderer",
    "EgressConfSnapshot",
    "EgressConfStore",
    "EgressPolicyPublisher",
    "EgressPublishOutcome",
    "EgressPublishResult",
]
