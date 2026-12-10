"""Formal projector -> GenAI span wiring against real PostgreSQL (P5-A01/A02).

Events are appended straight to ``execution_events`` (no orchestrator): the
projector only reads facts, so the hash-chained stream plus the usage ledger
rows it joins are the whole input. One root Agent Run makes two model calls,
three tool calls (one MCP) and starts one child Run.
"""

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.domain.execution.events import NewEvent
from app.domain.execution.store import AppendContext, StreamRef
from app.domain.execution.trace_identity import span_id_for, trace_id_for
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import OwnerScope
from app.infrastructure.execution.postgres_event_store import PostgresEventStore
from app.infrastructure.execution.postgres_formal_projector import PostgresFormalProjector
from app.infrastructure.observability.genai_exporter import GenAISpanExporter
from app.infrastructure.security.db_authorization import configure_session_authorization
from core.config import load_deployment_settings
from tests.app.alembic.test_execution_view_migration import isolated_database  # noqa: F401
from tests.app.execution_database_fixture import (
    isolated_execution_database as _db_schema,  # noqa: F401
)
from tests.app.execution_test_support import (
    authenticated_session_factory,
    execution_admin_session,
    execution_kernel_database_uri,
    run_policy_snapshot_json,
)

NOW = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
EXPECTED_NAMES = sorted(
    [
        "chat fake-model",
        "chat fake-model",
        "execute_tool mcp_srv_search",
        "execute_tool file_read",
        "execute_tool shell_exec",
        "execute_tool child_run.start",
        "invoke_agent agent",
        "invoke_agent agent",
    ]
)


@pytest.fixture
async def kernel_factory(_db_schema):  # noqa: F811
    engine = create_async_engine(execution_kernel_database_uri())
    factory = authenticated_session_factory(
        engine, signing_secret=load_deployment_settings().session_secret
    )
    try:
        yield factory
    finally:
        await engine.dispose()


def _exporter() -> tuple[GenAISpanExporter, InMemorySpanExporter]:
    memory = InMemorySpanExporter()
    settings = load_deployment_settings().model_copy(update={"otel_enabled": True})
    return GenAISpanExporter(settings=settings, exporter=memory), memory


class _Scenario:
    def __init__(self, kernel_factory) -> None:
        self.factory = kernel_factory
        self.owner = f"genai-{uuid4()}"
        self.scope = OwnerScope.personal(self.owner)
        self.root = uuid4()
        self.child = uuid4()
        self.versions: dict[UUID, int] = {}
        self.child_activity = uuid4()
        self.tools = {
            "mcp_srv_search": (uuid4(), uuid4()),
            "file_read": (uuid4(), uuid4()),
            "shell_exec": (uuid4(), uuid4()),
        }
        self.config_id = "cfg-" + uuid4().hex[:12]
        self.tick = 0

    async def append(self, run_id: UUID, event: NewEvent):
        stream = StreamRef(stream_type="run", stream_id=str(run_id))
        version = self.versions.get(run_id, 0)
        self.tick += 1
        async with self.factory() as session:
            await configure_session_authorization(
                session, AuthorizationContext.system("genai-append")
            )
            result = await PostgresEventStore(session).append(
                stream,
                version,
                (event,),
                AppendContext(
                    owner_user_id=self.owner,
                    team_id=None,
                    correlation_id=self.root,
                    causation_id=None,
                    occurred_at=NOW + timedelta(seconds=self.tick),
                ),
            )
            await session.commit()
        self.versions[run_id] = version + 1
        return result.events[0]

    async def created(self, run_id: UUID, parent: UUID | None) -> None:
        await self.append(
            run_id,
            NewEvent(
                event_type="RunCreated",
                event_schema_version=1,
                public_payload={
                    "family": "agent",
                    "source_entity_type": "session" if parent is None else "agent_delegation",
                    "source_entity_id": f"s-{run_id}",
                    "parent_run_id": str(parent) if parent else None,
                    "input": {},
                },
                internal_payload={
                    "semantic_payload": {},
                    "policy_snapshot": run_policy_snapshot_json("agent"),
                },
            ),
        )
        await self.append(
            run_id,
            NewEvent(
                event_type="RunStarted",
                event_schema_version=1,
                public_payload={},
                internal_payload={},
            ),
        )

    async def requested(self, activity: UUID, activity_type: str, invocation: UUID | None):
        await self.append(
            self.root,
            NewEvent(
                event_type="ActivityRequested",
                event_schema_version=4,
                public_payload={
                    "activity_id": str(activity),
                    "activity_type": activity_type,
                    "timeout_at": (NOW + timedelta(hours=1)).isoformat(),
                    "input_ref": None,
                    "input_digest": "digest",
                    "input_payload": {},
                    "public_data": {},
                    "parent_activity_id": None,
                    "invocation_id": str(invocation) if invocation else None,
                    "subject_digest": None,
                    "handler_version": None,
                    "definition_digest": None,
                    "generation": 0,
                },
                internal_payload={"input_payload": {}},
            ),
        )

    async def call_started(self, activity: UUID) -> None:
        await self.append(
            self.root,
            NewEvent(
                event_type="ActivityCallStarted",
                event_schema_version=2,
                public_payload={
                    "activity_id": str(activity),
                    "generation": 0,
                    "result_ref": None,
                    "result_summary": None,
                    "decision_data": {},
                    "public_data": {},
                    "claim_generation": 1,
                },
                internal_payload={},
            ),
        )

    async def completed(self, activity: UUID, public_data: dict) -> None:
        await self.append(
            self.root,
            NewEvent(
                event_type="ActivityCompleted",
                event_schema_version=2,
                public_payload={
                    "activity_id": str(activity),
                    "generation": 0,
                    "result_ref": None,
                    "result_summary": None,
                    "decision_data": {},
                    "public_data": public_data,
                    "claim_generation": 1,
                },
                internal_payload={"decision_digest": None},
            ),
        )

    async def model_call(self) -> None:
        activity, identity = uuid4(), str(uuid4())
        await self.requested(activity, "model.call", None)
        await self.call_started(activity)
        params = {"owner": self.owner, "run": self.root, "activity": activity, "id": identity}
        async with execution_admin_session() as db:
            await db.execute(
                text(
                    "INSERT INTO execution_model_dispatches(call_identity,run_id,activity_id,"
                    "generation,claim_generation,attempt_id,logical_group,ordinal,configuration_id,"
                    "request_snapshot,owner_user_id,created_by) VALUES (:id,:run,:activity,0,1,"
                    ":attempt,'main',1,:config,'{}'::jsonb,:owner,'genai-test')"
                ),
                {**params, "attempt": str(uuid4()), "config": self.config_id},
            )
            fact = {
                "call_identity": identity,
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
                "model_revision": "fake-model-2026",
                "finish_reasons": ["stop"],
            }
            await db.execute(
                text(
                    "INSERT INTO execution_model_settlements(call_identity,fact,owner_user_id,"
                    "created_by) VALUES (:id,CAST(:fact AS jsonb),:owner,'genai-test')"
                ),
                {**params, "fact": json.dumps(fact)},
            )
            await db.commit()
        usage = await self.append(
            self.root,
            NewEvent(
                event_type="ModelUsageRecorded",
                event_schema_version=1,
                public_payload={},
                internal_payload={"call_identity": identity, "phase": "settlement"},
            ),
        )
        async with execution_admin_session() as db:
            await db.execute(
                text(
                    "INSERT INTO execution_usage_publications(call_identity,phase,event_id,"
                    "event_position,owner_user_id,created_by) VALUES (:id,'settlement',:event,"
                    ":position,:owner,'genai-test')"
                ),
                {**params, "event": usage.event_id, "position": usage.position},
            )
            await db.commit()
        await self.completed(activity, {"kind": "message", "message": "ok"})

    async def seed(self) -> None:
        await self.created(self.root, None)
        async with execution_admin_session() as db:
            body = {
                "provider": "openai",
                "configured_model": "fake-model",
                "requested_model": "fake-model",
                "context_manifest": {"digest": "m" * 64},
            }
            await db.execute(
                text(
                    "INSERT INTO execution_configurations(id,run_id,body,purpose,owner_user_id,"
                    "created_by) VALUES (:id,:run,CAST(:body AS jsonb),'production',:owner,"
                    "'genai-test')"
                ),
                {
                    "id": self.config_id,
                    "run": self.root,
                    "body": json.dumps(body),
                    "owner": self.owner,
                },
            )
            await db.commit()
        await self.model_call()
        for name, (activity, invocation) in self.tools.items():
            await self.requested(activity, "tool.call", invocation)
            await self.call_started(activity)
            await self.completed(
                activity,
                {
                    "kind": "tool",
                    "name": name,
                    "tool_call_id": f"call-{name}",
                    "status": "completed",
                },
            )
        await self.requested(self.child_activity, "child_run.start", None)
        await self.call_started(self.child_activity)
        await self.created(self.child, self.root)
        await self.append(
            self.child,
            NewEvent(
                event_type="RunCompleted",
                event_schema_version=1,
                public_payload={"result_ref": None},
                internal_payload={},
            ),
        )
        await self.completed(self.child_activity, {})
        await self.model_call()
        await self.append(
            self.root,
            NewEvent(
                event_type="RunCompleted",
                event_schema_version=1,
                public_payload={"result_ref": None},
                internal_payload={},
            ),
        )


def _projector(kernel_factory, exporter) -> PostgresFormalProjector:
    return PostgresFormalProjector(
        session_factory=kernel_factory,
        authorization=AuthorizationContext.system("genai-projector"),
        span_exporter=exporter,
    )


@pytest.mark.asyncio
async def test_two_round_three_tool_one_child_run_forms_single_trace(kernel_factory):  # P5-A01
    scenario = _Scenario(kernel_factory)
    await scenario.seed()
    exporter, memory = _exporter()
    await _projector(kernel_factory, exporter).run_once(scenario.scope, limit=1000)

    spans = memory.get_finished_spans()
    assert {s.context.trace_id for s in spans} == {int(trace_id_for(scenario.root), 16)}
    names = sorted(s.name for s in spans)
    assert names == EXPECTED_NAMES
    assert names.count("chat fake-model") == 2
    assert names.count("execute_tool child_run.start") == 1
    assert len([n for n in names if n.startswith("execute_tool ")]) == 4
    child = next(
        s
        for s in spans
        if s.name == "invoke_agent agent" and s.attributes["opencitadel.run.parent_id"]
    )
    child_tool = next(s for s in spans if s.name == "execute_tool child_run.start")
    assert child.parent.span_id == int(span_id_for("activity", str(scenario.child_activity)), 16)
    assert child.parent.span_id == child_tool.context.span_id
    root = next(s for s in spans if s.name == "invoke_agent agent" and s is not child)
    assert root.parent is None
    assert all(
        "gen_ai.tool.call.id" in s.attributes for s in spans if s.name.startswith("execute_tool ")
    )
    mcp = next(s for s in spans if s.name == "execute_tool mcp_srv_search")
    activity, invocation = scenario.tools["mcp_srv_search"]
    assert mcp.attributes["gen_ai.tool.type"] == "mcp"
    assert mcp.attributes["gen_ai.tool.call.id"] == str(invocation)
    assert mcp.context.span_id == int(span_id_for("invocation", str(invocation)), 16)
    # The span starts at ActivityCallStarted, not at the terminal event.
    assert mcp.start_time < mcp.end_time
    native = next(s for s in spans if s.name == "execute_tool file_read")
    assert native.attributes["gen_ai.tool.type"] == "native"
    chat = next(s for s in spans if s.name == "chat fake-model")
    assert chat.attributes["gen_ai.provider.name"] == "openai"
    assert chat.attributes["gen_ai.usage.input_tokens"] == 10
    assert chat.attributes["gen_ai.response.model"] == "fake-model-2026"
    assert chat.attributes["opencitadel.context.manifest_digest"] == "m" * 64
    assert chat.parent.span_id == int(span_id_for("run", str(scenario.root)), 16)
    assert exporter.status().errors_total == 0
    async with execution_admin_session() as db:
        row = (
            await db.execute(
                text(
                    "SELECT started_at, invocation_id FROM execution_activity_projection "
                    "WHERE activity_id=:id"
                ),
                {"id": activity},
            )
        ).one()
    assert row.started_at is not None
    assert row.invocation_id == invocation


@pytest.mark.asyncio
async def test_reprojection_after_crash_neither_duplicates_nor_loses_spans(  # P5-A02
    kernel_factory, monkeypatch
):
    scenario = _Scenario(kernel_factory)
    await scenario.seed()
    exporter, memory = _exporter()
    projector = _projector(kernel_factory, exporter)
    # First pass stops right after the first model.call settlement.
    async with execution_admin_session() as db:
        settled = await db.scalar(
            text(
                "SELECT count(*) FROM execution_events WHERE owner_user_id=:owner AND position <= "
                "(SELECT min(position) FROM execution_events WHERE owner_user_id=:owner "
                "AND event_type='ModelUsageRecorded')"
            ),
            {"owner": scenario.owner},
        )
    first = await projector.run_once(scenario.scope, limit=settled)
    assert first.processed == settled
    assert [s.name for s in memory.get_finished_spans()] == ["chat fake-model"]

    # The worker dies after deriving/exporting the rest but before its commit.
    original = PostgresFormalProjector._write_checkpoint
    crashed = []

    def crash_once(*args, **kwargs):
        if not crashed:
            crashed.append(True)
            raise RuntimeError("simulated SIGKILL before commit")
        return original(*args, **kwargs)

    monkeypatch.setattr(PostgresFormalProjector, "_write_checkpoint", staticmethod(crash_once))
    with pytest.raises(RuntimeError, match="SIGKILL"):
        await projector.run_once(scenario.scope, limit=1000)
    recovered = await projector.run_once(scenario.scope, limit=1000)
    assert recovered.processed > 0

    spans = memory.get_finished_spans()
    assert Counter(s.context.span_id for s in spans).most_common(1)[0][1] == 1
    assert sorted(s.name for s in spans) == EXPECTED_NAMES


@pytest.mark.asyncio
async def test_rebuild_does_not_reexport_unless_flag(kernel_factory):
    scenario = _Scenario(kernel_factory)
    await scenario.seed()
    exporter, memory = _exporter()
    projector = _projector(kernel_factory, exporter)
    await projector.run_once(scenario.scope, limit=1000)
    before = exporter.status().exported_total
    assert before == len(EXPECTED_NAMES)

    await projector.rebuild(scenario.scope)
    assert exporter.status().exported_total == before
    assert len(memory.get_finished_spans()) == before

    await projector.rebuild(scenario.scope, reexport_spans=True)
    assert exporter.status().exported_total == before + len(EXPECTED_NAMES)
    assert sorted(s.name for s in memory.get_finished_spans()[before:]) == EXPECTED_NAMES


@pytest.mark.asyncio
async def test_span_derivation_failure_never_rolls_back_projection(kernel_factory, monkeypatch):
    scenario = _Scenario(kernel_factory)
    await scenario.seed()
    exporter, memory = _exporter()
    projector = _projector(kernel_factory, exporter)

    def broken(*args, **kwargs):
        raise ValueError("deriver bug")

    monkeypatch.setattr(projector._span_deriver, "derive", broken)
    result = await projector.run_once(scenario.scope, limit=1000)
    assert result.processed > 0
    assert memory.get_finished_spans() == ()
    assert exporter.status().errors_total > 0
    async with execution_admin_session() as db:
        status = await db.scalar(
            text("SELECT status FROM execution_run_projection WHERE run_id=:id"),
            {"id": scenario.root},
        )
    assert status == "completed"


def _memory_tracer():
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    memory = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    return provider.get_tracer("test"), memory


@pytest.mark.asyncio
async def test_internal_spans_link_to_genai_spans(monkeypatch):
    from types import SimpleNamespace

    from app.application.execution import activity_worker, decision_worker
    from app.domain.execution.definition import DefinitionUnavailable
    from app.domain.execution.run import RunState

    tracer, memory = _memory_tracer()
    monkeypatch.setattr(activity_worker, "_tracer", tracer)
    monkeypatch.setattr(decision_worker, "_tracer", tracer)
    run_id, activity_id, root_id = uuid4(), uuid4(), uuid4()

    class _Roots:
        async def resolve(self, value):
            assert value == run_id
            return root_id

    worker = object.__new__(activity_worker.ActivityWorker)
    worker._worker_id = "w-1"
    worker._root_runs = _Roots()

    async def traced(claim, *, now):
        return "succeeded"

    worker._execute_claim_traced = traced
    claim = SimpleNamespace(
        request=SimpleNamespace(
            aggregate_id=str(run_id), activity_id=activity_id, activity_type="tool.call"
        )
    )
    assert await worker._execute_claim_span(claim, now=NOW) == "succeeded"

    def unavailable(*args, **kwargs):
        raise DefinitionUnavailable("test")

    class _Source:
        async def load_ready(self, *, limit):
            return (SimpleNamespace(state=RunState(run_id=run_id), decision_payloads={}),)

    monkeypatch.setattr(decision_worker, "next_command", unavailable)
    monkeypatch.setattr(
        decision_worker,
        "run_execution_context",
        lambda state: SimpleNamespace(correlation_id=run_id),
    )
    await decision_worker.DecisionWorker(source=_Source(), run_service=None).run_once(
        now=NOW, limit=1
    )

    spans = {s.name: s for s in memory.get_finished_spans()}
    execute = spans["activity.execute"]
    assert execute.name == "activity.execute"
    assert execute.links[0].context.span_id == int(span_id_for("activity", str(activity_id)), 16)
    # A child Run's activity links into its root Run's trace.
    assert execute.links[0].context.trace_id == int(trace_id_for(root_id), 16)
    decision = spans["run.decision"]
    assert decision.links[0].context.span_id == int(span_id_for("run", str(run_id)), 16)


@pytest.mark.asyncio
async def test_root_run_resolver_matches_projector_trace_root(kernel_factory):  # P5-A05
    from app.infrastructure.execution.root_run_resolver import PostgresRootRunResolver

    scenario = _Scenario(kernel_factory)
    await scenario.seed()
    exporter, memory = _exporter()
    await _projector(kernel_factory, exporter).run_once(scenario.scope, limit=1000)
    resolver = PostgresRootRunResolver(
        session_factory=kernel_factory,
        authorization=AuthorizationContext.system("genai-root"),
    )

    assert await resolver.resolve(scenario.child) == scenario.root
    assert await resolver.resolve(scenario.root) == scenario.root
    unknown = uuid4()
    assert await resolver.resolve(unknown) == unknown
    trace_ids = {s.context.trace_id for s in memory.get_finished_spans()}
    assert trace_ids == {int(trace_id_for(await resolver.resolve(scenario.child)), 16)}


@pytest.mark.asyncio
async def test_parent_chain_is_bounded_and_short_circuits_on_known_root():
    from app.infrastructure.execution.root_run_resolver import MAX_ROOT_DEPTH, follow_parent_chain

    chain = [uuid4() for _ in range(MAX_ROOT_DEPTH + 3)]
    parents = {chain[i]: chain[i + 1] for i in range(len(chain) - 1)}

    async def parent_of(run_id):
        return parents.get(run_id)

    assert await follow_parent_chain(chain[-3], chain[-2], parent_of=parent_of) == chain[-1]
    # Beyond 16 hops the deepest ancestor reached is used.
    assert (
        await follow_parent_chain(chain[0], chain[1], parent_of=parent_of) == chain[MAX_ROOT_DEPTH]
    )
    known = uuid4()
    assert (
        await follow_parent_chain(
            chain[0],
            chain[1],
            parent_of=parent_of,
            known_root=lambda run_id: known if run_id == chain[2] else None,
        )
        == known
    )
