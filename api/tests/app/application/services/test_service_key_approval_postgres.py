"""Decision ⑦ on real PostgreSQL: a service key decides a T1, never a T2.

The owner's unbound key decides the owner's personal T1 approval through the
real decision unit of work; the kernel applies it and the delivered audit
entry names the key (``service_key:<id>``) as the approver. A T2 decided by
the same key is refused before anything is written.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import text

from app.domain.errors import ApprovalForbidden
from app.domain.models.scope import Principal
from app.domain.models.service_api_key import ServiceKeyApprover
from tests.app.alembic.test_execution_view_migration import isolated_database  # noqa: F401
from tests.app.application.services.test_approval_audit_atomicity_postgres import _World
from tests.app.execution_database_fixture import isolated_execution_database  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("isolated_execution_database")]


KEY_ID = "pg-key-1"


async def _world(tier: str, *, revoked: bool = False) -> _World:
    world = _World(tier=tier)
    await world.seed()
    from tests.app.execution_test_support import execution_admin_session

    # The owner's unbound key with an explicitly declared approvals:decide scope.
    async with execution_admin_session() as session:
        await session.execute(
            text(
                "INSERT INTO service_api_keys (id, owner_user_id, name, key_hash, prefix, "
                "revoked_at, legacy_full) VALUES (:id, :owner, 'bot', :hash, 'oc_', "
                "CASE WHEN :revoked THEN now() ELSE NULL END, false)"
            ),
            {"id": KEY_ID, "owner": world.owner, "hash": uuid4().hex, "revoked": revoked},
        )
        await session.execute(
            text(
                "INSERT INTO service_api_key_scopes (key_id, scope) "
                "VALUES (:id, 'approvals:decide')"
            ),
            {"id": KEY_ID},
        )
        await session.commit()
    return world


async def _decide_with_key(world: _World) -> None:
    key = ServiceKeyApprover(key_id=KEY_ID, owner_user_id=world.owner, team_id=None)
    await world.agent_service().decide_approval(
        approval_id=world.approval_id,
        owner_scope=world.scope,
        decision="approved",
        principal=Principal(user_id=key.approver_id, global_role=world.principal.global_role),
        actor_ip="203.0.113.9",
        service_key=key,
    )


async def test_owners_key_decides_t1_and_the_audit_names_the_key():
    world = await _world("T1")
    try:
        await _decide_with_key(world)
        assert len(await world.decide_commands()) == 1
        assert (await world.run_kernel_inbox()).accepted == 1
        assert [event.event_type for event in await world.decided_events()] == ["ApprovalDecided"]
        assert (await world.dispatch_outbox()).audited == 1
        (audit,) = await world.audit_rows()
        assert audit.action == "agent_approval_approved"
        assert audit.actor_user_id == "service_key:pg-key-1"
        assert audit.metadata["approver"] == {
            "type": "service_key",
            "service_key_id": "pg-key-1",
            "owner_user_id": world.owner,
        }
        (decided,) = await world.rows(
            "SELECT COALESCE(public_payload->>'actor_user_id', internal_payload->>'actor_user_id') "
            "AS actor FROM execution_events "
            "WHERE stream_id = :run_text AND event_type = 'ApprovalDecided'"
        )
        assert decided.actor == "service_key:pg-key-1"
    finally:
        await world.close()


async def test_key_is_refused_a_t2_and_nothing_is_written():
    world = await _world("T2")
    try:
        with pytest.raises(ApprovalForbidden) as refused:
            await _decide_with_key(world)
        assert refused.value.data == {
            "code": "APPROVER_NOT_ELIGIBLE",
            "reason": "SERVICE_KEY_TIER_NOT_ALLOWED",
        }
        assert await world.decide_commands() == []
        assert await world.outbox_rows() == []
    finally:
        await world.close()


async def test_key_revoked_before_the_decision_is_refused_under_the_owners_rls():
    world = await _world("T1", revoked=True)
    try:
        with pytest.raises(ApprovalForbidden) as refused:
            await _decide_with_key(world)
        assert refused.value.data == {
            "code": "APPROVER_NOT_ELIGIBLE",
            "reason": "SERVICE_KEY_REVOKED",
        }
        assert await world.decide_commands() == []
    finally:
        await world.close()
