"""Bind an internal read_source call to the model that formally requested it."""

from sqlalchemy import text

from app.application.execution import activity_types
from app.domain.execution.context_models import ContextCompilation
from app.domain.execution.tool_contract import ToolApprovalSubject
from app.domain.models.authorization import AuthorizationContext
from app.infrastructure.execution.context_delegated_source import (
    DELEGABLE_KINDS,
    DELEGABLE_PREFIXES,
)
from app.infrastructure.execution.verified_run_loader import PostgresVerifiedRunLoader


class ContextReadService:
    def __init__(self, *, uow_factory, objects, pages):
        self.uow_factory, self.objects, self.pages = uow_factory, objects, pages

    async def read_for_activity(self, context, *, source_id, cursor=None, limit=8192):
        manifest = await self._originating_manifest(
            context, activity_types.TOOL_CALL, tool_name="context_read_source"
        )
        return await self.pages.read(manifest, source_id=source_id, cursor=cursor, limit=limit)

    async def delegated_sources(self, context, handles, *, limit):
        """Freeze delegated handles against the originating model turn's manifest (P3-07).

        For a ``child_run.start`` (delegation) Activity: the manifest the
        delegating model turn was prepared from, bound by the same lineage as
        ``read_for_activity``. Each handle must name a source of its closure
        (``CONTEXT_SOURCE_NOT_IN_CLOSURE``) of a delegable kind
        (``DELEGATION_SOURCE_UNSUPPORTED``); its first ``limit`` bytes are read
        under one validation of the whole closure, as read_source reads them.
        """
        manifest = await self._originating_manifest(context, activity_types.CHILD_RUN_START)
        refs = []
        for handle in handles:
            ref = manifest.resolve_handle(handle) if isinstance(handle, str) else None
            if ref is None or ref.scope_key != manifest.boundary.scope_key:
                raise ValueError("CONTEXT_SOURCE_NOT_IN_CLOSURE")
            if ref.kind not in DELEGABLE_KINDS or not ref.source_id.startswith(DELEGABLE_PREFIXES):
                raise ValueError("DELEGATION_SOURCE_UNSUPPORTED")
            refs.append(ref)
        values = []
        async with self.uow_factory(AuthorizationContext.system("execution-kernel")) as work:
            read = await self.pages.reader.bind_in_uow(work, manifest)
            for ref in refs:
                try:
                    text_value, _following, total = await read(ref, offset=0, limit=limit)
                except ValueError as error:
                    if str(error) == "CONTEXT_SOURCE_KIND_UNSUPPORTED":
                        raise ValueError("DELEGATION_SOURCE_UNSUPPORTED") from error
                    raise
                values.append(
                    {
                        "kind": ref.kind,
                        "parent_ref": ref.model_dump(mode="json"),
                        "text": text_value,
                        "total_bytes": total,
                    }
                )
        return {"boundary": manifest.boundary.model_dump(mode="json"), "sources": values}

    async def _originating_manifest(self, context, activity_type, *, tool_name=None):
        scope = context.run.owner_scope
        async with self.uow_factory(AuthorizationContext.system("execution-kernel")) as work:
            state = (
                await PostgresVerifiedRunLoader(work.db_session).load(
                    context.run.run_id,
                    owner_scope=(None if scope.team_id else scope.user_id, scope.team_id),
                    required_pin=context.run.definition_pin,
                )
            ).replay.state
            if (
                context.activity_id,
                activity_type,
                context.generation,
            ) not in state.requested_activities:
                raise ValueError("CONTEXT_SOURCE_READ_LINEAGE_INVALID")

            async def request(identity):
                return await work.db_session.scalar(
                    text(
                        "SELECT request_payload FROM execution_activity_tasks WHERE activity_id=:activity "
                        "AND aggregate_id=CAST(CAST(:run AS uuid) AS text) AND request_generation=:generation"
                    ),
                    {"activity": identity, "run": state.run_id, "generation": context.generation},
                )

            body = await request(context.activity_id)
            if not isinstance(body, dict) or not isinstance(body.get("subject"), dict):
                raise ValueError("CONTEXT_SOURCE_READ_LINEAGE_INVALID")  # noqa: TRY004 - stable failure code
            subject = ToolApprovalSubject.model_validate(body["subject"])
            call_id = body.get("tool_call", {}).get("call_id")
            if call_id != subject.tool_call_id or tool_name not in {None, subject.tool_name}:
                raise ValueError("CONTEXT_SOURCE_READ_LINEAGE_INVALID")
            model_id = subject.originating_activity_id
            if (
                model_id,
                activity_types.MODEL_CALL,
                context.generation,
            ) not in state.requested_activities or (
                model_id,
                "succeeded",
                context.generation,
            ) not in state.settled_activities:
                raise ValueError("CONTEXT_SOURCE_READ_LINEAGE_INVALID")
            model_request = await request(model_id)
            ref = model_request.get("context_ref") if isinstance(model_request, dict) else None
            if not isinstance(ref, str) or not any(
                result == ref
                and generation == context.generation
                and (identity, activity_types.CONTEXT_PREPARE, generation)
                in state.requested_activities
                and (identity, "succeeded", generation) in state.settled_activities
                for identity, generation, result, _, _ in state.activity_results
            ):
                raise ValueError("CONTEXT_SOURCE_READ_LINEAGE_INVALID")
            prepared = await self.objects.load_context_document(ref)
            manifest = ContextCompilation.model_validate(prepared.get("compilation")).manifest
            if (
                prepared.get("kind") != "context_prepare"
                or manifest is None
                or manifest.definition_pin != state.definition_pin
                or manifest.boundary.current_run_id != state.run_id
                or manifest.digest != model_request.get("context_digest")
                or not any(
                    tool.get("function", {}).get("name") == subject.tool_name
                    for tool in manifest.tools
                )
            ):
                raise ValueError("CONTEXT_SOURCE_READ_LINEAGE_INVALID")
        return manifest
