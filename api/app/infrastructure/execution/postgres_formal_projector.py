"""PostgreSQL formal projections derived solely from ``execution_events``."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import case, delete, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.execution import activity_types
from app.application.execution.decisions.base import PLAN_STEP_DECLINED
from app.application.execution.delegation_cascade import (
    DELEGATION_CASCADE_DESTINATION,
    cascade_outbox_rows,
)
from app.application.execution.outbox_dispatcher import (
    APPROVAL_ESCALATION_DESTINATION,
    APPROVAL_NOTICE_DESTINATION,
)
from app.application.ports.execution import (
    ApprovalEscalationNotice,
    ApprovalNotifierPort,
    ApprovalWaitingNotice,
    FormalProjectorResult,
)
from app.domain.execution.events import StoredEvent
from app.domain.execution.run import (
    RunAggregate,
    RunFamily,
    RunState,
    RunStatus,
    expiry_declines,
    validated_run_policy_snapshot,
)
from app.domain.execution.serialization import (
    canonical_json_bytes,
    canonical_state_hash,
)
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.notification import Notification
from app.domain.models.scope import OwnerScope, OwnerScopeType
from app.domain.services.tools.credential_patterns import redact_credentials
from app.infrastructure.execution.models import (
    ExecutionActivityProjectionORM,
    ExecutionApprovalProjectionORM,
    ExecutionDelegationORM,
    ExecutionEventORM,
    ExecutionOutboxORM,
    ExecutionProjectorCheckpointORM,
    ExecutionPublicEventORM,
    ExecutionResourceBuildProjectionORM,
    ExecutionRunProjectionORM,
    ExecutionToolExposureORM,
)
from app.infrastructure.execution.postgres_delegations import project_delegation
from app.infrastructure.execution.postgres_event_store import PostgresEventStore
from app.infrastructure.execution.postgres_tool_exposure import (
    project_tool_exposure,
    public_exposure,
)
from app.infrastructure.execution.root_run_resolver import follow_parent_chain, projected_parent
from app.infrastructure.models.approver_group import ApproverGroupMemberORM, ApproverGroupORM
from app.infrastructure.models.knowledge_base import KnowledgeBaseModel
from app.infrastructure.models.knowledge_version import KnowledgeBaseVersionORM
from app.infrastructure.models.notification import NotificationModel
from app.infrastructure.models.patrol import (
    PatrolPackModel,
    PatrolRemediationModel,
    PatrolRunModel,
)
from app.infrastructure.models.session import SessionModel
from app.infrastructure.models.team import TeamMemberORM
from app.infrastructure.observability.execution_metrics import (
    observe_round_parallelism,
    record_policy_decision,
    record_projection_credential_redaction,
    record_replay_failure,
)
from app.infrastructure.observability.genai_spans import (
    DerivedSpan,
    DispatchFact,
    GenAISpanDeriver,
)
from app.infrastructure.observability.governance_metrics import (
    record_approval_escalation,
    record_policy_drift,
    record_policy_evaluated,
)
from app.infrastructure.repositories.db_notification_repository import DBNotificationRepository
from app.infrastructure.security.db_authorization import configure_session_authorization

if TYPE_CHECKING:
    from app.infrastructure.observability.genai_exporter import GenAISpanExporter

logger = logging.getLogger(__name__)

_CHECKPOINT_NAME = "formal"
_CHECKPOINT_SCHEMA_VERSION = 1
# Formal events that can close a GenAI span; every other event skips derivation.
_SPAN_EVENTS = frozenset(
    {
        "RunCompleted",
        "RunFailed",
        "RunCancelled",
        "ActivityCompleted",
        "ActivityFailed",
        "ActivityOutcomeUnknown",
        "ActivityCancelled",
        "ModelUsageRecorded",
        "ApprovalDecided",
        "ApprovalExpired",
    }
)
# Tool pack by name, mirroring the static assembly in
# app.application.execution.agent_tool_catalog (_TOOL_ASSEMBLY): MCP tools are
# named ``mcp_<server>_<tool>`` (mcp_client.build_mcp_tool_name) and the A2A
# pack exposes exactly these two tools. Anything else is unresolvable here and
# left to the deriver (reported as ``native``).
_MCP_TOOL_PREFIX = "mcp_"
_A2A_TOOL_NAMES = frozenset({"get_remote_agent_cards", "call_remote_agent"})
_DISPATCH_FACT_SQL = text("""
SELECT d.call_identity, d.activity_id, d.created_at, c.body, s.fact, s.created_at AS settled_at,
 EXISTS(SELECT 1 FROM evaluation_budget_reservations r
   WHERE CAST(r.call_identity AS text)=d.call_identity AND r.scope_key=d.scope_key) AS reserved
FROM execution_model_dispatches d
JOIN execution_configurations c ON c.scope_key=d.scope_key AND c.id=d.configuration_id
JOIN execution_model_settlements s ON s.scope_key=d.scope_key AND s.call_identity=d.call_identity
WHERE d.call_identity=:identity AND d.run_id=:run
 AND d.owner_user_id IS NOT DISTINCT FROM :owner AND d.team_id IS NOT DISTINCT FROM :team
""")


def _without_credentials(value, *, surface: str):
    """P4-06 backstop: a credential that still reaches projection is redacted.

    Production already blocks or redacts credentials; the projector must never
    stall on one (a stuck projector halts every Run), so it writes the
    redacted value, counts the hit and continues.
    """
    redacted, kinds = redact_credentials(value)
    for kind in kinds:
        record_projection_credential_redaction(surface, kind)
    if kinds:
        logger.warning("projection redacted credential pattern(s) %s in %s", list(kinds), surface)
    return redacted


def _tool_pack(name: object) -> str | None:
    if not isinstance(name, str) or not name:
        return None
    if name.startswith(_MCP_TOOL_PREFIX):
        return "mcp"
    if name in _A2A_TOOL_NAMES:
        return "a2a"
    return None


class PostgresApprovalNotifier:
    """Persist an ``approval_waiting`` notification and publish a realtime hint.

    Since K4-2 this runs from the outbox dispatcher, not the projection
    transaction: the projector durably records each notice as an outbox row and
    the dispatcher redelivers through this notifier until it succeeds. The
    kernel's system authorization scope is reused so the cross-tenant insert
    into ``notifications`` passes row-level security.
    """

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        authorization: AuthorizationContext,
        publisher: object | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._authorization = authorization
        self._publisher = publisher

    @staticmethod
    def _build_notification(notice: ApprovalWaitingNotice, user_id: str) -> Notification:
        # Literal i18n_key values: the quality-baseline contract scans the AST
        # for constant i18n_key keywords to keep contracts/i18n-runtime-keys.json
        # in sync with the UI catalog.
        if notice.kind == "clarification_waiting":
            return Notification(
                user_id=user_id,
                type="clarification_waiting",
                message=f"任务等待你的选择：{notice.subject_label}",
                i18n_key="notifications.clarificationWaiting",
                i18n_params={"subject": notice.subject_label},
                session_id=notice.session_id,
                approval_id=str(notice.approval_id),
            )
        if notice.kind == "clarification_expired":
            return Notification(
                user_id=user_id,
                type="clarification_expired",
                message="澄清超时未选择，任务已取消"
                + (f"：{notice.subject_label}" if notice.subject_label else ""),
                i18n_key="notifications.clarificationExpired",
                i18n_params={"subject": notice.subject_label},
                session_id=notice.session_id,
                approval_id=str(notice.approval_id),
            )
        if notice.kind == "approval_expired_declined":
            return Notification(
                user_id=user_id,
                type="approval_expired_declined",
                message="审批超时未处理，已按拒绝处理"
                + (f"：{notice.subject_label}" if notice.subject_label else ""),
                i18n_key="notifications.approvalExpiredDeclined",
                i18n_params={"subject": notice.subject_label},
                session_id=notice.session_id,
                approval_id=str(notice.approval_id),
            )
        if notice.kind == "approval_expired_extended":
            return Notification(
                user_id=user_id,
                type="approval_expired_extended",
                message="审批超时未处理，已自动延长一次"
                + (f"：{notice.subject_label}" if notice.subject_label else ""),
                i18n_key="notifications.approvalExpiredExtended",
                i18n_params={"subject": notice.subject_label},
                session_id=notice.session_id,
                approval_id=str(notice.approval_id),
            )
        if notice.kind == "approval_expired":
            return Notification(
                user_id=user_id,
                type="approval_expired",
                message="审批超时未处理，Run 已取消"
                + (f"：{notice.subject_label}" if notice.subject_label else ""),
                i18n_key="notifications.approvalExpired",
                i18n_params={"subject": notice.subject_label},
                session_id=notice.session_id,
                approval_id=str(notice.approval_id),
            )
        return Notification(
            user_id=user_id,
            type="approval_waiting",
            message=f"审批等待处理：{notice.subject_label}",
            i18n_key="notifications.approvalWaiting",
            i18n_params={"subject": notice.subject_label},
            session_id=notice.session_id,
            approval_id=str(notice.approval_id),
        )

    async def approval_waiting(self, notice: ApprovalWaitingNotice) -> None:
        notifications: list[Notification] = []
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            recipients = (
                [notice.user_id]
                if notice.user_id
                else await self._team_reviewers(session, notice.team_id)
            )
            if not recipients:
                logger.warning("审批通知无可用接收人 run=%s team=%s", notice.run_id, notice.team_id)
                return
            repository = DBNotificationRepository(session)
            for user_id in recipients:
                notification = self._build_notification(notice, user_id)
                await repository.save(notification)
                notifications.append(notification)
            await session.commit()
        if self._publisher is not None:
            for notification in notifications:
                try:
                    await self._publisher.publish(
                        notification.user_id,
                        json.dumps(notification.model_dump(mode="json")),
                    )
                except (OSError, RuntimeError, ValueError) as exc:
                    logger.warning("审批通知 Redis 发布失败 user=%s: %s", notification.user_id, exc)

    async def approval_escalated(self, notice: ApprovalEscalationNotice) -> None:
        """In-app escalation to the level's audience of the Run's team.

        ``team_owner`` -> the team's OWNERs; ``approver_group`` -> members of
        the team's approver groups (kernel read since 0056), or the team's
        OWNER/ADMIN when it has no group members. A personal Run, or a team
        with nobody at that level, is logged and skipped: escalation never
        blocks the Run.
        The ``approval_escalated`` notice names the level and carries the
        approval id, so deciding the approval marks it read.
        """
        notifications: list[Notification] = []
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            # Delivery may run long after the timer fired: an approval decided
            # (or expired) meanwhile must not leave a stale unread ping.
            if not await self._pending(session, notice):
                return
            recipients = await self._escalation_recipients(session, notice)
            if not recipients:
                logger.warning(
                    "审批升级无可用接收人 run=%s level=%s team=%s",
                    notice.run_id,
                    notice.level,
                    notice.team_id,
                )
                return
            repository = DBNotificationRepository(session)
            for user_id in recipients:
                notification = self._escalation_notification(notice, user_id)
                await repository.save(notification)
                notifications.append(notification)
            await session.commit()
        if self._publisher is not None:
            for notification in notifications:
                try:
                    await self._publisher.publish(
                        notification.user_id,
                        json.dumps(notification.model_dump(mode="json")),
                    )
                except (OSError, RuntimeError, ValueError) as exc:
                    logger.warning("审批升级 Redis 发布失败 user=%s: %s", notification.user_id, exc)

    async def approval_pending(self, notice: ApprovalEscalationNotice) -> bool:
        """The same pending read the in-app path uses, for the webhook level."""
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            return await self._pending(session, notice)

    @staticmethod
    async def _pending(session: AsyncSession, notice: ApprovalEscalationNotice) -> bool:
        status = await session.scalar(
            select(ExecutionApprovalProjectionORM.status).where(
                ExecutionApprovalProjectionORM.approval_id == notice.approval_id,
                ExecutionApprovalProjectionORM.run_id == notice.run_id,
            )
        )
        if status != "pending":
            logger.info(
                "审批升级跳过：审批已不再待处理 approval=%s level=%s status=%s",
                notice.approval_id,
                notice.level,
                status,
            )
        return status == "pending"

    @staticmethod
    def _escalation_notification(notice: ApprovalEscalationNotice, user_id: str) -> Notification:
        # Literal i18n_key values (quality-baseline AST scan), one per level.
        if notice.level == "team_owner":
            return Notification(
                user_id=user_id,
                type="approval_escalated",
                message=f"审批临近超时，已升级给团队负责人：{notice.subject_label}",
                i18n_key="notifications.approvalEscalatedTeamOwner",
                i18n_params={"subject": notice.subject_label},
                session_id=notice.session_id,
                approval_id=str(notice.approval_id),
            )
        return Notification(
            user_id=user_id,
            type="approval_escalated",
            message=f"审批临近超时，已升级给审批组：{notice.subject_label}",
            i18n_key="notifications.approvalEscalatedApproverGroup",
            i18n_params={"subject": notice.subject_label},
            session_id=notice.session_id,
            approval_id=str(notice.approval_id),
        )

    @classmethod
    async def _escalation_recipients(
        cls, session: AsyncSession, notice: ApprovalEscalationNotice
    ) -> list[str]:
        if not notice.team_id:
            return []
        if notice.level == "approver_group":
            members = await session.execute(
                select(ApproverGroupMemberORM.user_id)
                .join(ApproverGroupORM, ApproverGroupORM.id == ApproverGroupMemberORM.group_id)
                .where(ApproverGroupORM.team_id == notice.team_id)
                .order_by(ApproverGroupMemberORM.user_id)
            )
            found = list(dict.fromkeys(members.scalars().all()))
            if found:
                return found
            roles: tuple[str, ...] = ("owner", "admin")
        elif notice.level == "team_owner":
            roles = ("owner",)
        else:
            return []
        rows = await session.execute(
            select(TeamMemberORM.user_id)
            .where(TeamMemberORM.team_id == notice.team_id, TeamMemberORM.role.in_(roles))
            .order_by(TeamMemberORM.user_id)
        )
        return list(rows.scalars().all())

    @staticmethod
    async def _team_reviewers(session: AsyncSession, team_id: str | None) -> list[str]:
        """Reviewers for a purely team-owned approval: owners/admins, else everyone."""
        if not team_id:
            return []
        rows = (
            await session.execute(
                select(TeamMemberORM.user_id, TeamMemberORM.role).where(
                    TeamMemberORM.team_id == team_id
                )
            )
        ).all()
        privileged = [user_id for user_id, role in rows if role in ("owner", "admin")]
        return privileged or [user_id for user_id, _role in rows]


@dataclass
class _RunTracker:
    """In-memory fold of one Run's projection across a projection batch (P2-17).

    The batch evolves the Run state event by event but writes the run
    projection row (and its derived session / resource-build rows) only once,
    after the Run's last event in the batch — collapsing O(events) round trips
    into O(runs). The previous row is read and hash-verified exactly once.
    """

    state: RunState
    created_at: datetime
    last_event: StoredEvent
    # Trace root (phase 5), resolved once per batch on the first span.
    root_run_id: UUID | None = None


@dataclass
class _MetricsPass:
    """Live-pass metric observations, emitted only after the pass commits.

    A rebuild replays history and a rolled-back pass is retried, so counting
    during the transaction would double-count; the live pass flushes once.
    """

    rounds: list[int] = field(default_factory=list)
    decisions: list[tuple[str, str]] = field(default_factory=list)
    # Phase-4 governance (P4-10): frozen policy tiers, escalation levels and
    # POLICY_DRIFT failures, counted once per committed live pass.
    policy_tiers: list[str] = field(default_factory=list)
    escalations: list[str] = field(default_factory=list)
    drifts: int = 0

    def observe(self, event: StoredEvent) -> None:
        payload = event.public_payload
        if event.event_type == "RoundBatchDeclared":
            order = payload.get("call_order")
            if isinstance(order, list) and order:
                self.rounds.append(len(order))
        elif event.event_type == "ApprovalDecided":
            # Policy tier is not yet carried by the event (phase 4): unknown.
            self.decisions.append((str(payload["decision"]), str(payload.get("tier") or "unknown")))
        elif event.event_type == "PolicyEvaluated":
            self.policy_tiers.append(str(payload.get("tier") or "unknown"))
        elif event.event_type == "ApprovalEscalated":
            self.escalations.append(str(payload.get("level") or "unknown"))
        elif event.event_type == "ActivityFailed" and payload.get("failure_code") == "POLICY_DRIFT":
            self.drifts += 1

    def flush(self) -> None:
        for count in self.rounds:
            observe_round_parallelism(count)
        for decision, tier in self.decisions:
            record_policy_decision(decision, tier)
        for tier in self.policy_tiers:
            record_policy_evaluated(tier)
        for level in self.escalations:
            record_approval_escalation(level)
        for _ in range(self.drifts):
            record_policy_drift()


@dataclass(frozen=True)
class _SpanPass:
    """How one projector pass exports GenAI spans: scope resource and force flag."""

    scope_key: str
    force: bool


def decision_due_at(state: RunState, occurred_at: datetime) -> datetime | None:
    """When the decision planner must next look at this Run.

    Armed after every event that leaves the Run QUEUED or RUNNING — including
    RUNNING with active Activities, because round-batch planners keep
    dispatching a round's calls while others are in flight (planners that have
    nothing to do return idle and the row is disarmed). WAITING never arms it:
    approvals resume via DecideApproval/ExpireApproval commands and retry-waits
    are driven by the durable retry timer (K2-4), both of which produce new
    events that re-arm the row here.
    """
    return occurred_at if state.status in {RunStatus.QUEUED, RunStatus.RUNNING} else None


class PostgresFormalProjector:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        authorization: AuthorizationContext,
        span_exporter: GenAISpanExporter | None = None,
        span_deriver: GenAISpanDeriver | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._authorization = authorization
        self._aggregate = RunAggregate()
        # GenAI spans are derived observation: never part of the projection's
        # correctness, never able to fail or roll back a pass.
        self._span_exporter = span_exporter
        self._span_deriver = span_deriver or GenAISpanDeriver()

    async def run_once(
        self,
        owner_scope: OwnerScope,
        *,
        limit: int,
        through_position: int | None = None,
        notify: bool = True,
        reexport_spans: bool | None = None,
        cascade_after: int | None = None,
    ) -> FormalProjectorResult:
        """Project one batch of the scope's events.

        ``cascade_after`` is only set by :meth:`rebuild`: delegation cascade
        rows (P3-07) of events past that position (the checkpoint before the
        rebuild) were never written by a live pass, so the replay writes them
        (idempotent by dedupe key); earlier ones are not re-sent.

        ``reexport_spans`` is only set by :meth:`rebuild`: ``None`` (a live
        pass) exports newly closed GenAI spans, ``False`` replays history
        without exporting, ``True`` re-exports bypassing the exporter dedupe.
        """
        if limit <= 0:
            raise ValueError("limit must be positive")
        key, owner_user_id, team_id = self._scope_parts(owner_scope)
        notices: list[tuple[ApprovalWaitingNotice | ApprovalEscalationNotice, int]] = []
        # Parent -> child cascades of delegated Runs (P3-07): outbox rows.
        cascades: list[tuple[str, dict, int]] = []
        span_pass = (
            _SpanPass(scope_key=key, force=bool(reexport_spans))
            if self._span_exporter is not None and reexport_spans is not False
            else None
        )
        metrics_pass = _MetricsPass() if notify and reexport_spans is None else None
        async with self._session_factory() as session:
            try:
                await configure_session_authorization(session, self._authorization)
                # P2-18: never queue behind another worker's in-flight pass on
                # the same scope — yield this round and let the caller move on.
                if not await self._try_lock(session, key):
                    return FormalProjectorResult(processed=0, last_position=0, busy=True)
                checkpoint, checkpoint_busy = await self._checkpoint(session, key)
                if checkpoint_busy:
                    return FormalProjectorResult(processed=0, last_position=0, busy=True)
                last_position = checkpoint.last_position if checkpoint else 0
                events = await PostgresEventStore(
                    session,
                    event_registries={"run": self._aggregate.event_registry},
                ).read_scope(
                    after_position=last_position,
                    limit=limit,
                    owner_user_id=owner_user_id,
                    team_id=team_id,
                    through_position=through_position,
                )
                trackers: dict[str, _RunTracker] = {}
                for event in events:
                    await self._project_event(
                        session, event, notices, trackers, span_pass, cascades=cascades
                    )
                    if metrics_pass is not None and event.stream_type == "run":
                        metrics_pass.observe(event)
                    last_position = event.position
                for tracker in trackers.values():
                    await self._flush_run(session, tracker)
                # Approval notices are persisted as outbox rows inside the
                # projection transaction (K4-2): a crash after commit can no
                # longer lose a reviewer ping, and the dedupe_key unique
                # constraint keeps replays from duplicating one. A rebuild
                # (notify=False) replays history and must not re-notify.
                if notify:
                    for notice, event_position in notices:
                        if isinstance(notice, ApprovalEscalationNotice):
                            await self._write_escalation_outbox(session, notice, event_position)
                        else:
                            await self._write_notice_outbox(session, notice, event_position)
                if notify or cascade_after is not None:
                    for dedupe_key, payload, event_position in cascades:
                        if notify or event_position > cascade_after:
                            await self._write_cascade_outbox(
                                session, dedupe_key, payload, event_position
                            )
                self._write_checkpoint(
                    session,
                    checkpoint=checkpoint,
                    key=key,
                    owner_user_id=owner_user_id,
                    team_id=team_id,
                    last_position=last_position,
                )
                await session.commit()
            except (OSError, RuntimeError, ValueError, SQLAlchemyError):
                await session.rollback()
                raise
        if metrics_pass is not None:
            metrics_pass.flush()
        if span_pass is not None and events:
            # Once per pass, after the commit and off the event loop: delivery
            # latency of the collector never holds the projection transaction.
            await asyncio.to_thread(self._span_exporter.flush)
        return FormalProjectorResult(
            processed=len(events),
            last_position=last_position,
        )

    async def rebuild_views(self, owner_scope: OwnerScope, *, target_algorithm_version: int = 1):
        """Rebuild only disposable workbench views; operational recovery is separate."""
        from app.infrastructure.execution.postgres_execution_view import PostgresExecutionView

        return await PostgresExecutionView(
            session_factory=self._session_factory, authorization=self._authorization
        ).rebuild_scope_shadow(owner_scope, target_algorithm_version)

    async def rebuild(
        self,
        owner_scope: OwnerScope,
        *,
        through_position: int | None = None,
        batch_size: int = 1000,
        reexport_spans: bool = False,
    ) -> FormalProjectorResult:
        """Tear the scope's projection down and replay it.

        Replayed spans already reached the collector when first projected, so a
        rebuild exports none unless ``reexport_spans`` (then deliberately
        bypassing the exporter dedupe).
        """
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        key, owner_user_id, team_id = self._scope_parts(owner_scope)
        async with self._session_factory() as session:
            try:
                await configure_session_authorization(session, self._authorization)
                # The destructive delete phase must run: block on the scope
                # lock instead of yielding (the kernel's regular passes are
                # short, and a rebuilding scope is excluded from discovery).
                await self._lock(session, key)
                # Cascades of events the live projector had not reached yet
                # are still owed (P3-07): written during the replay below.
                cascade_after = (
                    await session.scalar(
                        select(ExecutionProjectorCheckpointORM.last_position).where(
                            ExecutionProjectorCheckpointORM.projector_name == _CHECKPOINT_NAME,
                            ExecutionProjectorCheckpointORM.owner_scope_key == key,
                        )
                    )
                    or 0
                )
                target = through_position
                if target is None:
                    target = await PostgresEventStore(session).latest_scope_position(
                        owner_user_id=owner_user_id,
                        team_id=team_id,
                    )
                await self._delete_scope(
                    session,
                    key=key,
                    owner_user_id=owner_user_id,
                    team_id=team_id,
                )
                await session.commit()
            except (OSError, RuntimeError, ValueError, SQLAlchemyError):
                await session.rollback()
                raise

        processed = 0
        last_position = 0
        while True:
            batch = await self.run_once(
                owner_scope,
                limit=batch_size,
                through_position=target,
                notify=False,
                reexport_spans=reexport_spans,
                cascade_after=cascade_after,
            )
            if batch.busy:
                await asyncio.sleep(0.1)
                continue
            processed += batch.processed
            last_position = batch.last_position
            if batch.processed == 0:
                break
        return FormalProjectorResult(
            processed=processed,
            last_position=last_position,
        )

    async def _project_event(
        self,
        session: AsyncSession,
        event: StoredEvent,
        notices: list[tuple[ApprovalWaitingNotice | ApprovalEscalationNotice, int]],
        trackers: dict[str, _RunTracker],
        span_pass: _SpanPass | None = None,
        *,
        cascades: list[tuple[str, dict, int]] | None = None,
    ) -> None:
        run_state: RunState | None = None
        approval_kind: str | None = None
        tracker: _RunTracker | None = None
        if event.stream_type == "run":
            tracker = await self._track_run(session, event, trackers)
            run_state = tracker.state
            from app.infrastructure.execution.postgres_view_observations import observe_formal

            await observe_formal(session, event, run_state)
            await self._project_activity(session, event, run_state)
            await project_tool_exposure(session, event, run_state.run_id)
            await project_delegation(
                session,
                event,
                run_state,
                root_run_id=lambda: self._tracked_root(session, tracker, trackers),
            )
            if cascades is not None:
                cascades.extend(
                    (dedupe_key, payload, event.position)
                    for dedupe_key, payload in cascade_outbox_rows(run_state, event)
                )
            lineage = (
                await self._approval_lineage(session, tracker, trackers)
                if event.event_type in {"ApprovalRequested", "ApprovalBatchRequested"}
                else None
            )
            await self._project_approval(session, event, run_state, lineage=lineage)
            await self._project_product_lifecycle(session, event, run_state)
            await self._project_resource_build_failure(session, event, run_state)
            approval_kind = await self._approval_kind(session, event)
            notices.extend(
                [
                    (await self._with_subject(session, notice, run_state), event.position)
                    for notice in self._collect_approval_notice(event, run_state, approval_kind)
                ]
            )
            if event.event_type == "ApprovalEscalated":
                notices.append(
                    (await self._escalation_notice(session, event, run_state), event.position)
                )
        await self._project_public_event(session, event, run_state, approval_kind)
        if span_pass is not None and tracker is not None and event.event_type in _SPAN_EVENTS:
            await self._export_spans(session, event, tracker, trackers, span_pass)

    async def _export_spans(
        self,
        session: AsyncSession,
        event: StoredEvent,
        tracker: _RunTracker,
        trackers: dict[str, _RunTracker],
        span_pass: _SpanPass,
    ) -> None:
        """Derive and queue the spans this event closes; failures only count.

        The fact reads run in a savepoint so a failing lookup cannot poison the
        projection transaction. Spans are queued before the pass commits: a
        crash before commit re-derives identical span IDs on replay (deduped by
        the exporter), whereas exporting after commit could lose them.
        """
        exporter = self._span_exporter
        assert exporter is not None
        try:
            async with session.begin_nested():
                dispatch = await self._dispatch_fact(session, event, tracker.state)
                spans = await self._derive_spans(
                    session, event, tracker, dispatch=dispatch, trackers=trackers
                )
        except Exception as exc:  # noqa: BLE001 - observation must never fail projection
            logger.warning(
                "GenAI span derivation failed event=%s type=%s: %s",
                event.event_id,
                event.event_type,
                exc,
            )
            exporter.record_failure(f"derive {type(exc).__name__}: {exc}")
            return
        if spans:
            exporter.export(spans, force=span_pass.force, scope_key=span_pass.scope_key)

    async def _derive_spans(
        self,
        session: AsyncSession,
        event: StoredEvent,
        tracker: _RunTracker,
        *,
        dispatch: DispatchFact | None,
        trackers: dict[str, _RunTracker],
    ) -> list[DerivedSpan]:
        state = tracker.state
        if tracker.root_run_id is None:
            tracker.root_run_id = await self._root_run_id(session, state, trackers)
        payload = event.public_payload
        started_at: datetime | None = None
        approval_requested_at: datetime | None = None
        parent_activity_id: UUID | None = None
        parent_state: RunState | None = None
        invocation_id: UUID | None = None
        tool_pack: str | None = None
        if event.event_type in {"RunCompleted", "RunFailed", "RunCancelled"}:
            started_at = tracker.created_at
            if state.parent_run_id is not None:
                parent_state = await self._run_state(session, state.parent_run_id, trackers)
                parent_activity_id = await self._delegating_activity(session, state.parent_run_id)
        elif event.event_type.startswith("Activity"):
            row = (
                await session.execute(
                    select(
                        ExecutionActivityProjectionORM.started_at,
                        ExecutionActivityProjectionORM.invocation_id,
                    ).where(
                        ExecutionActivityProjectionORM.activity_id
                        == UUID(str(payload["activity_id"]))
                    )
                )
            ).one_or_none()
            if row is not None:
                started_at, invocation_id = row.started_at, row.invocation_id
            public_data = payload.get("public_data")
            if isinstance(public_data, dict):
                tool_pack = _tool_pack(public_data.get("name"))
        elif event.event_type in {"ApprovalDecided", "ApprovalExpired"}:
            approval_requested_at = await session.scalar(
                select(ExecutionApprovalProjectionORM.requested_at).where(
                    ExecutionApprovalProjectionORM.approval_id == UUID(str(payload["approval_id"]))
                )
            )
        return self._span_deriver.derive(
            event,
            state,
            root_run_id=tracker.root_run_id,
            activity_started_at=started_at,
            approval_requested_at=approval_requested_at,
            dispatch=dispatch,
            parent_activity_id=parent_activity_id,
            invocation_id=invocation_id,
            tool_pack=tool_pack,
            parent_state=parent_state,
        )

    async def _root_run_id(
        self,
        session: AsyncSession,
        state: RunState,
        trackers: dict[str, _RunTracker] | None = None,
    ) -> UUID:
        """Follow ``parent_run_id`` up to the trace root (at most 16 hops).

        Parents projected earlier in this batch are read from their tracker:
        their projection row is only written when the batch flushes.
        """
        trackers = trackers or {}

        async def parent_of(run_id: UUID) -> UUID | None:
            tracked = trackers.get(str(run_id))
            if tracked is not None:
                return tracked.state.parent_run_id
            return await projected_parent(session, run_id)

        def known_root(run_id: UUID) -> UUID | None:
            tracked = trackers.get(str(run_id))
            return tracked.root_run_id if tracked is not None else None

        return await follow_parent_chain(
            state.run_id, state.parent_run_id, parent_of=parent_of, known_root=known_root
        )

    async def _run_state(
        self,
        session: AsyncSession,
        run_id: UUID,
        trackers: dict[str, _RunTracker],
    ) -> RunState | None:
        tracked = trackers.get(str(run_id))
        if tracked is not None:
            return tracked.state
        raw = await session.scalar(
            select(ExecutionRunProjectionORM.state).where(
                ExecutionRunProjectionORM.run_id == run_id
            )
        )
        return RunState.model_validate(raw) if raw is not None else None

    @staticmethod
    async def _delegating_activity(session: AsyncSession, parent_run_id: UUID) -> UUID | None:
        """The parent's latest ``child_run.start`` activity.

        Child admission is idempotent per parent Run (``child:{parent}``), so a
        parent holds at most one live delegation; neither the child's events
        nor its state name the delegating activity.
        """
        return await session.scalar(
            select(ExecutionActivityProjectionORM.activity_id)
            .where(
                ExecutionActivityProjectionORM.run_id == parent_run_id,
                ExecutionActivityProjectionORM.activity_type == activity_types.CHILD_RUN_START,
            )
            .order_by(ExecutionActivityProjectionORM.created_at.desc())
            .limit(1)
        )

    @staticmethod
    async def _dispatch_fact(
        session: AsyncSession,
        event: StoredEvent,
        state: RunState,
    ) -> DispatchFact | None:
        """Assemble one settled physical model call from the usage ledger."""
        if event.event_type != "ModelUsageRecorded":
            return None
        if event.internal_payload.get("phase") != "settlement":
            return None
        row = (
            (
                await session.execute(
                    _DISPATCH_FACT_SQL,
                    {
                        "identity": str(event.internal_payload["call_identity"]),
                        "run": UUID(event.stream_id),
                        "owner": event.owner_user_id,
                        "team": event.team_id,
                    },
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        body = row["body"] if isinstance(row["body"], dict) else {}
        fact = row["fact"] if isinstance(row["fact"], dict) else {}
        manifest = body.get("context_manifest")
        activity_type = next(
            (kind for item, kind, _ in state.requested_activities if item == row["activity_id"]),
            activity_types.MODEL_CALL,
        )
        ttft = fact.get("ttft_ms")
        return DispatchFact(
            call_identity=str(row["call_identity"]),
            activity_id=row["activity_id"],
            activity_type=activity_type,
            provider=str(body.get("provider") or "unknown"),
            request_model=str(
                body.get("requested_model") or body.get("configured_model") or "unknown"
            ),
            response_model=fact.get("model_revision")
            if isinstance(fact.get("model_revision"), str)
            else None,
            usage=fact.get("usage") if isinstance(fact.get("usage"), dict) else {},
            finish_reasons=[str(item) for item in fact.get("finish_reasons") or []],
            manifest_digest=manifest.get("digest") if isinstance(manifest, dict) else None,
            reserved=bool(row["reserved"]),
            ttft_ms=ttft if type(ttft) is int and ttft >= 0 else None,
            created_at=row["created_at"],
            settled_at=row["settled_at"],
            # The ordinal is not recorded with the dispatch yet; unknown stays absent.
            compaction_ordinal=None,
        )

    async def _approval_kind(
        self,
        session: AsyncSession,
        event: StoredEvent,
    ) -> str | None:
        """The approval's kind, for shaping decided/expired public events.

        Requested events carry it in the payload; decided/expired events only
        carry the approval_id, so the kind comes from the approval projection
        row written when the request was projected (same scope, earlier
        position — always present by the time its settlement is processed).
        """
        if event.event_type == "ApprovalRequested":
            return str(event.public_payload.get("approval_kind") or "tool_effect")
        if event.event_type not in ("ApprovalDecided", "ApprovalExpired", "ApprovalExtended"):
            return None
        record = await session.get(
            ExecutionApprovalProjectionORM,
            UUID(str(event.public_payload["approval_id"])),
        )
        return record.approval_kind if record is not None else "tool_effect"

    async def _track_run(
        self,
        session: AsyncSession,
        event: StoredEvent,
        trackers: dict[str, _RunTracker],
    ) -> _RunTracker:
        tracker = trackers.get(event.stream_id)
        if tracker is None:
            run_id = UUID(event.stream_id)
            existing = await session.get(ExecutionRunProjectionORM, run_id)
            if existing is None:
                previous = self._aggregate.initial_state(event.stream_id)
                created_at = event.occurred_at
            else:
                previous = RunState.model_validate(existing.state)
                if canonical_state_hash(existing.state) != existing.state_hash:
                    record_replay_failure("projection_hash_mismatch")
                    raise ValueError("execution_run_projection state hash mismatch")
                created_at = existing.created_at
            tracker = _RunTracker(state=previous, created_at=created_at, last_event=event)
            trackers[event.stream_id] = tracker
        tracker.state = self._aggregate.evolve(tracker.state, event)
        tracker.last_event = event
        return tracker

    async def _write_notice_outbox(
        self,
        session: AsyncSession,
        notice: ApprovalWaitingNotice,
        event_position: int,
    ) -> None:
        scope = f"user:{notice.user_id}" if notice.user_id else f"team:{notice.team_id}"
        dedupe_key = (
            f"{APPROVAL_NOTICE_DESTINATION}:"
            f"{uuid5(NAMESPACE_URL, f'opencitadel:{notice.approval_id}:{notice.kind}:{scope}')}"
        )
        await session.execute(
            pg_insert(ExecutionOutboxORM)
            .values(
                outbox_id=uuid4(),
                event_position=event_position,
                destination=APPROVAL_NOTICE_DESTINATION,
                dedupe_key=dedupe_key,
                payload={
                    "user_id": notice.user_id,
                    "approval_id": str(notice.approval_id),
                    "run_id": str(notice.run_id),
                    "session_id": notice.session_id,
                    "subject_label": notice.subject_label,
                    "team_id": notice.team_id,
                    "kind": notice.kind,
                },
                owner_user_id=notice.user_id,
                team_id=notice.team_id if notice.user_id is None else None,
            )
            .on_conflict_do_nothing(index_elements=["dedupe_key"])
        )

    @staticmethod
    async def _with_subject(
        session: AsyncSession, notice: ApprovalWaitingNotice, run_state: RunState
    ) -> ApprovalWaitingNotice:
        """Expired/extended events carry only the approval id: the subject
        label comes from the approval projection row of the request."""
        if notice.subject_label:
            return notice
        label = await session.scalar(
            select(ExecutionApprovalProjectionORM.subject_label).where(
                ExecutionApprovalProjectionORM.approval_id == notice.approval_id,
                ExecutionApprovalProjectionORM.run_id == run_state.run_id,
            )
        )
        return replace(notice, subject_label=str(label)) if label else notice

    @staticmethod
    async def _escalation_notice(
        session: AsyncSession, event: StoredEvent, run_state: RunState
    ) -> ApprovalEscalationNotice:
        payload = event.public_payload
        approval_id = UUID(str(payload["approval_id"]))
        level = str(payload["level"])
        # The webhook URL is read from the Run's frozen governance only here,
        # into the outbox row; it never enters an event, log or notification.
        snapshot = run_state.policy_snapshot
        webhook_url = (
            snapshot.common.governance.escalation.webhook_url
            if level == "webhook" and snapshot is not None
            else None
        )
        subject_label = await session.scalar(
            select(ExecutionApprovalProjectionORM.subject_label).where(
                ExecutionApprovalProjectionORM.approval_id == approval_id,
                ExecutionApprovalProjectionORM.run_id == run_state.run_id,
            )
        )
        return ApprovalEscalationNotice(
            approval_id=approval_id,
            run_id=run_state.run_id,
            level=level,
            tier=payload.get("tier"),
            batch_id=UUID(str(payload["batch_id"])) if payload.get("batch_id") else None,
            team_id=event.team_id,
            owner_user_id=event.owner_user_id,
            session_id=run_state.source_entity_id
            if run_state.source_entity_type == "session"
            else None,
            subject_label=str(subject_label or ""),
            webhook_url=webhook_url,
        )

    async def _write_escalation_outbox(
        self,
        session: AsyncSession,
        notice: ApprovalEscalationNotice,
        event_position: int,
    ) -> None:
        # Idempotency key = approval id + level: at most one delivery row per
        # escalation step, whatever replays or duplicate projections happen.
        dedupe_key = (
            f"{APPROVAL_ESCALATION_DESTINATION}:"
            f"{uuid5(NAMESPACE_URL, f'opencitadel:{notice.approval_id}:escalation:{notice.level}')}"
        )
        await session.execute(
            pg_insert(ExecutionOutboxORM)
            .values(
                outbox_id=uuid4(),
                event_position=event_position,
                destination=APPROVAL_ESCALATION_DESTINATION,
                dedupe_key=dedupe_key,
                payload={
                    "approval_id": str(notice.approval_id),
                    "run_id": str(notice.run_id),
                    "level": notice.level,
                    "tier": notice.tier,
                    "batch_id": str(notice.batch_id) if notice.batch_id else None,
                    "team_id": notice.team_id,
                    "owner_user_id": notice.owner_user_id,
                    "session_id": notice.session_id,
                    "subject_label": notice.subject_label,
                    "webhook_url": notice.webhook_url,
                },
                owner_user_id=notice.owner_user_id,
                team_id=notice.team_id if notice.owner_user_id is None else None,
            )
            .on_conflict_do_nothing(index_elements=["dedupe_key"])
        )

    @staticmethod
    def _collect_approval_notice(
        event: StoredEvent,
        run_state: RunState,
        approval_kind: str | None,
    ) -> tuple[ApprovalWaitingNotice, ...]:
        if event.event_type not in (
            "ApprovalRequested",
            "ApprovalBatchRequested",
            "ApprovalExpired",
            "ApprovalExtended",
        ):
            return ()
        # Personal-scope runs notify their owner (the initiating user). A purely
        # team-owned Run (owner_user_id is None) carries the team id instead so
        # the notifier can fan out to the team's reviewers — otherwise team
        # approvals sit silent until they expire.
        user_id = event.owner_user_id
        if not user_id and not event.team_id:
            return ()
        payload = event.public_payload
        session_id = (
            run_state.source_entity_id if run_state.source_entity_type == "session" else None
        )

        def notice(item: dict, item_kind: str | None) -> ApprovalWaitingNotice:
            # Clarifications are conversation interactions, not governance
            # approvals: they get their own notification wording and never look
            # like a pending review (澄清不是审批).
            clarification = item_kind == "clarification"
            if event.event_type == "ApprovalExtended":
                kind = "approval_expired_extended"
            elif event.event_type == "ApprovalExpired":
                # The Run goes on when on_expire declines the call: never say
                # it was cancelled (same rule the aggregate applied).
                kind = (
                    "approval_expired_declined"
                    if expiry_declines(run_state, item_kind)
                    else "clarification_expired"
                    if clarification
                    else "approval_expired"
                )
            else:
                kind = "clarification_waiting" if clarification else "approval_waiting"
            subject = str(item.get("subject_label") or "")
            if clarification and event.event_type == "ApprovalRequested":
                # For the clarification card the meaningful subject is the question.
                subject = _without_credentials(
                    str(item.get("risk_summary") or subject), surface="approval_notice"
                )[:128]
            return ApprovalWaitingNotice(
                user_id=user_id,
                approval_id=UUID(str(item["approval_id"])),
                run_id=run_state.run_id,
                session_id=session_id,
                subject_label=subject,
                team_id=None if user_id else event.team_id,
                kind=kind,
            )

        if event.event_type == "ApprovalBatchRequested":
            # One waiting notice per subject, same recipients as a single
            # approval. Batch expiry needs none of its own: each item's
            # ApprovalExpired already carries its expired notice.
            return tuple(
                notice(item, str(item.get("approval_kind") or "tool_effect"))
                for item in payload["subjects"]
            )
        return (notice(payload, approval_kind),)

    async def _terminal_time(self, session, state, event):
        if state.status not in {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}:
            return None
        if state.terminal_event_id == event.event_id:
            return event.occurred_at
        # Metadata facts may follow termination. Preserve the timestamp of the
        # exact persisted terminal fact, including same-batch replay/rebuild.
        occurred_at = await session.scalar(
            select(ExecutionEventORM.occurred_at).where(
                ExecutionEventORM.event_id == state.terminal_event_id,
                ExecutionEventORM.stream_type == "run",
                ExecutionEventORM.stream_id == str(state.run_id),
                ExecutionEventORM.owner_user_id.is_not_distinct_from(event.owner_user_id),
                ExecutionEventORM.team_id.is_not_distinct_from(event.team_id),
            )
        )
        if occurred_at is None:
            raise ValueError("terminal event authority unavailable")
        return occurred_at

    async def _flush_run(
        self,
        session: AsyncSession,
        tracker: _RunTracker,
    ) -> None:
        """UPSERT one Run's projection row from its batch-final state (P2-17).

        All intermediate states within the batch share this transaction and
        were never visible outside it, so persisting only the final fold is
        observably identical to the previous per-event UPSERTs.
        """
        state = tracker.state
        event = tracker.last_event
        created_at = tracker.created_at
        if state.family is None:
            raise ValueError("Run projection cannot persist an uncreated Run")
        policy_snapshot = validated_run_policy_snapshot(state)
        state_json = state.model_dump(mode="json")
        values = {
            "run_id": state.run_id,
            "family": state.family.value,
            "definition_digest": state.definition_pin.manifest_digest
            if state.definition_pin
            else None,
            "source_entity_type": state.source_entity_type,
            "source_entity_id": state.source_entity_id,
            "execution_policy_revision_id": policy_snapshot.execution_revision_id,
            "execution_policy_digest": policy_snapshot.execution_policy_digest,
            "status": state.status.value,
            "terminal": state.status
            in {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED},
            # Decision-readiness columns (D4): load_ready filters on these in
            # SQL; see ``decision_due_at`` for the arming rule.
            "wait_reason": state.wait_reason,
            "active_activity_count": len(state.active_activity_ids),
            "pending_approval_count": len(state.pending_approvals),
            "decision_due_at": decision_due_at(state, event.occurred_at),
            "parent_run_id": state.parent_run_id,
            "correlation_id": state.correlation_id,
            "owner_user_id": event.owner_user_id,
            "team_id": event.team_id,
            "stream_version": state.stream_version,
            "last_event_position": event.position,
            "state": state_json,
            "state_hash": canonical_state_hash(state),
            "last_event_hash": event.event_hash,
            "created_at": created_at,
            "updated_at": event.occurred_at,
            "terminal_at": await self._terminal_time(session, state, event),
        }
        await session.execute(
            pg_insert(ExecutionRunProjectionORM)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["run_id"],
                set_={key: value for key, value in values.items() if key != "run_id"},
            )
        )
        if state.source_entity_type == "session" and state.source_entity_id:
            session_status = {
                RunStatus.NEW: "pending",
                RunStatus.QUEUED: "pending",
                RunStatus.RUNNING: "running",
                RunStatus.WAITING: "waiting",
                RunStatus.COMPLETED: "completed",
                RunStatus.FAILED: "failed",
                RunStatus.CANCELLED: "cancelled",
            }[state.status]
            scope_filter = (
                SessionModel.owner_user_id == event.owner_user_id
                if event.owner_user_id is not None
                else SessionModel.team_id == event.team_id
            )
            session_values: dict[str, object] = {
                "status": session_status,
                # Optimistic monotonic guard: never let a replayed/out-of-order
                # older event regress the session's execution status. Paired with
                # the WHERE last_event_position guard below.
                "last_event_position": event.position,
            }
            if state.status in {
                RunStatus.COMPLETED,
                RunStatus.FAILED,
                RunStatus.CANCELLED,
            }:
                session_values.update(
                    active_execution_run_id=None,
                    active_execution_request_id=None,
                )
            else:
                session_values["active_execution_run_id"] = state.run_id
            await session.execute(
                update(SessionModel)
                .where(
                    SessionModel.id == state.source_entity_id,
                    scope_filter,
                    or_(
                        SessionModel.active_execution_run_id.is_(None),
                        SessionModel.active_execution_run_id == state.run_id,
                    ),
                    or_(
                        SessionModel.last_event_position.is_(None),
                        SessionModel.last_event_position < event.position,
                    ),
                )
                .values(**session_values)
            )
        await self._flush_resource_build(session, event, state)

    async def _project_product_lifecycle(
        self,
        session: AsyncSession,
        event: StoredEvent,
        state: RunState,
    ) -> None:
        if event.event_type not in {"RunFailed", "RunCancelled"}:
            return
        pack_scope = select(PatrolPackModel.id)
        if event.owner_user_id is not None:
            pack_scope = pack_scope.where(
                PatrolPackModel.owner_user_id == event.owner_user_id,
                PatrolPackModel.team_id.is_(None),
            )
        elif event.team_id is not None:
            pack_scope = pack_scope.where(
                PatrolPackModel.team_id == event.team_id,
            )
        else:
            raise ValueError("product projection requires an owner scope")

        failure_code = str(
            event.public_payload.get("failure_code")
            or event.public_payload.get("reason")
            or "EXECUTION_TERMINATED"
        )
        if (
            state.family == RunFamily.PATROL
            and state.source_entity_type == "patrol_pack_validation"
            and state.source_entity_id
        ):
            await session.execute(
                update(PatrolPackModel)
                .where(
                    PatrolPackModel.id == state.source_entity_id,
                    PatrolPackModel.id.in_(pack_scope),
                    PatrolPackModel.status == "validating",
                    PatrolPackModel.validation_run_id == str(state.run_id),
                    or_(
                        PatrolPackModel.last_event_position.is_(None),
                        PatrolPackModel.last_event_position < event.position,
                    ),
                )
                .values(
                    status="invalid",
                    last_validated_at=event.occurred_at,
                    last_validated_version=None,
                    validation_run_id=None,
                    validation_summary={
                        "ok": False,
                        "errors": [f"Validation Run terminated: {failure_code}"],
                        "validation_run_id": str(state.run_id),
                        "failure_code": failure_code,
                        "capability_hash": None,
                        "enabled_tools": [],
                        "dry_run": {},
                    },
                    last_event_position=event.position,
                    updated_at=event.occurred_at,
                )
            )
            return
        if (
            state.family == RunFamily.PATROL
            and state.source_entity_type == "patrol_run"
            and state.source_entity_id
        ):
            product_status = "cancelled" if event.event_type == "RunCancelled" else "failed"
            await session.execute(
                update(PatrolRunModel)
                .where(
                    PatrolRunModel.id == state.source_entity_id,
                    PatrolRunModel.pack_id.in_(pack_scope),
                    PatrolRunModel.status.in_(("queued", "running")),
                    or_(
                        PatrolRunModel.last_event_position.is_(None),
                        PatrolRunModel.last_event_position < event.position,
                    ),
                )
                .values(
                    status=product_status,
                    finished_at=event.occurred_at,
                    summary={
                        "error_code": failure_code,
                        "error_message": (
                            "Formal execution terminated before Patrol result finalization"
                        ),
                    },
                    last_event_position=event.position,
                    updated_at=event.occurred_at,
                )
            )
            return

        if state.family != RunFamily.REMEDIATION:
            return
        remediation_id = state.semantic_payload.get("remediation_id")
        if not isinstance(remediation_id, str) or not remediation_id:
            raise ValueError("Remediation Run is missing remediation_id")
        owned_patrol_runs = select(PatrolRunModel.id).where(PatrolRunModel.pack_id.in_(pack_scope))
        product_status = case(
            (
                PatrolRemediationModel.status == "proposed",
                "cancelled",
            ),
            else_="failed",
        )
        await session.execute(
            update(PatrolRemediationModel)
            .where(
                PatrolRemediationModel.id == remediation_id,
                PatrolRemediationModel.run_id.in_(owned_patrol_runs),
                PatrolRemediationModel.status.in_(("proposed", "executing")),
                or_(
                    PatrolRemediationModel.last_event_position.is_(None),
                    PatrolRemediationModel.last_event_position < event.position,
                ),
            )
            .values(
                status=product_status,
                error_code=failure_code,
                error_message=(
                    # A declined approval ends the Run before the remediation
                    # Activity exists: nothing was sent to the actuator.
                    "Remediation declined by the reviewer; nothing was sent (not_sent)"
                    if failure_code == PLAN_STEP_DECLINED
                    else "Formal remediation execution terminated before a durable outcome "
                    "was recorded"
                ),
                last_event_position=event.position,
                updated_at=event.occurred_at,
            )
        )

    async def _project_activity(
        self,
        session: AsyncSession,
        event: StoredEvent,
        run_state: RunState,
    ) -> None:
        if event.event_type not in {
            "ActivityRequested",
            "ActivityCallStarted",
            "ActivityCompleted",
            "ActivityFailed",
            "ActivityOutcomeUnknown",
            "ActivityCancelled",
        }:
            return
        activity_id = UUID(str(event.public_payload["activity_id"]))
        # populate_existing: earlier events of this batch upserted the row with
        # Core statements, which leave a cached identity-map instance stale.
        existing = await session.get(
            ExecutionActivityProjectionORM, activity_id, populate_existing=True
        )
        if event.event_type == "ActivityRequested":
            status = "pending"
            activity_type = str(event.public_payload["activity_type"])
            created_at = event.occurred_at
            attempt = 0
            started_at = None
            invocation_id = self._requested_invocation(event.public_payload)
        else:
            if existing is None:
                raise ValueError("Activity projection is missing its request")
            activity_type = existing.activity_type
            created_at = existing.created_at
            attempt = existing.attempt
            started_at = existing.started_at
            invocation_id = existing.invocation_id
            status = {
                "ActivityCallStarted": "running",
                "ActivityCompleted": "succeeded",
                "ActivityFailed": "failed",
                "ActivityOutcomeUnknown": "unknown",
                "ActivityCancelled": "cancelled",
            }[event.event_type]
            if event.event_type == "ActivityCallStarted":
                attempt += 1
                started_at = event.occurred_at
        terminal = status in {"succeeded", "failed", "unknown", "cancelled"}
        # Historical v1 events upcast an unknown generation as None. The
        # formal activity baseline predates retries and is generation zero.
        generation = int(event.public_payload.get("generation") or 0)
        state_json = {
            "activity_id": str(activity_id),
            "run_id": str(run_state.run_id),
            "activity_type": activity_type,
            "status": status,
            "generation": generation,
        }
        # A context preparation's tool exposure plan (P3-06), read by GET …/tools.
        exposure = public_exposure(event)
        if exposure is not None:
            state_json["exposure"] = exposure
        values = {
            "activity_id": activity_id,
            "run_id": run_state.run_id,
            "activity_type": activity_type,
            "status": status,
            "attempt": attempt,
            "generation": generation,
            "result_summary": _without_credentials(
                event.public_payload.get("result_summary"), surface="activity_result_summary"
            ),
            "failure_code": event.public_payload.get("failure_code"),
            "owner_user_id": event.owner_user_id,
            "team_id": event.team_id,
            "stream_version": event.stream_version,
            "last_event_position": event.position,
            "state": state_json,
            "state_hash": self._json_hash(state_json),
            "created_at": created_at,
            "updated_at": event.occurred_at,
            "terminal_at": event.occurred_at if terminal else None,
            "started_at": started_at,
            "invocation_id": invocation_id,
        }
        await session.execute(
            pg_insert(ExecutionActivityProjectionORM)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["activity_id"],
                set_={
                    key: value
                    for key, value in values.items()
                    if key not in {"activity_id", "created_at"}
                },
            )
        )

    @staticmethod
    def _requested_invocation(payload: dict) -> UUID | None:
        """The tool invocation an ActivityRequested carries (v2+ field, else public_data)."""
        public_data = payload.get("public_data")
        for value in (
            payload.get("invocation_id"),
            public_data.get("invocation_id") if isinstance(public_data, dict) else None,
        ):
            if isinstance(value, str) and value:
                try:
                    return UUID(value)
                except ValueError:
                    return None
        return None

    async def _tracked_root(
        self,
        session: AsyncSession,
        tracker: _RunTracker,
        trackers: dict[str, _RunTracker],
    ) -> UUID:
        if tracker.root_run_id is None:
            tracker.root_run_id = await self._root_run_id(session, tracker.state, trackers)
        return tracker.root_run_id

    @staticmethod
    async def _write_cascade_outbox(
        session: AsyncSession, dedupe_key: str, payload: dict, event_position: int
    ) -> None:
        """One parent -> child cascade row (P3-07), in the parent's (= child's) scope."""
        await session.execute(
            pg_insert(ExecutionOutboxORM)
            .values(
                outbox_id=uuid4(),
                event_position=event_position,
                destination=DELEGATION_CASCADE_DESTINATION,
                dedupe_key=dedupe_key,
                payload=payload,
                owner_user_id=payload.get("owner_user_id"),
                team_id=payload.get("team_id"),
            )
            .on_conflict_do_nothing(index_elements=["dedupe_key"])
        )

    async def _approval_lineage(
        self,
        session: AsyncSession,
        tracker: _RunTracker,
        trackers: dict[str, _RunTracker],
    ) -> dict[str, UUID | None]:
        """Lineage columns of an approval requested by the tracked Run."""
        state = tracker.state
        if tracker.root_run_id is None:
            tracker.root_run_id = await self._root_run_id(session, state, trackers)
        return {
            "root_run_id": tracker.root_run_id,
            "parent_run_id": state.parent_run_id,
            "delegation_id": PostgresFormalProjector._optional_uuid(
                state.semantic_payload.get("delegation_id")
            ),
        }

    @staticmethod
    def _optional_uuid(value: object) -> UUID | None:
        if isinstance(value, str) and value:
            try:
                return UUID(value)
            except ValueError:
                return None
        return None

    @staticmethod
    async def _upsert_pending_approval(
        session: AsyncSession,
        event: StoredEvent,
        run_state: RunState,
        subject: dict,
        *,
        batch_id: UUID | None,
        invocation_id: UUID | None,
        lineage: dict[str, UUID | None],
    ) -> None:
        values = {
            "approval_id": UUID(str(subject["approval_id"])),
            "run_id": run_state.run_id,
            "source_entity_type": run_state.source_entity_type,
            "source_entity_id": run_state.source_entity_id,
            "approval_kind": str(subject["approval_kind"]),
            "subject_activity_id": UUID(str(subject["subject_activity_id"])),
            "subject_label": str(subject["subject_label"]),
            "risk_summary": _without_credentials(
                str(subject["risk_summary"]), surface="approval_risk_summary"
            ),
            "status": "pending",
            "decision": None,
            "decided_by_user_id": None,
            "feedback": "",
            "owner_user_id": event.owner_user_id,
            "team_id": event.team_id,
            "request_event_position": event.position,
            "decision_event_position": None,
            "requested_at": event.occurred_at,
            "decided_at": None,
            "batch_id": batch_id,
            "root_run_id": lineage.get("root_run_id"),
            "parent_run_id": lineage.get("parent_run_id"),
            "delegation_id": lineage.get("delegation_id"),
            "invocation_id": invocation_id,
            # Policy fields of RequestApproval v3 / batch subject v2 (absent before).
            "tier": subject.get("tier"),
            "self_approval_permitted": subject.get("self_approval_permitted"),
            # T2 quorum: what the Run requires (evolved state), no votes yet.
            "quorum_required": PostgresFormalProjector._required_approvals(
                run_state, UUID(str(subject["approval_id"]))
            ),
            "quorum_approvers": None,
            # Approval card: frozen policy hits and credential scopes (names
            # and scope strings only; any other key is never projected).
            "matched_policy_ids": (
                [str(item) for item in subject["matched_policy_ids"]]
                if isinstance(subject.get("matched_policy_ids"), list)
                else None
            ),
            "credential_scopes": (
                [
                    {"integration_name": item["integration_name"], "scope": item["scope"]}
                    for item in subject["credential_scopes"]
                    if isinstance(item, dict)
                ]
                if isinstance(subject.get("credential_scopes"), list)
                else None
            ),
            # Tool preview (P4-04): status and the already sanitized summary;
            # credential patterns are redacted again before the write.
            # "changed": a re-approval after a send-time preview change (⑪).
            "preview_status": (
                subject["preview_status"]
                if subject.get("preview_status")
                in {"ready", "changed", "preview_unavailable", "none"}
                else None
            ),
            "preview_summary": (
                _without_credentials(
                    subject["preview_summary"], surface="approval_preview_summary"
                )[:2048]
                if isinstance(subject.get("preview_summary"), str)
                else None
            ),
        }
        await session.execute(
            pg_insert(ExecutionApprovalProjectionORM)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["approval_id"],
                set_={key: value for key, value in values.items() if key != "approval_id"},
            )
        )

    @staticmethod
    def _required_approvals(run_state: RunState, approval_id: UUID) -> int:
        pending = run_state.pending_approval(approval_id)
        return pending.required_approvals if pending is not None else 1

    @staticmethod
    async def _project_approval(
        session: AsyncSession,
        event: StoredEvent,
        run_state: RunState,
        *,
        lineage: dict[str, UUID | None] | None = None,
    ) -> None:
        def subject_invocation(subject: object) -> UUID | None:
            # The private approval subject binds the tool invocation.
            if not isinstance(subject, dict):
                return None
            return PostgresFormalProjector._optional_uuid(subject.get("invocation_id"))

        if event.event_type == "ApprovalRequested":
            await PostgresFormalProjector._upsert_pending_approval(
                session,
                event,
                run_state,
                event.public_payload,
                batch_id=None,
                invocation_id=subject_invocation(event.internal_payload.get("subject")),
                lineage=lineage or {},
            )
            return
        if event.event_type == "ApprovalBatchRequested":
            # One approval row per subject, all sharing the batch identity.
            payload = event.public_payload
            batch_id = UUID(str(payload["batch_id"]))
            subjects = list(payload["subjects"])
            private = event.internal_payload.get("subjects")
            private_subjects = list(private) if isinstance(private, list) else []
            private_subjects += [None] * (len(subjects) - len(private_subjects))
            for subject, private_subject in zip(subjects, private_subjects, strict=False):
                await PostgresFormalProjector._upsert_pending_approval(
                    session,
                    event,
                    run_state,
                    subject,
                    batch_id=batch_id,
                    invocation_id=subject_invocation(private_subject),
                    lineage=lineage or {},
                )
            return
        if event.event_type == "ApprovalQuorumProgress":
            # A counted T2 vote short of its quorum: still pending.
            payload = event.public_payload
            await session.execute(
                update(ExecutionApprovalProjectionORM)
                .where(
                    ExecutionApprovalProjectionORM.approval_id == UUID(str(payload["approval_id"])),
                    ExecutionApprovalProjectionORM.run_id == run_state.run_id,
                    ExecutionApprovalProjectionORM.status == "pending",
                )
                .values(
                    quorum_required=int(payload["required"]),
                    quorum_approvers=[str(voter) for voter in payload["approvers"]],
                )
            )
            return
        if event.event_type == "ApprovalDecided":
            payload = event.public_payload
            decision = str(payload["decision"])
            approval_id = UUID(str(payload["approval_id"]))
            await session.execute(
                update(ExecutionApprovalProjectionORM)
                .where(
                    ExecutionApprovalProjectionORM.approval_id == approval_id,
                    ExecutionApprovalProjectionORM.run_id == run_state.run_id,
                    ExecutionApprovalProjectionORM.status == "pending",
                )
                .values(
                    status=decision,
                    decision=decision,
                    decided_by_user_id=str(payload["actor_user_id"]),
                    feedback=_without_credentials(
                        str(payload.get("feedback") or ""), surface="approval_feedback"
                    ),
                    decision_event_position=event.position,
                    decided_at=event.occurred_at,
                )
            )
            await PostgresFormalProjector._mark_approval_notifications_read(session, [approval_id])
            return
        if event.event_type == "ApprovalExpired":
            payload = event.public_payload
            approval_id = UUID(str(payload["approval_id"]))
            await session.execute(
                update(ExecutionApprovalProjectionORM)
                .where(
                    ExecutionApprovalProjectionORM.approval_id == approval_id,
                    ExecutionApprovalProjectionORM.run_id == run_state.run_id,
                    ExecutionApprovalProjectionORM.status == "pending",
                )
                .values(
                    status="expired",
                    decision="expired",
                    decided_by_user_id=None,
                    feedback="",
                    decision_event_position=event.position,
                    decided_at=event.occurred_at,
                )
            )
            await PostgresFormalProjector._mark_approval_notifications_read(session, [approval_id])
            return
        if event.event_type == "ApprovalBatchExpired":
            # Each item's ApprovalExpired normally settled it already; the
            # batch summary still settles any listed row left pending.
            approval_ids = [UUID(str(item)) for item in event.public_payload["approval_ids"]]
            await session.execute(
                update(ExecutionApprovalProjectionORM)
                .where(
                    ExecutionApprovalProjectionORM.approval_id.in_(approval_ids),
                    ExecutionApprovalProjectionORM.run_id == run_state.run_id,
                    ExecutionApprovalProjectionORM.status == "pending",
                )
                .values(
                    status="expired",
                    decision="expired",
                    decided_by_user_id=None,
                    feedback="",
                    decision_event_position=event.position,
                    decided_at=event.occurred_at,
                )
            )
            await PostgresFormalProjector._mark_approval_notifications_read(session, approval_ids)
            return
        if event.event_type in {"RunCompleted", "RunFailed", "RunCancelled"}:
            # An expiry emits ApprovalExpired *then* RunCancelled; the approval is
            # already 'expired' (no longer pending) by the time this runs, so this
            # blanket cancel only touches approvals still genuinely pending.
            cancelled_ids = list(
                (
                    await session.execute(
                        update(ExecutionApprovalProjectionORM)
                        .where(
                            ExecutionApprovalProjectionORM.run_id == run_state.run_id,
                            ExecutionApprovalProjectionORM.status == "pending",
                        )
                        .values(
                            status="cancelled",
                            decision="cancelled",
                            decided_by_user_id=None,
                            feedback="",
                            decision_event_position=event.position,
                            decided_at=event.occurred_at,
                        )
                        .returning(ExecutionApprovalProjectionORM.approval_id)
                    )
                ).scalars()
            )
            await PostgresFormalProjector._mark_approval_notifications_read(session, cancelled_ids)

    async def _flush_resource_build(
        self,
        session: AsyncSession,
        event: StoredEvent,
        state: RunState,
    ) -> None:
        """UPSERT the resource-build row from the Run's batch-final state (P2-17)."""
        if state.family is not RunFamily.KB_INGEST:
            return
        build_id = str(state.semantic_payload.get("build_id") or state.source_entity_id)
        resource_kind = "knowledge_base"
        progress = {
            RunStatus.NEW: 0,
            RunStatus.QUEUED: 0,
            RunStatus.RUNNING: 25,
            RunStatus.WAITING: 50,
            RunStatus.COMPLETED: 100,
            RunStatus.FAILED: 100,
            RunStatus.CANCELLED: 100,
        }[state.status]
        existing = await session.get(ExecutionResourceBuildProjectionORM, build_id)
        # Fine-grained progress/phase is written off-stream by the activity
        # worker's progress sink; the projector only derives a coarse floor from
        # the Run status and must never regress a fresher off-stream value.
        phase = existing.phase if existing is not None else None
        if existing is not None and not self._is_terminal_status(state.status):
            progress = max(progress, existing.progress)
        values = {
            "build_id": build_id,
            "run_id": state.run_id,
            "resource_kind": resource_kind,
            "resource_id": self._optional_string(state.semantic_payload.get("resource_id"))
            or state.source_entity_id,
            "status": state.status.value,
            "phase": phase,
            "progress": progress,
            "active_version_id": self._optional_string(
                state.semantic_payload.get("active_version_id")
            ),
            "candidate_version_id": self._optional_string(state.semantic_payload.get("version_id")),
            "failure_code": state.failure_code,
            "owner_user_id": event.owner_user_id,
            "team_id": event.team_id,
            "stream_version": state.stream_version,
            "last_event_position": event.position,
            "state": state.model_dump(mode="json"),
            "state_hash": canonical_state_hash(state),
            "created_at": existing.created_at if existing else event.occurred_at,
            "updated_at": event.occurred_at,
            "terminal_at": await self._terminal_time(session, state, event),
        }
        await session.execute(
            pg_insert(ExecutionResourceBuildProjectionORM)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["build_id"],
                set_={
                    key: value
                    for key, value in values.items()
                    if key not in {"build_id", "created_at"}
                },
            )
        )

    @staticmethod
    async def _mark_approval_notifications_read(
        session: AsyncSession,
        approval_ids: list[UUID],
    ) -> None:
        """Settle the waiting notifications of decided/expired approvals.

        Any ApprovalDecided verdict (approved, rejected, declined_with_feedback)
        and every approval of an ApprovalBatchExpired settles here.

        Same transaction as the approval projection update: once an approval
        (or clarification) is no longer pending, its "waiting" notification
        must stop nagging. Idempotent and replay-safe (rebuilds re-mark rows
        that are already read).
        """
        if not approval_ids:
            return
        await session.execute(
            update(NotificationModel)
            .where(
                NotificationModel.approval_id.in_([str(item) for item in approval_ids]),
                NotificationModel.read.is_(False),
            )
            .values(read=True)
        )

    async def _project_resource_build_failure(
        self,
        session: AsyncSession,
        event: StoredEvent,
        state: RunState,
    ) -> None:
        """Per-event terminal side effects on the KB product tables.

        These are event-type conditioned (unlike the state-derived build row,
        which is flushed once per Run per batch), so they stay per event.
        """
        if state.family is not RunFamily.KB_INGEST:
            return
        if event.event_type not in {"RunCancelled", "RunFailed"}:
            return
        build_id = str(state.semantic_payload.get("build_id") or state.source_entity_id)
        resource_id = (
            self._optional_string(state.semantic_payload.get("resource_id"))
            or state.source_entity_id
        )
        error_code = (
            "BUILD_CANCELLED"
            if event.event_type == "RunCancelled"
            else state.failure_code or "BUILD_FAILED"
        )
        await session.execute(
            update(KnowledgeBaseVersionORM)
            .where(
                KnowledgeBaseVersionORM.build_id == build_id,
                KnowledgeBaseVersionORM.published_at.is_(None),
            )
            .values(state="failed")
        )
        await session.execute(
            update(KnowledgeBaseModel)
            .where(
                KnowledgeBaseModel.id == resource_id,
                or_(
                    KnowledgeBaseModel.last_event_position.is_(None),
                    KnowledgeBaseModel.last_event_position < event.position,
                ),
            )
            .values(
                status=case(
                    (
                        KnowledgeBaseModel.active_version_id.is_not(None),
                        "ready",
                    ),
                    else_="failed",
                ),
                error=error_code,
                last_event_position=event.position,
                updated_at=event.occurred_at,
            )
        )

    @staticmethod
    async def _project_public_event(
        session: AsyncSession,
        event: StoredEvent,
        state: RunState | None,
        approval_kind: str | None = None,
    ) -> None:
        public_shape = PostgresFormalProjector._public_shape(event, approval_kind)
        if public_shape is None:
            return
        event_type, payload = public_shape
        payload = _without_credentials(payload, surface="public_event")
        # Dedupe on the source event identity: replays and rebuilds re-insert
        # the same event_id, while the feed's own ``seq`` keeps advancing.
        await session.execute(
            pg_insert(ExecutionPublicEventORM)
            .values(
                position=event.position,
                event_id=event.event_id,
                run_id=state.run_id if state else None,
                source_entity_type=state.source_entity_type if state else None,
                source_entity_id=state.source_entity_id if state else None,
                stream_type=event.stream_type,
                stream_id=event.stream_id,
                stream_version=event.stream_version,
                event_type=event_type,
                payload=payload,
                owner_user_id=event.owner_user_id,
                team_id=event.team_id,
                occurred_at=event.occurred_at,
            )
            .on_conflict_do_nothing(index_elements=["event_id"])
        )

    @staticmethod
    def _public_shape(
        event: StoredEvent,
        approval_kind: str | None = None,
    ) -> tuple[str, dict] | None:
        meta = {
            "event_id": str(event.event_id),
            "created_at": int(event.occurred_at.timestamp()),
            "schema_version": 1,
            "visibility": "user",
            "channel": "ui",
            "persist": True,
        }
        payload = event.public_payload
        if event.event_type == "RunCreated":
            public_input = payload.get("input", {})
            if not isinstance(public_input, dict):
                public_input = {}
            return "message", {**meta, **public_input}
        if event.event_type in {"RunStarted", "RunResumed"}:
            return "session_status", {**meta, "status": "running"}
        if event.event_type == "RunWaiting":
            return "session_status", {
                **meta,
                "status": "waiting",
                "reason": payload.get("reason"),
            }
        if event.event_type == "RunCompleted":
            return "done", {**meta, "status": "completed"}
        if event.event_type == "RunCancelled":
            return "session_status", {
                **meta,
                "status": "cancelled",
                "reason": payload.get("reason"),
            }
        if event.event_type in {"RunFailed", "RunAttemptFailed"}:
            failure_code = str(payload.get("failure_code") or "RUN_FAILED")
            return "error", {
                **meta,
                "error": failure_code,
                "code": failure_code,
                "retryable": event.event_type == "RunAttemptFailed",
            }
        if event.event_type == "ApprovalRequested":
            raw_choices = payload.get("choices")
            choices = (
                [str(choice) for choice in raw_choices]
                if isinstance(raw_choices, list) and raw_choices
                else None
            )
            # 澄清不是审批：clarification 走独立的 "ask" 公共事件，不进入
            # 审批卡片/收件箱语义；治理侧的正式审批投影仍完整记录它。
            if str(payload.get("approval_kind") or "tool_effect") == "clarification":
                return "ask", {
                    **meta,
                    "ask_id": str(payload["approval_id"]),
                    "status": "pending",
                    "question": str(payload["risk_summary"]),
                    "choices": choices or [],
                    "tool_name": str(payload["subject_label"]),
                    "subject_activity_id": str(payload["subject_activity_id"]),
                }
            return "approval", {
                **meta,
                "approval_id": str(payload["approval_id"]),
                "kind": "tool",
                "approval_kind": "tool_effect",
                "payload": {
                    "subject_activity_id": str(payload["subject_activity_id"]),
                    "tool_name": str(payload["subject_label"]),
                    "note": str(payload["risk_summary"]),
                },
                "options": ["approve", "reject"],
            }
        if event.event_type == "ApprovalDecided" and approval_kind == "clarification":
            decision = str(payload["decision"])
            return "ask", {
                **meta,
                "ask_id": str(payload["approval_id"]),
                "status": "resolved" if decision == "approved" else "declined",
                "choice": str(payload.get("feedback") or ""),
            }
        if event.event_type == "ApprovalExpired" and approval_kind == "clarification":
            return "ask", {
                **meta,
                "ask_id": str(payload["approval_id"]),
                "status": "expired",
            }
        if event.event_type == "ApprovalDecided":
            return "approval", {
                **meta,
                "approval_id": str(payload["approval_id"]),
                "kind": "tool",
                "payload": {
                    "decision": str(payload["decision"]),
                    "feedback": str(payload.get("feedback") or ""),
                },
                "options": [],
            }
        if event.event_type == "ActivityRequested":
            public_data = payload.get("public_data", {})
            if payload.get("activity_type") == activity_types.TOOL_CALL and isinstance(
                public_data, dict
            ):
                name = str(public_data.get("name") or "tool")
                return "tool", {
                    **meta,
                    "tool_call_id": str(public_data.get("tool_call_id") or ""),
                    "name": name,
                    "function": name,
                    "args": public_data.get("arguments") or {},
                    "status": "started",
                }
            return None
        if event.event_type == "ActivityCompleted":
            public_data = payload.get("public_data", {})
            if not isinstance(public_data, dict):
                return None
            kind = public_data.get("kind")
            if kind == "message":
                return "message", {
                    **meta,
                    "role": str(public_data.get("role") or "assistant"),
                    "message": str(public_data.get("message") or ""),
                }
            if kind == "tool":
                name = str(public_data.get("name") or "tool")
                return "tool", {
                    **meta,
                    "tool_call_id": str(public_data.get("tool_call_id") or ""),
                    "name": name,
                    "function": name,
                    "args": public_data.get("arguments") or {},
                    "status": str(public_data.get("status") or "completed"),
                    "content": public_data.get("content"),
                }
            return None
        return None

    async def _checkpoint(
        self,
        session: AsyncSession,
        key: str,
    ) -> tuple[ExecutionProjectorCheckpointORM | None, bool]:
        """Lock and return the scope checkpoint; (None, True) means "busy".

        P2-18: ``skip_locked`` never queues behind a concurrent holder. A
        missing row is disambiguated from a locked one by a plain re-read: only
        when the row genuinely does not exist may the caller create it.
        """
        checkpoint = await session.scalar(
            select(ExecutionProjectorCheckpointORM)
            .where(
                ExecutionProjectorCheckpointORM.projector_name == _CHECKPOINT_NAME,
                ExecutionProjectorCheckpointORM.owner_scope_key == key,
            )
            .with_for_update(skip_locked=True)
        )
        if checkpoint is None:
            held_elsewhere = await session.scalar(
                select(ExecutionProjectorCheckpointORM.last_position).where(
                    ExecutionProjectorCheckpointORM.projector_name == _CHECKPOINT_NAME,
                    ExecutionProjectorCheckpointORM.owner_scope_key == key,
                )
            )
            if held_elsewhere is not None:
                return None, True
            return None, False
        self._validate_checkpoint(checkpoint, key)
        return checkpoint, False

    @staticmethod
    def _write_checkpoint(
        session: AsyncSession,
        *,
        checkpoint: ExecutionProjectorCheckpointORM | None,
        key: str,
        owner_user_id: str | None,
        team_id: str | None,
        last_position: int,
    ) -> None:
        state = PostgresFormalProjector._checkpoint_state(key, last_position)
        state_hash = PostgresFormalProjector._json_hash(state)
        if checkpoint is None:
            session.add(
                ExecutionProjectorCheckpointORM(
                    projector_name=_CHECKPOINT_NAME,
                    owner_scope_key=key,
                    owner_user_id=owner_user_id,
                    team_id=team_id,
                    last_position=last_position,
                    state=state,
                    state_hash=state_hash,
                )
            )
            return
        checkpoint.last_position = last_position
        checkpoint.state = state
        checkpoint.state_hash = state_hash
        checkpoint.updated_at = datetime.now(UTC)

    @staticmethod
    def _checkpoint_state(key: str, last_position: int) -> dict:
        return {
            "schema_version": _CHECKPOINT_SCHEMA_VERSION,
            "owner_scope_key": key,
            "last_position": last_position,
        }

    @staticmethod
    def _validate_checkpoint(
        checkpoint: ExecutionProjectorCheckpointORM,
        key: str,
    ) -> None:
        expected_state = PostgresFormalProjector._checkpoint_state(
            key,
            checkpoint.last_position,
        )
        expected_hash = PostgresFormalProjector._json_hash(expected_state)
        if checkpoint.state != expected_state or not hmac.compare_digest(
            checkpoint.state_hash,
            expected_hash,
        ):
            raise ValueError("formal projector checkpoint integrity check failed")

    @staticmethod
    async def _delete_scope(
        session: AsyncSession,
        *,
        key: str,
        owner_user_id: str | None,
        team_id: str | None,
    ) -> None:
        for model in (
            ExecutionActivityProjectionORM,
            ExecutionApprovalProjectionORM,
            ExecutionResourceBuildProjectionORM,
            ExecutionRunProjectionORM,
            ExecutionPublicEventORM,
            ExecutionToolExposureORM,
            ExecutionDelegationORM,
        ):
            scope_filter = (
                model.owner_user_id == owner_user_id
                if owner_user_id is not None
                else model.team_id == team_id
            )
            await session.execute(delete(model).where(scope_filter))
        await session.execute(
            delete(ExecutionProjectorCheckpointORM).where(
                ExecutionProjectorCheckpointORM.projector_name == _CHECKPOINT_NAME,
                ExecutionProjectorCheckpointORM.owner_scope_key == key,
            )
        )

    @staticmethod
    def _lock_key(key: str) -> int:
        digest = hashlib.sha256(f"{_CHECKPOINT_NAME}\0{key}".encode()).digest()
        return int.from_bytes(digest[:8], byteorder="big", signed=True)

    @staticmethod
    async def _lock(session: AsyncSession, key: str) -> None:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:lock_key)"),
            {"lock_key": PostgresFormalProjector._lock_key(key)},
        )

    @staticmethod
    async def _try_lock(session: AsyncSession, key: str) -> bool:
        """Non-blocking scope lock (P2-18): False means another pass holds it."""
        acquired = await session.scalar(
            text("SELECT pg_try_advisory_xact_lock(:lock_key)"),
            {"lock_key": PostgresFormalProjector._lock_key(key)},
        )
        return bool(acquired)

    @staticmethod
    def _scope_parts(
        owner_scope: OwnerScope,
    ) -> tuple[str, str | None, str | None]:
        if owner_scope.type == OwnerScopeType.PERSONAL:
            if owner_scope.team_id is not None:
                raise ValueError("personal scope cannot include team_id")
            return f"user:{owner_scope.user_id}", owner_scope.user_id, None
        if owner_scope.type == OwnerScopeType.TEAM and owner_scope.team_id:
            return f"team:{owner_scope.team_id}", None, owner_scope.team_id
        raise ValueError("team scope requires team_id")

    @staticmethod
    def _is_terminal_status(status: RunStatus) -> bool:
        return status in {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}

    @staticmethod
    def _json_hash(value: dict) -> str:
        return hashlib.sha256(canonical_json_bytes(value)).hexdigest()

    @staticmethod
    def _optional_string(value: object) -> str | None:
        return value if isinstance(value, str) and value else None


__all__ = [
    "ApprovalNotifierPort",
    "ApprovalWaitingNotice",
    "PostgresApprovalNotifier",
    "PostgresFormalProjector",
]
