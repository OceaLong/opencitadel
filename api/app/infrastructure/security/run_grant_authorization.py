"""Run-grant claims: an independently signed envelope next to the DB claims (P4-05).

The seven-claim tuple of ``db_authorization`` (and ``opencitadel_authorization_valid()``)
is untouched. A transaction acting for one Run additionally carries:

* ``app.run_id`` / ``app.grant_digest``: the Run and the grant digest it acts under;
* ``app.run_grant_envelope``: canonical JSON ``{authorization_signature, expires,
  grant_digest, run_id}``, bound to this transaction's claim signature;
* ``app.run_grant_signature``: HMAC-SHA256 over ``opencitadel:p4:run-grant:v1:``
  + the exact envelope bytes, with the database authorization signing secret.

``opencitadel_run_grant_valid(envelope, signature)`` verifies the MAC before it
parses anything, then requires the claim binding, an unexpired envelope, the
Run's current grant unrevoked, unexpired and equal to the signed digest, and
its requester still active (and still a member of the Run's team). The tenant
RLS write predicate of every execution root table refuses any write from a
transaction whose envelope is present but not valid. The envelope binds the
transaction to one Run's grant; the predicate does not check that each written
row belongs to that Run.

``PostgresRunGrantGuard`` is the send-time serialisation point: in its own
transaction it takes ``FOR SHARE`` on the grant row and ``FOR KEY SHARE`` on
the requester's ``users`` row and (team Runs) ``team_members`` row, binds and
verifies the envelope, and holds those locks until the physical send returns.
A revocation, team removal, team deletion or user deletion therefore either
commits before the guard reads (the guard refuses: nothing is sent) or waits
until the send has returned; none can commit between the last check and the
send. Those writers wait at most ``WRITER_LOCK_TIMEOUT`` (``lock_or_busy``,
taken before any other lock) and then fail as busy (409), so overlapping sends
delay them but never hang them (team deletion, team removal, user deletion and
the admin user delete take it as their first lock). Non-key updates of those
rows (password reset, last login, a member's role change) are not blocked by
KEY SHARE; deleting them is. The requester's status is checked once per guard
and preflight: a status change committed mid-send by any path other than
``save()`` (which waits for the send) does not stop that send, only the next.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.models.authorization import AuthorizationContext

logger = logging.getLogger(__name__)

RUN_GRANT_SIGNATURE_DOMAIN = "opencitadel:p4:run-grant:v1:"
# How long a writer that conflicts with a held send guard (revocation, team
# removal, user deletion) waits before it fails as busy.
WRITER_LOCK_TIMEOUT = "5s"
LOCK_NOT_AVAILABLE = "55P03"
# A bound envelope is short-lived: it authorises one transaction's writes.
RUN_GRANT_ENVELOPE_TTL = timedelta(minutes=5)

_RUN_GRANT_SQL = text(
    """
    SELECT
        set_config('app.run_id', :run_id, true),
        set_config('app.grant_digest', :grant_digest, true),
        set_config('app.run_grant_envelope', :envelope, true),
        set_config('app.run_grant_signature', :signature, true)
    """
)
_VALID_SQL = text(
    "SELECT public.opencitadel_run_grant_valid("
    "current_setting('app.run_grant_envelope', true),"
    "current_setting('app.run_grant_signature', true))"
)

# Envelope-less transactions (API requests, projector, reconciler, kernel
# maintenance, admission) keep the plain tenant predicate; a present envelope
# must be valid. Appended to the execution root tables' write predicate.
RUN_GRANT_WRITE_CLAUSE = (
    "(COALESCE(current_setting('app.run_grant_envelope', true), '') = ''"
    " OR opencitadel_run_grant_valid("
    "current_setting('app.run_grant_envelope', true),"
    " current_setting('app.run_grant_signature', true)))"
)

# Lock-free and STABLE: it runs inside RLS predicates. Every failure is
# ``false`` (the predicate refuses), never an exception.
RUN_GRANT_VALID_FUNCTION = r"""
CREATE OR REPLACE FUNCTION public.opencitadel_run_grant_valid(encoded text, signature text)
RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    secret text; expected bytea; supplied bytea; difference integer := 0; i integer;
    envelope jsonb; run uuid; current_grant record; principal record;
BEGIN
    IF NOT public.opencitadel_authorization_valid() THEN RETURN false; END IF;
    IF encoded IS NULL OR octet_length(encoded)>4096 OR signature IS NULL
        OR signature !~ '^[0-9a-f]{64}$' THEN RETURN false; END IF;
    SELECT signing_secret INTO secret FROM public.execution_authorization_secrets WHERE singleton;
    IF secret IS NULL THEN RETURN false; END IF;
    expected := public.hmac(convert_to('opencitadel:p4:run-grant:v1:' || encoded,'UTF8'),
        convert_to(secret,'UTF8'),'sha256');
    supplied := decode(signature,'hex');
    FOR i IN 0..31 LOOP
        difference := difference | (get_byte(expected,i) # get_byte(supplied,i));
    END LOOP;
    IF difference<>0 THEN RETURN false; END IF;
    -- Parsed only after the MAC verified: these bytes were produced by the kernel.
    envelope := encoded::jsonb;
    IF envelope->>'authorization_signature' IS DISTINCT FROM current_setting('app.auth_signature',true)
        OR envelope->>'run_id' IS DISTINCT FROM current_setting('app.run_id',true)
        OR envelope->>'grant_digest' IS DISTINCT FROM current_setting('app.grant_digest',true) THEN
        RETURN false;
    END IF;
    IF envelope->>'expires' IS NULL
        OR (envelope->>'expires')::numeric<=extract(epoch FROM clock_timestamp()) THEN
        RETURN false;
    END IF;
    run := (envelope->>'run_id')::uuid;
    SELECT g.digest, g.revoked_at, g.expires_at INTO current_grant
        FROM public.execution_delegated_grants g WHERE g.run_id=run
        ORDER BY g.epoch DESC LIMIT 1;
    IF NOT FOUND OR current_grant.revoked_at IS NOT NULL
        OR current_grant.digest IS DISTINCT FROM envelope->>'grant_digest'
        OR current_grant.expires_at<=clock_timestamp() THEN
        RETURN false;
    END IF;
    SELECT p.requester_user_id, p.team_id INTO principal
        FROM public.execution_run_principals p WHERE p.run_id=run;
    IF NOT FOUND THEN RETURN false; END IF;
    IF NOT EXISTS(SELECT 1 FROM public.users u
        WHERE u.id=principal.requester_user_id AND u.status='active') THEN
        RETURN false;
    END IF;
    IF principal.team_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM public.team_members m
        WHERE m.team_id=principal.team_id AND m.user_id=principal.requester_user_id) THEN
        RETURN false;
    END IF;
    RETURN true;
END $$
"""
DROP_RUN_GRANT_VALID_FUNCTION = (
    "DROP FUNCTION IF EXISTS public.opencitadel_run_grant_valid(text, text)"
)


def sign_run_grant_envelope(
    *,
    run_id: UUID,
    grant_digest: str,
    expires_at: datetime,
    authorization_signature: str,
    signing_secret: str,
) -> tuple[str, str]:
    """The exact envelope bytes and their MAC (what the SQL function verifies)."""
    if not signing_secret:
        raise ValueError("database authorization signing secret must not be empty")
    if expires_at.tzinfo is None:
        raise ValueError("run grant envelope expiry must be timezone-aware")
    encoded = json.dumps(
        {
            "authorization_signature": authorization_signature,
            "expires": expires_at.timestamp(),
            "grant_digest": grant_digest,
            "run_id": str(run_id),
        },
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    signature = hmac.new(
        signing_secret.encode(),
        (RUN_GRANT_SIGNATURE_DOMAIN + encoded).encode(),
        hashlib.sha256,
    ).hexdigest()
    return encoded, signature


async def configure_run_grant_authorization(
    session: AsyncSession,
    *,
    run_id: UUID,
    grant_digest: str,
    expires_at: datetime,
    authorization_signature: str,
    signing_secret: str,
) -> None:
    """Bind the signed run-grant envelope to the current transaction (four GUCs)."""
    encoded, signature = sign_run_grant_envelope(
        run_id=run_id,
        grant_digest=grant_digest,
        expires_at=expires_at,
        authorization_signature=authorization_signature,
        signing_secret=signing_secret,
    )
    await session.execute(
        _RUN_GRANT_SQL,
        {
            "run_id": str(run_id),
            "grant_digest": grant_digest,
            "envelope": encoded,
            "signature": signature,
        },
    )


class SendInFlightError(RuntimeError):
    """A writer did not get a row a send guard holds within ``WRITER_LOCK_TIMEOUT``."""


async def lock_or_busy(session: AsyncSession, statement, params=None, *, error=None):
    """Run one locking statement with the writer lock timeout, then restore it.

    The timeout applies to this statement only. Lock unavailable raises
    ``error`` (default ``SendInFlightError("send_in_flight")``); the
    transaction is then aborted and the caller's unit of work rolls back.
    """
    previous = await session.scalar(text("SELECT current_setting('lock_timeout')"))
    await session.execute(
        text("SELECT set_config('lock_timeout', :value, true)"), {"value": WRITER_LOCK_TIMEOUT}
    )
    try:
        result = await session.execute(statement, params or {})
    except DBAPIError as failure:
        code = getattr(failure.orig, "sqlstate", None) or getattr(failure.orig, "pgcode", None)
        if code == LOCK_NOT_AVAILABLE:
            raise (error or SendInFlightError("send_in_flight")) from failure
        raise
    await session.execute(
        text("SELECT set_config('lock_timeout', :value, true)"), {"value": previous}
    )
    return result


async def _hold_requester(session: AsyncSession, run_id: UUID) -> None:
    """``FOR KEY SHARE`` on the requester's ``users`` and ``team_members`` rows,
    re-verified below by ``opencitadel_run_grant_valid``: removal or deletion
    waits for the send; non-key updates (role change, password) do not."""
    principal = (
        (
            await session.execute(
                text(
                    "SELECT requester_user_id, team_id FROM execution_run_principals"
                    " WHERE run_id = :run"
                ),
                {"run": run_id},
            )
        )
        .mappings()
        .first()
    )
    if principal is None:
        raise PermissionError("run_principal_missing")
    await session.execute(
        # KEY SHARE: blocks deletion of the requester, not ordinary updates
        # (password reset, last login); status is re-verified by the function.
        text("SELECT id FROM users WHERE id=:id FOR KEY SHARE"),
        {"id": principal["requester_user_id"]},
    )
    if principal["team_id"]:
        await session.execute(
            text(
                "SELECT user_id FROM team_members WHERE team_id=:team AND user_id=:user"
                " FOR KEY SHARE"
            ),
            {"team": principal["team_id"], "user": principal["requester_user_id"]},
        )


async def bind_run_grant(
    session: AsyncSession,
    run_id: UUID,
    *,
    signing_secret: str,
    now: datetime | None = None,
) -> bool:
    """Lock the Run's grant and requester rows (shared), bind the envelope, verify it in SQL.

    False for a Run admitted before grants existed (nothing to bind: its
    requester checks alone govern it). A revoked, expired, tampered or
    otherwise invalid grant raises ``PermissionError``; the shared lock is
    held until the caller's transaction ends.
    """
    from app.infrastructure.execution.postgres_run_principals import PostgresRunPrincipalStore

    status = await PostgresRunPrincipalStore(session).grant_status(run_id, lock=True)
    if status is None:
        return False
    grant, revoked = status
    current = now or datetime.now(UTC)
    if revoked:
        raise PermissionError("run_grant_revoked")
    if grant.expires_at <= current:
        raise PermissionError("run_grant_expired")
    await _hold_requester(session, run_id)
    claims = await session.scalar(text("SELECT current_setting('app.auth_signature', true)"))
    await configure_run_grant_authorization(
        session,
        run_id=run_id,
        grant_digest=grant.digest,
        expires_at=min(grant.expires_at, current + RUN_GRANT_ENVELOPE_TTL),
        authorization_signature=claims or "",
        signing_secret=signing_secret,
    )
    if await session.scalar(_VALID_SQL) is not True:
        raise PermissionError("run_grant_invalid")
    return True


class PostgresRunGrantGuard:
    """Send-time run-grant guard (``RunGrantGuard`` port) on PostgreSQL.

    ``hold`` uses its own session factory: production passes a dedicated pool
    (one connection per concurrent claim), so a held guard never competes with
    the handler's own units of work for the process pool.
    """

    def __init__(
        self,
        session_factory: Callable[[], AsyncSession],
        *,
        authorization: AuthorizationContext,
        signing_secret: str,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not signing_secret:
            raise ValueError("database authorization signing secret must not be empty")
        self._sessions = session_factory
        self._authorization = authorization
        self._secret = signing_secret
        self._clock = clock or (lambda: datetime.now(UTC))

    async def bind(self, uow, run_id: UUID) -> None:
        """Bind the envelope in the caller's (preflight) transaction: its
        writes to execution root tables pass RLS only while the grant is valid."""
        await bind_run_grant(
            uow.execution_usage.session, run_id, signing_secret=self._secret, now=self._clock()
        )

    @asynccontextmanager
    async def hold(self, run_id: UUID) -> AsyncIterator[None]:
        """Hold the Run's grant against revocation for the body (the send).

        Raises ``PermissionError`` before the body when the grant is not
        valid, ``RuntimeError`` when the guard cannot be established.
        """
        from app.infrastructure.security.db_authorization import configure_session_authorization

        async with self._sessions() as session:
            try:
                await configure_session_authorization(
                    session, self._authorization, signing_secret=self._secret
                )
                await bind_run_grant(
                    session, run_id, signing_secret=self._secret, now=self._clock()
                )
            except (DBAPIError, PoolTimeoutError) as error:
                # Includes guard-pool exhaustion: not sent, retryable.
                await _quiet_rollback(session)
                raise RuntimeError("run_grant_guard_unavailable") from error
            try:
                yield
            finally:
                # Read-only: ending the transaction releases the shared locks.
                # A rollback failure never replaces the send's own result.
                await _quiet_rollback(session)


async def _quiet_rollback(session: AsyncSession) -> None:
    try:
        await session.rollback()
    except Exception:
        logger.warning("run grant guard rollback failed", exc_info=True)


__all__ = [
    "DROP_RUN_GRANT_VALID_FUNCTION",
    "RUN_GRANT_SIGNATURE_DOMAIN",
    "RUN_GRANT_VALID_FUNCTION",
    "RUN_GRANT_WRITE_CLAUSE",
    "WRITER_LOCK_TIMEOUT",
    "PostgresRunGrantGuard",
    "SendInFlightError",
    "bind_run_grant",
    "configure_run_grant_authorization",
    "lock_or_busy",
    "sign_run_grant_envelope",
]
