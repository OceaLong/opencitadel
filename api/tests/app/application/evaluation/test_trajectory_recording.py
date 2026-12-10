# ruff: noqa: F811
"""P5-A08: the kernel recording worker binds a Trajectory and a model cassette (real PG)."""

import json
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from sqlalchemy import text

from tests.app.alembic.test_execution_view_migration import isolated_database  # noqa: F401
from tests.app.application.services.test_execution_usage_postgres import (
    fresh_f07_database,  # noqa: F401
)
from tests.app.infrastructure.repositories.test_evaluation_dataset_repository import (
    datasets,  # noqa: F401
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fresh_f07_database")]

_PRIMARY = {"content": None, "rejection": {"status": 429, "code": "rate_limit_exceeded"}}


def _tool_output(call_id, content):
    return {
        "kind": "tool",
        "message": {
            "role": "tool",
            "tool_call_id": call_id,
            "name": "read_file",
            "content": json.dumps({"success": True, "message": content}),
        },
    }


def _tool_input(call_id, path):
    return {
        "round": 0,
        "tool_call": {"call_id": call_id, "name": "read_file", "arguments": {"filepath": path}},
    }


async def _subject_run(ds, scope, principal, isolated_database, *, capture_final):
    """Agent Run: retrieval, model:0 (429 primary + fallback), tool, approval, tool, model:1."""
    from app.application.evaluation.configuration_metadata import builtin_contracts
    from app.application.execution.activity_inputs import ActivityObjectStore
    from app.application.execution.activity_registry import ActivityRegistry
    from app.application.execution.activity_worker import ActivityWorker
    from app.application.execution.run_service import RunService
    from app.domain.evaluation.recording import RecordedContract
    from app.domain.execution.activity import ActivityOutcome
    from app.domain.execution.commands import CommandEnvelope
    from app.domain.execution.run import RunAggregate
    from app.domain.models.authorization import AuthorizationContext
    from app.infrastructure.execution.postgres_activity_store import PostgresActivityStore
    from app.infrastructure.execution.postgres_execution_content import ExecutionContentWriter
    from app.infrastructure.execution.postgres_formal_projector import PostgresFormalProjector
    from app.infrastructure.execution.postgres_run_context_source import PostgresRunContextSource
    from app.infrastructure.execution.sqlalchemy_orchestrator import SqlAlchemyExecutionOrchestrator
    from app.infrastructure.repositories.db_evaluation_recording_repository import (
        DBEvaluationRecordingRepository,
    )
    from tests.app.execution_test_support import execution_admin_session, run_policy_snapshot_json

    run_id = uuid4()
    kernel_auth = AuthorizationContext.system("p5-trajectory-test")
    orchestrator = SqlAlchemyExecutionOrchestrator(
        session_factory=execution_admin_session,
        aggregates={"run": RunAggregate()},
        authorization=kernel_auth,
    )

    async def command(name, payload, schema=1):
        result = await orchestrator.handle(
            CommandEnvelope(
                command_id=uuid4(),
                command_type=name,
                command_schema_version=schema,
                stream_type="run",
                stream_id=str(run_id),
                owner_user_id=scope.user_id,
                team_id=None,
                correlation_id=run_id,
                causation_id=None,
                issued_at=datetime.now(UTC),
                payload=payload,
            )
        )
        assert result.status == "accepted", result

    def identity(key):
        return uuid5(NAMESPACE_URL, f"opencitadel:{run_id}:activity:0:{key}")

    await command(
        "CreateRun",
        {
            "family": "agent",
            "source_entity_type": "session",
            "source_entity_id": "trajectory-source",
            "semantic_payload": {},
            "policy_snapshot": run_policy_snapshot_json("agent"),
        },
    )
    await command("StartRun", {})
    storage = ActivityObjectStore(ds.objects)
    input_ref, input_digest = await storage.put_input(
        run_id, {"message": "query", "mode": "agent", "session_id": "trajectory-source"}
    )
    descriptor = builtin_contracts(("read_file",), mode="agent", allowed_tools=None)[0]
    contract = RecordedContract(
        name="read_file",
        pack=descriptor["pack"],
        schema_body=descriptor["schema"],
        policy=descriptor["policy"],
        binding_revision="one",
        authority_revision="one",
    )
    calls = [
        {
            "id": call_id,
            "type": "function",
            "function": {"name": "read_file", "arguments": json.dumps({"filepath": path})},
        }
        for call_id, path in (("call-one", "/one"), ("call-two", "/two"))
    ]
    approval_id = uuid4()
    plan = [
        (
            "retrieval:0",
            "retrieval.search",
            {},
            {
                "kind": "retrieval",
                "message": {
                    "role": "system",
                    "content": json.dumps({"query": "query", "sources": []}),
                },
            },
            None,
        ),
        (
            "model:0",
            "model.call",
            {"round": 0},
            {"kind": "model", "message": {"role": "assistant", "content": "", "tool_calls": calls}},
            None,
        ),
        (
            "tool:0:0:call-one",
            "tool.call",
            _tool_input("call-one", "/one"),
            _tool_output("call-one", "first"),
            "model:0",
        ),
        ("approval", None, None, None, "tool:0:1:call-two"),
        (
            "tool:0:1:call-two",
            "tool.call",
            _tool_input("call-two", "/two"),
            _tool_output("call-two", "second"),
            "model:0",
        ),
        (
            "model:1",
            "model.call",
            {"round": 1},
            {"kind": "model", "message": {"role": "assistant", "content": "final answer"}},
            None,
        ),
    ]
    projector = PostgresFormalProjector(
        session_factory=execution_admin_session, authorization=kernel_auth
    )
    for key, kind, payload, output, parent in plan:
        if key == "approval":
            await command(
                "RequestApproval",
                {
                    "approval_id": str(approval_id),
                    "subject_activity_id": str(identity(parent)),
                    "approval_kind": "tool",
                    "risk_summary": "reads a file",
                    "subject_label": "read_file",
                },
            )
            await command(
                "DecideApproval",
                {
                    "approval_id": str(approval_id),
                    "decision": "approved",
                    "actor_user_id": scope.user_id,
                },
            )
            await projector.run_once(scope, limit=1000)
            continue
        public = {}
        if kind == "tool.call":
            call = payload["tool_call"]
            public = {
                "tool_call_id": call["call_id"],
                "name": call["name"],
                "arguments": call["arguments"],
            }
        await command(
            "RequestActivity",
            {
                "activity_id": str(identity(key)),
                "activity_type": kind,
                "timeout_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
                "input_ref": input_ref,
                "input_digest": input_digest,
                "input_payload": payload,
                "public_data": public,
                "parent_activity_id": str(identity(parent)) if parent else None,
            },
            2,
        )
        await projector.run_once(scope, limit=1000)

        class Handler:
            activity_type = kind
            idempotent = True

            async def execute(self, request, context, kind=kind, output=output):
                if kind == "model.call":
                    async with execution_admin_session() as db:
                        await DBEvaluationRecordingRepository(db).capture(
                            scope,
                            run_id,
                            request.activity_id,
                            {
                                "fingerprint": "fixed",
                                "contracts": [contract.model_dump(mode="json")],
                            },
                        )
                        await db.commit()
                ref = await storage.put_result(request.activity_id, output)
                return ActivityOutcome.succeeded(result_ref=ref, result_summary="done")

        registry = ActivityRegistry()
        registry.register(Handler())
        worker = ActivityWorker(
            store=PostgresActivityStore(
                session_factory=execution_admin_session, authorization=kernel_auth
            ),
            run_contexts=PostgresRunContextSource(
                session_factory=execution_admin_session, authorization=kernel_auth
            ),
            run_service=RunService(orchestrator=orchestrator),
            registry=registry,
            worker_id="p5-trajectory",
            content_writer=ExecutionContentWriter(
                session_factory=execution_admin_session,
                authorization=kernel_auth,
                objects=storage,
            ),
        )
        stats = await worker.run_once(now=datetime.now(UTC), limit=1)
        assert stats.succeeded == 1, stats
        await projector.run_once(scope, limit=1000)
    await command("CompleteRun", {})
    await projector.run_once(scope, limit=1000)

    # Physical receipts as the evaluation dispatch path leaves them: model:0 has
    # a rejected primary (ordinal 1) and a fallback (ordinal 2); model:1 one send.
    sends = [
        ("model:0", "primary", 1, "openai", "primary-model", _PRIMARY),
        ("model:0", "fallback", 2, "anthropic", "fallback-model", None),
        ("model:1", "primary", 1, "openai", "primary-model", None),
    ]
    async with execution_admin_session() as db:
        for config, provider, model in (
            ("primary", "openai", "primary-model"),
            ("fallback", "anthropic", "fallback-model"),
        ):
            await db.execute(
                text(
                    "INSERT INTO execution_configurations(id,run_id,body,purpose,owner_user_id,created_by) VALUES(:id,:run,CAST(:body AS jsonb),'evaluation_subject',:owner,'test')"
                ),
                {
                    "id": config,
                    "run": run_id,
                    "body": json.dumps({"provider": provider, "configured_model": model}),
                    "owner": scope.user_id,
                },
            )
        # Inserted newest first: cassette order must come from dispatch identity.
        for key, config, ordinal, _provider, model, rejection in reversed(sends):
            call_identity = f"{key}:{ordinal}"
            activity = identity(key)
            await db.execute(
                text(
                    "INSERT INTO execution_model_dispatches(call_identity,run_id,activity_id,generation,claim_generation,attempt_id,logical_group,ordinal,configuration_id,request_snapshot,owner_user_id,created_by) VALUES(:identity,:run,:activity,0,1,:attempt,'invoke:0',:ordinal,:config,CAST(:snapshot AS jsonb),:owner,'test')"
                ),
                {
                    "identity": call_identity,
                    "run": run_id,
                    "activity": activity,
                    "attempt": f"{activity}:1",
                    "ordinal": ordinal,
                    "config": config,
                    "snapshot": json.dumps(
                        {
                            "request": {"model": model, "messages": [{"role": "user"}]},
                            "native_payload_digest": uuid5(NAMESPACE_URL, call_identity).hex * 2,
                        }
                    ),
                    "owner": scope.user_id,
                },
            )
            usage = None if rejection else {"prompt_tokens": 3, "total_tokens": 7}
            await db.execute(
                text(
                    "INSERT INTO execution_model_settlements(call_identity,fact,owner_user_id,created_by) VALUES(:identity,CAST(:fact AS jsonb),:owner,'test')"
                ),
                {
                    "identity": call_identity,
                    "fact": json.dumps({"call_identity": call_identity, "usage": usage}),
                    "owner": scope.user_id,
                },
            )
            if key == "model:1" and not capture_final:
                continue  # e.g. a response over 1 MiB: settled but never captured
            body = (
                {"rejection": rejection["rejection"]}
                if rejection
                else {"content": "answer", "finish_reason": "stop", "model": model}
            )
            await db.execute(
                text(
                    "INSERT INTO evaluation_model_response_captures(call_identity,run_id,body,digest,owner_user_id,created_by) VALUES(:identity,:run,CAST(:body AS jsonb),:digest,:owner,'test')"
                ),
                {
                    "identity": call_identity,
                    "run": run_id,
                    "body": json.dumps(body),
                    "digest": "d" * 64,
                    "owner": scope.user_id,
                },
            )
        await db.commit()
    return run_id, len(sends)


async def _record(datasets, isolated_database, *, capture_final):
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.application.evaluation.recording_service import RecordingService
    from app.application.evaluation.recording_source import RecordingSource
    from app.application.evaluation.recording_worker import RecordingWorker
    from app.application.services.execution_content_service import ExecutionContentService
    from app.application.services.execution_view_service import ExecutionViewService
    from app.domain.models.authorization import AuthorizationContext
    from app.infrastructure.execution.postgres_execution_view import PostgresExecutionView
    from app.infrastructure.repositories.db_uow import DBUnitOfWork
    from app.infrastructure.repositories.recording_object_lifecycle import RecordingObjectLifecycle
    from app.infrastructure.security.api_key_cipher import ApiKeyCipher
    from core.config import load_deployment_settings
    from tests.app.execution_test_support import execution_kernel_database_uri

    ds, scope, principal, _, _ = datasets
    auth = AuthorizationContext.for_principal(principal, scope=scope)
    run_id, dispatch_count = await _subject_run(
        ds, scope, principal, isolated_database, capture_final=capture_final
    )
    views = ExecutionViewService(
        PostgresExecutionView(session_factory=ds.uow_factory().session_factory, authorization=auth),
        cursor_secret=b"p5-trajectory-view-secret",
    )
    reader = ExecutionContentService(
        lambda: ds.uow_factory(auth), views, None, cursor_secret=b"p5-trajectory-content"
    )
    source = RecordingSource(reader, views)
    api = RecordingService(ds.uow_factory, source=source, cursor_secret=b"p5-trajectory-cursor")
    selections = [
        {"tool": "read_file", "allowed_fields": ["success", "message"]},
        {"tool": "__retrieval__", "allowed_fields": ["query", "sources"]},
    ]
    job = await api.create(scope, principal, run_id, selections, request_id=str(uuid4()))
    # The worker lives in the kernel process (RecordingMaintenance): kernel login role.
    engine, _ = isolated_database
    kernel = create_async_engine(
        make_url(execution_kernel_database_uri()).set(database=engine.url.database)
    )
    settings = load_deployment_settings()

    def kernel_uow(authorization=None):
        return DBUnitOfWork(
            async_sessionmaker(
                kernel,
                expire_on_commit=False,
                info={
                    "database_authorization_signing_secret": (
                        settings.database_authorization_signing_secret
                    )
                },
            ),
            secret_cipher=ApiKeyCipher("test"),
            audit_signing_key="test",
            audit_signing_key_id="test",
            database_authorization_signing_secret=settings.database_authorization_signing_secret,
            authorization_context=authorization,
        )

    lifecycle = RecordingObjectLifecycle(
        ds.object_intents.factory, ds.objects, signing_secret=ds.object_intents.secret
    )
    try:
        worker_service = RecordingService(kernel_uow, source=source)
        await RecordingWorker(worker_service, lifecycle, trajectories=True).generate(
            scope, principal, job.id
        )
    finally:
        await kernel.dispose()
    status = await api.status(scope, principal, job.id)
    assert status.status == "ready", status
    return api, ds, scope, principal, auth, run_id, job, dispatch_count


async def test_trajectory_order_matches_formal_events_and_cassette_counts_physical_calls(
    datasets, isolated_database
):  # P5-A08
    from app.domain.evaluation.trajectory import trajectory_digest

    service, ds, scope, principal, auth, run_id, job, dispatch_count = await _record(
        datasets, isolated_database, capture_final=True
    )
    job_id = job.id
    result = await service.result(scope, principal, job_id)
    async with ds.uow_factory(auth) as work:
        repo = work.evaluation_recording
        traj = await repo.trajectory(scope, result["trajectory"]["id"])
        cassette = await repo.cassette(scope, result["cassette"]["id"])
        manifest = await repo.version(scope, result["version_id"])
    assert [s.kind for s in traj.steps] == [
        "model_call",
        "tool_call",
        "approval",
        "tool_call",
        "model_call",
    ]
    assert result["cassette"]["entry_count"] == 3 == dispatch_count
    assert traj.steps[0].logical_identity == "model:0"
    assert traj.steps[4].logical_identity == "model:1"
    first_tool, approval, second_tool = traj.steps[1:4]
    assert first_tool.logical_identity == "tool:0:0:call-one"
    assert (first_tool.tool, first_tool.effect, first_tool.approval_required) == (
        "read_file",
        "read",
        False,
    )
    assert approval.decision == "approved"
    assert approval.logical_identity == "approval:tool:0:1:call-two:0"
    assert approval.tool == "read_file"
    assert second_tool.approval_required
    assert second_tool.approved
    assert first_tool.args_digest != second_tool.args_digest
    assert first_tool.contract_digest == second_tool.contract_digest
    assert traj.steps[0].tokens == 7
    assert traj.steps[4].tokens == 7
    assert "/one" not in traj.model_dump_json()  # digests only, never raw arguments
    # Cassette replays the rejected primary before the fallback, per dispatch identity.
    m0 = "model:0"
    assert [(e.logical_identity, e.attempt, e.fallback_ordinal) for e in cassette.entries] == [
        (m0, 0, 1),
        (m0, 0, 2),
        ("model:1", 0, 1),
    ]
    assert cassette.entries[0].rejection.status == 429
    assert cassette.entries[1].provider == "anthropic"
    assert cassette.entries[1].request_model == "fallback-model"
    assert cassette.complete
    assert result["cassette"]["status"] == "ready"
    assert manifest.trajectory_digest == trajectory_digest(traj)
    assert (str(manifest.trajectory_id), str(manifest.cassette_id)) == (
        result["trajectory"]["id"],
        result["cassette"]["id"],
    )
    from tests.app.execution_test_support import execution_admin_session

    async with execution_admin_session() as db:  # audit rows are system-written
        audit = (
            await db.execute(
                text(
                    "SELECT metadata FROM audit_logs WHERE action='evaluation.trajectory_recorded' AND resource_id=:job"
                ),
                {"job": str(job_id)},
            )
        ).scalar_one()
    assert audit == {
        "revision": 1,
        "job_id": str(job_id),
        "run_id": str(run_id),
        "trajectory_digest": manifest.trajectory_digest,
        "cassette_digest": manifest.cassette_digest,
        "step_count": 5,
        "entry_count": 3,
    }


async def test_recording_result_exposes_trajectory_and_cassette_status(datasets, isolated_database):
    import httpx
    from fastapi import FastAPI

    from app.domain.models.scope import WorkspaceContext
    from app.interfaces.auth_dependencies import get_workspace_context
    from app.interfaces.endpoints.evaluation_recording_routes import router
    from app.interfaces.errors.exception_handlers import register_exception_handlers
    from app.interfaces.service_dependencies import get_recording_service

    service, ds, scope, principal, auth, _, job, _ = await _record(
        datasets, isolated_database, capture_final=False
    )
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router)
    app.dependency_overrides[get_recording_service] = lambda: service
    app.dependency_overrides[get_workspace_context] = lambda: WorkspaceContext(
        scope=scope, principal=principal
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get(f"/evaluation/recordings/{job.id}/result")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["trajectory"]["step_count"] == 5
    assert len(data["trajectory"]["digest"]) == 64
    # The final response was never captured: an explicit gap, not a dropped entry.
    assert data["cassette"]["entry_count"] == 3
    assert data["cassette"]["status"] == "missing"
    async with ds.uow_factory(auth) as work:
        cassette = await work.evaluation_recording.cassette(scope, data["cassette"]["id"])
    assert [e.gap for e in cassette.entries] == [None, None, "capture_missing"]
    assert "answer" not in response.text
    assert "/one" not in response.text


async def test_audit_bridge_rejects_mismatched_trajectory_recorded(datasets, isolated_database):
    from app.domain.models.audit_log import AuditLog
    from app.domain.models.authorization import AuthorizationContext
    from tests.app.execution_test_support import execution_admin_session

    _, ds, scope, principal, _, _, job, _ = await _record(
        datasets, isolated_database, capture_final=True
    )
    async with execution_admin_session() as db:
        recorded = (
            await db.execute(
                text(
                    "SELECT metadata FROM audit_logs WHERE action='evaluation.trajectory_recorded' AND resource_id=:job"
                ),
                {"job": str(job.id)},
            )
        ).scalar_one()
    request_id = "recording-publish:" + str(job.id)
    auth = AuthorizationContext.for_principal(principal, scope=scope, request_id=request_id)

    def intent(**changes):
        return AuditLog(
            actor_user_id=principal.user_id,
            team_id=scope.team_id,
            action="evaluation.trajectory_recorded",
            resource_type="evaluation_recording",
            resource_id=str(job.id),
            request_id=request_id,
            metadata={**recorded, **changes},
        )

    # Positive control: the genuine fact passes the same bridge (then rolls back).
    async with ds.uow_factory(auth) as work:
        await work.audit.add_evaluation(intent(), authorization=auth)
    for changes in (
        {"step_count": recorded["step_count"] + 1},
        {"entry_count": recorded["entry_count"] - 1},
        {"cassette_digest": "f" * 64},
        {"cassette_digest": None},
        {"trajectory_digest": "e" * 64},
        {"run_id": str(uuid4())},
    ):
        async with ds.uow_factory(auth) as work:
            with pytest.raises(PermissionError, match="evaluation audit trajectory mismatch"):
                await work.audit.add_evaluation(intent(**changes), authorization=auth)
