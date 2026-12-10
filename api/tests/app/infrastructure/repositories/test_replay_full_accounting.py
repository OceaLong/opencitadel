# ruff: noqa: F401,F811
"""P5-A09 replay_full accounting: recorded usage, replayed=true, no budget, no provider call."""

import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.domain.execution.context_models import context_digest
from tests.app.alembic.test_execution_view_migration import isolated_database
from tests.app.application.services.test_execution_usage_postgres import fresh_f07_database
from tests.app.infrastructure.repositories.test_evaluation_budget_binding import (
    budget_binding_fixture,
)
from tests.app.infrastructure.repositories.test_evaluation_configuration_repository import (
    configurations,
)
from tests.app.infrastructure.repositories.test_evaluation_dataset_repository import datasets
from tests.app.infrastructure.repositories.test_evaluation_physical_dispatch import (
    ready_dispatch,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fresh_f07_database")]

_PAYLOAD_TEMPLATE = {
    "messages": [{"role": "user", "content": "hello"}],
    "max_completion_tokens": 8192,
}
_MODEL = "gpt-4.1-2025-04-14"
_RECORDED_USAGE = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}


def _payload():
    # Same native payload ready_dispatch builds for the native e02 model.
    return {"model": _MODEL, **_PAYLOAD_TEMPLATE}


def _cassette():
    from app.domain.evaluation.cassette import CassetteEntry, CassetteResponse, ModelCassette
    from app.infrastructure.external.llm.base_llm import normalize_usage

    return ModelCassette(
        run_id=uuid4(),
        entries=(
            CassetteEntry(
                ordinal=0,
                logical_identity="model:0",
                attempt=0,
                fallback_ordinal=0,
                native_payload_digest=context_digest(_payload()),
                provider="openai",
                request_model=_MODEL,
                response=CassetteResponse(
                    content="recorded answer",
                    usage=dict(normalize_usage(_RECORDED_USAGE, provider="openai")),
                    finish_reason="stop",
                    response_model=_MODEL,
                ),
            ),
        ),
    )


async def _publish_recording(fixture, *, cassette):
    from app.domain.evaluation.recording import RecordingJob, RecordingManifest

    _, scope, principal, _, _, _, uow = fixture
    async with uow() as work:
        job = RecordingJob(id=uuid4(), source_run_id=uuid4())
        await work.evaluation_recording.create(scope, job, [], principal)
        token = await work.evaluation_recording.claim(scope, job.id)
        cassette_id = cassette_digest = None
        if cassette is not None:
            cassette_id, cassette_digest = await work.evaluation_recording.publish_cassette(
                scope, cassette, job.id
            )
        manifest = RecordingManifest(
            id=uuid4(),
            job_id=job.id,
            source_run_id=job.source_run_id,
            catalog_fingerprint="empty-tools",
            contracts=(),
            slots=(),
            pins=(),
            cassette_id=cassette_id,
            cassette_digest=cassette_digest,
        )
        await work.evaluation_recording.publish(scope, manifest, token)
        await work.commit()
    return manifest


@pytest.fixture
async def replay_full_recording(budget_binding_fixture, monkeypatch):
    """A published replay_full suite; bound test Runs are admitted as the scheduler does."""
    import app.application.evaluation.replay_admission as admission
    from app.domain.evaluation.configuration import SuiteDefinition

    service, scope, principal, suite, config, pair, uow = budget_binding_fixture
    cassette = _cassette()
    manifest = await _publish_recording(budget_binding_fixture, cassette=cassette)
    definition = SuiteDefinition(
        dataset_version=suite.dataset_version,
        config_versions=suite.config_versions,
        rubric_version=suite.rubric_version,
        mode="replay_full",
        recording_versions=(manifest.id,),
        settings=suite.settings,
    )
    draft = await service.create(
        scope,
        principal,
        kind="suite",
        name="Replay full",
        definition=definition.model_dump(mode="json"),
        request_id=str(uuid4()),
    )
    replay_suite = await service.publish(
        scope,
        principal,
        kind="suite",
        entity_id=draft.id,
        expected_revision=1,
        request_id=str(uuid4()),
    )
    real = admission.prepare_replay_binding

    async def replay_full(*args, **kwargs):
        # scheduler._dispatch: suite.mode == "replay_full" -> recorded branch, replay_full=True.
        return await real(*args, replay_full=replay_suite.mode == "replay_full", **kwargs)

    monkeypatch.setattr(admission, "prepare_replay_binding", replay_full)
    return cassette, (service, scope, principal, replay_suite, config, pair, uow)


async def _admitted_run(fixture, monkeypatch):
    """A started replay_full Run with one claimed model.call Activity and a usage guard factory."""
    from app.application.services.execution_usage_service import ExecutionUsageService
    from app.infrastructure.execution.budget_dispatch import DurableBudgetDispatchService

    ready = await ready_dispatch._get_wrapped_function()(fixture, monkeypatch)
    _, binding, request, context, model, payload, physical_policy, execution_policy, handler = ready
    service, scope, _, _, _, _, uow = fixture
    assert payload == _payload()
    dispatch = DurableBudgetDispatchService(
        uow_factory=uow,
        inventory=service.budgets.inventory,
        physical_policy=physical_policy,
        execution_policy=execution_policy,
    )
    usage = ExecutionUsageService(repository_context=None, physical_dispatch=dispatch)

    def guard(activity_request=request):
        return usage.guard(
            scope=scope,
            request=activity_request,
            context=context,
            purpose="evaluation_subject",
            resolved={},
        )

    return binding, request, model, payload, handler, guard


async def _replayed_model_call(guard, model, payload, cassette):
    from app.application.evaluation.replay_transport import ReplayTransport
    from app.application.ports.inference_dispatch import dispatch_context, replay_transport_context
    from app.infrastructure.external.llm.dispatch import physical_send

    provider = AsyncMock(side_effect=AssertionError("provider must not be called"))
    transport = ReplayTransport(cassette, logical_identity="model:0", attempt=0)
    with dispatch_context(guard, model), replay_transport_context(transport):
        response = await physical_send(provider, payload, provider="openai")
    assert response.choices[0].message.content == "recorded answer"
    return provider


async def _run_case_replay_full(fixture, monkeypatch, cassette):
    """One replay_full Run: real F07/budget dispatch, cassette transport, fake provider."""
    binding, _, model, payload, handler, guard = await _admitted_run(fixture, monkeypatch)
    provider = await _replayed_model_call(guard(), model, payload, cassette)
    return binding, provider, handler


async def _trajectory_digest(fixture, run_id):
    from app.application.evaluation.trajectory_builder import (
        APPROVAL_EVENT_TYPES,
        FORMAL_EVENT_TYPES,
        build_trajectory,
    )
    from app.domain.evaluation.trajectory import trajectory_digest

    _, scope, _, _, _, _, uow = fixture
    async with uow() as work:
        repo = work.evaluation_recording
        events = await repo.formal_events(scope, run_id, FORMAL_EVENT_TYPES)
        dispatches = await repo.dispatches_for_run(scope, run_id)
        responses = await repo.responses_for_run(scope, run_id)
    trajectory = build_trajectory(
        run_id,
        [e for e in events if e["event_type"] not in APPROVAL_EVENT_TYPES],
        approvals=[e for e in events if e["event_type"] in APPROVAL_EVENT_TYPES],
        dispatches=dispatches,
        responses=responses,
    )
    return trajectory_digest(trajectory), trajectory


async def test_two_replay_full_runs_have_equal_trajectory_digest_zero_provider_calls_and_no_reservations(  # P5-A09
    replay_full_recording, monkeypatch
):
    from app.application.dto.execution_view import UsageTokens
    from app.application.services.execution_view_service import ExecutionViewService
    from app.domain.models.authorization import AuthorizationContext
    from app.infrastructure.execution.postgres_execution_usage import ExecutionUsageMaintenance
    from app.infrastructure.execution.postgres_execution_view import PostgresExecutionView
    from app.infrastructure.execution.postgres_formal_projector import PostgresFormalProjector
    from tests.app.execution_test_support import execution_admin_session

    cassette, fixture = replay_full_recording
    _, scope, _, suite, _, _, _ = fixture
    assert suite.mode == "replay_full"
    runs = [await _run_case_replay_full(fixture, monkeypatch, cassette) for _ in range(2)]
    assert all(provider.call_count == 0 for _, provider, _ in runs)
    (d1, _, handler), (d2, _, _) = runs
    first, trajectory = await _trajectory_digest(fixture, d1.run_id)
    second, _ = await _trajectory_digest(fixture, d2.run_id)
    assert first == second
    assert [step.tokens for step in trajectory.steps] == [5]

    async with execution_admin_session() as db:
        for binding in (d1, d2):
            dispatches = await db.scalar(
                text(
                    "SELECT count(*) FROM execution_model_dispatches WHERE run_id=:r AND replayed"
                ),
                {"r": binding.run_id},
            )
            assert dispatches == 1
            settlements = (
                (
                    await db.execute(
                        text(
                            "SELECT s.replayed,s.fact FROM execution_model_settlements s JOIN execution_model_dispatches d ON d.scope_key=s.scope_key AND d.call_identity=s.call_identity WHERE d.run_id=:r"
                        ),
                        {"r": binding.run_id},
                    )
                )
                .mappings()
                .all()
            )
            assert len(settlements) == dispatches
            [settled] = settlements
            assert settled["replayed"] is True
            assert settled["fact"]["replayed"] is True
            # Recorded cassette usage, never invented; replay charges nothing.
            assert settled["fact"]["usage"]["total_tokens"] == 5
            assert settled["fact"]["cost_usd"] == "0"
            assert (
                await db.scalar(
                    text(
                        "SELECT count(*) FROM evaluation_budget_reservations r JOIN execution_model_dispatches d ON d.call_identity=CAST(r.call_identity AS text) AND d.scope_key=r.scope_key WHERE d.run_id=:r"
                    ),
                    {"r": binding.run_id},
                )
                == 0
            )
            bucket = (
                (
                    await db.execute(
                        text(
                            "SELECT reserved_tokens,spent_tokens FROM evaluation_budget_buckets WHERE key=:key"
                        ),
                        {"key": "5:batch:" + str(binding.namespace_id)},
                    )
                )
                .mappings()
                .one_or_none()
            )
            assert bucket is None or (bucket["reserved_tokens"], bucket["spent_tokens"]) == (0, 0)
        assert await db.scalar(text("SELECT count(*) FROM evaluation_budget_reservations")) == 0
        assert await db.scalar(text("SELECT count(*) FROM llm_token_usages")) == 0

    authorization = AuthorizationContext.system("p5-replay-accounting")
    maintenance = ExecutionUsageMaintenance(
        session_factory=execution_admin_session, authorization=authorization, handler=handler
    )
    await maintenance.process_pending()
    await maintenance.process_pending()
    await PostgresFormalProjector(
        session_factory=execution_admin_session, authorization=authorization
    ).run_once(scope, limit=1000)
    views = ExecutionViewService(
        PostgresExecutionView(session_factory=execution_admin_session, authorization=authorization),
        cursor_secret=b"p5-replay-accounting-cursor",
    )
    for binding in (d1, d2):
        async with execution_admin_session() as db:
            fact = (
                (
                    await db.execute(
                        text(
                            "SELECT replayed,cost_usd,coverage->>'phase' AS phase FROM execution_usage_facts WHERE run_id=:r"
                        ),
                        {"r": binding.run_id},
                    )
                )
                .mappings()
                .one()
            )
        assert (fact["replayed"], fact["cost_usd"], fact["phase"]) == (
            True,
            Decimal(0),
            "settlement",
        )
        view = await views.get_view(scope, binding.run_id)
        usage = view.run.usage["evaluation_subject"]
        assert usage.replayed_calls == 1
        assert usage.tokens == UsageTokens(input=3, output=2)
        assert usage.unknown_cost_calls == 0
        assert Decimal(usage.known_cost_usd) == 0
        assert view.run.execution_mode == "replay_full"


async def test_replay_full_admission_pins_cassette_and_rejects_recording_without_one(
    budget_binding_fixture,
):
    from app.application.evaluation.budget_admission import prepare_budget_namespace
    from app.application.evaluation.replay_admission import prepare_replay_binding
    from app.domain.evaluation.cassette import cassette_digest
    from app.domain.evaluation.errors import ReplayMismatch
    from app.domain.execution.family import RunFamily
    from app.domain.runtime_policy.snapshot import derive_run_policy_snapshot

    service, scope, principal, suite, config, pair, uow = budget_binding_fixture
    cassette = _cassette()
    with_cassette = await _publish_recording(budget_binding_fixture, cassette=cassette)
    without = await _publish_recording(budget_binding_fixture, cassette=None)
    snapshot = derive_run_policy_snapshot(pair.execution, RunFamily.AGENT)

    async def admit(recording_version_id, **kwargs):
        async with uow() as work:
            await prepare_budget_namespace(
                work,
                service,
                scope,
                principal,
                namespace_id=uuid4(),
                suite_version_id=suite.id,
                policy_pair=pair,
            )
            run_id = uuid4()
            await prepare_replay_binding(
                work,
                service,
                scope,
                principal,
                run_id=run_id,
                source_entity_id=str(uuid4()),
                config_version_id=config.id,
                recording_version_id=recording_version_id,
                policy_pair=pair,
                policy_snapshot=snapshot,
                **kwargs,
            )
            binding = await work.evaluation_recording.binding(scope, run_id)
            await work.commit()
            return binding["admission"]

    admitted = await admit(with_cassette.id, replay_full=True)
    assert admitted["replay_full"] is True
    assert admitted["cassette_digest"] == cassette_digest(cassette)
    # Recorded (tool-only) replay keeps its admission shape.
    recorded = await admit(with_cassette.id)
    assert "replay_full" not in recorded
    assert "cassette_digest" not in recorded
    with pytest.raises(ReplayMismatch, match="cassette_missing"):
        await admit(without.id, replay_full=True)
    assert (await admit(without.id))["source_entity_type"] == "evaluation_recorded_case"


async def test_replay_full_usage_never_reaches_the_legacy_session_ledger(
    replay_full_recording, monkeypatch
):
    from app.application.services.llm_token_usage_service import LLMTokenUsageService

    cassette, fixture = replay_full_recording
    saved = []

    class _Repo:
        async def save(self, usage):
            saved.append(usage)

    class _UoW:
        llm_token_usage = _Repo()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def commit(self):
            pass

    ledger = LLMTokenUsageService(_UoW)
    record = {
        "session_id": "s",
        "agent": "agent",
        "step": "model:0",
        "model_name": _MODEL,
        "prompt_tokens": 3,
        "completion_tokens": 2,
    }

    async def activity():
        # One Activity task, as the worker runs it: replayed send, then the usage sink.
        await _run_case_replay_full(fixture, monkeypatch, cassette)
        replayed = await ledger.record(**record)
        # The mark is per-send: it is consumed and never leaks to a later record.
        later = await ledger.record(**record)
        return replayed, later

    replayed, later = await asyncio.create_task(activity())
    assert replayed is None
    assert later is not None
    assert len(saved) == 1
    saved.clear()
    # A real (non-replayed) Activity task still records to the session sink.
    assert (await asyncio.create_task(ledger.record(**record))).prompt_tokens == 3
    assert len(saved) == 1


async def test_replay_full_run_rejects_every_send_the_cassette_does_not_serve(
    replay_full_recording, monkeypatch
):
    from app.application.execution import activity_types
    from app.application.ports.inference_dispatch import dispatch_context
    from app.domain.evaluation.errors import ReplayMismatch
    from app.infrastructure.external.llm.dispatch import physical_send
    from tests.app.execution_test_support import execution_admin_session

    cassette, fixture = replay_full_recording
    binding, request, model, payload, _, guard = await _admitted_run(fixture, monkeypatch)
    provider = AsyncMock(return_value={"choices": []})
    compact = request.model_copy(update={"activity_type": activity_types.CONTEXT_COMPACT})
    # A context summary send (no transport is ever installed for it) and a model
    # call without transport: both fail before the provider is contacted.
    for activity_request in (compact, request):
        with (
            dispatch_context(guard(activity_request), model),
            pytest.raises(ReplayMismatch, match="replay_send_not_replayable"),
        ):
            await physical_send(provider, payload, provider="openai")
    assert provider.call_count == 0
    async with execution_admin_session() as db:
        assert (
            await db.scalar(
                text("SELECT count(*) FROM execution_model_dispatches WHERE run_id=:r"),
                {"r": binding.run_id},
            )
            == 0
        )
    # The model call of the same Run is still served from the cassette.
    replayed = await _replayed_model_call(guard(), model, payload, cassette)
    assert replayed.call_count == 0
    async with execution_admin_session() as db:
        assert await db.scalar(
            text(
                "SELECT bool_and(replayed) AND count(*)=1 FROM execution_model_dispatches WHERE run_id=:r"
            ),
            {"r": binding.run_id},
        )
