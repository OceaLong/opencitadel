"""Durable outbox orchestration over injected persistence and wake-up ports."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from app.application.execution.delegation_cascade import (
    DELEGATION_CASCADE_DESTINATION,
    DelegationCascadePort,
    decode_cascade,
    deliver_cascade,
)
from app.application.ports.execution import (
    ApprovalAuditDeliveryPort,
    ApprovalEscalationNotice,
    ApprovalEscalationNotifierPort,
    ApprovalEscalationWebhookPort,
    ApprovalNotifierPort,
    ApprovalWaitingNotice,
    OutboxClaim,
    OutboxStorePort,
    WakeupMessage,
    WakeupPublisherPort,
)

logger = logging.getLogger(__name__)

# Outbox destination for durable approval reviewer notices (K4-2). Rows carry
# the notice as their payload; everything else on the stream is a wakeup hint.
APPROVAL_NOTICE_DESTINATION = "approval.notice"
# Outbox destination for ``ApprovalEscalated`` (Phase 4). One row per approval
# and level (dedupe key), delivered at least once; a failure is retried with the
# outbox backoff and never touches the Run.
APPROVAL_ESCALATION_DESTINATION = "approval.escalation"
_ESCALATION_LEVELS = frozenset({"approver_group", "team_owner", "webhook"})
# Default wall-clock budget of one escalation webhook POST, and the share of
# the claim TTL it may never eat into: a delivery must end (delivered or
# failed) while this worker still owns the claim, or another worker re-claims
# the row and POSTs again.
DEFAULT_ESCALATION_WEBHOOK_TIMEOUT = timedelta(seconds=10)
CLAIM_SAFETY_MARGIN = timedelta(seconds=5)


@dataclass(frozen=True)
class DispatchStats:
    claimed: int
    published: int
    failed: int
    # Approval audit entries delivered into the audit chain this pass; not
    # outbox claims, so kept apart from ``claimed``/``published``.
    audited: int = 0

    @property
    def work(self) -> int:
        """Rows this pass acted on: the control plane keeps draining while > 0."""
        return self.claimed + self.audited


class OutboxDispatcher:
    def __init__(
        self,
        *,
        store: OutboxStorePort,
        publisher: WakeupPublisherPort,
        approval_notifier: ApprovalNotifierPort | None = None,
        escalation_notifier: ApprovalEscalationNotifierPort | None = None,
        escalation_webhook: ApprovalEscalationWebhookPort | None = None,
        # Approval-decision audit outbox (Phase 4): written with the decision,
        # delivered here into audit_logs.
        approval_audit: ApprovalAuditDeliveryPort | None = None,
        # Parent -> child cascades of delegated Runs (P3-07): written by the
        # projector, delivered here as the child's grant revocation and CancelRun.
        delegation_cascade: DelegationCascadePort | None = None,
        # Public UI origin for the webhook's approval link (relative if unset).
        approval_link_base: str = "",
        # None: DEFAULT_ESCALATION_WEBHOOK_TIMEOUT, shortened to fit the claim TTL.
        escalation_webhook_timeout: timedelta | None = None,
        claim_ttl: timedelta = timedelta(seconds=30),
        base_retry_delay: timedelta = timedelta(seconds=1),
        max_retry_delay: timedelta = timedelta(minutes=5),
        # Exception types absorbed per claim (failed + retried with backoff).
        # The persistence adapter contributes its driver exceptions (e.g.
        # SQLAlchemy's) at wiring time — the application layer deliberately
        # does not import persistence libraries.
        delivery_errors: tuple[type[Exception], ...] = (OSError, RuntimeError, ValueError),
    ) -> None:
        if claim_ttl <= timedelta(0):
            raise ValueError("claim_ttl must be positive")
        # The margin never exceeds half of a short claim TTL.
        self._claim_margin = min(CLAIM_SAFETY_MARGIN, claim_ttl / 2)
        if escalation_webhook_timeout is None:
            escalation_webhook_timeout = min(
                DEFAULT_ESCALATION_WEBHOOK_TIMEOUT, claim_ttl - self._claim_margin
            )
        if not timedelta(0) < escalation_webhook_timeout <= claim_ttl - self._claim_margin:
            raise ValueError("escalation webhook timeout must fit inside the claim TTL")
        if base_retry_delay <= timedelta(0):
            raise ValueError("base_retry_delay must be positive")
        if max_retry_delay < base_retry_delay:
            raise ValueError("max_retry_delay must not be smaller than base delay")
        self._store = store
        self._publisher = publisher
        self._approval_notifier = approval_notifier
        self._escalation_notifier = escalation_notifier
        self._escalation_webhook = escalation_webhook
        self._approval_audit = approval_audit
        self._delegation_cascade = delegation_cascade
        self._approval_link = f"{approval_link_base.rstrip('/')}/approvals"
        self._escalation_webhook_timeout = escalation_webhook_timeout.total_seconds()
        self._claim_ttl = claim_ttl
        self._base_retry_delay = base_retry_delay
        self._max_retry_delay = max_retry_delay
        self._delivery_errors = delivery_errors

    async def dispatch_batch(self, *, limit: int, now: datetime) -> DispatchStats:
        claims = await self._store.claim_batch(
            limit=limit,
            now=now,
            claim_ttl=self._claim_ttl,
        )
        # Claims are delivered one after another under one claim TTL; every
        # bounded delivery must finish before this deadline.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (self._claim_ttl - self._claim_margin).total_seconds()
        published = failed = 0
        for claim in claims:
            try:
                await self._deliver(claim, deadline=deadline)
            except self._delivery_errors as error:
                acknowledged = await self._mark_failed(
                    claim,
                    now=now,
                    error_type=type(error).__name__,
                )
                failed += int(acknowledged)
                continue
            acknowledged = await self._store.mark_delivered(claim, now=now)
            published += int(acknowledged)
            failed += int(not acknowledged)
        audited = await self._deliver_audit(limit=limit, now=now)
        return DispatchStats(len(claims), published, failed, audited)

    async def _deliver_audit(self, *, limit: int, now: datetime) -> int:
        if self._approval_audit is None:
            return 0
        try:
            return await self._approval_audit.deliver_pending(limit=limit, now=now)
        except self._delivery_errors as error:
            # Undelivered rows stay pending and are retried on the next pass.
            logger.warning("审批审计投递失败 error=%s", type(error).__name__)
            return 0

    async def _deliver(self, claim: OutboxClaim, *, deadline: float) -> None:
        if claim.destination == APPROVAL_NOTICE_DESTINATION:
            # Durable approval notice (K4-2): rebuild the notice from the
            # persisted payload and hand it to the notifier. Failures leave the
            # row undelivered so the next pass redelivers it; the projector's
            # dedupe_key keeps replays from ever inserting a duplicate row.
            if self._approval_notifier is None:
                raise RuntimeError("no approval notifier configured for approval.notice outbox row")
            await self._approval_notifier.approval_waiting(self._decode_notice(claim))
            return
        if claim.destination == APPROVAL_ESCALATION_DESTINATION:
            await self._deliver_escalation(claim, deadline=deadline)
            return
        if claim.destination == DELEGATION_CASCADE_DESTINATION:
            if self._delegation_cascade is None:
                raise RuntimeError(
                    "no delegation cascade configured for run.delegation_cascade row"
                )
            await deliver_cascade(self._delegation_cascade, decode_cascade(claim.payload))
            return
        await self._publisher.publish(
            WakeupMessage(
                destination=claim.destination,
                dedupe_key=claim.dedupe_key,
                event_position=claim.event_position,
            )
        )

    @staticmethod
    def _decode_notice(claim: OutboxClaim) -> ApprovalWaitingNotice:
        payload = claim.payload
        if not isinstance(payload, dict):
            # ValueError on purpose (not TypeError): this is a bad persisted
            # row, absorbed by the delivery-error boundary and retried.
            raise ValueError("approval.notice outbox row is missing its payload")  # noqa: TRY004
        try:
            return ApprovalWaitingNotice(
                user_id=payload.get("user_id") or None,
                approval_id=UUID(str(payload["approval_id"])),
                run_id=UUID(str(payload["run_id"])),
                session_id=payload.get("session_id") or None,
                subject_label=str(payload.get("subject_label") or ""),
                team_id=payload.get("team_id") or None,
                kind=str(payload.get("kind") or "approval_waiting"),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"invalid approval.notice payload: {error}") from error

    async def _deliver_escalation(self, claim: OutboxClaim, *, deadline: float) -> None:
        notice = self._decode_escalation(claim)
        if notice.level != "webhook":
            if self._escalation_notifier is None:
                raise RuntimeError("no escalation notifier configured for approval.escalation row")
            await self._escalation_notifier.approval_escalated(notice)
            return
        if not notice.webhook_url:
            # Governance froze no URL (the aggregate does not schedule this
            # level then); nothing to send, nothing to retry.
            logger.warning(
                "审批升级 webhook 未配置 approval=%s run=%s", notice.approval_id, notice.run_id
            )
            return
        if self._escalation_webhook is None or self._escalation_notifier is None:
            raise RuntimeError("no escalation webhook configured for approval.escalation row")
        # Same pending read as the in-app levels: a retry after the approval
        # was decided or expired settles the row without any external POST.
        if not await self._escalation_notifier.approval_pending(notice):
            return
        # An untrusted receiver gets a bounded slice of this pass: at most the
        # webhook timeout, and never past the claim deadline. A slow one fails
        # this attempt (retried with the outbox backoff) instead of stalling
        # the rows behind it or outliving the claim.
        budget = min(self._escalation_webhook_timeout, deadline - asyncio.get_running_loop().time())
        if budget <= 0:
            raise RuntimeError("claim time exhausted before the escalation webhook")
        try:
            async with asyncio.timeout(budget):
                await self._escalation_webhook.post(
                    notice.webhook_url,
                    escalation_webhook_payload(
                        notice, link=self._approval_link, delivery_id=claim.dedupe_key
                    ),
                    idempotency_key=claim.dedupe_key,
                )
        except TimeoutError:
            raise RuntimeError("escalation webhook exceeded its delivery budget") from None

    @staticmethod
    def _decode_escalation(claim: OutboxClaim) -> ApprovalEscalationNotice:
        payload = claim.payload
        if not isinstance(payload, dict):
            raise ValueError("approval.escalation outbox row is missing its payload")  # noqa: TRY004
        try:
            level = str(payload["level"])
            if level not in _ESCALATION_LEVELS:
                raise ValueError("unknown escalation level")
            return ApprovalEscalationNotice(
                approval_id=UUID(str(payload["approval_id"])),
                run_id=UUID(str(payload["run_id"])),
                level=level,
                tier=payload.get("tier") or None,
                batch_id=UUID(str(payload["batch_id"])) if payload.get("batch_id") else None,
                team_id=payload.get("team_id") or None,
                owner_user_id=payload.get("owner_user_id") or None,
                session_id=payload.get("session_id") or None,
                subject_label=str(payload.get("subject_label") or ""),
                webhook_url=payload.get("webhook_url") or None,
            )
        except (KeyError, TypeError, ValueError) as error:
            # Only the error class: the row may carry the webhook URL.
            raise ValueError(
                f"invalid approval.escalation payload: {type(error).__name__}"
            ) from None

    async def _mark_failed(
        self,
        claim: OutboxClaim,
        *,
        now: datetime,
        error_type: str,
    ) -> bool:
        return await self._store.mark_failed(
            claim,
            now=now,
            error_type=error_type,
            base_retry_delay=self._base_retry_delay,
            max_retry_delay=self._max_retry_delay,
        )


def escalation_webhook_payload(
    notice: ApprovalEscalationNotice, *, link: str, delivery_id: str
) -> dict:
    """The external webhook body: identities, tier, level and a link only.

    Never the subject label, tool arguments, prompts or any Run content: the
    receiver is outside the trust boundary.
    """
    return {
        "event": "approval.escalated",
        "delivery_id": delivery_id,
        "approval_id": str(notice.approval_id),
        "batch_id": str(notice.batch_id) if notice.batch_id else None,
        "run_id": str(notice.run_id),
        "team_id": notice.team_id,
        "tier": notice.tier,
        "level": notice.level,
        "link": link,
    }


__all__ = [
    "APPROVAL_ESCALATION_DESTINATION",
    "APPROVAL_NOTICE_DESTINATION",
    "CLAIM_SAFETY_MARGIN",
    "DEFAULT_ESCALATION_WEBHOOK_TIMEOUT",
    "DispatchStats",
    "OutboxDispatcher",
    "escalation_webhook_payload",
]
