"""Bounded private context materialization from accepted cuts and formal results."""

from types import SimpleNamespace

from sqlalchemy import select, text

from app.application.execution import activity_types
from app.application.execution.context_collection import ContextInputCollectionStore
from app.application.execution.context_evidence import protocol_sources
from app.application.execution.context_handles import ContextHandles
from app.application.execution.context_system_prompt import context_system_prompt
from app.application.execution.loaded_skills import loaded_skills, with_loaded_skills
from app.application.execution.system_prompt import deferred_catalog_prompt
from app.application.execution.tool_exposure import (
    exposure_set,
    public_exposure,
    round_snapshot,
    system_prompt_catalog,
)
from app.application.ports.context_preparation import ContextCompilerInput
from app.domain.evaluation.context_profile import context_profiles
from app.domain.execution.context_models import (
    AcceptedContextCut,
    ContextBoundary,
    ContextCompilation,
    ContextMessage,
    ContextSource,
    ContextSourceRef,
    context_digest,
)
from app.domain.execution.context_summary import ContextCompactBinding, ContextSummary
from app.domain.execution.serialization import canonical_json_bytes
from app.domain.models.authorization import AuthorizationContext
from app.infrastructure.execution.context_activity_sources import ContextActivitySources
from app.infrastructure.execution.context_checkpoints import publish_completed_checkpoints
from app.infrastructure.execution.context_delegated_source import delegated_sources
from app.infrastructure.execution.context_effect_notes import current_effect_notes
from app.infrastructure.execution.context_formal_request import context_activity_request
from app.infrastructure.execution.context_original_lookup import OriginalLookup
from app.infrastructure.execution.context_original_reader import ContextOriginalReader
from app.infrastructure.execution.context_plan_source import head_plan_source
from app.infrastructure.execution.context_reasoning_sources import previous_round_reasoning
from app.infrastructure.execution.context_resource_authority import validate_input_resources
from app.infrastructure.execution.context_round_results import (
    previous_round_batch_digest,
    round_result_sources,
    round_tool_activities,
)
from app.infrastructure.execution.context_session_effects import session_effect_obligations
from app.infrastructure.execution.context_skill_source import loaded_skill_sources
from app.infrastructure.execution.context_source_reader import ContextSourceReader
from app.infrastructure.execution.models import ExecutionEventORM
from app.infrastructure.execution.postgres_context_checkpoint import PostgresContextCheckpointStore
from app.infrastructure.execution.postgres_context_sources import PostgresContextSources


class PostgresContextPreparation:
    def __init__(self, *, uow_factory, objects, storage, usage, tools, sources):
        self.uow_factory, self.objects, self.storage = uow_factory, objects, storage
        self.usage, self.tools, self.sources = usage, tools, sources

    async def materialize(self, request, context, payload, *, definition):
        policy, scope = definition.context_policy, context.run.owner_scope
        thinking = payload.get("thinking_enabled") is True
        candidates = await self.usage.candidates(scope, context)
        summary_candidates, _, _ = await self.usage.summary_authority(scope, context)
        if candidates is None:
            raise ValueError("CONTEXT_CANDIDATE_PROFILE_UNAVAILABLE")
        if thinking and any(
            (candidate.get("capabilities") or {}).get("reasoning_passthrough") is not True
            or candidate["settings"].get("thinking_mode") is None
            for candidate in candidates.proof["candidates"]
        ):
            # Admission rejects this combination; a frozen proof must agree.
            raise ValueError("CONTEXT_REASONING_PASSTHROUGH_UNSUPPORTED")
        current_round = request.input_payload.get("round")
        if type(current_round) is not int:
            current_round = None
        allow_tools = request.input_payload.get("allow_tools") is True
        catalog = (
            await self.tools.definitions(
                with_loaded_skills(payload, request.input_payload), context
            )
            if allow_tools
            else None
        )
        if catalog is not None:
            # P3-08 round-0 plan_required override; model.call applies the same.
            catalog = round_snapshot(catalog, request.input_payload)
        definitions = catalog.definitions if catalog else ()
        # Live catalogs only: replayed/isolated snapshots carry no plan (P3-06).
        plan = catalog.exposure if catalog else None
        if any(item.contract is None for item in definitions):
            raise ValueError("CONTEXT_TOOL_CONTRACT_INCOMPLETE")
        async with self.uow_factory(AuthorizationContext.system("execution-kernel")) as work:
            key = f"team:{scope.team_id}" if scope.team_id else f"user:{scope.user_id}"
            if context.run.source_entity_type == "session":
                cut = AcceptedContextCut.model_validate(payload.get("_context_boundary"))
            else:
                position = await work.db_session.scalar(
                    select(ExecutionEventORM.position).where(
                        ExecutionEventORM.owner_scope_key == key,
                        ExecutionEventORM.stream_type == "run",
                        ExecutionEventORM.stream_id == str(context.run.run_id),
                        ExecutionEventORM.stream_version == 1,
                    )
                )
                if position is None:
                    raise ValueError("CONTEXT_SOURCE_BOUNDARY_MISMATCH")
                cut = AcceptedContextCut(
                    scope_key=key,
                    collection_id=str(context.run.run_id),
                    through_position=position - 1,
                )
            boundary = ContextBoundary(
                **cut.model_dump(exclude={"format_version"}),
                current_input_digest=request.input_digest,
                current_run_id=context.run.run_id,
            )
            _, epoch, state, actual_input = await self.sources.open(work, boundary)
            await validate_input_resources(work, scope, payload)
            if (
                actual_input != payload
                or state.definition_pin != context.run.definition_pin
                or state.retry_generation != request.generation
                or (request.activity_id, activity_types.CONTEXT_PREPARE, request.generation)
                not in state.requested_activities
            ):
                raise ValueError("CONTEXT_PREPARATION_REQUEST_MISMATCH")
            actual = await work.db_session.scalar(
                text(
                    "SELECT request_payload FROM execution_activity_tasks WHERE activity_id=:activity "
                    "AND aggregate_id=CAST(CAST(:run AS uuid) AS text) AND request_generation=:generation"
                ),
                {
                    "activity": request.activity_id,
                    "run": state.run_id,
                    "generation": request.generation,
                },
            )
            if canonical_json_bytes(actual) != canonical_json_bytes(request.input_payload):
                raise ValueError("CONTEXT_PREPARATION_REQUEST_MISMATCH")
            if state.source_entity_type == "evaluation_judge":
                from app.infrastructure.execution.context_judge_authority import (
                    judge_context_sources,
                )

                sources = await judge_context_sources(
                    work, state, scope=scope, scope_key=key, epoch=epoch, request=request
                )
                if (
                    len(
                        canonical_json_bytes([source.model_dump(mode="json") for source in sources])
                    )
                    > policy.prepare_bytes
                ):
                    raise ValueError("CONTEXT_SOURCE_BYTES_EXCEEDED")
                judge_handles = ContextHandles(state).table(source.ref for source in sources)
                await work.commit()
                # Judge materials are protected in full: do not retrieve ambient
                # history, compact rubric anchors, or turn evidence into tools.
                return ContextCompilerInput(
                    pin=definition.pin,
                    boundary=boundary,
                    policy=policy,
                    candidates=context_profiles(
                        candidates, output_tokens=policy.main_output_tokens
                    ),
                    summary_candidates=context_profiles(
                        summary_candidates, output_tokens=policy.summary_output_tokens
                    ),
                    sources=sources,
                    handles=judge_handles,
                )
            collected, byte_count = [], 0

            def add(source):
                nonlocal byte_count
                byte_count += len(canonical_json_bytes(source.model_dump(mode="json")))
                if byte_count > policy.prepare_bytes or len(collected) >= 4096:
                    raise ValueError("CONTEXT_SOURCE_BYTES_EXCEEDED")
                collected.append(source)

            def fixed(identity, kind, content, *, current=False):
                message = ContextMessage(
                    role="system" if kind == "platform" else "user", content=content
                )
                digest = context_digest([message.model_dump(mode="json")])
                return ContextSource(
                    ref=ContextSourceRef(
                        source_id=f"{identity}:{state.run_id}",
                        scope_key=key,
                        run_id=state.run_id,
                        kind=kind,
                        digest=request.input_digest if current else digest,
                        formal_position=0,
                        authorization_epoch=epoch,
                    ),
                    messages=(message,),
                    messages_digest=digest,
                    protected=True,
                    current_task=current,
                )

            add(
                fixed(
                    "platform",
                    "platform",
                    context_system_prompt(payload, family=state.family.value),
                )
            )
            prompt = payload.get("message")
            if not isinstance(prompt, str) or not prompt.strip():
                raise ValueError("CONTEXT_CURRENT_INPUT_INVALID")
            add(fixed("input", "user", prompt, current=True))
            # P3-08: the recorded plan head only (one row by digest), protected.
            plan_source = await head_plan_source(
                work.db_session, scope, state, scope_key=key, epoch=epoch
            )
            if plan_source is not None:
                add(plan_source)
            # P3-11: each skill loaded by an earlier round, protected (catalog order).
            for skill_source in await loaded_skill_sources(
                work.db_session,
                scope,
                payload,
                loaded_skills(with_loaded_skills(payload, request.input_payload)),
                run_id=state.run_id,
                scope_key=key,
                epoch=epoch,
            ):
                add(skill_source)
            # P3-07: sources the delegating parent handed over, frozen in input.
            for delegated in delegated_sources(
                payload, run_id=state.run_id, scope_key=key, epoch=epoch
            ):
                add(delegated)
            from app.infrastructure.execution.context_file_authority import (
                attachment_source,
                validate_context_files,
            )

            files = await validate_context_files(work.db_session, scope, payload)
            # Model-visible names: Run-independent, never an internal source id.
            handles = ContextHandles(state, files=[item.file_id for item in files])
            text_attachments = set()
            for evidence in files:
                attachment = await attachment_source(
                    self.objects, evidence, run_id=state.run_id, scope_key=key, epoch=epoch
                )
                add(attachment)
                if evidence.representation == "text":
                    text_attachments.add(attachment.ref.source_id)
            # The current Run's ledger is append-only: one note per change, each
            # after the Activities settled when it was produced (never rewritten).
            for note in await current_effect_notes(
                work,
                self.objects,
                scope,
                boundary,
                state,
                generation=request.generation,
                epoch=epoch,
            ):
                add(note)
            for source in await session_effect_obligations(work, state, boundary, epoch=epoch):
                add(source)

            async def live(*_args):
                # sources.open holds the principal and membership locks until
                # this same transaction exits; no permission cache escapes it.
                return epoch

            await publish_completed_checkpoints(
                work,
                state,
                boundary,
                scope=scope,
                objects=self.objects,
                sources=self.sources,
            )
            checkpoint = await PostgresContextCheckpointStore(
                work.db_session,
                objects=self.objects,
                sources=self.sources,
            ).select(
                work,
                boundary,
                compiler_version=definition.compiler_version,
                authorization_epoch=epoch,
            )
            covered = set()
            if checkpoint is not None:
                for item in checkpoint.summaries:
                    closure = tuple(
                        ref.model_copy(update={"authorization_epoch": epoch})
                        for ref in item.original_closure
                    )
                    body = await self.objects.load_result_bounded(item.result_ref)
                    summary = ContextSummary.model_validate(body.get("summary"))
                    message = ContextMessage(role="user", content=summary.model_dump_json())
                    add(
                        ContextSource(
                            ref=ContextSourceRef(
                                source_id=f"checkpoint:{checkpoint.digest}:{item.activity_id}",
                                scope_key=key,
                                run_id=checkpoint.run_id,
                                kind="summary",
                                digest=item.result_digest,
                                formal_position=max(ref.formal_position for ref in closure),
                                authorization_epoch=epoch,
                            ),
                            messages=(message,),
                            messages_digest=context_digest([message.model_dump(mode="json")]),
                            original_closure=closure,
                        )
                    )
                    covered.update((ref.source_id, ref.digest) for ref in closure)
            original_lookups = ()
            lookup = (
                OriginalLookup(boundary, policy)
                if state.family.value == "ask" and policy.ask_retrievals
                else None
            )
            if payload.get("conversation"):
                raise ValueError("CONTEXT_COLLECTION_UNBOUND")
            if payload.get("_context_collection") is not None:
                if state.source_entity_type == "session":
                    raise ValueError("CONTEXT_SESSION_REQUIRES_FORMAL_CUT")
                store = ContextInputCollectionStore(self.objects)
                collection = store.bound(payload, run_id=state.run_id, scope_key=key)
                for page in collection.pages:
                    messages = await store.page(collection, page, limit=policy.read_bytes)
                    for ordinal, message in enumerate(messages, page.first):
                        source = store.source(collection, ordinal, message, epoch=epoch)
                        add(source)
                        if lookup is not None:
                            lookup.index.add(source.ref, message.content)
            if context.run.source_entity_type == "session":
                reader = ContextSourceReader(work.db_session, self.storage, authorizer=live)
                history = PostgresContextSources(
                    work.db_session, signing_secret=work.evaluation_budget.secret
                )
                cursor = None
                while True:
                    page = await history.page(cut, cursor=cursor, limit=100)
                    for descriptor in page.sources:
                        # Earlier Runs are named by their turn, oldest first.
                        handles.turn(descriptor.run_id)
                        if lookup is not None:
                            await lookup.add(reader, cut, descriptor, epoch=epoch)
                        if (descriptor.source_id, descriptor.object_digest) in covered:
                            continue
                        source = await reader.read(
                            cut,
                            descriptor,
                            limit=policy.read_bytes,
                            handle=handles.handle(descriptor),
                        )
                        if descriptor.kind == "assistant":
                            previous = await self.sources.source_state(
                                work, scope, boundary, descriptor.run_id
                            )
                            handles.bind(previous)
                            closure = await self.sources.answer_dependencies(
                                work, previous, descriptor.object_ref, epoch=epoch
                            )
                            source = source.model_copy(update={"original_closure": closure})
                        add(source)
                    cursor = page.next_cursor
                    if cursor is None:
                        break
            activity_sources, evidence = ContextActivitySources(self.objects, self.storage), []
            evidence_bytes = 0

            def note(item):
                nonlocal evidence_bytes
                evidence.append(item)
                evidence_bytes += len(
                    canonical_json_bytes(
                        {
                            "ref": item.ref.model_dump(mode="json"),
                            "message": item.message.model_dump(mode="json"),
                        }
                    )
                )
                if len(evidence) > 4096 or evidence_bytes + byte_count > policy.prepare_bytes:
                    raise ValueError("CONTEXT_SOURCE_BYTES_EXCEEDED")

            # v3 rounds: tool results come from the declared call_order with
            # typed placeholders, never from activity completion order.
            batched = definition.context_protocol_version >= 3
            round_tools = round_tool_activities(state) if batched else frozenset()
            kinds = {
                (identity, generation): kind
                for identity, kind, generation in state.requested_activities
            }
            for identity, generation, _, _, _ in state.activity_results:
                if generation != request.generation or kinds.get((identity, generation)) not in {
                    activity_types.MODEL_CALL,
                    activity_types.TOOL_CALL,
                    activity_types.RETRIEVAL_SEARCH,
                }:
                    continue
                if identity in round_tools:
                    continue
                note(
                    await activity_sources.read(
                        state,
                        identity,
                        generation,
                        scope_key=key,
                        epoch=epoch,
                        limit=policy.read_bytes,
                        before_read=live,
                    )
                )
            for record in state.rounds if batched else ():
                for item in await round_result_sources(
                    self.objects,
                    state,
                    round_index=record.round_index,
                    scope_key=key,
                    epoch=epoch,
                    read_limit=policy.read_bytes,
                    storage=self.storage,
                    before_read=live,
                ):
                    note(item)
            for source in protocol_sources(evidence):
                add(source)
            if thinking and current_round:
                # Only the immediately preceding model turn's reasoning continues.
                reasoning = await previous_round_reasoning(
                    self.objects,
                    state,
                    current_round=current_round,
                    scope_key=key,
                    epoch=epoch,
                    read_limit=policy.read_bytes,
                    storage=self.storage,
                    before_read=live,
                )
                if reasoning is not None:
                    add(reasoning)
            for source in await self.completed_summaries(work, state, boundary, epoch):
                add(source)
            if lookup is not None:
                # Summary and answer closures retain original tool/KB results,
                # including sources no longer present as recent protocol units.
                reader = ContextOriginalReader(
                    uow_factory=self.uow_factory,
                    sources=self.sources,
                    objects=self.objects,
                    storage=self.storage,
                )
                indexed = {item[0] for item in lookup.index.documents}
                refs = {}
                dependencies = {
                    source.ref.source_id: source.original_closure for source in collected
                }
                attachment_runs = {state.run_id}
                for source in collected:
                    for ref in (source.ref, *source.original_closure):
                        if (
                            ref.source_id.startswith("attachment:")
                            and ref.run_id not in attachment_runs
                        ):
                            owner = await self.sources.source_state(
                                work, scope, boundary, ref.run_id
                            )
                            original = await self.objects.load_input_bounded(
                                key=owner.semantic_payload["input_ref"],
                                expected_digest=owner.semantic_payload["input_digest"],
                                limit=policy.read_bytes,
                            )
                            files = await validate_context_files(work.db_session, scope, original)
                            text_attachments.update(
                                f"attachment:{owner.run_id}:{item.file_id}"
                                for item in files
                                if item.representation == "text"
                            )
                            attachment_runs.add(ref.run_id)
                        if (
                            ref.source_id.startswith(("activity:", "collection:", "formal:"))
                            or ref.source_id in text_attachments
                        ) and refs.setdefault(ref.source_id, ref) != ref:
                            raise ValueError("CONTEXT_SOURCE_IDENTITY_CONFLICT")
                missing = tuple(ref for ref in refs.values() if ref.source_id not in indexed)
                read_original = (
                    await reader.bind_in_uow(
                        work,
                        SimpleNamespace(boundary=boundary, policy=policy, original_closure=missing),
                    )
                    if missing
                    else None
                )
                for ref in missing:
                    if ref.source_id in indexed:
                        continue

                    async def read_span(offset, limit, *, selected=ref):
                        return await read_original(selected, offset=offset, limit=limit)

                    await lookup.add_original(ref, read_span)
                    indexed.add(ref.source_id)
                await self.bind_handles(work, scope, boundary, handles, collected, policy)
                matches, record = lookup.search(prompt, handles.handle)
                original_lookups = (record,)
                for source in matches:
                    closure = dependencies.get(source.ref.source_id, ())
                    # An answer already read from history carries its closure.
                    if (
                        source.ref.kind == "assistant"
                        and source.ref.source_id in lookup.descriptors
                        and source.ref.source_id not in dependencies
                    ):
                        descriptor = lookup.descriptors[source.ref.source_id]
                        previous = await self.sources.source_state(
                            work, scope, boundary, descriptor.run_id
                        )
                        closure = await self.sources.answer_dependencies(
                            work, previous, descriptor.object_ref, epoch=epoch
                        )
                    source = source.model_copy(update={"original_closure": closure})
                    old = next(
                        (item for item in collected if item.ref.source_id == source.ref.source_id),
                        None,
                    )
                    if old is not None:
                        # A lookup excerpt must not replace a complete tool protocol
                        # unit. Keep it as the source and protect the whole unit.
                        if any(message.tool_calls for message in old.messages):
                            source = old.model_copy(update={"protected": True})
                        collected.remove(old)
                        byte_count -= len(canonical_json_bytes(old.model_dump(mode="json")))
                    add(source)
            closure = {}
            for source in collected:
                for ref in (
                    source.original_closure
                    if source.ref.kind == "summary"
                    else (source.ref, *source.original_closure)
                ):
                    if closure.setdefault(ref.source_id, ref) != ref:
                        raise ValueError("CONTEXT_SOURCE_IDENTITY_CONFLICT")
            await self.sources.validate_in_uow(work, boundary, tuple(closure.values()))
            await self.bind_handles(work, scope, boundary, handles, collected, policy)
            names = handles.table((*(source.ref for source in collected), *closure.values()))
            await work.commit()
            return ContextCompilerInput(
                pin=definition.pin,
                boundary=boundary,
                policy=policy,
                candidates=context_profiles(candidates, output_tokens=policy.main_output_tokens),
                summary_candidates=context_profiles(
                    summary_candidates, output_tokens=policy.summary_output_tokens
                ),
                sources=tuple(collected),
                original_lookups=original_lookups,
                tools=tuple(item.tool_schema for item in definitions),
                tool_contract_digests=tuple(item.contract.digest for item in definitions),
                tool_contracts=tuple(item.contract for item in definitions),
                compactions_used=sum(
                    kind == activity_types.CONTEXT_COMPACT
                    for _, kind, _ in state.requested_activities
                ),
                round_batch_digest=previous_round_batch_digest(
                    state, request.input_payload.get("round")
                )
                if batched
                else None,
                current_round=current_round,
                handles=names,
                exposure_set=exposure_set(plan) if plan is not None else None,
                public_exposure=public_exposure(plan, round_index=current_round)
                if plan is not None
                else None,
                # Only a tiered round lists its deferred tools (P3-06).
                tool_catalog=deferred_catalog_prompt(**system_prompt_catalog(plan)) or None,
            )

    async def bind_handles(self, work, scope, boundary, handles, sources, policy):
        """Bind each earlier Run a source names, with its input files, for its handles."""
        from app.infrastructure.execution.context_file_authority import validate_context_files

        refs = [
            ref
            for source in sources
            for ref in (source.ref, *source.original_closure)
            if ref.run_id not in handles.states
            or (ref.source_id.startswith("attachment:") and ref.run_id not in handles.files)
        ]
        for run_id in dict.fromkeys(ref.run_id for ref in refs):
            owner = handles.states.get(run_id) or await self.sources.source_state(
                work, scope, boundary, run_id, require_completed=False
            )
            files = None
            if any(
                ref.run_id == run_id and ref.source_id.startswith("attachment:") for ref in refs
            ):
                original = await self.objects.load_input_bounded(
                    key=owner.semantic_payload["input_ref"],
                    expected_digest=owner.semantic_payload["input_digest"],
                    limit=policy.read_bytes,
                )
                files = [
                    item.file_id
                    for item in await validate_context_files(work.db_session, scope, original)
                ]
            handles.bind(owner, files=files)

    async def completed_summaries(self, work, state, boundary, epoch):
        """This generation's summaries the compiler can still select, oldest first.

        Compaction is sequential within a generation: the context gate requests
        the next prepare only after every chunk of the previous plan settled, and
        a plan compacts every summary it was given (each is a group of one of its
        chunks, or superseded by one that is). So once every chunk of a plan has
        a summary, each summary that settled before that plan's prepare is
        superseded by them in the compiler. Those are not read again: reading
        every plan on every prepare grew with compactions x plan size.
        """
        position = {
            (identity, generation): index
            for index, (identity, generation, *_rest) in enumerate(state.activity_results)
        }
        values, horizon, finished = [], -1, {}
        for index in range(len(state.activity_results) - 1, -1, -1):
            identity, generation, result_ref, _, _ = state.activity_results[index]
            if index < horizon:
                break
            if (
                identity,
                activity_types.CONTEXT_COMPACT,
                generation,
            ) not in state.requested_activities:
                continue
            if (
                generation != state.retry_generation
                or (identity, "succeeded", generation) not in state.settled_activities
            ):
                continue
            payload = await context_activity_request(
                work.db_session, state, identity, generation, activity_types.CONTEXT_COMPACT
            )
            binding = ContextCompactBinding.model_validate(payload)
            if not any(
                item[0] == binding.prepare_activity_id
                and item[1] == generation
                and item[2] == binding.prepare_ref
                for item in state.activity_results
            ):
                raise ValueError("CONTEXT_SUMMARY_LINEAGE_UNAVAILABLE")
            prepared = await self.objects.load_context_document(binding.prepare_ref)
            plan = ContextCompilation.model_validate(prepared.get("compilation")).compaction
            if (
                plan is None
                or plan.digest != binding.compaction_digest
                or plan.boundary != boundary
                or plan.definition_pin != state.definition_pin
            ):
                raise ValueError("CONTEXT_SUMMARY_PREPARATION_MISMATCH")
            chunk = next(
                (
                    item
                    for item in plan.chunks
                    if item.ordinal == binding.ordinal and item.digest == binding.chunk_digest
                ),
                None,
            )
            if chunk is None:
                raise ValueError("CONTEXT_SUMMARY_PREPARATION_MISMATCH")
            body = await self.objects.load_result_bounded(result_ref)
            summary = ContextSummary.model_validate(body.get("summary"))
            if body.get("kind") != "context_compact":
                raise ValueError("CONTEXT_SUMMARY_FORMAT_INVALID")
            summary.require_chunk(chunk)
            message = ContextMessage(role="user", content=summary.model_dump_json())
            values.append(
                ContextSource(
                    ref=ContextSourceRef(
                        source_id=f"summary:{identity}:{generation}",
                        scope_key=boundary.scope_key,
                        run_id=state.run_id,
                        kind="summary",
                        digest=result_ref.rsplit("/", 1)[-1].removesuffix(".json"),
                        formal_position=max(item.formal_position for item in chunk.sources),
                        local_sequence=max(item.local_sequence for item in chunk.sources),
                        authorization_epoch=epoch,
                    ),
                    messages=(message,),
                    messages_digest=context_digest([message.model_dump(mode="json")]),
                    original_closure=chunk.sources,
                )
            )
            done = finished.setdefault(binding.prepare_activity_id, set())
            done.add(chunk.ordinal)
            if len(done) == len(plan.chunks):
                prepared_at = position.get((binding.prepare_activity_id, generation))
                if prepared_at is not None:
                    horizon = max(horizon, prepared_at)
        return tuple(reversed(values))
