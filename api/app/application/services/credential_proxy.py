"""Kernel credential proxy: ``secret://`` references become plaintext only at send.

Integration records and their runtime snapshots hold references, never
credentials. The proxy resolves them through ``IntegrationSecretResolver`` at
the moment a connection is opened (MCP ``url``/``headers``/``env``) or a
request is sent (``inject``). The plaintext lives only in the returned values
handed to the transport: it is never stored back on a record or runtime,
logged, put into an event, or exposed to the model.

Before the first resolution the proxy runs a verify-only key check (every
configured kek id must match its registered key check value). A true mismatch
fails closed for every later call; a check value that is not registered yet
(fresh deploy, the API registers it at startup) is retried with backoff. The
proxy never registers a check value.

``record_credential_leak_blocked`` is the single ``credential_leak_blocked_total``
counter for every send refused because its arguments carry a credential.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from app.application.ports.observability import GovernanceCounter
from app.application.services.integration_secret_resolver import (
    IntegrationSecretKeyUnregistered,
    IntegrationSecretResolver,
)
from app.application.services.integration_secret_service import IntegrationSecretKeyMismatch
from app.domain.models.scope import OwnerScope
from app.domain.models.secret_ref import is_secret_ref, looks_like_secret_ref

if TYPE_CHECKING:
    import httpx

    from app.domain.models.integration_runtime import MCPServerRuntime


_CREDENTIAL_LEAK_BLOCKED = GovernanceCounter("credential_leak_blocked_total")
_KEY_CHECK_BACKOFF_SECONDS = (1.0, 2.0, 5.0, 15.0, 30.0, 60.0)


def record_credential_leak_blocked(surface: str, kinds: tuple[str, ...]) -> None:
    for kind in kinds or ("unknown",):
        _CREDENTIAL_LEAK_BLOCKED.add(1, {"surface": surface, "kind": kind})


class CredentialUnavailable(RuntimeError):
    """A reference could not be turned into a credential (no plaintext in the message)."""


class _CredentialHolder(Protocol):
    url: str | None
    headers: dict[str, str] | None
    env: dict[str, str] | None


@dataclass(frozen=True, slots=True)
class MCPConnectionCredentials:
    """Connection-time values for one MCP server; never persisted."""

    url: str | None
    headers: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)

    def __repr__(self) -> str:
        return (
            "MCPConnectionCredentials(url=<redacted>, "
            f"headers={sorted(self.headers)}, env={sorted(self.env)})"
        )


# (integration id, owner scope) -> header name -> value or ``secret://`` reference.
IntegrationHeaderSource = Callable[[str, OwnerScope | None], Awaitable[Mapping[str, str]]]


class CredentialProxy:
    def __init__(
        self,
        *,
        resolver: IntegrationSecretResolver,
        integration_headers: IntegrationHeaderSource | None = None,
    ) -> None:
        self._resolver = resolver
        self._integration_headers = integration_headers
        self._verified = False
        self._verify_error: BaseException | None = None
        self._unregistered_attempts = 0
        self._retry_at = 0.0
        self._verify_lock = asyncio.Lock()
        self._clock = time.monotonic

    async def _ensure_keys_verified(self) -> None:
        if self._verified:
            return
        async with self._verify_lock:
            if self._verify_error is not None:
                raise CredentialUnavailable("integration secret keys failed verification")
            if self._verified:
                return
            if self._clock() < self._retry_at:
                raise CredentialUnavailable("integration secret key check value not registered yet")
            try:
                await self._resolver.verify_keys()
            except IntegrationSecretKeyUnregistered:
                # Not a mismatch: the API registers the check value at startup.
                # Retry later with backoff; nothing resolves meanwhile.
                delay = _KEY_CHECK_BACKOFF_SECONDS[
                    min(self._unregistered_attempts, len(_KEY_CHECK_BACKOFF_SECONDS) - 1)
                ]
                self._unregistered_attempts += 1
                self._retry_at = self._clock() + delay
                raise CredentialUnavailable(
                    "integration secret key check value not registered yet"
                ) from None
            except IntegrationSecretKeyMismatch as error:
                # A key mismatch is permanent for this process: fail closed.
                self._verify_error = error
                raise CredentialUnavailable("integration secret keys failed verification") from None
            except (LookupError, RuntimeError, OSError, ValueError) as error:
                raise CredentialUnavailable("integration secret keys are unavailable") from error
            self._verified = True

    async def _value(self, value: str, *, scope: OwnerScope | None) -> str:
        if not looks_like_secret_ref(value):
            return value
        if not is_secret_ref(value):
            # The mask or a malformed reference is never sent as a credential.
            raise CredentialUnavailable("integration credential reference is invalid")
        await self._ensure_keys_verified()
        try:
            return await self._resolver.resolve(value, scope=scope)
        except (LookupError, RuntimeError, OSError, ValueError):
            # ``from None``: never chain resolver internals into transport errors.
            raise CredentialUnavailable("integration credential is unavailable") from None

    async def _mapping(
        self, values: Mapping[str, str] | None, *, scope: OwnerScope | None
    ) -> dict[str, str]:
        return {key: await self._value(item, scope=scope) for key, item in (values or {}).items()}

    async def headers_for(
        self, record: _CredentialHolder, *, scope: OwnerScope | None
    ) -> dict[str, str]:
        return await self._mapping(record.headers, scope=scope)

    async def env_for(
        self, record: _CredentialHolder, *, scope: OwnerScope | None
    ) -> dict[str, str]:
        return await self._mapping(record.env, scope=scope)

    async def url_for(self, record: _CredentialHolder, *, scope: OwnerScope | None) -> str | None:
        return await self._value(record.url, scope=scope) if record.url else record.url

    async def resolve_mcp(self, server: MCPServerRuntime) -> MCPConnectionCredentials:
        """The MCP client's connection-time resolver (``credential_resolver``)."""
        scope = server.credential_scope
        return MCPConnectionCredentials(
            url=await self.url_for(server, scope=scope),
            headers=await self.headers_for(server, scope=scope),
            env=await self.env_for(server, scope=scope),
        )

    async def inject(
        self, request: httpx.Request, integration_id: str, scope: OwnerScope | None
    ) -> httpx.Request:
        """Set the integration's credential headers on an outgoing request.

        Called by the transport right before the physical send; the request
        object is not retained by the proxy.
        """
        if self._integration_headers is None:
            return request
        headers = await self._integration_headers(integration_id, scope)
        for name, value in headers.items():
            request.headers[name] = await self._value(value, scope=scope)
        return request


__all__ = [
    "CredentialProxy",
    "CredentialUnavailable",
    "IntegrationHeaderSource",
    "MCPConnectionCredentials",
    "record_credential_leak_blocked",
]
