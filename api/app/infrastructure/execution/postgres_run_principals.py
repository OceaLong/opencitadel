"""PostgreSQL store for Run principals and delegated grants (caller's transaction)."""

import json
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ports.run_principals import RunGrantBusyError
from app.domain.execution.principal import DelegatedGrant, RunPrincipal
from app.infrastructure.security.run_grant_authorization import lock_or_busy


class RunGrantIntegrityError(PermissionError):
    """A stored grant no longer matches its recorded digest (fail closed)."""


def _owner(team_id: str | None, requester_user_id: str) -> dict[str, str | None]:
    return {
        "owner_user_id": None if team_id else requester_user_id,
        "team_id": team_id,
    }


class PostgresRunPrincipalStore:
    def __init__(self, session: AsyncSession, *, clock=None) -> None:
        self._session = session
        self._clock = clock or (lambda: datetime.now(UTC))

    async def create(self, principal: RunPrincipal, grant: DelegatedGrant) -> None:
        if grant.run_id != principal.run_id:
            raise ValueError("grant belongs to another Run")
        now = self._clock()
        owner = _owner(principal.team_id, principal.requester_user_id)
        # An admission retry (same idempotency key, same Run) keeps the rows
        # written by the first admission.
        await self._session.execute(
            text(
                "INSERT INTO execution_run_principals (run_id, principal_id, requester_user_id,"
                " purpose, definition_pin_digest, depth, external_ids, created_at,"
                " owner_user_id, team_id) VALUES (:run, :principal, :requester, :purpose,"
                " :pin, :depth, CAST(:external AS jsonb), :now, :owner_user_id, :team_id)"
                " ON CONFLICT (run_id) DO NOTHING"
            ),
            {
                "run": principal.run_id,
                "principal": principal.principal_id,
                "requester": principal.requester_user_id,
                "purpose": principal.purpose,
                "pin": principal.definition_pin_digest,
                "depth": principal.depth,
                "external": _json(principal.external_ids),
                "now": now,
                **owner,
            },
        )
        await self._session.execute(
            text(
                "INSERT INTO execution_delegated_grants (grant_id, run_id, tools, kb_versions,"
                " integrations, budget, expires_at, issuer_user_id, epoch, digest, created_at,"
                " owner_user_id, team_id) VALUES (:grant, :run, CAST(:tools AS jsonb),"
                " CAST(:kb AS jsonb), CAST(:integrations AS jsonb), CAST(:budget AS jsonb),"
                " :expires, :issuer, :epoch, :digest, :now, :owner_user_id, :team_id)"
                " ON CONFLICT DO NOTHING"
            ),
            {
                "grant": grant.grant_id,
                "run": grant.run_id,
                "tools": _json(list(grant.tools)),
                "kb": _json(list(grant.kb_versions)),
                "integrations": _json(list(grant.integrations)),
                "budget": _json(grant.budget),
                "expires": grant.expires_at,
                "issuer": grant.issuer,
                "epoch": grant.epoch,
                "digest": grant.digest,
                "now": now,
                **owner,
            },
        )

    async def principal_for(self, run_id: UUID) -> RunPrincipal | None:
        row = (
            (
                await self._session.execute(
                    text(
                        "SELECT run_id, requester_user_id, team_id, purpose,"
                        " definition_pin_digest, depth, external_ids"
                        " FROM execution_run_principals WHERE run_id = :run"
                    ),
                    {"run": run_id},
                )
            )
            .mappings()
            .first()
        )
        return RunPrincipal.model_validate(dict(row)) if row is not None else None

    async def grant_status(
        self, run_id: UUID, *, lock: bool = False, for_update: bool = False
    ) -> tuple[DelegatedGrant, bool] | None:
        statement = text(
            "SELECT grant_id, run_id, tools, kb_versions, integrations, budget,"
            " expires_at, issuer_user_id, epoch, digest, revoked_at"
            " FROM execution_delegated_grants WHERE run_id = :run"
            " ORDER BY epoch DESC LIMIT 1"
            # Revocation takes the row exclusively up front: two
            # revokers never both hold FOR SHARE and then upgrade.
            + (" FOR UPDATE" if for_update else " FOR SHARE" if lock else "")
        )
        if for_update:
            # A send holds the grant (shared) until it returns; a revocation
            # waits for it, bounded for this lock only, then is busy (409).
            result = await lock_or_busy(
                self._session,
                statement,
                {"run": run_id},
                error=RunGrantBusyError("run_grant_send_in_flight"),
            )
        else:
            result = await self._session.execute(statement, {"run": run_id})
        row = result.mappings().first()
        if row is None:
            return None
        grant = DelegatedGrant(
            grant_id=row["grant_id"],
            run_id=row["run_id"],
            tools=tuple(row["tools"]),
            kb_versions=tuple(row["kb_versions"]),
            integrations=tuple(row["integrations"]),
            budget=dict(row["budget"]),
            expires_at=row["expires_at"],
            issuer=row["issuer_user_id"],
            epoch=row["epoch"],
        )
        if grant.digest != row["digest"]:
            raise RunGrantIntegrityError("run_grant_digest_mismatch")
        return grant, row["revoked_at"] is not None

    async def grant_for(
        self, run_id: UUID, *, lock: bool = False, for_update: bool = False
    ) -> DelegatedGrant | None:
        status = await self.grant_status(run_id, lock=lock, for_update=for_update)
        return status[0] if status is not None else None

    async def revoke(self, grant_id: UUID, reason: str) -> bool:
        result = await self._session.execute(
            text(
                "UPDATE execution_delegated_grants SET revoked_at = :now, revoked_reason = :reason"
                " WHERE grant_id = :grant AND revoked_at IS NULL"
            ),
            {"grant": grant_id, "reason": reason, "now": self._clock()},
        )
        return result.rowcount == 1


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


__all__ = [
    "PostgresRunPrincipalStore",
    "RunGrantBusyError",
    "RunGrantIntegrityError",
]
