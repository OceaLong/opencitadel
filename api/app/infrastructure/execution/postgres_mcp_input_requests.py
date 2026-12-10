"""``execution_mcp_input_requests``: durable MCP input requests (P3-10).

Kernel side (``McpInputRequestPort``): a server's ``elicitation/create`` during
a tool invocation becomes a ``pending`` row bound to the Run, invocation,
Activity and server, plus an off-stream public ``ask`` event (the
clarification card shows it to the requester). The worker then polls the row
until the requester answers or the deadline passes / the Run ends; an unanswered
request is marked ``expired``. Nothing here ever answers on anyone's behalf.

API side: the Run's requests are listed, and a requester (or, in a team, a
team owner/admin) records one answer, validated against the stored schema.
The answer goes back only to the requesting worker (and through it to the
requesting server session); public events never carry its content.

Tenant RLS as an execution root table (0066mcp_input_requests).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4, uuid5

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.ports.mcp_ports import (
    MAX_INPUT_REQUESTS_PER_INVOCATION,
    McpElicitationTimeout,
    McpInputAnswer,
    McpInputNotAllowed,
    derive_choices,
    validate_answer,
)
from app.domain.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import OwnerScope, Principal
from app.domain.models.team import TeamRole
from app.infrastructure.execution.models import (
    ExecutionMcpInputRequestORM,
    ExecutionPublicEventORM,
    ExecutionRunPrincipalORM,
    ExecutionRunProjectionORM,
)
from app.infrastructure.security.db_authorization import configure_session_authorization

logger = logging.getLogger(__name__)

_TEAM_ANSWERERS = frozenset({TeamRole.OWNER, TeamRole.ADMIN})
_ROW = ExecutionMcpInputRequestORM


def _now() -> datetime:
    return datetime.now(UTC)


def _scoped(scope: OwnerScope, run_id: UUID):
    if scope.team_id:
        owner = (_ROW.team_id == scope.team_id, _ROW.owner_user_id.is_(None))
    else:
        owner = (_ROW.owner_user_id == scope.user_id, _ROW.team_id.is_(None))
    return (_ROW.run_id == run_id, *owner)


def _effective_status(row, run_terminal: bool, now: datetime) -> str:
    """A pending request of an ended Run or past its deadline reads as expired."""
    if row.status == "pending" and (run_terminal or row.expires_at <= now):
        return "expired"
    return row.status


def _view(row, run_terminal: bool, now: datetime) -> dict:
    return {
        "request_id": row.request_id,
        "run_id": row.run_id,
        "invocation_id": row.invocation_id,
        "activity_id": row.activity_id,
        "server": row.server_name,
        "kind": row.kind,
        "status": _effective_status(row, run_terminal, now),
        "message": row.message,
        "requested_schema": row.requested_schema,
        "choices": derive_choices(row.requested_schema),
        "created_at": row.created_at,
        "expires_at": row.expires_at,
        "answered_at": row.answered_at,
    }


class PostgresMcpInputRequests:
    """Durable MCP input requests over the execution database (both roles)."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        authorization: AuthorizationContext,
        poll_seconds: float = 1.0,
    ) -> None:
        if poll_seconds <= 0:
            raise ValueError("poll_seconds must be positive")
        self._session_factory = session_factory
        self._authorization = authorization
        self._poll_seconds = poll_seconds

    async def _session(self) -> AsyncSession:
        session = self._session_factory()
        await configure_session_authorization(session, self._authorization)
        return session

    # -- kernel role: McpInputRequestPort -------------------------------------

    async def request(
        self,
        *,
        run_id: UUID,
        invocation_id: UUID,
        activity_id: UUID,
        server: str,
        kind: Literal["elicitation"],
        message: str,
        requested_schema: dict,
        deadline: datetime,
    ) -> McpInputAnswer:
        if kind != "elicitation":
            raise ValueError("unsupported input request kind")
        request_id = uuid4()
        async with await self._session() as session:
            run = (
                await session.execute(
                    select(
                        ExecutionRunProjectionORM.owner_user_id,
                        ExecutionRunProjectionORM.team_id,
                        ExecutionRunProjectionORM.terminal,
                        ExecutionRunProjectionORM.source_entity_type,
                        ExecutionRunProjectionORM.source_entity_id,
                    ).where(ExecutionRunProjectionORM.run_id == run_id)
                )
            ).one_or_none()
            if run is None or run.terminal or deadline <= _now():
                raise McpElicitationTimeout()
            # Serialize requests of one invocation so the cap holds under races.
            await session.execute(
                select(func.pg_advisory_xact_lock(func.hashtext(f"mcp-input:{invocation_id}")))
            )
            raised = await session.scalar(
                select(func.count()).where(_ROW.invocation_id == invocation_id)
            )
            if raised >= MAX_INPUT_REQUESTS_PER_INVOCATION:
                raise McpInputNotAllowed("too_many_requests")
            row = {
                "request_id": request_id,
                "run_id": run_id,
                "invocation_id": invocation_id,
                "activity_id": activity_id,
                "server_name": server,
                "kind": kind,
                "status": "pending",
                "message": message,
                "requested_schema": requested_schema,
                "expires_at": deadline,
                "owner_user_id": run.owner_user_id,
                "team_id": run.team_id,
            }
            await session.execute(pg_insert(_ROW).values(**row))
            await self._public_ask(
                session,
                run,
                row,
                "pending",
                {
                    "question": message,
                    "choices": derive_choices(requested_schema),
                    "source": "mcp_input",
                    "server": server,
                    "requested_schema": requested_schema,
                    "subject_activity_id": str(activity_id),
                    "expires_at": deadline.isoformat(),
                },
            )
            await session.commit()
        try:
            return await self._wait(request_id, run, row, deadline)
        except asyncio.CancelledError:
            # The call was cancelled (Run cancelled, lease lost): the request
            # can no longer be answered into this invocation.
            await asyncio.shield(self._expire(request_id, run, row))
            raise
        except McpElicitationTimeout:
            raise
        except Exception:
            # A store fault while waiting: the request must not stay answerable.
            await self._expire(request_id, run, row)
            raise

    async def _wait(self, request_id: UUID, run, row: dict, deadline: datetime) -> McpInputAnswer:
        while True:
            async with await self._session() as session:
                current = (
                    await session.execute(
                        select(_ROW.status, _ROW.answer, ExecutionRunProjectionORM.terminal)
                        .join(
                            ExecutionRunProjectionORM,
                            ExecutionRunProjectionORM.run_id == _ROW.run_id,
                        )
                        .where(_ROW.request_id == request_id)
                    )
                ).one()
            if current.status == "answered":
                answer = McpInputAnswer.model_validate(current.answer)
                async with await self._session() as session:
                    await self._public_ask(
                        session, run, row, "resolved", {"choice": "", "action": answer.action}
                    )
                    await session.commit()
                return answer
            if current.status == "expired" or current.terminal or _now() >= deadline:
                answer = await self._expire(request_id, run, row)
                if answer is not None:
                    return answer
                raise McpElicitationTimeout()
            await asyncio.sleep(
                min(self._poll_seconds, max(0.0, (deadline - _now()).total_seconds()))
            )

    async def _expire(self, request_id: UUID, run, row: dict) -> McpInputAnswer | None:
        """Mark the request expired; an answer that won the race is returned instead."""
        try:
            async with await self._session() as session:
                expired = await session.scalar(
                    update(_ROW)
                    .where(_ROW.request_id == request_id, _ROW.status == "pending")
                    .values(status="expired")
                    .returning(_ROW.request_id)
                )
                if expired is None:
                    answer = await session.scalar(
                        select(_ROW.answer).where(
                            _ROW.request_id == request_id, _ROW.status == "answered"
                        )
                    )
                    if answer is not None:
                        await self._public_ask(
                            session,
                            run,
                            row,
                            "resolved",
                            {"choice": "", "action": answer.get("action")},
                        )
                        await session.commit()
                        return McpInputAnswer.model_validate(answer)
                await self._public_ask(session, run, row, "expired", {})
                await session.commit()
        except Exception:
            logger.warning("MCP 输入请求过期标记失败 request=%s", request_id, exc_info=True)
        return None

    async def _public_ask(self, session, run, row: dict, status: str, extra: dict) -> None:
        """Off-stream public ``ask`` event (idempotent per request and status)."""
        now = _now()
        event_id = uuid5(row["request_id"], f"ask:{status}")
        payload = {
            "event_id": str(event_id),
            "created_at": int(now.timestamp()),
            "schema_version": 1,
            "visibility": "user",
            "channel": "ui",
            "persist": True,
            "ask_id": str(row["request_id"]),
            "status": status,
            **extra,
        }
        await session.execute(
            pg_insert(ExecutionPublicEventORM)
            .values(
                position=None,
                event_id=event_id,
                run_id=row["run_id"],
                source_entity_type=run.source_entity_type,
                source_entity_id=run.source_entity_id,
                stream_type="run",
                stream_id=str(row["run_id"]),
                stream_version=0,
                event_type="ask",
                payload=payload,
                owner_user_id=run.owner_user_id,
                team_id=run.team_id,
                occurred_at=now,
            )
            .on_conflict_do_nothing(index_elements=["event_id"])
        )

    # -- API role: list and answer --------------------------------------------

    async def list_for_run(
        self, scope: OwnerScope, run_id: UUID, *, status: str | None = None
    ) -> list[dict]:
        async with await self._session() as session:
            terminal = await self._run_terminal(session, scope, run_id)
            rows = (
                await session.scalars(
                    select(_ROW).where(*_scoped(scope, run_id)).order_by(_ROW.created_at)
                )
            ).all()
        now = _now()
        views = [_view(row, terminal, now) for row in rows]
        return [view for view in views if status is None or view["status"] == status]

    async def answer(
        self,
        scope: OwnerScope,
        principal: Principal,
        run_id: UUID,
        request_id: UUID,
        answer: McpInputAnswer,
    ) -> dict:
        async with await self._session() as session:
            terminal = await self._run_terminal(session, scope, run_id)
            row = await session.scalar(
                select(_ROW)
                .where(_ROW.request_id == request_id, *_scoped(scope, run_id))
                .with_for_update()
            )
            if row is None:
                raise NotFoundError("输入请求不存在")
            await self._require_answerer(session, scope, principal, run_id)
            now = _now()
            if _effective_status(row, terminal, now) != "pending":
                raise ConflictError("输入请求已结束")
            try:
                valid = validate_answer(row.requested_schema, answer)
            except McpInputNotAllowed as refused:
                raise BadRequestError(f"输入不符合请求: {refused.reason}") from refused
            await session.execute(
                update(_ROW)
                .where(_ROW.request_id == request_id, _ROW.status == "pending")
                .values(
                    status="answered",
                    answer=valid.model_dump(mode="json"),
                    answered_at=now,
                    answered_by=principal.user_id,
                )
            )
            await session.commit()
            row.status, row.answered_at = "answered", now
            return _view(row, terminal, now)

    @staticmethod
    async def _run_terminal(session, scope: OwnerScope, run_id: UUID) -> bool:
        owner = (
            (
                ExecutionRunProjectionORM.team_id == scope.team_id,
                ExecutionRunProjectionORM.owner_user_id.is_(None),
            )
            if scope.team_id
            else (
                ExecutionRunProjectionORM.owner_user_id == scope.user_id,
                ExecutionRunProjectionORM.team_id.is_(None),
            )
        )
        terminal = await session.scalar(
            select(ExecutionRunProjectionORM.terminal).where(
                ExecutionRunProjectionORM.run_id == run_id, *owner
            )
        )
        if terminal is None:
            raise NotFoundError("运行不存在")
        return bool(terminal)

    @staticmethod
    async def _require_answerer(
        session, scope: OwnerScope, principal: Principal, run_id: UUID
    ) -> None:
        """The Run's requester answers; in a team, also a team owner/admin.

        Personal Runs are their owner's. Auditors never answer.
        """
        if principal.is_auditor:
            raise ForbiddenError("审计员为只读角色，无法执行此操作")
        if scope.team_id is None:
            if principal.user_id != scope.user_id:
                raise ForbiddenError("无权应答该输入请求")
            return
        requester = await session.scalar(
            select(ExecutionRunPrincipalORM.requester_user_id).where(
                ExecutionRunPrincipalORM.run_id == run_id
            )
        )
        if requester == principal.user_id:
            return
        if principal.team_roles.get(scope.team_id) in _TEAM_ANSWERERS:
            return
        raise ForbiddenError("只有运行的发起人或团队管理员可以应答")


__all__ = ["PostgresMcpInputRequests"]
