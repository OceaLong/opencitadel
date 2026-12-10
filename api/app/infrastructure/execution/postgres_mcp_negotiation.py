"""``integration_mcp_negotiation``: the MCP negotiation record (P3-10, 0068mcp_negotiation).

One row per MCP server: what its latest session negotiated at ``initialize``
(protocol version, bounded capabilities), its latest tool listing digest and
the ``tools/list_changed`` notifications that triggered re-listing. Written by
the execution kernel's MCP client under the system authorization; a fault here
never fails a connection or a listing (the client logs and goes on).

Latest row per server: sessions are pooled per config and (with elicitation)
per owner scope, so several sessions of one server may negotiate; each upsert
overwrites the row (last writer wins) and listings update the same row. It is
an operational record of what the server last negotiated, not a history and
not an input to execution (the catalog fingerprint uses the live session's
negotiation). The capabilities stored are a structural summary only (declared
capability names, ``tools.listChanged``, Tasks booleans), never server values.
"""

from __future__ import annotations

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.ports.mcp_ports import McpNegotiation
from app.domain.models.authorization import AuthorizationContext
from app.infrastructure.security.db_authorization import configure_session_authorization

_UPSERT = text(
    "INSERT INTO integration_mcp_negotiation "
    "(server_id, owner_user_id, team_id, protocol_version, capabilities, negotiated_at) "
    "VALUES (:server_id, :owner_user_id, :team_id, :protocol_version, "
    "CAST(:capabilities AS jsonb), :negotiated_at) "
    "ON CONFLICT (server_id) DO UPDATE SET "
    "owner_user_id = EXCLUDED.owner_user_id, team_id = EXCLUDED.team_id, "
    "protocol_version = EXCLUDED.protocol_version, capabilities = EXCLUDED.capabilities, "
    "negotiated_at = EXCLUDED.negotiated_at"
)
_RECORD_TOOLS = text(
    "UPDATE integration_mcp_negotiation SET tools_digest = :tools_digest, "
    "tools_listed_at = clock_timestamp(), "
    "list_changed_at = CASE WHEN :list_changed THEN clock_timestamp() ELSE list_changed_at END, "
    "list_changed_count = list_changed_count + CASE WHEN :list_changed THEN 1 ELSE 0 END "
    "WHERE server_id = :server_id"
)


class PostgresMcpNegotiationStore:
    """``McpNegotiationStore`` on PostgreSQL (kernel role, system authorization)."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        authorization: AuthorizationContext,
    ) -> None:
        self._session_factory = session_factory
        self._authorization = authorization

    async def upsert(
        self,
        server_id: str,
        negotiation: McpNegotiation,
        *,
        owner_user_id: str | None,
        team_id: str | None,
    ) -> None:
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            await session.execute(
                _UPSERT,
                {
                    "server_id": server_id,
                    "owner_user_id": None if team_id else owner_user_id,
                    "team_id": team_id,
                    "protocol_version": negotiation.protocol_version[:64],
                    "capabilities": json.dumps(
                        negotiation.capabilities, sort_keys=True, ensure_ascii=False, default=str
                    ),
                    "negotiated_at": negotiation.negotiated_at,
                },
            )
            await session.commit()

    async def record_tools(self, server_id: str, *, tools_digest: str, list_changed: bool) -> None:
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            await session.execute(
                _RECORD_TOOLS,
                {
                    "server_id": server_id,
                    "tools_digest": tools_digest,
                    "list_changed": list_changed,
                },
            )
            await session.commit()

    async def get(self, server_id: str) -> dict | None:
        """The record of one server (operators, tests)."""
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            row = (
                (
                    await session.execute(
                        text(
                            "SELECT * FROM integration_mcp_negotiation WHERE server_id = :server_id"
                        ),
                        {"server_id": server_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            return dict(row) if row is not None else None


__all__ = ["PostgresMcpNegotiationStore"]
