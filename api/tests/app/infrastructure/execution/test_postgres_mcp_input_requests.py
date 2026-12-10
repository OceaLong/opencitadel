"""P3-10: durable MCP input requests (0066mcp_input_requests) on real PostgreSQL.

Kernel role: a pending row + public ``ask`` event, then the wait ends with the
requester's answer, the deadline, or the Run ending. API role: only the Run's
requester (or a team owner/admin) answers, within the Run's tenant scope,
with an answer that matches the stored schema.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.application.ports.mcp_ports import (
    McpElicitationTimeout,
    McpInputAnswer,
    McpInputNotAllowed,
)
from app.domain.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import OwnerScope, Principal
from app.domain.models.team import TeamRole
from app.infrastructure.execution.postgres_mcp_input_requests import PostgresMcpInputRequests
from core.config import load_deployment_settings
from tests.app.execution_test_support import (
    authenticated_session_factory,
    execution_admin_session,
    execution_kernel_database_uri,
)

SCHEMA = {
    "type": "object",
    "properties": {"name": {"type": "string", "title": "收件人"}},
    "required": ["name"],
}


async def _seed_run(run_id, *, team, requester):
    now = datetime.now(UTC)
    async with execution_admin_session() as session:
        await session.execute(
            text(
                "INSERT INTO execution_run_projection (run_id, family, source_entity_type, "
                "source_entity_id, execution_policy_revision_id, execution_policy_digest, "
                "status, terminal, correlation_id, owner_user_id, team_id, stream_version, "
                "last_event_position, state, state_hash, last_event_hash, created_at, "
                "updated_at) VALUES (:run, 'agent', 'session', :source, :rev, :digest, "
                "'running', false, :corr, NULL, :team, 1, 1, '{}'::jsonb, :hash, :hash, "
                ":now, :now)"
            ),
            {
                "run": run_id,
                "source": "p3-input-" + uuid4().hex,
                "rev": uuid4(),
                "digest": "sha256:" + "0" * 64,
                "corr": uuid4(),
                "team": team,
                "hash": "a" * 64,
                "now": now,
            },
        )
        await session.execute(
            text(
                "INSERT INTO execution_run_principals (run_id, principal_id, "
                "requester_user_id, purpose, definition_pin_digest, depth, external_ids, "
                "created_at, owner_user_id, team_id) VALUES (:run, :pid, :req, 'interactive', "
                ":pin, 0, '{}'::jsonb, :now, NULL, :team)"
            ),
            {
                "run": run_id,
                "pid": f"agent:{run_id}",
                "req": requester,
                "pin": "b" * 64,
                "now": now,
                "team": team,
            },
        )
        await session.commit()


async def _cleanup(run_id):
    async with execution_admin_session() as session:
        for table in (
            "execution_mcp_input_requests",
            "execution_public_events",
            "execution_run_principals",
            "execution_run_projection",
        ):
            await session.execute(text(f"DELETE FROM {table} WHERE run_id = :run"), {"run": run_id})
        await session.commit()


@pytest.fixture
async def stores():
    settings = load_deployment_settings()
    kernel_engine = create_async_engine(execution_kernel_database_uri())
    api_engine = create_async_engine(settings.sqlalchemy_database_uri)
    secret = settings.database_authorization_signing_secret
    kernel = PostgresMcpInputRequests(
        session_factory=authenticated_session_factory(kernel_engine, signing_secret=secret),
        authorization=AuthorizationContext.system("p3-27"),
        poll_seconds=0.05,
    )
    api_sessions = authenticated_session_factory(api_engine, signing_secret=secret)

    def api(principal: Principal, scope: OwnerScope) -> PostgresMcpInputRequests:
        return PostgresMcpInputRequests(
            session_factory=api_sessions,
            authorization=AuthorizationContext.for_principal(principal, scope=scope),
        )

    yield kernel, api
    await kernel_engine.dispose()
    await api_engine.dispose()


def _ask(kernel, run_id, invocation_id=None, seconds=10.0):
    return kernel.request(
        run_id=run_id,
        invocation_id=invocation_id or uuid4(),
        activity_id=uuid4(),
        server="fixture",
        kind="elicitation",
        message="收件人？",
        requested_schema=SCHEMA,
        deadline=datetime.now(UTC) + timedelta(seconds=seconds),
    )


async def _pending(api_store, scope, run_id):
    for _ in range(100):
        items = await api_store.list_for_run(scope, run_id, status="pending")
        if items:
            return items
        await asyncio.sleep(0.02)
    raise AssertionError("request never became pending")


async def _ask_events(run_id):
    async with execution_admin_session() as session:
        rows = await session.execute(
            text(
                "SELECT payload FROM execution_public_events WHERE run_id = :run "
                "AND event_type = 'ask' ORDER BY seq"
            ),
            {"run": run_id},
        )
        return [row.payload for row in rows]


@pytest.mark.usefixtures("postgres_integration")
@pytest.mark.asyncio
async def test_p3_a23_requester_answer_reaches_the_waiting_invocation(stores):
    kernel, api = stores
    team, requester = "p3-team-" + uuid4().hex, "p3-req-" + uuid4().hex
    run_id = uuid4()
    await _seed_run(run_id, team=team, requester=requester)
    owner = Principal(user_id=requester, team_roles={team: TeamRole.MEMBER})
    scope = OwnerScope.team(requester, team)
    store = api(owner, scope)
    try:
        waiting = asyncio.create_task(_ask(kernel, run_id))
        (item,) = await _pending(store, scope, run_id)
        assert item["message"] == "收件人？"
        assert item["server"] == "fixture"
        assert item["choices"] == []
        # Not a valid answer for this schema: refused, request stays pending.
        with pytest.raises(BadRequestError):
            await store.answer(
                scope, owner, run_id, item["request_id"], McpInputAnswer(action="accept")
            )
        answered = await store.answer(
            scope,
            owner,
            run_id,
            item["request_id"],
            McpInputAnswer(action="accept", content={"name": "张三"}),
        )
        assert answered["status"] == "answered"
        assert await asyncio.wait_for(waiting, 5) == McpInputAnswer(
            action="accept", content={"name": "张三"}
        )
        # Answered once: a second answer is a conflict.
        with pytest.raises(ConflictError):
            await store.answer(
                scope, owner, run_id, item["request_id"], McpInputAnswer(action="decline")
            )
        events = await _ask_events(run_id)
        assert [event["status"] for event in events] == ["pending", "resolved"]
        assert events[0]["ask_id"] == str(item["request_id"])
        assert events[0]["source"] == "mcp_input"
        # The answer content never enters the public feed.
        assert "张三" not in str(events[1])
    finally:
        await _cleanup(run_id)


@pytest.mark.usefixtures("postgres_integration")
@pytest.mark.asyncio
async def test_p3_only_requester_or_team_admin_answers_within_scope(stores):
    kernel, api = stores
    team, requester = "p3-team-" + uuid4().hex, "p3-req-" + uuid4().hex
    member, admin = "p3-mem-" + uuid4().hex, "p3-adm-" + uuid4().hex
    outsider_team = "p3-team-" + uuid4().hex
    run_id = uuid4()
    await _seed_run(run_id, team=team, requester=requester)
    try:
        waiting = asyncio.create_task(_ask(kernel, run_id))
        owner = Principal(user_id=requester, team_roles={team: TeamRole.MEMBER})
        scope = OwnerScope.team(requester, team)
        (item,) = await _pending(api(owner, scope), scope, run_id)
        other = Principal(user_id=member, team_roles={team: TeamRole.MEMBER})
        with pytest.raises(ForbiddenError):
            await api(other, OwnerScope.team(member, team)).answer(
                OwnerScope.team(member, team),
                other,
                run_id,
                item["request_id"],
                McpInputAnswer(action="decline"),
            )
        # Another team never sees the Run or its requests.
        stranger = Principal(user_id=member, team_roles={outsider_team: TeamRole.OWNER})
        stranger_scope = OwnerScope.team(member, outsider_team)
        with pytest.raises(NotFoundError):
            await api(stranger, stranger_scope).list_for_run(stranger_scope, run_id)
        with pytest.raises(NotFoundError):
            await api(stranger, stranger_scope).answer(
                stranger_scope,
                stranger,
                run_id,
                item["request_id"],
                McpInputAnswer(action="cancel"),
            )
        boss = Principal(user_id=admin, team_roles={team: TeamRole.ADMIN})
        await api(boss, OwnerScope.team(admin, team)).answer(
            OwnerScope.team(admin, team),
            boss,
            run_id,
            item["request_id"],
            McpInputAnswer(action="decline"),
        )
        assert await asyncio.wait_for(waiting, 5) == McpInputAnswer(action="decline")
    finally:
        await _cleanup(run_id)


@pytest.mark.usefixtures("postgres_integration")
@pytest.mark.asyncio
async def test_p3_unanswered_request_expires_at_deadline(stores):
    kernel, api = stores
    owner_id = "p3-own-" + uuid4().hex
    team = "p3-team-" + uuid4().hex
    run_id = uuid4()
    await _seed_run(run_id, team=team, requester=owner_id)
    owner = Principal(user_id=owner_id, team_roles={team: TeamRole.MEMBER})
    scope = OwnerScope.team(owner_id, team)
    try:
        with pytest.raises(McpElicitationTimeout):
            await _ask(kernel, run_id, seconds=0.3)
        (item,) = await api(owner, scope).list_for_run(scope, run_id)
        assert item["status"] == "expired"
        with pytest.raises(ConflictError):
            await api(owner, scope).answer(
                scope, owner, run_id, item["request_id"], McpInputAnswer(action="decline")
            )
        assert [e["status"] for e in await _ask_events(run_id)] == ["pending", "expired"]
    finally:
        await _cleanup(run_id)


@pytest.mark.usefixtures("postgres_integration")
@pytest.mark.asyncio
async def test_p3_ending_the_run_expires_pending_requests(stores):
    kernel, api = stores
    owner_id, team = "p3-own-" + uuid4().hex, "p3-team-" + uuid4().hex
    run_id = uuid4()
    await _seed_run(run_id, team=team, requester=owner_id)
    owner = Principal(user_id=owner_id, team_roles={team: TeamRole.MEMBER})
    scope = OwnerScope.team(owner_id, team)
    try:
        waiting = asyncio.create_task(_ask(kernel, run_id))
        await _pending(api(owner, scope), scope, run_id)
        async with execution_admin_session() as session:
            await session.execute(
                text(
                    "UPDATE execution_run_projection SET terminal = true, status = 'cancelled' "
                    "WHERE run_id = :run"
                ),
                {"run": run_id},
            )
            await session.commit()
        with pytest.raises(McpElicitationTimeout):
            await asyncio.wait_for(waiting, 5)
        (item,) = await api(owner, scope).list_for_run(scope, run_id)
        assert item["status"] == "expired"
        # A Run that already ended takes no new request.
        with pytest.raises(McpElicitationTimeout):
            await _ask(kernel, run_id)
    finally:
        await _cleanup(run_id)


@pytest.mark.usefixtures("postgres_integration")
@pytest.mark.asyncio
async def test_p3_requests_per_invocation_are_capped_and_rows_are_kernel_immutable(stores):
    kernel, _ = stores
    owner_id, team = "p3-own-" + uuid4().hex, "p3-team-" + uuid4().hex
    run_id, invocation_id = uuid4(), uuid4()
    await _seed_run(run_id, team=team, requester=owner_id)
    try:
        for _ in range(3):
            with pytest.raises(McpElicitationTimeout):
                await _ask(kernel, run_id, invocation_id, seconds=0.1)
        with pytest.raises(McpInputNotAllowed):
            await _ask(kernel, run_id, invocation_id)
        # The kernel role may only expire: never write an answer.
        session = await kernel._session()
        async with session:
            with pytest.raises(Exception, match="permission denied"):
                await session.execute(
                    text(
                        "UPDATE execution_mcp_input_requests SET answer = '{}'::jsonb "
                        "WHERE run_id = :run"
                    ),
                    {"run": run_id},
                )
    finally:
        await _cleanup(run_id)


@pytest.mark.usefixtures("postgres_integration")
@pytest.mark.asyncio
async def test_p3_cancelled_or_failed_wait_expires_the_request_at_once(stores, monkeypatch):
    kernel, api = stores
    owner_id, team = "p3-own-" + uuid4().hex, "p3-team-" + uuid4().hex
    run_id = uuid4()
    await _seed_run(run_id, team=team, requester=owner_id)
    owner = Principal(user_id=owner_id, team_roles={team: TeamRole.MEMBER})
    scope = OwnerScope.team(owner_id, team)
    try:
        # The tool call is cancelled (Run cancelled / lease lost) while waiting.
        waiting = asyncio.create_task(_ask(kernel, run_id, seconds=30))
        await _pending(api(owner, scope), scope, run_id)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        (first,) = await api(owner, scope).list_for_run(scope, run_id)
        assert first["status"] == "expired"
        assert first["expires_at"] > datetime.now(UTC)  # expired now, not by deadline

        # A store fault while waiting expires the row instead of leaving it answerable.
        async def broken(*_args, **_kwargs):
            raise OSError("database unavailable")

        monkeypatch.setattr(kernel, "_wait", broken)
        with pytest.raises(OSError, match="database unavailable"):
            await _ask(kernel, run_id, seconds=30)
        statuses = [i["status"] for i in await api(owner, scope).list_for_run(scope, run_id)]
        assert statuses == ["expired", "expired"]
        async with execution_admin_session() as session:
            stored = (
                (
                    await session.execute(
                        text("SELECT status FROM execution_mcp_input_requests WHERE run_id = :run"),
                        {"run": run_id},
                    )
                )
                .scalars()
                .all()
            )
        assert stored == ["expired", "expired"]
    finally:
        await _cleanup(run_id)
