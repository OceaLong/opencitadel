# ruff: noqa: F401,F811
"""Decision 13: an evaluation subject's delegated child shares its parent's evaluation.

Real PostgreSQL: the child is bound in the parent's namespace and work unit, shares
the parent's execution slot (subject limit 1, no deadlock) and environment lease.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text

from tests.app.alembic.test_execution_view_migration import isolated_database
from tests.app.application.services.test_execution_usage_postgres import fresh_f07_database
from tests.app.infrastructure.repositories.test_evaluation_budget_binding import (
    budget_binding_fixture,
)
from tests.app.infrastructure.repositories.test_evaluation_configuration_repository import (
    configurations,
)
from tests.app.infrastructure.repositories.test_evaluation_dataset_repository import datasets
from tests.app.infrastructure.repositories.test_evaluation_execution_slots import run_command
from tests.app.infrastructure.repositories.test_evaluation_physical_dispatch import ready_dispatch

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fresh_f07_database")]

KERNEL_ACTOR = "execution-kernel"


async def _isolated_parent(fixture, *, case_index=0):
    """One isolated evaluation subject: namespace, leased environment, budget binding."""
    from app.application.evaluation.budget_admission import (
        prepare_budget_binding,
        prepare_budget_namespace,
    )
    from app.application.evaluation.environment_admission import prepare_environment_binding
    from app.application.ports.evaluation_environment import AdapterRegistry
    from app.domain.evaluation.budget_binding import BudgetBindingSelection
    from app.domain.evaluation.configuration import SuiteDefinition, SuiteSettings
    from app.domain.evaluation.environment import CaseSlot, EnvironmentLease, transition
    from app.domain.execution.family import RunFamily
    from app.domain.models.authorization import AuthorizationContext
    from app.domain.runtime_policy.snapshot import derive_run_policy_snapshot
    from tests.app.infrastructure.repositories.test_evaluation_environment_repository import (
        version,
    )

    service, scope, principal, recorded_suite, config, pair, uow = fixture
    value = version()

    class Adapter:
        revision = "1"
        fixture_revisions = frozenset({"1"})
        healthcheck_revisions = frozenset({"1"})
        tool_names = frozenset()

        def validate(self, value, targets):
            assert targets == ()

    registry = AdapterRegistry(adapters={"test": Adapter()})
    async with uow(AuthorizationContext.system("environment-test")) as work:
        await work.evaluation_environment.register(scope, "environment", value)
        await work.commit()
    draft = await service.create(
        scope,
        principal,
        kind="suite",
        name="Isolated delegation",
        definition=SuiteDefinition(
            dataset_version=recorded_suite.dataset_version,
            config_versions=recorded_suite.config_versions,
            rubric_version=recorded_suite.rubric_version,
            mode="isolated",
            environment_version=value.id,
            settings=SuiteSettings(token_budget=3000000),
        ).model_dump(mode="json"),
        request_id=str(uuid4()),
    )
    suite = await service.publish(
        scope,
        principal,
        kind="suite",
        entity_id=draft.id,
        expected_revision=1,
        request_id=str(uuid4()),
    )
    namespace_id, run_id = uuid4(), uuid4()
    source = f"isolated-{case_index}"
    snapshot = derive_run_policy_snapshot(pair.execution, RunFamily.AGENT)
    async with uow(AuthorizationContext.system(KERNEL_ACTOR)) as work:
        namespace = await prepare_budget_namespace(
            work,
            service,
            scope,
            principal,
            namespace_id=namespace_id,
            suite_version_id=suite.id,
            policy_pair=pair,
        )
        lease = EnvironmentLease(
            id=uuid4(),
            environment_version=value.id,
            case_slot=CaseSlot(
                workspace="user:" + scope.user_id,
                batch_id=namespace_id,
                case_id=namespace.case_ids[0],
                config_version=config.id,
                repeat=1,
            ),
            generation=1,
            revision=1,
            state="allocated",
            requester=principal.model_dump(mode="json"),
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        await work.evaluation_environment.allocate(scope, lease, (), concurrency=2)
        preparing = transition(lease, "preparing")
        await work.evaluation_environment.save(scope, lease, preparing)
        await work.evaluation_environment.save(scope, preparing, transition(preparing, "ready"))
        await prepare_environment_binding(
            work,
            service,
            scope,
            principal,
            run_id=run_id,
            source_entity_id=source,
            config_version_id=config.id,
            lease_id=lease.id,
            policy_pair=pair,
            policy_snapshot=snapshot,
            registry=registry,
        )
        binding = await prepare_budget_binding(
            work,
            service,
            scope,
            principal,
            selection=BudgetBindingSelection(
                namespace_id=namespace_id,
                run_id=run_id,
                source_entity_id=source,
                case_id=namespace.case_ids[0],
                config_version_id=config.id,
                subject_config_version_id=config.id,
                repeat=1,
            ),
            policy_pair=pair,
            policy_snapshot=snapshot,
        )
        await work.commit()
    return binding, snapshot, lease


def _kernel(fixture, policy):
    from app.domain.execution.run import RunAggregate
    from app.domain.models.authorization import AuthorizationContext
    from app.infrastructure.execution.evaluation_execution import EvaluationExecutionGuard
    from app.infrastructure.execution.sqlalchemy_orchestrator import SqlAlchemyExecutionOrchestrator
    from core.config import load_deployment_settings
    from tests.app.execution_test_support import authenticated_session_factory

    uow = fixture[-1]
    factory = authenticated_session_factory(
        uow().session_factory.kw["bind"],
        signing_secret=load_deployment_settings().database_authorization_signing_secret,
    )
    guard = EvaluationExecutionGuard(
        policy, session_factory=factory, authorization=AuthorizationContext.system(KERNEL_ACTOR)
    )
    return SqlAlchemyExecutionOrchestrator(
        session_factory=factory,
        aggregates={"run": RunAggregate()},
        authorization=guard.authorization,
        evaluation_execution=guard,
    )


async def _occupied(uow, key="0:global"):
    async with uow() as work:
        return await work.db_session.scalar(
            text("SELECT occupied FROM evaluation_execution_pools WHERE key=:key"), {"key": key}
        )


async def _bind_child(fixture, parent, child_run_id, delegation_id, tool_allowlist=()):
    from app.domain.models.authorization import AuthorizationContext
    from app.infrastructure.execution.evaluation_delegation import EvaluationDelegationBinder

    _, scope, *_, uow = fixture
    async with uow(AuthorizationContext.system(KERNEL_ACTOR)) as work:
        lease = await EvaluationDelegationBinder().bind(
            work,
            owner_scope=scope,
            parent_run_id=parent.run_id,
            child_run_id=child_run_id,
            delegation_id=delegation_id,
            tool_allowlist=tool_allowlist,
        )
        await work.commit()
        return lease


async def test_child_shares_parent_slot_namespace_lineage_and_environment_at_subject_limit_1(
    budget_binding_fixture,
):
    from app.domain.evaluation.execution_slots import (
        ExecutionCapacityUnavailable,
        ExecutionSlotPolicy,
    )
    from app.infrastructure.repositories.db_evaluation_execution_repository import (
        DBEvaluationExecutionRepository,
    )
    from app.infrastructure.repositories.db_evaluation_lineage_repository import (
        DBEvaluationLineageRepository,
    )

    fixture = budget_binding_fixture
    _, scope, *_, uow = fixture
    policy = ExecutionSlotPolicy(revision=1, subject_limit=1)
    parent, snapshot, environment_lease = await _isolated_parent(fixture)
    other, _, _ = await _isolated_parent(fixture, case_index=1)
    handler = _kernel(fixture, policy)
    async with uow() as work:
        await DBEvaluationExecutionRepository(work.db_session).prepare(scope, parent.run_id, policy)
        await work.commit()
    for kind in ("CreateRun", "StartRun"):
        assert (
            await handler.handle(run_command(fixture, parent, snapshot, kind))
        ).status == "accepted"
    subject_pool = "2:user:" + scope.user_id + ":evaluation_subject"
    assert await _occupied(uow, subject_pool) == 1
    # The subject limit is real: another case cannot take a second slot.
    async with uow() as work:
        with pytest.raises(ExecutionCapacityUnavailable):
            await DBEvaluationExecutionRepository(work.db_session).prepare(
                scope, other.run_id, policy
            )

    child_run_id, delegation_id = uuid4(), uuid4()
    lease = await _bind_child(fixture, parent, child_run_id, delegation_id)
    assert lease["phase"] == "prepared"
    async with uow() as work:
        child = await work.evaluation_budget_control.binding(scope, child_run_id)
        assert child.source_entity_type == "delegation"
        assert child.source_entity_id == str(delegation_id)
        assert child.parent_run_id == parent.run_id
        # Same namespace (batch bucket), case, configuration, proof and requester.
        for field in (
            "namespace_id",
            "case_id",
            "config_version_id",
            "subject_config_version_id",
            "repeat",
            "purpose",
            "requester",
            "candidate_proof",
            "policy_digest",
        ):
            assert getattr(child, field) == getattr(parent, field), field
        lineages = DBEvaluationLineageRepository(work.db_session)
        parent_lineage = await lineages.get(scope, parent.run_id)
        child_lineage = await lineages.assert_current(scope, child_run_id)
        assert child_lineage["work_unit_id"] == parent_lineage["work_unit_id"]
        assert child_lineage["root_run_id"] == parent_lineage["root_run_id"]
        assert child_lineage["predecessor_run_id"] is None
        # The parent stays current: the child is not its replacement.
        await lineages.assert_current(scope, parent.run_id)
        environment = await work.evaluation_environment.binding(scope, child_run_id)
        assert environment["lease_id"] == environment_lease.id
        assert environment["admission"]["source_entity_type"] == "delegation"
        assert environment["admission"]["source_entity_id"] == str(delegation_id)
    # Re-admission (redelivered activity) is idempotent.
    assert (await _bind_child(fixture, parent, child_run_id, delegation_id))["run_id"] == (
        child_run_id
    )

    child_command = child.model_copy(update={"run_id": child_run_id})
    for kind in ("CreateRun", "StartRun"):
        assert (
            await handler.handle(run_command(fixture, child_command, snapshot, kind))
        ).status == "accepted"
    async with uow() as work:
        phase = await work.db_session.scalar(
            text("SELECT phase FROM evaluation_execution_leases WHERE run_id=:run"),
            {"run": child_run_id},
        )
    assert phase == "held"
    # Parent and child run together inside the one subject slot.
    assert await _occupied(uow, subject_pool) == 1
    assert await _occupied(uow) == 1
    assert (
        await handler.handle(
            run_command(fixture, child_command, snapshot, "CancelRun", {"reason": "test"})
        )
    ).status == "accepted"
    assert await _occupied(uow, subject_pool) == 1
    assert (
        await handler.handle(
            run_command(fixture, parent, snapshot, "CancelRun", {"reason": "test"})
        )
    ).status == "accepted"
    assert await _occupied(uow, subject_pool) == 0


async def test_child_needs_the_parent_to_hold_its_slot(budget_binding_fixture):
    from app.domain.evaluation.execution_slots import ExecutionSlotPolicy
    from app.infrastructure.repositories.db_evaluation_execution_repository import (
        DBEvaluationExecutionRepository,
    )

    fixture = budget_binding_fixture
    _, scope, *_, uow = fixture
    policy = ExecutionSlotPolicy(revision=1, subject_limit=1)
    parent, snapshot, _ = await _isolated_parent(fixture)
    handler = _kernel(fixture, policy)
    async with uow() as work:
        await DBEvaluationExecutionRepository(work.db_session).prepare(scope, parent.run_id, policy)
        await work.commit()
    # Prepared, not yet running: no held slot to share.
    with pytest.raises(ValueError, match="DELEGATION_EVALUATION_SLOT_UNAVAILABLE"):
        await _bind_child(fixture, parent, uuid4(), uuid4())
    for kind in ("CreateRun", "StartRun"):
        assert (
            await handler.handle(run_command(fixture, parent, snapshot, kind))
        ).status == "accepted"
    child_run_id = uuid4()
    await _bind_child(fixture, parent, child_run_id, uuid4())
    async with uow() as work:
        child = await work.evaluation_budget_control.binding(scope, child_run_id)
    # The parent waits (approval): its slot is released, so the child may not start.
    approval = run_command(
        fixture,
        parent,
        snapshot,
        "RequestApproval",
        {
            "approval_id": str(uuid4()),
            "subject_activity_id": str(uuid4()),
            "approval_kind": "tool_call",
            "risk_summary": "test",
            "subject_label": "test",
        },
    )
    assert (await handler.handle(approval)).status == "accepted"
    assert (
        await handler.handle(run_command(fixture, child, snapshot, "CreateRun"))
    ).status == "deferred"
    async with uow() as work:
        assert (
            await work.db_session.scalar(
                text("SELECT count(*) FROM execution_events WHERE stream_id=:run"),
                {"run": str(child_run_id)},
            )
            == 0
        )


async def test_replayed_or_unbound_parents_never_bind_a_child(budget_binding_fixture):
    from tests.app.infrastructure.repositories.test_evaluation_execution_slots import bound_run

    fixture = budget_binding_fixture
    uow = fixture[-1]
    recorded, _ = await bound_run(fixture)
    with pytest.raises(ValueError, match="DELEGATION_EVALUATION_REPLAYED"):
        await _bind_child(fixture, recorded, uuid4(), uuid4())
    production = type("Run", (), {"run_id": uuid4()})()
    with pytest.raises(ValueError, match="DELEGATION_EVALUATION_BUDGET_UNAVAILABLE"):
        await _bind_child(fixture, production, uuid4(), uuid4())
    async with uow() as work:
        assert (
            await work.db_session.scalar(
                text("SELECT count(*) FROM evaluation_budget_bindings WHERE body ? 'parent_run_id'")
            )
            == 0
        )


async def test_child_sends_reserve_in_the_parent_batch_under_their_own_logical_rounds(
    ready_dispatch,
):
    """Budget layer: the child's sends hit the parent's batch bucket once each, and its
    model rounds never share the parent's logical attempt counter (same lineage root)."""
    from app.application.execution.decisions.base import activity_identity
    from app.application.execution.run_context import run_execution_context
    from app.domain.evaluation.budget_binding import BudgetRunBinding
    from app.domain.execution.activity import ActivityContext
    from app.domain.execution.run import RunState
    from app.domain.models.authorization import AuthorizationContext
    from app.infrastructure.execution.budget_dispatch import DurableBudgetDispatchService
    from app.infrastructure.execution.postgres_activity_store import PostgresActivityStore
    from app.infrastructure.external.llm.base_llm import normalize_usage
    from app.infrastructure.repositories.db_evaluation_execution_repository import (
        DBEvaluationExecutionRepository,
    )
    from app.infrastructure.repositories.db_evaluation_lineage_repository import (
        DBEvaluationLineageRepository,
    )
    from core.config import load_deployment_settings
    from tests.app.execution_test_support import authenticated_session_factory

    (
        fixture,
        parent,
        request,
        context,
        model,
        payload,
        physical_policy,
        execution_policy,
        handler,
    ) = ready_dispatch
    service, scope, _, _, _, _, uow = fixture
    dispatch = DurableBudgetDispatchService(
        uow_factory=uow,
        inventory=service.budgets.inventory,
        physical_policy=physical_policy,
        execution_policy=execution_policy,
    )
    usage = normalize_usage(
        {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}, provider="openai"
    )
    # The parent exhausts its own first round (3 sends).
    for _ in range(3):
        identity = (await dispatch.before_send(scope, request, context, model, payload)).consume()
        await dispatch.after_send(scope, identity, usage, model.model_name)
    # The child binding, lineage and shared lease as the binder writes them (the
    # binder itself refuses this recorded parent; this test covers the send path).
    child_run_id = uuid4()
    auth = AuthorizationContext.system(KERNEL_ACTOR)
    async with uow(auth) as work:
        repo = DBEvaluationExecutionRepository(work.db_session)
        child = BudgetRunBinding.model_validate(
            {
                **parent.model_dump(mode="json"),
                "run_id": str(child_run_id),
                "source_entity_type": "delegation",
                "source_entity_id": str(uuid4()),
                "parent_run_id": str(parent.run_id),
            }
        )
        await repo.controls.bind(scope, child)
        await DBEvaluationLineageRepository(work.db_session).link_delegated(scope, child_run_id)
        await repo.prepare_delegated(scope, child)
        await work.commit()
    snapshot = context.run.policy_snapshot
    for kind in ("CreateRun", "StartRun"):
        assert (
            await handler.handle(run_command(fixture, child, snapshot, kind))
        ).status == "accepted"
    async with uow(auth) as work:
        state = RunState.model_validate(
            await work.db_session.scalar(
                text("SELECT state FROM evaluation_execution_leases WHERE run_id=:run"),
                {"run": child_run_id},
            )
        )
    activity_id = activity_identity(state, "model:0")
    assert (
        await handler.handle(
            run_command(
                fixture,
                child,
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
    factory = authenticated_session_factory(
        uow().session_factory.kw["bind"],
        signing_secret=load_deployment_settings().database_authorization_signing_secret,
    )
    store = PostgresActivityStore(session_factory=factory, authorization=auth)
    claim = (
        await store.claim(
            now=datetime.now(UTC), limit=1, worker_id="d2", claim_ttl=timedelta(minutes=5)
        )
    )[0]
    assert claim.request.activity_id == activity_id
    assert await store.mark_call_started(claim, now=datetime.now(UTC))
    assert (
        await handler.handle(
            run_command(
                fixture,
                child,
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
    async with uow(auth) as work:
        state = RunState.model_validate(
            await work.db_session.scalar(
                text("SELECT state FROM evaluation_execution_leases WHERE run_id=:run"),
                {"run": child_run_id},
            )
        )
    child_context = ActivityContext(
        worker_id="d2",
        claim_generation=claim.claim_generation,
        idempotency_key=str(activity_id),
        owner_user_id=scope.user_id,
        team_id=None,
        run=run_execution_context(state),
    )
    identity = (
        await dispatch.before_send(scope, claim.request, child_context, model, payload)
    ).consume()
    await dispatch.after_send(scope, identity, usage, model.model_name)
    async with uow(auth) as work:
        rows = (
            (
                await work.db_session.execute(
                    text("SELECT run_id,sends FROM evaluation_model_logical_calls ORDER BY sends")
                )
            )
            .mappings()
            .all()
        )
        assert [(row["run_id"], row["sends"]) for row in rows] == [
            (child_run_id, 1),
            (parent.run_id, 3),
        ]
        demand = await work.db_session.scalar(
            text(
                "SELECT r.demand FROM evaluation_budget_reservations r WHERE CAST(r.call_identity AS text)=:id"
            ),
            {"id": identity},
        )
        assert "5:batch:" + str(parent.namespace_id) in {b["key"] for b in demand["buckets"]}
        # One settled reservation per send: 3 parent + 1 child, each counted once.
        assert (
            await work.db_session.scalar(
                text("SELECT count(*) FROM evaluation_budget_reservations WHERE state='settled'")
            )
            == 4
        )
