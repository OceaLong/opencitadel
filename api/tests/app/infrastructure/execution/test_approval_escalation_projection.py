"""P4-A07 against PostgreSQL: escalation outbox rows and the OWNER notice.

The formal projector turns each ``ApprovalEscalated`` into one
``approval.escalation`` outbox row per approval and level (idempotent across
re-projection); only the ``webhook`` row carries the frozen URL. The kernel's
approval notifier delivers ``team_owner`` to the team's OWNERs and
``approver_group`` to the team's approver-group members (kernel SELECT since
0056), falling back to OWNER/ADMIN when the team has no group; a team with
nobody at that level is logged and skipped.
"""

from __future__ import annotations

import logging
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.application.execution.outbox_dispatcher import APPROVAL_ESCALATION_DESTINATION
from app.application.ports.execution import ApprovalEscalationNotice
from app.domain.execution.events import NewEvent
from app.domain.execution.store import StreamRef
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import OwnerScope
from app.domain.utils.notification_message import decode_notification_message
from app.infrastructure.execution.models import ExecutionOutboxORM
from app.infrastructure.execution.postgres_event_store import PostgresEventStore
from app.infrastructure.execution.postgres_formal_projector import (
    PostgresApprovalNotifier,
    PostgresFormalProjector,
)
from app.infrastructure.models.notification import NotificationModel
from app.infrastructure.security.db_authorization import configure_session_authorization
from core.config import load_deployment_settings
from tests.app.alembic.test_execution_view_migration import isolated_database  # noqa: F401
from tests.app.domain.execution.test_approval_escalation import WEBHOOK, Run, _approval_id, _request
from tests.app.execution_database_fixture import (
    isolated_execution_database as _db_schema,  # noqa: F401
)
from tests.app.execution_test_support import (
    authenticated_session_factory,
    execution_admin_session,
    execution_kernel_database_uri,
)
from tests.app.infrastructure.execution.test_approval_closed_loop import (
    _cleanup,
    _context,
    _seed_user,
)


@pytest.fixture
async def kernel_factory(_db_schema):  # noqa: F811
    engine = create_async_engine(execution_kernel_database_uri())
    try:
        yield authenticated_session_factory(
            engine, signing_secret=load_deployment_settings().session_secret
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_projector_writes_one_escalation_row_per_approval_and_level(kernel_factory) -> None:
    run = Run(webhook_url=WEBHOOK)
    _request(run, tier="T2")
    for timer in run.timers_of("EscalateApproval"):
        assert run.fire(timer) == ["ApprovalEscalated"]

    owner = f"p4-escalation-{uuid4()}"
    scope = OwnerScope.personal(owner)
    stream = StreamRef(stream_type="run", stream_id=str(uuid4()))
    projector = PostgresFormalProjector(
        session_factory=kernel_factory,
        authorization=AuthorizationContext.system("p4-escalation-projector"),
    )
    try:
        await _seed_user(owner)
        async with kernel_factory() as session:
            await configure_session_authorization(
                session, AuthorizationContext.system("p4-escalation-append")
            )
            await PostgresEventStore(session).append(
                stream,
                0,
                tuple(
                    NewEvent(
                        event_type=item.event_type,
                        event_schema_version=item.event_schema_version,
                        public_payload=item.public_payload,
                        internal_payload=item.internal_payload,
                    )
                    for item in run.events
                ),
                _context(owner),
            )
            await session.commit()
        await projector.run_once(scope, limit=100)
        # A rebuild replays history without re-notifying; a second live pass
        # has nothing new. Either way: still exactly one row per level.
        await projector.rebuild(scope)
        await projector.run_once(scope, limit=100)

        async with execution_admin_session() as session:
            rows = (
                (
                    await session.execute(
                        select(ExecutionOutboxORM).where(
                            ExecutionOutboxORM.owner_user_id == owner,
                            ExecutionOutboxORM.destination == APPROVAL_ESCALATION_DESTINATION,
                        )
                    )
                )
                .scalars()
                .all()
            )
        by_level = {row.payload["level"]: row for row in rows}
        assert sorted(by_level) == ["team_owner", "webhook"]
        assert len(rows) == 2
        assert len({row.dedupe_key for row in rows}) == 2
        for level, row in by_level.items():
            assert row.payload["approval_id"] == str(_approval_id(0))
            assert row.payload["tier"] == "T2"
            assert row.payload["subject_label"] == "rollback_release"
            assert row.payload["webhook_url"] == (WEBHOOK if level == "webhook" else None)
    finally:
        await _cleanup([owner])


@pytest.fixture
async def team():
    marker = uuid4().hex[:10]
    ids = {
        "team": f"p4-esc-team-{marker}",
        "lonely": f"p4-esc-lonely-{marker}",
        "owner": f"p4-esc-owner-{marker}",
        "member": f"p4-esc-member-{marker}",
        "approver": f"p4-esc-approver-{marker}",
        "group": str(uuid4()),
    }
    async with execution_admin_session() as session:
        for user in ("owner", "member", "approver"):
            await session.execute(
                text("INSERT INTO users (id, email, username) VALUES (:id, :email, :id)"),
                {"id": ids[user], "email": f"{ids[user]}@test.invalid"},
            )
        for team_id in (ids["team"], ids["lonely"]):
            await session.execute(
                text("INSERT INTO teams (id, name, created_by) VALUES (:id, :id, :owner)"),
                {"id": team_id, "owner": ids["owner"]},
            )
        for user, role in (("owner", "owner"), ("member", "member"), ("approver", "member")):
            await session.execute(
                text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, :r)"),
                {"t": ids["team"], "u": ids[user], "r": role},
            )
        # The lonely team has members but no OWNER and no approver group.
        await session.execute(
            text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'member')"),
            {"t": ids["lonely"], "u": ids["member"]},
        )
        await session.execute(
            text(
                "INSERT INTO approver_groups (id, team_id, name, created_by) "
                "VALUES (:id, :team, 'reviewers', :owner)"
            ),
            {"id": ids["group"], "team": ids["team"], "owner": ids["owner"]},
        )
        await session.execute(
            text(
                "INSERT INTO approver_group_members (group_id, user_id, added_by) "
                "VALUES (:group, :user, :owner)"
            ),
            {"group": ids["group"], "user": ids["approver"], "owner": ids["owner"]},
        )
        await session.commit()
    try:
        yield ids
    finally:
        async with execution_admin_session() as session:
            for user in ("owner", "member", "approver"):
                await session.execute(
                    text("DELETE FROM notifications WHERE user_id = :id"), {"id": ids[user]}
                )
            for team_id in (ids["team"], ids["lonely"]):
                await session.execute(
                    text("DELETE FROM execution_approval_projection WHERE team_id = :id"),
                    {"id": team_id},
                )
                await session.execute(text("DELETE FROM teams WHERE id = :id"), {"id": team_id})
            for user in ("owner", "member", "approver"):
                await session.execute(text("DELETE FROM users WHERE id = :id"), {"id": ids[user]})
            await session.commit()


async def _notice(team_id: str, level: str, *, status: str = "pending") -> ApprovalEscalationNotice:
    """An escalation of a projected approval in ``status`` (delivery re-checks it)."""
    notice = ApprovalEscalationNotice(
        approval_id=uuid4(),
        run_id=uuid4(),
        level=level,
        tier="T1",
        batch_id=None,
        team_id=team_id,
        owner_user_id=None,
        session_id=None,
        subject_label="rollback_release",
    )
    if team_id:
        async with execution_admin_session() as session:
            await session.execute(
                text(
                    "INSERT INTO execution_approval_projection (approval_id, run_id,"
                    " source_entity_type, source_entity_id, approval_kind,"
                    " subject_activity_id, subject_label, risk_summary, status,"
                    " request_event_position, requested_at, team_id)"
                    " VALUES (:a, :r, 'session', 's-1', 'tool_effect', :sa, 'rollback_release',"
                    " 'r', :status, 1, now(), :team)"
                ),
                {
                    "a": notice.approval_id,
                    "r": notice.run_id,
                    "sa": uuid4(),
                    "status": status,
                    "team": team_id,
                },
            )
            await session.commit()
    return notice


async def _recipients(approval_id) -> list[str]:
    async with execution_admin_session() as session:
        rows = await session.execute(
            select(NotificationModel.user_id, NotificationModel.type).where(
                NotificationModel.approval_id == str(approval_id)
            )
        )
        return sorted(f"{user}:{kind}" for user, kind in rows.all())


@pytest.mark.asyncio
async def test_notifier_reaches_team_owner_and_approver_group(kernel_factory, team) -> None:
    notifier = PostgresApprovalNotifier(
        session_factory=kernel_factory,
        authorization=AuthorizationContext.system("p4-escalation-notifier"),
    )
    owner_notice = await _notice(team["team"], "team_owner")
    await notifier.approval_escalated(owner_notice)
    assert await _recipients(owner_notice.approval_id) == [f"{team['owner']}:approval_escalated"]

    # The kernel reads the team's approver groups (0056) and pings members.
    group_notice = await _notice(team["team"], "approver_group")
    await notifier.approval_escalated(group_notice)
    assert await _recipients(group_notice.approval_id) == [f"{team['approver']}:approval_escalated"]
    async with execution_admin_session() as session:
        messages = (
            await session.execute(
                select(NotificationModel.message).where(
                    NotificationModel.approval_id.in_(
                        [str(owner_notice.approval_id), str(group_notice.approval_id)]
                    )
                )
            )
        ).scalars()
        keys = [decode_notification_message(message)[1] for message in messages]
        assert sorted(keys) == [
            "notifications.approvalEscalatedApproverGroup",
            "notifications.approvalEscalatedTeamOwner",
        ]


@pytest.mark.asyncio
async def test_approver_group_without_a_group_falls_back_to_owner_admin(
    kernel_factory, team
) -> None:
    notifier = PostgresApprovalNotifier(
        session_factory=kernel_factory,
        authorization=AuthorizationContext.system("p4-escalation-notifier"),
    )
    async with execution_admin_session() as session:
        await session.execute(
            text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'admin')"),
            {"t": team["lonely"], "u": team["approver"]},
        )
        await session.commit()
    notice = await _notice(team["lonely"], "approver_group")
    await notifier.approval_escalated(notice)
    assert await _recipients(notice.approval_id) == [f"{team['approver']}:approval_escalated"]


@pytest.mark.asyncio
async def test_team_without_an_owner_is_logged_and_skipped(kernel_factory, team, caplog) -> None:
    notifier = PostgresApprovalNotifier(
        session_factory=kernel_factory,
        authorization=AuthorizationContext.system("p4-escalation-notifier"),
    )
    lonely = await _notice(team["lonely"], "team_owner")
    with caplog.at_level(logging.WARNING):
        await notifier.approval_escalated(lonely)
    assert await _recipients(lonely.approval_id) == []
    assert "审批升级无可用接收人" in caplog.text
    # A personal Run has no team audience at all.
    await notifier.approval_escalated(await _notice("", "team_owner"))


# ---------------------------------------------------------------------------
# Expiry notices name what happened; never "Run cancelled" when it goes on
# ---------------------------------------------------------------------------


def _expiry_notices(run: Run, event_type: str) -> list:
    from app.domain.execution.aggregate import replay

    index = next(i for i, item in enumerate(run.events) if item.event_type == event_type)
    state = replay(_aggregate(), run.events[: index + 1], stream_id=run.events[0].stream_id).state
    return list(
        PostgresFormalProjector._collect_approval_notice(run.events[index], state, "tool_effect")
    )


def _aggregate():
    from app.domain.execution.run import RunAggregate

    return RunAggregate()


@pytest.mark.parametrize(
    ("on_expire", "event_type", "kind"),
    [
        ("cancel_run", "ApprovalExpired", "approval_expired"),
        ("decline_with_feedback", "ApprovalExpired", "approval_expired_declined"),
        ("extend_once", "ApprovalExtended", "approval_expired_extended"),
    ],
)
def test_expiry_notice_kind_follows_on_expire(on_expire, event_type, kind) -> None:
    run = Run(on_expire=on_expire)
    _request(run)
    run.fire(run.timers_of("ExpireApproval")[0])
    (notice,) = _expiry_notices(run, event_type)
    assert notice.kind == kind
    assert notice.approval_id == _approval_id(0)


def test_extended_then_declined_notices_never_say_cancelled() -> None:
    run = Run(on_expire="extend_once")
    _request(run)
    run.fire(run.timers_of("ExpireApproval")[0])
    run.fire(run.timers_of("ExpireApproval")[1])
    (notice,) = _expiry_notices(run, "ApprovalExpired")
    assert notice.kind == "approval_expired_declined"


@pytest.mark.parametrize(
    ("kind", "notification_type", "i18n_key", "text"),
    [
        (
            "approval_expired_declined",
            "approval_expired_declined",
            "notifications.approvalExpiredDeclined",
            "已按拒绝处理",
        ),
        (
            "approval_expired_extended",
            "approval_expired_extended",
            "notifications.approvalExpiredExtended",
            "已自动延长一次",
        ),
    ],
)
def test_expiry_notifications_have_their_own_type_and_key(
    kind, notification_type, i18n_key, text
) -> None:
    from app.application.ports.execution import ApprovalWaitingNotice

    notification = PostgresApprovalNotifier._build_notification(
        ApprovalWaitingNotice(
            user_id="u1",
            approval_id=uuid4(),
            run_id=uuid4(),
            session_id=None,
            subject_label="rollback_release",
            kind=kind,
        ),
        "u1",
    )
    assert (notification.type, notification.i18n_key) == (notification_type, i18n_key)
    assert text in notification.message
    assert "取消" not in notification.message


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["approved", "declined_with_feedback", "expired", "cancelled"])
async def test_escalation_of_an_approval_no_longer_pending_is_skipped(
    kernel_factory, team, status
) -> None:
    notifier = PostgresApprovalNotifier(
        session_factory=kernel_factory,
        authorization=AuthorizationContext.system("p4-escalation-notifier"),
    )
    decided = await _notice(team["team"], "team_owner", status=status)
    await notifier.approval_escalated(decided)
    assert await _recipients(decided.approval_id) == []
    # An approval the projection has never seen is not pending either.
    unknown = await _notice("", "team_owner")
    await notifier.approval_escalated(
        ApprovalEscalationNotice(**{**unknown.__dict__, "team_id": team["team"]})
    )
    assert await _recipients(unknown.approval_id) == []


@pytest.mark.asyncio
async def test_extended_notice_carries_the_subject_label(kernel_factory) -> None:
    """``ApprovalExtended`` has no subject: the outbox row gets it from the projection."""
    run = Run(on_expire="extend_once")
    _request(run)
    run.fire(run.timers_of("ExpireApproval")[0])

    owner = f"p4-extended-{uuid4()}"
    scope = OwnerScope.personal(owner)
    stream = StreamRef(stream_type="run", stream_id=str(uuid4()))
    projector = PostgresFormalProjector(
        session_factory=kernel_factory,
        authorization=AuthorizationContext.system("p4-extended-projector"),
    )
    try:
        await _seed_user(owner)
        async with kernel_factory() as session:
            await configure_session_authorization(
                session, AuthorizationContext.system("p4-extended-append")
            )
            await PostgresEventStore(session).append(
                stream,
                0,
                tuple(
                    NewEvent(
                        event_type=item.event_type,
                        event_schema_version=item.event_schema_version,
                        public_payload=item.public_payload,
                        internal_payload=item.internal_payload,
                    )
                    for item in run.events
                ),
                _context(owner),
            )
            await session.commit()
        await projector.run_once(scope, limit=100)
        async with execution_admin_session() as session:
            payloads = (
                (
                    await session.execute(
                        select(ExecutionOutboxORM.payload).where(
                            ExecutionOutboxORM.owner_user_id == owner,
                            ExecutionOutboxORM.destination == "approval.notice",
                        )
                    )
                )
                .scalars()
                .all()
            )
        extended = [item for item in payloads if item["kind"] == "approval_expired_extended"]
        assert [item["subject_label"] for item in extended] == ["rollback_release"]
    finally:
        await _cleanup([owner])


@pytest.mark.asyncio
async def test_webhook_retry_after_the_decision_posts_nothing(kernel_factory, team) -> None:
    from app.application.execution.outbox_dispatcher import OutboxDispatcher
    from app.application.ports.execution import OutboxClaim

    notifier = PostgresApprovalNotifier(
        session_factory=kernel_factory,
        authorization=AuthorizationContext.system("p4-escalation-notifier"),
    )
    decided = await _notice(team["team"], "webhook", status="approved")
    row = OutboxClaim(
        outbox_id=uuid4(),
        event_position=1,
        destination=APPROVAL_ESCALATION_DESTINATION,
        dedupe_key=f"{APPROVAL_ESCALATION_DESTINATION}:{uuid4()}",
        generation=1,
        attempt=2,
        payload={
            "approval_id": str(decided.approval_id),
            "run_id": str(decided.run_id),
            "level": "webhook",
            "tier": "T1",
            "batch_id": None,
            "team_id": team["team"],
            "owner_user_id": None,
            "session_id": None,
            "subject_label": "rollback_release",
            "webhook_url": WEBHOOK,
        },
    )
    posts: list = []
    delivered: list = []

    class _Store:
        async def claim_batch(self, *, limit, now, claim_ttl):
            return (row,)

        async def mark_delivered(self, claim, *, now):
            delivered.append(claim)
            return True

        async def mark_failed(self, claim, **kwargs):  # pragma: no cover
            raise AssertionError("a decided approval's row must settle, not fail")

    class _Webhook:
        async def post(self, url, payload, *, idempotency_key):  # pragma: no cover
            posts.append(url)

    class _Publisher:
        async def publish(self, message):  # pragma: no cover
            raise AssertionError("not a wakeup row")

    dispatcher = OutboxDispatcher(
        store=_Store(),
        publisher=_Publisher(),
        escalation_notifier=notifier,
        escalation_webhook=_Webhook(),
    )
    from datetime import UTC, datetime

    await dispatcher.dispatch_batch(limit=10, now=datetime.now(UTC))
    assert posts == []
    assert delivered == [row]
