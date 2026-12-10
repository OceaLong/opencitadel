"""Formal facts a delegating parent may observe about its child Runs (P3-07)."""

from sqlalchemy import text

from app.application.execution.activities.child_run import (
    CONTEXT_SOURCE_NOT_IN_CLOSURE,
    DELEGATION_SOURCE_UNSUPPORTED,
    ChildRunOutcome,
)
from app.application.execution.context_objects import ContextObjectStore
from app.domain.execution.context_index import OriginalContentIndex
from app.domain.execution.run import RunStatus
from app.domain.models.authorization import AuthorizationContext
from app.infrastructure.execution.verified_run_loader import PostgresVerifiedRunLoader

# Bytes of the child's final answer read for the parent's inline summary.
DELEGATION_SUMMARY_MAX_BYTES = 32768


class PostgresDelegationReader:
    def __init__(self, *, uow_factory, context_reads, objects, storage) -> None:
        self._uow_factory = uow_factory
        self._context_reads = context_reads
        self._objects = objects
        self._storage = storage

    async def delegated_sources(self, context, request, handles, *, limit):
        del request  # the lineage is bound through the Activity context
        try:
            return await self._context_reads.delegated_sources(context, handles, limit=limit)
        except ValueError as error:
            if str(error) == DELEGATION_SOURCE_UNSUPPORTED:
                raise
            # No verifiable originating manifest, or a handle it does not
            # name: nothing is inside its closure.
            raise ValueError(CONTEXT_SOURCE_NOT_IN_CLOSURE) from error

    @staticmethod
    async def parent_open(work, *, parent_run_id, owner_scope) -> bool:
        """Whether the parent may still admit a child, in the admission transaction (P3-07).

        Takes the parent scope's append lock (the one every event append
        holds), so a cancellation either committed before this read -- a
        terminal event, or a CancelRun waiting in the parent's inbox, refuses
        the child -- or appends only after this admission commits; its cascade
        then reaches a child whose CreateRun is already queued.
        """
        from app.infrastructure.execution.postgres_event_store import PostgresEventStore

        session = work.db_session
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {
                "key": PostgresEventStore._scope_advisory_lock_key(
                    None if owner_scope.team_id else owner_scope.user_id, owner_scope.team_id
                )
            },
        )
        closed = await session.scalar(
            text(
                "SELECT 1 FROM execution_events WHERE stream_type='run' AND stream_id=:run "
                "AND event_type IN ('RunCancelled', 'RunFailed', 'RunCompleted') LIMIT 1"
            ),
            {"run": str(parent_run_id)},
        )
        if closed is not None:
            return False
        cancelling = await session.scalar(
            text(
                "SELECT 1 FROM execution_command_inbox WHERE stream_type='run' "
                "AND stream_id=:run AND command_type='CancelRun' "
                "AND status IN ('received', 'processing', 'accepted') LIMIT 1"
            ),
            {"run": str(parent_run_id)},
        )
        return cancelling is None

    async def child_outcome(self, *, child_run_id, owner_scope) -> ChildRunOutcome | None:
        async with self._uow_factory(AuthorizationContext.system("execution-kernel")) as work:
            loaded = await PostgresVerifiedRunLoader(work.db_session).load(
                child_run_id,
                owner_scope=(
                    None if owner_scope.team_id else owner_scope.user_id,
                    owner_scope.team_id,
                ),
            )
            state = loaded.replay.state
            if state.status == RunStatus.NEW:
                # Admitted (its CreateRun waits in the inbox) or not admitted.
                pending = await work.db_session.scalar(
                    text(
                        "SELECT 1 FROM execution_command_inbox WHERE stream_type='run' "
                        "AND stream_id=:run AND command_type='CreateRun' LIMIT 1"
                    ),
                    {"run": str(child_run_id)},
                )
                if pending is None:
                    return None
                return ChildRunOutcome(child_run_id=child_run_id, status=RunStatus.NEW)
        summary = (
            await self._summary(state.result_ref)
            if state.status == RunStatus.COMPLETED and state.result_ref
            else None
        )
        return ChildRunOutcome(
            child_run_id=child_run_id,
            status=state.status,
            wait_reason=state.wait_reason,
            failure_code=state.failure_code,
            result_ref=state.result_ref,
            usage_total=state.usage_total,
            summary=summary,
        )

    async def _summary(self, result_ref: str) -> str:
        """The head of the child's final answer, read bounded (never the whole object)."""
        body = await self._objects.load_result_bounded(result_ref)
        if "_context_index" in body:
            index = OriginalContentIndex.model_validate(body["_context_index"])

            async def before_read(_index):
                return None

            data, _following = await ContextObjectStore(self._storage).read_span(
                index, limit=DELEGATION_SUMMARY_MAX_BYTES, before_read=before_read
            )
            return data.decode("utf-8")  # read_span ends on a character boundary
        message = body.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        return content if isinstance(content, str) else ""


__all__ = ["PostgresDelegationReader"]
