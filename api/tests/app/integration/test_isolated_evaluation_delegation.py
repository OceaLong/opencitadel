# ruff: noqa: F401,F811 -- owned PostgreSQL fixture graph
"""Decision 13 end to end on real PostgreSQL: an isolated evaluation case delegates.

A real isolated batch admits its subject Run (scheduler, environment lease, budget
binding, prepared lease) under a subject limit of 1. The subject's ``agent_delegate``
call goes through the real ``child_run.start`` handler and the real admission
service: the binder binds the child in the admission transaction, the child's
CreateRun is accepted inside the parent's slot, the child's catalog is the isolated
environment's (narrowed to its allow-list, never a real integration), its model
send reserves against the batch once, and the result summary counts it once.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text

from tests.app.alembic.test_execution_view_migration import isolated_database
from tests.app.application.services.test_execution_usage_postgres import fresh_f07_database
from tests.app.infrastructure.repositories.test_evaluation_budget_binding import (
    budget_binding_fixture,
)
from tests.app.infrastructure.repositories.test_evaluation_configuration_repository import (
    configurations,
)
from tests.app.infrastructure.repositories.test_evaluation_dataset_repository import datasets

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fresh_f07_database")]

KERNEL = "execution-kernel"


async def _inbox_command(factory, auth, run_id):
    from app.infrastructure.execution.models import ExecutionCommandInboxORM
    from app.infrastructure.execution.postgres_inbox_source import PostgresInboxSource

    async with factory(auth) as work:
        row = await work.db_session.scalar(
            select(ExecutionCommandInboxORM).where(
                ExecutionCommandInboxORM.stream_id == str(run_id),
                ExecutionCommandInboxORM.command_type == "CreateRun",
            )
        )
        return PostgresInboxSource._to_command(row)


async def _lease_state(factory, auth, run_id):
    from app.domain.execution.run import RunState

    async with factory(auth) as work:
        row = (
            (
                await work.db_session.execute(
                    text("SELECT phase,state FROM evaluation_execution_leases WHERE run_id=:run"),
                    {"run": run_id},
                )
            )
            .mappings()
            .one()
        )
    return row["phase"], RunState.model_validate(row["state"]) if row["state"] else None


async def _send_once(handler, dispatch, fixture, binding, snapshot, model, payload):
    """One real model.call send of ``binding``'s Run through the durable budget dispatch."""
    from app.application.execution.decisions.base import activity_identity
    from app.application.execution.run_context import run_execution_context
    from app.domain.execution.activity import ActivityContext
    from app.domain.models.authorization import AuthorizationContext
    from app.infrastructure.execution.postgres_activity_store import PostgresActivityStore
    from app.infrastructure.external.llm.base_llm import normalize_usage
    from tests.app.infrastructure.repositories.test_evaluation_execution_slots import run_command

    _, scope, *_, factory = fixture
    auth = AuthorizationContext.system(KERNEL)
    _, state = await _lease_state(factory, auth, binding.run_id)
    activity_id = activity_identity(state, "model:0")
    assert (
        await handler.handle(
            run_command(
                fixture,
                binding,
                snapshot,
                "RequestActivity",
                {
                    "activity_id": str(activity_id),
                    "activity_type": "model.call",
                    "timeout_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
                    "input_ref": "test",
                    "input_digest": "test",
                },
            )
        )
    ).status == "accepted"
    store = PostgresActivityStore(session_factory=handler._session_factory, authorization=auth)
    claims = await store.claim(
        now=datetime.now(UTC), limit=5, worker_id=str(uuid4()), claim_ttl=timedelta(minutes=5)
    )
    (claim,) = [item for item in claims if item.request.activity_id == activity_id]
    assert await store.mark_call_started(claim, now=datetime.now(UTC))
    assert (
        await handler.handle(
            run_command(
                fixture,
                binding,
                snapshot,
                "MarkActivityCallStarted",
                {
                    "activity_id": str(activity_id),
                    "generation": 0,
                    "claim_generation": claim.claim_generation,
                },
            ).model_copy(
                update={"command_schema_version": 2, "activity_lease_proof": claim.lease_proof}
            )
        )
    ).status == "accepted"
    _, state = await _lease_state(factory, auth, binding.run_id)
    context = ActivityContext(
        worker_id=claim.worker_id,
        claim_generation=claim.claim_generation,
        idempotency_key=str(activity_id),
        owner_user_id=scope.user_id,
        team_id=None,
        run=run_execution_context(state),
    )
    identity = (await dispatch.before_send(scope, claim.request, context, model, payload)).consume()
    await dispatch.after_send(
        scope,
        identity,
        normalize_usage(
            {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}, provider="openai"
        ),
        model.model_name,
    )
    return identity, claim


async def test_decision13_isolated_case_delegates_into_its_own_environment_at_subject_limit_1(
    budget_binding_fixture, monkeypatch
):
    from types import SimpleNamespace

    from app.application.evaluation.environment_runtime import EnvironmentRuntime
    from app.application.execution.activities import child_run as child_run_module
    from app.application.execution.activities.child_run import ChildRunActivityHandler
    from app.application.execution.activity_inputs import ActivityObjectStore
    from app.application.execution.admission import RunAdmissionService
    from app.application.execution.command_ingress import CommandIngress
    from app.application.execution.run_context import run_execution_context
    from app.application.services.inference_model_service import InferenceModelService
    from app.domain.evaluation.budget import BudgetPolicy
    from app.domain.evaluation.environment import transition
    from app.domain.evaluation.execution_slots import ExecutionSlotPolicy
    from app.domain.execution.activity import ActivityContext
    from app.domain.models.authorization import AuthorizationContext
    from app.infrastructure.adapters.inference_ports import InfrastructureInferenceProviderAdapter
    from app.infrastructure.execution.budget_dispatch import DurableBudgetDispatchService
    from app.infrastructure.execution.evaluation_delegation import EvaluationDelegationBinder
    from app.infrastructure.repositories.db_evaluation_budget_policy_repository import (
        DBEvaluationBudgetPolicyRepository,
    )
    from app.infrastructure.security.api_key_cipher import ApiKeyCipher
    from app.infrastructure.storage.memory import InMemoryObjectStorage
    from tests.app.application.execution import test_delegation_activity as delegation
    from tests.app.infrastructure.repositories.test_evaluation_batch_repository import (
        actual_handler,
        isolated_scheduled_batch,
    )
    from tests.app.infrastructure.repositories.test_evaluation_execution_slots import run_command

    fixture = budget_binding_fixture
    suites, scope, principal, _suite, _config, pair, factory = fixture
    auth = AuthorizationContext.system(KERNEL)
    policy = ExecutionSlotPolicy(revision=1, subject_limit=1)
    physical = BudgetPolicy(
        revision=1, global_concurrency=10, user_concurrency=10, provider_concurrency=10
    )

    # 1. A real isolated batch admits its one subject Run.
    _service, scheduler, batch = await isolated_scheduled_batch(fixture)
    scheduler.execution_policy = policy
    await scheduler.tick(datetime.now(UTC))
    async with factory(auth) as work:
        (lease_id,) = (
            (await work.db_session.execute(text("SELECT id FROM evaluation_environment_leases")))
            .scalars()
            .all()
        )
        lease = await work.evaluation_environment.lease(scope, lease_id)
        await work.evaluation_environment.save(scope, lease, transition(lease, "ready"))
        await DBEvaluationBudgetPolicyRepository(work.db_session).bootstrap(physical)
        await work.commit()
    assert (await scheduler.tick(datetime.now(UTC))).dispatched == 1
    async with factory(auth) as work:
        (row,) = await work.evaluation_batch.results(scope, batch.id)
        parent = await work.evaluation_budget_control.binding(scope, row["run_id"])
    handler = actual_handler(fixture, policy)
    from app.domain.execution.commands import CommandEnvelope

    assert (
        await handler.handle(CommandEnvelope.model_validate(row["envelope"]))
    ).status == "accepted"
    _, state = await _lease_state(factory, auth, parent.run_id)
    snapshot = state.policy_snapshot
    assert (
        await handler.handle(run_command(fixture, parent, snapshot, "StartRun"))
    ).status == "accepted"
    subject_pool = "2:user:" + scope.user_id + ":evaluation_subject"

    async def occupied():
        async with factory(auth) as work:
            return await work.db_session.scalar(
                text("SELECT occupied FROM evaluation_execution_pools WHERE key=:key"),
                {"key": subject_pool},
            )

    assert await occupied() == 1

    # 2. The parent's model send (usage booked to the batch).
    monkeypatch.setattr(ApiKeyCipher, "decrypt_versioned", lambda self, value: "fixture-credential")
    models = InferenceModelService(factory, InfrastructureInferenceProviderAdapter(), None, None)
    model = await models.resolve_chat("e02-model", scope=scope)
    payload = {
        "model": model.model_name,
        "messages": [{"role": "user", "content": "hello"}],
        "max_completion_tokens": 8192,
    }
    dispatch = DurableBudgetDispatchService(
        uow_factory=factory,
        inventory=suites.budgets.inventory,
        physical_policy=physical,
        execution_policy=policy,
    )
    parent_send, parent_claim = await _send_once(
        handler, dispatch, fixture, parent, snapshot, model, payload
    )

    from tests.app.execution_test_support import with_current_test_claim

    completed = run_command(
        fixture,
        parent,
        snapshot,
        "CompleteActivity",
        {
            "activity_id": str(parent_claim.request.activity_id),
            "generation": 0,
            "result_ref": "test/result",
            "result_summary": "delegating",
        },
    )
    assert (
        await handler.handle(await with_current_test_claim(handler, completed))
    ).status == "accepted"

    # 3. The subject's agent_delegate call through the real child_run.start handler
    # and the real admission service (the binder runs in its admission transaction).
    objects = ActivityObjectStore(InMemoryObjectStorage())
    parent_input = {
        "message": "parent task",
        "mode": "agent",
        "model_id": "e02-model",
        "_execution_usage": {"purpose": "evaluation_subject"},
    }
    input_ref, input_digest = await objects.put_input(parent.run_id, parent_input, scope=scope)

    async def load_contract(objects, subject, *, call, request, **_):
        return delegation.CONTRACT

    monkeypatch.setattr(child_run_module, "load_contract", load_contract)

    async def revision(revision_id):
        assert revision_id == pair.execution.revision.id
        return pair.execution.revision

    class Heads:
        async def active_execution(self, **kwargs):
            raise AssertionError("a delegated child inherits its parent's frozen policy")

    admission = RunAdmissionService(
        command_ingress=CommandIngress(writer=None),
        activity_objects=objects,
        policy_heads=Heads(),
        execution_revisions=revision,
        transaction_factory=lambda: factory(auth),
    )
    child_handler = ChildRunActivityHandler(
        objects=objects,
        admission=admission,
        runs=None,
        delegations=SimpleNamespace(child_outcome=_no_child),
        tools=delegation._Gate(),
        evaluation=EvaluationDelegationBinder(),
    )
    request = delegation._request(allowlist=["read_file"]).model_copy(
        update={
            "aggregate_id": str(parent.run_id),
            "input_ref": input_ref,
            "input_digest": input_digest,
        }
    )
    _, state = await _lease_state(factory, auth, parent.run_id)
    context = ActivityContext(
        worker_id="delegate",
        claim_generation=1,
        idempotency_key="delegate",
        owner_user_id=scope.user_id,
        team_id=None,
        run=run_execution_context(state),
    )
    outcome = await child_handler.execute(request, context)
    assert outcome.status == "deferred", outcome
    delegation_id = UUID(request.input_payload["delegation"]["delegation_id"])
    async with factory(auth) as work:
        child_run_id = await work.db_session.scalar(
            text("SELECT run_id FROM evaluation_budget_bindings WHERE source_entity_id=:id"),
            {"id": str(delegation_id)},
        )
        child = await work.evaluation_budget_control.binding(scope, child_run_id)
        environment = await work.evaluation_environment.binding(scope, child_run_id)
        parent_environment = await work.evaluation_environment.binding(scope, parent.run_id)
    assert child.parent_run_id == parent.run_id
    assert child.namespace_id == batch.id
    # Same environment lease; the child's catalog is narrowed to its allow-list.
    assert environment["lease_id"] == parent_environment["lease_id"] == lease_id
    assert environment["admission"]["source_entity_type"] == "delegation"
    assert set(environment["admission"]["tool_names"]) <= {"read_file"}
    assert all(c["name"] == "read_file" for c in environment["admission"]["contracts"])

    # 4. The child's CreateRun (submitted in that transaction) runs in the parent's slot.
    create = await _inbox_command(factory, auth, child_run_id)
    assert create.payload["source_entity_type"] == "delegation"
    assert (await handler.handle(create)).status == "accepted"
    assert (
        await handler.handle(run_command(fixture, child, snapshot, "StartRun"))
    ).status == "accepted"
    assert (await _lease_state(factory, auth, child_run_id))[0] == "held"
    assert await occupied() == 1

    # The child is isolated: its tools resolve only in the environment binding.
    runtime = EnvironmentRuntime(factory, scheduler.environments.registry, None)
    _, child_state = await _lease_state(factory, auth, child_run_id)
    child_context = SimpleNamespace(run=run_execution_context(child_state))
    assert await runtime.active(child_context)

    # 5. The child's own model send reserves against the same batch, once.
    child_send, child_claim = await _send_once(
        handler, dispatch, fixture, child, snapshot, model, payload
    )
    async with factory(auth) as work:
        rows = (
            (
                await work.db_session.execute(
                    text(
                        "SELECT r.demand->>'batch_id' AS batch,d.run_id FROM execution_model_dispatches d "
                        "JOIN evaluation_budget_reservations r ON CAST(r.call_identity AS text)=d.call_identity "
                        "ORDER BY d.run_id"
                    )
                )
            )
            .mappings()
            .all()
        )
    assert sorted((row["run_id"], row["batch"]) for row in rows) == sorted(
        [(parent.run_id, str(batch.id)), (child_run_id, str(batch.id))]
    )
    assert parent_send != child_send

    # 6. The parent waits (approval for a parallel call) and releases its slot: the
    # child's activities defer, so the subject limit of 1 is never exceeded.
    from app.application.execution.run_context import RunContextUnavailableError

    guard = handler._evaluation_execution
    approval = uuid4()
    assert (
        await handler.handle(
            run_command(
                fixture,
                parent,
                snapshot,
                "RequestApproval",
                {
                    "approval_id": str(approval),
                    "subject_activity_id": str(uuid4()),
                    "approval_kind": "tool_call",
                    "risk_summary": "test",
                    "subject_label": "test",
                },
            )
        )
    ).status == "accepted"
    assert await occupied() == 0
    _, child_state = await _lease_state(factory, auth, child_run_id)
    with pytest.raises(RunContextUnavailableError):
        await guard.before_activity(child_claim, run_execution_context(child_state))
    # Nothing holds the slot meanwhile: the waiting parent's child is not a second case.
    assert await occupied() == 0
    assert (
        await handler.handle(
            run_command(
                fixture,
                parent,
                snapshot,
                "DecideApproval",
                {
                    "approval_id": str(approval),
                    "decision": "approved",
                    "actor_user_id": scope.user_id,
                },
            )
        )
    ).status == "accepted"
    assert await occupied() == 1
    await guard.before_activity(child_claim, run_execution_context(child_state))

    # 7. Environment cleanup waits for every Run bound to the lease, the child too.
    from app.infrastructure.execution.postgres_formal_projector import PostgresFormalProjector

    projector = PostgresFormalProjector(
        session_factory=handler._session_factory, authorization=auth
    )

    async def environment_state():
        await projector.run_once(scope, limit=200)
        await scheduler.tick(datetime.now(UTC))
        async with factory(auth) as work:
            return (await work.evaluation_environment.lease(scope, lease_id)).state

    assert (
        await handler.handle(
            run_command(fixture, parent, snapshot, "CancelRun", {"reason": "test"})
        )
    ).status == "accepted"
    assert await environment_state() == "leased"
    assert (
        await handler.handle(run_command(fixture, child, snapshot, "CancelRun", {"reason": "test"}))
    ).status == "accepted"
    assert await environment_state() != "leased"
    assert await occupied() == 0

    # 8. The result summary counts the child's send once, with the parent's (0070).
    async with suites.uow_factory(
        AuthorizationContext.for_principal(principal, scope=scope)
    ) as work:
        summary = await work.evaluation_summary.capture(
            scope,
            principal,
            batch.id,
            source="model",
            dimension="correctness",
            rubric_id=_suite.rubric_version,
        )
        await work.commit()
    (result,) = summary["rows"]
    assert result["subject_usage"]["calls"] == 2
    assert result["subject_usage"]["tokens"] == 10


async def _no_child(**_):
    return None
