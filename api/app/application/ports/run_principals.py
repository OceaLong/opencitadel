"""Run principals and delegated grants, written in the caller's transaction."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any, Protocol
from uuid import UUID

from app.domain.execution.principal import DelegatedGrant, RunPrincipal


class RunGrantBusyError(RuntimeError):
    """A revocation did not get the grant within its lock timeout: a send that
    already holds the grant (``RunGrantGuard.hold``) is still in flight."""


class RunPrincipalStore(Protocol):
    async def create(self, principal: RunPrincipal, grant: DelegatedGrant) -> None:
        """Insert both rows; an admission retry for the same Run is a no-op."""

    async def principal_for(self, run_id: UUID) -> RunPrincipal | None: ...

    async def grant_for(
        self, run_id: UUID, *, lock: bool = False, for_update: bool = False
    ) -> DelegatedGrant | None:
        """The Run's current grant; ``lock`` holds it against revocation (shared),
        ``for_update`` takes it exclusively (the revocation path)."""

    async def grant_status(
        self, run_id: UUID, *, lock: bool = False, for_update: bool = False
    ) -> tuple[DelegatedGrant, bool] | None:
        """The Run's grant and whether it is revoked, verified against its digest."""

    async def revoke(self, grant_id: UUID, reason: str) -> bool:
        """Mark the grant revoked; False when it already was (or is unknown)."""


# Binds a store to the unit of work (transaction) the caller writes in.
RunPrincipalStoreFactory = Callable[[Any], RunPrincipalStore]


class RunGrantGuard(Protocol):
    """Send-time run-grant enforcement (P4-05): the database checks the grant.

    Both raise ``PermissionError`` when the Run's grant is revoked, expired,
    tampered or its requester no longer authorised; a Run admitted before
    grants existed has nothing to bind and passes.
    """

    async def bind(self, uow: Any, run_id: UUID) -> None:
        """Bind the signed grant envelope to ``uow``'s transaction (its
        execution writes then pass RLS only while the grant is valid)."""

    def hold(self, run_id: UUID) -> AbstractAsyncContextManager[None]:
        """Hold the grant against revocation (shared lock) for the body: a
        revocation commits before the check or waits until the body ends."""


__all__ = ["RunGrantBusyError", "RunGrantGuard", "RunPrincipalStore", "RunPrincipalStoreFactory"]
