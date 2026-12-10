"""Session-facing admission/query facade for the universal execution Run."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncGenerator, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from app.application.execution.admission import RunAdmissionService
from app.application.execution.command_ingress import CommandIngress
from app.application.execution.decisions.context import context_enabled
from app.application.execution.public_projection import (
    PublicEventPage,
    PublicExecutionEvent,
)
from app.application.ports.queries import (
    ApprovalInboxEntry,
    PublicProjectionPort,
    RunProjectionPort,
)
from app.application.ports.run_principals import RunGrantBusyError, RunPrincipalStoreFactory
from app.application.ports.streams import WakeupBroadcastPort
from app.application.services.approver_eligibility import (
    ApprovalDecisionGate,
    QuorumVote,
    needs_quorum,
)
from app.domain.errors import ApprovalForbidden, ConflictError, ForbiddenError, NotFoundError
from app.domain.execution.commands import CommandContext, RegisteredCommand
from app.domain.execution.run import RunFamily
from app.domain.models.audit_log import AuditLog
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.file import File
from app.domain.models.scope import OwnerScope, Principal
from app.domain.models.service_api_key import ServiceKeyApprover
from app.domain.models.session import Session
from app.domain.models.session_mode import SessionMode
from app.domain.models.skill import SkillBinding
from app.domain.models.team import TeamRole
from app.domain.repositories.uow import IUnitOfWork

_TERMINAL_EVENTS = frozenset({"done", "error"})
_APPROVAL_VERDICTS = frozenset({"approved", "rejected", "declined_with_feedback"})


@dataclass(frozen=True)
class BatchDecisionInput:
    """One reviewer verdict inside an approval batch, keyed by invocation."""

    invocation_id: UUID
    expected_subject_digest: str | None
    decision: str
    feedback: str = ""


@dataclass(frozen=True)
class BatchDecisionOutcome:
    invocation_id: UUID
    approval_id: UUID | None
    status: Literal["applied", "subject_changed", "not_pending"]


@dataclass(frozen=True)
class ApprovalBatchDecisionOutcome:
    run_id: UUID
    batch_id: UUID
    results: tuple[BatchDecisionOutcome, ...]


# Destination the OutboxDispatcher stamps on every appended execution event
# (see the execution orchestrator). The chat SSE loop treats any wakeup as a
# cue to re-query; the destination is documented here for intent, not filtering.
_EVENTS_DESTINATION = "execution.events"


def _decision_identity(
    entry: ApprovalInboxEntry, decision: str, principal: Principal, vote: QuorumVote
) -> str:
    """Inbox identity of one decision; distinct approvers' T2 votes never collapse.

    A single-approval decision keeps its pre-quorum identity, so a client
    retry dedupes as before. A vote on a T2 (quorum) approval names its voter
    and the earlier votes it was cast against, so each approver's vote -- and
    a re-vote after a drop -- is its own command. A retried T2 vote is not an
    idempotent success once its first command reached the inbox: the earlier
    vote read (stream + inbox) now contains the voter, so the retry is refused
    403 ``QUORUM_DUPLICATE_APPROVER`` before any command is written.
    """
    base = f"opencitadel:approval:{entry.approval_id}:{decision}"
    if not needs_quorum(entry):
        return base
    return f"{base}:{principal.user_id}:{','.join(vote.voters)}"


def _quorum_position(entry: ApprovalInboxEntry, decision: str, vote: QuorumVote) -> dict | None:
    """Where a vote stands in its T2 quorum: the counted approvals including it.

    None for an approval without a quorum. ``position`` is None for a verdict
    that settles the approval outright (rejected / declined_with_feedback).
    """
    if not needs_quorum(entry):
        return None
    counted = len(set(vote.voters) - set(vote.revoked)) + 1 if decision == "approved" else None
    return {"position": counted, "required": entry.quorum_required}


def _decision_audit(
    entry: ApprovalInboxEntry, decision: str, feedback: str, vote: QuorumVote
) -> dict[str, object]:
    """The audited facts of one verdict: no tool arguments, no feedback text."""
    return {
        "approval_id": str(entry.approval_id),
        "decision": decision,
        "tier": entry.tier,
        "quorum": _quorum_position(entry, decision, vote),
        "feedback_provided": bool(feedback),
        # A re-approval after a send-time preview change (decision ⑪): the
        # superseded approval's own decision entry stays in the chain.
        **(
            {"preview_changed": True} if getattr(entry, "preview_status", None) == "changed" else {}
        ),
    }


def _is_terminal(event: PublicExecutionEvent) -> bool:
    """Whether this event ends the chat stream (terminal, blocking approval,
    or a session status that will not produce further turn events)."""
    return (
        event.event_type in _TERMINAL_EVENTS
        or (event.event_type == "approval" and bool(event.payload.get("options")))
        or (
            event.event_type == "session_status"
            and event.payload.get("status") in {"waiting", "cancelled", "failed"}
        )
    )


logger = logging.getLogger(__name__)


class AgentService:
    """Admit session Runs and expose only their sanitized event projection."""

    def __init__(
        self,
        *,
        uow_factory: Callable[[], IUnitOfWork],
        admission_service: RunAdmissionService,
        command_ingress: CommandIngress,
        public_projection: PublicProjectionPort,
        run_projection: RunProjectionPort,
        events_wakeup: WakeupBroadcastPort | None = None,
        poll_interval_seconds: float = 0.2,
        idle_timeout_seconds: float = 120.0,
        fallback_poll_seconds: float = 30.0,
        context_sources_factory=None,
        reasoning_candidates=None,
        approval_gate: ApprovalDecisionGate | None = None,
        run_principals: RunPrincipalStoreFactory | None = None,
    ) -> None:
        if poll_interval_seconds <= 0 or idle_timeout_seconds <= 0:
            raise ValueError("poll and idle timeouts must be positive")
        if fallback_poll_seconds <= 0:
            raise ValueError("fallback poll interval must be positive")
        self._uow_factory = uow_factory
        self._admission = admission_service
        self._commands = command_ingress
        self._public = public_projection
        self._run_projection = run_projection
        # Optional Redis wake-up subscription over the outbox's
        # ``execution.events`` stream. When absent (not wired / Redis down) the
        # chat SSE degrades to the legacy fixed-interval DB poll.
        self._events_wakeup = events_wakeup
        self._poll_interval = poll_interval_seconds
        self._idle_timeout = idle_timeout_seconds
        self._fallback_poll = fallback_poll_seconds
        self._context_sources_factory = context_sources_factory
        # async (owner_scope, model_id) -> capabilities of every candidate the
        # Run may dispatch to (primary and fallbacks, in order).
        self._reasoning_candidates = reasoning_candidates
        # Every human approval decision passes approver eligibility; without a
        # gate no decision is accepted.
        self._approval_gate = approval_gate
        # Delegated grants of the Runs this service admits (P4-05); revoked on
        # user revocation and on cancellation.
        self._run_principals = run_principals

    async def chat(
        self,
        session_id: str,
        *,
        owner_scope: OwnerScope,
        message: str | None = None,
        request_id: UUID | None = None,
        attachments: list[str] | None = None,
        latest_event_id: str | None = None,
        timestamp: datetime | None = None,
        model_id: str | None = None,
        skill_id: str | None = None,
        thinking_enabled: bool | None = None,
        mode: SessionMode | None = None,
        skill_bindings: list[SkillBinding] | None = None,
        **_: object,
    ) -> AsyncGenerator[PublicExecutionEvent, None]:
        if message is not None:
            message = message.strip()
            if not message:
                raise ValueError("message must not be blank")
        elif request_id is not None:
            raise ValueError("request_id is only valid when message is present")
        if message is not None and request_id is None:
            raise ValueError("message admission requires request_id")
        async with self._uow_factory() as uow:
            session = await uow.session.get_by_id(session_id, scope=owner_scope)
            planned = (
                _with_skill_request(session.model_copy(deep=True), skill_id, skill_bindings)
                if session
                else None
            )
            effective_skill_id = planned.skill_id if planned else None
            skill = (
                await uow.skill.get_by_id(effective_skill_id, scope=owner_scope)
                if effective_skill_id
                else None
            )
            # P3-11: the other bound skills the Run may load (visible and enabled
            # now; admission freezes their metadata), in binding order.
            loadable_skill_ids = []
            for loadable_id in planned.loadable_skill_ids() if planned else ():
                loadable = await uow.skill.get_by_id(loadable_id, scope=owner_scope)
                if loadable is None and skill_bindings is not None:
                    # A binding this request names must be visible to the caller.
                    raise ValueError("skill does not exist or is disabled")
                if loadable is not None and loadable.enabled:
                    loadable_skill_ids.append(loadable_id)
            attachment_files = []
            for file_id in _attachment_ids(attachments):
                file = await uow.file.get_by_id(file_id, scope=owner_scope)
                if file is None:
                    raise ValueError(f"attachment does not exist or is not accessible: {file_id}")
                attachment_files.append(file)
        if session is None:
            raise ValueError("session does not exist")
        if effective_skill_id and (skill is None or not skill.enabled):
            raise ValueError("skill does not exist or is disabled")
        if attachment_files and not message:
            raise ValueError("attachments require a message")
        effective_model_id = _effective_id(model_id, session.model_id)
        if effective_model_id is None and skill is not None:
            effective_model_id = skill.recommended_model_id
        resolved_mode = mode or session.mode
        private_attachments = [_private_attachment(file) for file in attachment_files]
        public_attachments = [_public_attachment(file) for file in attachment_files]
        resource_bindings = [
            {**binding.model_dump(mode="json"), "is_current": True}
            for binding in session.resource_bindings
        ]

        cursor = latest_event_id
        conversation: list[dict[str, str]] = []
        if cursor is None and message is not None:
            current = await self.list_events(
                session_id,
                owner_scope=owner_scope,
                latest=True,
                limit=1,
            )
            cursor = current.events[-1].cursor if current.events else None
        if message is not None and self._context_sources_factory is None:
            history = await self.list_events(
                session_id,
                owner_scope=owner_scope,
                latest=True,
                limit=100,
            )
            conversation = [
                {
                    "role": str(event.payload["role"]),
                    "content": str(event.payload["message"]),
                }
                for event in history.events
                if event.event_type == "message"
                and event.payload.get("role") in {"user", "assistant"}
                and isinstance(event.payload.get("message"), str)
            ]

        admitted_run_id: UUID | None = session.active_execution_run_id
        if message is not None:
            async with self._uow_factory() as uow:
                locked_session = await uow.session.lock_by_id(
                    session_id,
                    scope=owner_scope,
                )
                if locked_session is None:
                    raise ValueError("session does not exist")
                if locked_session.active_execution_run_id is not None:
                    if locked_session.active_execution_request_id != request_id:
                        raise ValueError("session already has an active Run")
                    admitted_run_id = locked_session.active_execution_run_id
                else:

                    async def context_input(payload, definition):
                        if payload.get("thinking_enabled") is True and context_enabled(definition):
                            await self._require_reasoning_passthrough(
                                owner_scope,
                                payload.get("model_id"),
                                output_tokens=definition.context_policy.main_output_tokens,
                            )
                        sources = self._context_sources_factory(uow)
                        payload = dict(payload)
                        payload.pop("_context_boundary", None)
                        if context_enabled(definition):
                            cut = await sources.freeze(
                                owner_scope, session_id, request_id=request_id
                            )
                            payload.update(
                                conversation=[], _context_boundary=cut.model_dump(mode="json")
                            )
                        else:
                            payload["conversation"] = await sources.legacy_conversation(
                                owner_scope, session_id
                            )
                        return payload

                    if model_id is not None:
                        locked_session.model_id = model_id or None
                    _with_skill_request(locked_session, skill_id, skill_bindings)
                    if thinking_enabled is not None:
                        locked_session.thinking_enabled = thinking_enabled
                    if mode is not None:
                        locked_session.mode = mode
                    locked_session.latest_message = message
                    locked_session.latest_message_at = timestamp or datetime.now(UTC)
                    for file in attachment_files:
                        await uow.session.add_file(session_id, file)
                    idempotency_key = f"session:{session_id}:request:{request_id}"
                    admitted_run_id = await self._admission.admit(
                        family=(
                            RunFamily.ASK if resolved_mode == SessionMode.ASK else RunFamily.AGENT
                        ),
                        source_entity_type="session",
                        source_entity_id=session_id,
                        owner_scope=owner_scope,
                        private_input={
                            "message": message,
                            "attachments": private_attachments,
                            "model_id": effective_model_id,
                            "skill_id": effective_skill_id,
                            "temperature_override": (
                                skill.agent_params.temperature_override
                                if skill is not None
                                else None
                            ),
                            "thinking_enabled": (
                                thinking_enabled
                                if thinking_enabled is not None
                                else session.thinking_enabled
                            ),
                            "session_id": session_id,
                            "mode": resolved_mode.value,
                            "operator_scope": session.operator_scope,
                            "operator_domains": list(session.operator_domains),
                            "conversation": conversation,
                            "resource_bindings": resource_bindings,
                            **(
                                {"skill_bindings": loadable_skill_ids} if loadable_skill_ids else {}
                            ),
                        },
                        public_input={
                            "role": "user",
                            "message": message,
                            "attachments": public_attachments,
                            "resource_bindings": resource_bindings,
                        },
                        idempotency_key=idempotency_key,
                        command_sink=uow.execution_commands,
                        inference_read_context=uow,
                        **(
                            {"input_adapter": context_input}
                            if self._context_sources_factory is not None
                            else {}
                        ),
                    )
                    locked_session.attach_run(admitted_run_id, request_id)
                    await uow.session.save(locked_session)
                await uow.commit()

        # Event-driven fan-out. The first pass is an unconditional catch-up
        # query that drains everything already persisted; thereafter the loop
        # blocks on the Redis ``execution.events`` wake-up stream and only
        # re-queries the DB when hinted (or when the long fallback timeout
        # fires, guarding against a lost hint). With no wake-up port injected
        # it falls back to the legacy fixed-interval poll unchanged.
        idle = 0.0
        wakeup_cursor = "$"
        while True:
            page = await self.list_events(
                session_id,
                owner_scope=owner_scope,
                run_id=admitted_run_id,
                after=cursor,
                limit=100,
            )
            if page.events:
                idle = 0.0
                for event in page.events:
                    cursor = event.cursor
                    yield event
                    if _is_terminal(event):
                        return
                continue
            if self._events_wakeup is None:
                await asyncio.sleep(self._poll_interval)
                idle += self._poll_interval
            else:
                wakeup_cursor, waited = await self._await_events(wakeup_cursor)
                idle += waited
            if idle >= self._idle_timeout:
                return

    async def _require_reasoning_passthrough(self, owner_scope, model_id, *, output_tokens) -> None:
        """Thinking replays signed reasoning, so every candidate must pass it through.

        Each candidate must also declare a thinking mode; budget mode needs a
        budget that fits the Run's frozen output cap. The combination is rejected as a whole; an unsupported
        fallback is never silently dropped from the candidate chain.
        """
        candidates = (
            await self._reasoning_candidates(owner_scope, model_id)
            if self._reasoning_candidates is not None
            else ()
        )
        if not candidates or any(
            item.capabilities.reasoning_passthrough is not True
            or item.thinking_mode is None
            or (
                item.thinking_mode == "budget"
                and (
                    item.thinking_budget_tokens is None
                    or item.thinking_budget_tokens >= output_tokens
                )
            )
            for item in candidates
        ):
            raise ValueError("CONTEXT_REASONING_PASSTHROUGH_UNSUPPORTED")

    async def _await_events(self, cursor: str) -> tuple[str, float]:
        """Block on the outbox ``execution.events`` wake-up stream until a hint
        arrives or the fallback timeout elapses.

        Returns the advanced stream cursor and the wall-clock seconds waited so
        the caller can account idle time toward the connection idle budget. The
        stream is global, so unrelated events also wake us; rapid wakeups are
        coalesced to the base poll interval so a busy system can never drive a
        single session's DB re-query rate above the legacy cadence. On Redis
        unavailability it paces with a short sleep instead of hot-looping.
        """
        assert self._events_wakeup is not None
        started = time.monotonic()
        batch = await self._events_wakeup.read_broadcast(
            cursor,
            block_milliseconds=int(self._fallback_poll * 1000),
        )
        if not batch.connectivity.available:
            await asyncio.sleep(self._poll_interval)
            return cursor, time.monotonic() - started
        elapsed = time.monotonic() - started
        if elapsed < self._poll_interval:
            await asyncio.sleep(self._poll_interval - elapsed)
            elapsed = time.monotonic() - started
        return batch.cursor, elapsed

    async def list_events(
        self,
        session_id: str,
        *,
        owner_scope: OwnerScope,
        run_id: UUID | None = None,
        after: str | None = None,
        before: str | None = None,
        latest: bool = False,
        limit: int = 100,
    ) -> PublicEventPage:
        return await self._public.list_events(
            source_entity_type="session",
            source_entity_id=session_id,
            owner_scope=owner_scope,
            run_id=run_id,
            after=after,
            before=before,
            latest=latest,
            limit=limit,
        )

    async def stop_session(
        self,
        session_id: str,
        *,
        owner_scope: OwnerScope,
    ) -> None:
        run_id = await self._run_projection.latest_active_run_id(
            source_entity_type="session",
            source_entity_id=session_id,
            owner_scope=owner_scope,
        )
        if run_id is None:
            async with self._uow_factory() as uow:
                session = await uow.session.get_by_id(
                    session_id,
                    scope=owner_scope,
                )
            run_id = session.active_execution_run_id if session else None
        if run_id is None:
            return
        # Withdraw the Run's authority first: from here no approved call sends.
        # A failed revocation never blocks the cancellation itself.
        try:
            await self.revoke_grant(run_id, owner_scope=owner_scope, reason="run_cancelled")
        except Exception:
            logger.warning(
                "grant revocation failed before cancelling run %s", run_id, exc_info=True
            )
        owner_user_id, team_id = self._scope_parts(owner_scope)
        await self._commands.submit(
            RegisteredCommand(
                command_id=uuid5(
                    NAMESPACE_URL,
                    f"opencitadel:session-cancel:{run_id}",
                ),
                command_type="CancelRun",
                run_id=run_id,
                expected_stream_version=None,
                payload={"reason": "requested_by_user"},
            ),
            CommandContext(
                owner_user_id=owner_user_id,
                team_id=team_id,
                correlation_id=UUID(str(run_id)),
                causation_id=None,
                issued_at=datetime.now(UTC),
            ),
        )

    async def revoke_grant(
        self,
        run_id: UUID | str,
        *,
        owner_scope: OwnerScope,
        reason: str = "requested_by_user",
        principal: Principal | None = None,
    ) -> bool:
        """Revoke the Run's delegated grant and record ``RevokeGrant`` atomically.

        The grant row (read under the caller's scope; another workspace's Run
        is invisible) is marked revoked in the transaction that writes the
        command, so a send that already holds the grant finishes first and
        every later one fails closed. False when the Run has no live grant.

        ``principal`` (the user revocation API): only the Run's requester or
        an owner/admin of the Run's team may revoke (``ForbiddenError``); a Run
        not visible in the caller's workspace is ``NotFoundError``. A
        send still holding the grant past the lock timeout is a
        ``ConflictError`` (retry once it returned).
        """
        if self._run_principals is None:
            return False
        if principal is not None and principal.is_auditor:
            raise ForbiddenError()
        run = UUID(str(run_id))
        owner_user_id, team_id = self._scope_parts(owner_scope)
        async with self._uow_factory() as uow:
            store = self._run_principals(uow)
            if principal is not None and not await self._may_revoke(uow, store, run, principal):
                raise ForbiddenError("Only the Run's requester or a team admin may revoke it")
            try:
                grant = await store.grant_for(run, for_update=True)
            except RunGrantBusyError as error:
                raise ConflictError("A tool call of this Run is being sent; retry") from error
            if grant is None or not await store.revoke(grant.grant_id, reason):
                return False
            await self._commands.submit(
                RegisteredCommand(
                    command_id=uuid5(NAMESPACE_URL, f"opencitadel:grant-revoke:{grant.grant_id}"),
                    command_type="RevokeGrant",
                    run_id=run,
                    expected_stream_version=None,
                    payload={
                        "grant_id": str(grant.grant_id),
                        "epoch": grant.epoch,
                        "reason": reason,
                    },
                ),
                CommandContext(
                    owner_user_id=owner_user_id,
                    team_id=team_id,
                    correlation_id=run,
                    causation_id=None,
                    issued_at=datetime.now(UTC),
                ),
                sink=uow.execution_commands,
            )
            await uow.commit()
        return True

    @staticmethod
    async def _may_revoke(uow, store, run: UUID, principal: Principal) -> bool:
        owner = await store.principal_for(run)
        if owner is None:
            # Another workspace's Run (RLS hides it) or a Run without a grant.
            raise NotFoundError("Run not found")
        if owner.requester_user_id == principal.user_id:
            return True
        if owner.team_id is None:
            return False
        member = await uow.team.get_member(owner.team_id, principal.user_id)
        return member is not None and member.role in {TeamRole.OWNER, TeamRole.ADMIN}

    async def decide_approval(
        self,
        *,
        approval_id: UUID,
        owner_scope: OwnerScope,
        decision: str,
        principal: Principal,
        feedback: str = "",
        actor_ip: str = "",
        service_key: ServiceKeyApprover | None = None,
    ) -> UUID:
        """Submit one verdict (or T2 quorum vote) and its audit entry atomically.

        The approver lock, the eligibility read, the ``DecideApproval`` command
        and the ``agent_approval_{decision}`` audit outbox entry share one
        transaction: a failed audit write leaves no decision behind.

        ``service_key``: a service key decides (decision ⑦, T0/T1 only);
        ``principal`` is then its approver identity ``service_key:<id>``, which
        the command and the audit entry record as the actor.
        """
        if service_key is not None and principal.user_id != service_key.approver_id:
            raise ValueError("a service key decides only as its own approver identity")
        if decision not in _APPROVAL_VERDICTS:
            raise ValueError(
                "approval decision must be approved, rejected or declined_with_feedback"
            )
        # One projected row carries the Run and the frozen policy fields.
        entry = await self._run_projection.pending_approval(
            approval_id=approval_id, owner_scope=owner_scope
        )
        if entry is None:
            raise ValueError("pending approval does not exist")
        run_id = entry.run_id
        gate = self._require_approval_gate()
        owner_user_id, team_id = self._scope_parts(owner_scope)
        async with self._uow_factory() as uow:
            subject_digest = await uow.execution_usage.approval_subject(
                owner_scope, run_id, approval_id
            )
            # Checked under the approver lock of the transaction that writes
            # the decision, so a concurrent standing change cannot slip in;
            # a quorum vote also re-confirms every earlier voter there.
            votes = await gate.authorize(
                uow,
                actor=principal,
                owner_scope=owner_scope,
                run_id=run_id,
                approvals=(entry,),
                verdicts=(decision,),
                service_key=service_key,
            )
            vote = votes.get(approval_id, QuorumVote())
            command_id = uuid5(NAMESPACE_URL, _decision_identity(entry, decision, principal, vote))
            await self._commands.submit(
                RegisteredCommand(
                    command_id=command_id,
                    command_type="DecideApproval",
                    command_schema_version=4,
                    run_id=run_id,
                    expected_stream_version=None,
                    payload={
                        "approval_id": str(approval_id),
                        "decision": decision,
                        "actor_user_id": principal.user_id,
                        "feedback": feedback,
                        "expected_subject_digest": subject_digest,
                        "batch_id": None,
                        "revoked_approvers": list(vote.revoked),
                    },
                ),
                CommandContext(
                    owner_user_id=owner_user_id,
                    team_id=team_id,
                    correlation_id=run_id,
                    causation_id=None,
                    issued_at=datetime.now(UTC),
                ),
                sink=uow.execution_commands,
            )
            await uow.approval_audit.append(
                dedupe_key=str(command_id),
                run_id=run_id,
                owner_scope=owner_scope,
                log=AuditLog(
                    actor_user_id=principal.user_id,
                    actor_ip=actor_ip,
                    action=f"agent_approval_{decision}",
                    resource_type="run",
                    resource_id=str(run_id),
                    team_id=team_id,
                    metadata={
                        **_decision_audit(entry, decision, feedback, vote),
                        **(
                            {
                                "approver": {
                                    "type": "service_key",
                                    "service_key_id": service_key.key_id,
                                    "owner_user_id": service_key.owner_user_id,
                                }
                            }
                            if service_key is not None
                            else {}
                        ),
                    },
                ),
            )
            await uow.commit()
        return run_id

    def _require_approval_gate(self) -> ApprovalDecisionGate:
        if self._approval_gate is None:
            raise ApprovalForbidden("APPROVER_NOT_ELIGIBLE")
        return self._approval_gate

    async def decide_approval_batch(
        self,
        *,
        batch_id: UUID,
        owner_scope: OwnerScope,
        decisions: Sequence[BatchDecisionInput],
        principal: Principal,
        actor_ip: str = "",
    ) -> ApprovalBatchDecisionOutcome:
        """Decide several approvals of one batch with one atomic command.

        Items are resolved against the batch's projected pending approvals in
        the reviewer's scope: an unknown or already decided invocation (one of
        another batch or Run included) is ``not_pending`` and reveals nothing
        about it; a subject digest that no longer matches is
        ``subject_changed`` and stays pending. The remaining items go into a
        single ``DecideApprovalBatch``, which the Run applies all-or-nothing;
        each of them must pass approver eligibility with its own tier, and one
        refused item refuses the whole decision (``ApprovalForbidden``). A T2
        item is a quorum vote: it carries the earlier voters found ineligible and,
        short of its quorum, stays pending while the other items settle. The
        ``agent_approval_batch_decided`` audit outbox entry is written in the
        same transaction as the command and the approver lock.
        """
        if not decisions:
            raise ValueError("approval batch decision requires at least one item")
        if any(item.decision not in _APPROVAL_VERDICTS for item in decisions):
            raise ValueError(
                "approval decision must be approved, rejected or declined_with_feedback"
            )
        pending = await self._run_projection.pending_approvals_for_batch(
            batch_id=batch_id,
            owner_scope=owner_scope,
        )
        if not pending:
            raise ValueError("approval batch has no pending approval")
        run_ids = {entry.run_id for entry in pending}
        if len(run_ids) != 1:
            raise ValueError("approval batch spans more than one Run")
        run_id = next(iter(run_ids))
        by_invocation = {
            entry.invocation_id: entry for entry in pending if entry.invocation_id is not None
        }
        results: list[BatchDecisionOutcome] = []
        accepted: list[dict[str, object]] = []
        accepted_entries: list = []
        for item in decisions:
            entry = by_invocation.get(item.invocation_id)
            if entry is None:
                results.append(BatchDecisionOutcome(item.invocation_id, None, "not_pending"))
                continue
            if item.expected_subject_digest != entry.subject_digest:
                results.append(
                    BatchDecisionOutcome(item.invocation_id, entry.approval_id, "subject_changed")
                )
                continue
            results.append(BatchDecisionOutcome(item.invocation_id, entry.approval_id, "applied"))
            accepted_entries.append(entry)
            accepted.append(
                {
                    "approval_id": str(entry.approval_id),
                    "expected_subject_digest": entry.subject_digest,
                    "decision": item.decision,
                    "feedback": item.feedback,
                }
            )
        outcome = ApprovalBatchDecisionOutcome(
            run_id=run_id, batch_id=batch_id, results=tuple(results)
        )
        if not accepted:
            return outcome
        gate = self._require_approval_gate()
        owner_user_id, team_id = self._scope_parts(owner_scope)
        async with self._uow_factory() as uow:
            votes = await gate.authorize(
                uow,
                actor=principal,
                owner_scope=owner_scope,
                run_id=run_id,
                approvals=tuple(accepted_entries),
                verdicts=tuple(str(item["decision"]) for item in accepted),
            )
            seen: dict[str, list[str]] = {}
            audited: list[dict[str, object]] = []
            for item, entry in zip(accepted, accepted_entries, strict=True):
                vote = votes.get(UUID(str(item["approval_id"])), QuorumVote())
                item["revoked_approvers"] = list(vote.revoked)
                if vote.voters:
                    seen[str(item["approval_id"])] = list(vote.voters)
                audited.append(
                    _decision_audit(entry, str(item["decision"]), str(item["feedback"]), vote)
                )
            decided = sorted(accepted, key=lambda value: str(value["approval_id"]))
            # Every item now carries ``revoked_approvers`` (``[]`` when none), so
            # every batch identity hashes it, quorum or not. The earlier votes a
            # quorum item was cast against are hashed too: a re-vote after a
            # drop is a new command. A retried T2 vote whose first command
            # reached the inbox is refused 403 QUORUM_DUPLICATE_APPROVER above.
            identity = hashlib.sha256(
                json.dumps(
                    {"decisions": decided, "voters": seen} if seen else decided,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            command_id = uuid5(
                NAMESPACE_URL,
                f"opencitadel:approval-batch:{batch_id}:{principal.user_id}:{identity}",
            )
            await self._commands.submit(
                RegisteredCommand(
                    command_id=command_id,
                    command_type="DecideApprovalBatch",
                    command_schema_version=2,
                    run_id=run_id,
                    expected_stream_version=None,
                    payload={
                        "batch_id": str(batch_id),
                        "actor_user_id": principal.user_id,
                        "decisions": accepted,
                    },
                ),
                CommandContext(
                    owner_user_id=owner_user_id,
                    team_id=team_id,
                    correlation_id=run_id,
                    causation_id=None,
                    issued_at=datetime.now(UTC),
                ),
                sink=uow.execution_commands,
            )
            await uow.approval_audit.append(
                dedupe_key=str(command_id),
                run_id=run_id,
                owner_scope=owner_scope,
                log=AuditLog(
                    actor_user_id=principal.user_id,
                    actor_ip=actor_ip,
                    action="agent_approval_batch_decided",
                    resource_type="run",
                    resource_id=str(run_id),
                    team_id=team_id,
                    metadata={"batch_id": str(batch_id), "decisions": audited},
                ),
            )
            await uow.commit()
        return outcome

    async def refresh_tool_intent(
        self,
        *,
        run_id,
        activity_id,
        owner_scope: OwnerScope,
        principal: Principal,
        expected_subject_digest,
        reason,
        idempotency_key,
    ):
        if principal.is_auditor:
            raise ForbiddenError()
        refresh_id = uuid5(
            NAMESPACE_URL,
            f"opencitadel:tool-intent-refresh:{owner_scope.team_id or owner_scope.user_id}:{run_id}:{idempotency_key}",
        )
        owner_user_id, team_id = self._scope_parts(owner_scope)
        auth = AuthorizationContext.for_principal(principal, scope=owner_scope)
        async with self._uow_factory(auth) as uow:
            try:
                await uow.execution_usage.authorize_principal(owner_scope, principal, lock=True)
                # Renewal cannot silently replace the Run's signed requester.
                await uow.execution_usage.invocation_authority(owner_scope, run_id, lock=True)
            except PermissionError as error:
                raise ForbiddenError("Current Run authorization is no longer valid") from error
            await uow.execution_usage.tool_intent_refresh_target(
                owner_scope, run_id, activity_id, expected_subject_digest
            )
            try:
                await self._commands.submit(
                    RegisteredCommand(
                        command_id=refresh_id,
                        command_type="RefreshToolIntent",
                        run_id=run_id,
                        expected_stream_version=None,
                        payload={
                            "refresh_id": str(refresh_id),
                            "activity_id": str(activity_id),
                            "expected_subject_digest": expected_subject_digest,
                            "actor_user_id": principal.user_id,
                            "reason": reason,
                        },
                    ),
                    CommandContext(
                        owner_user_id=owner_user_id,
                        team_id=team_id,
                        correlation_id=run_id,
                        causation_id=None,
                        issued_at=datetime.now(UTC),
                    ),
                    sink=uow.execution_commands,
                )
            except ValueError as error:
                raise ConflictError(
                    "Refresh request identity was reused with a different intent"
                ) from error
            await uow.commit()
        return {"command_id": refresh_id, "status": "pending"}

    async def tool_intent_refresh_status(
        self, *, run_id, activity_id, command_id, owner_scope, principal
    ):
        async with self._uow_factory(
            AuthorizationContext.for_principal(principal, scope=owner_scope)
        ) as uow:
            return await uow.execution_usage.tool_intent_refresh_status(
                owner_scope, run_id, activity_id, command_id
            )

    async def shutdown(self) -> None:
        """The API facade owns no background tasks or Redis resources."""

    @staticmethod
    def _scope_parts(owner_scope: OwnerScope) -> tuple[str | None, str | None]:
        if owner_scope.team_id is not None:
            return None, owner_scope.team_id
        return owner_scope.user_id, None


def _with_skill_request(
    session: Session, skill_id: str | None, skill_bindings: list[SkillBinding] | None
) -> Session:
    """Apply a chat request's skill switch to ``session`` (bindings, then ``skill_id``).

    ``skill_bindings`` replaces the whole set; an old client's ``skill_id``
    re-points the primary (``""`` clears it), keeping the other bindings.
    """
    if skill_bindings is not None:
        session.set_skill_bindings(list(skill_bindings))
    if skill_id is not None:
        session.set_primary_skill(skill_id or None)
    return session


def _effective_id(requested: str | None, persisted: str | None) -> str | None:
    if requested == "":
        return None
    return requested if requested is not None else persisted


def _attachment_ids(attachments: list[str] | None) -> tuple[str, ...]:
    raw = attachments or []
    if len(raw) > 10:
        raise ValueError("at most 10 attachments are allowed")
    if any(not isinstance(file_id, str) or not file_id.strip() for file_id in raw):
        raise ValueError("attachment IDs must be non-empty strings")
    return tuple(dict.fromkeys(file_id.strip() for file_id in raw))


def _attachment_filename(file: File) -> str:
    basename = file.filename.replace("\\", "/").rsplit("/", 1)[-1]
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", basename).strip("._")
    return f"{file.id}-{safe or 'attachment'}"


def _public_attachment(file: File) -> dict[str, object]:
    return {
        "file_id": file.id,
        "filename": file.filename,
        "mime_type": file.mime_type,
        "size": file.size,
    }


def _private_attachment(file: File) -> dict[str, object]:
    return {
        **_public_attachment(file),
        "sandbox_path": f"/home/ubuntu/uploads/{_attachment_filename(file)}",
    }


__all__ = [
    "AgentService",
    "ApprovalBatchDecisionOutcome",
    "BatchDecisionInput",
    "BatchDecisionOutcome",
]
