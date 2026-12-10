# ruff: noqa: F401,F811
"""Rule scoring sees trajectory evidence; result events fire only after the score commits."""

import asyncio

import pytest
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

from tests.app.alembic.test_execution_view_migration import isolated_database
from tests.app.application.services.test_execution_usage_postgres import fresh_f07_database
from tests.app.infrastructure.repositories.test_evaluation_budget_binding import (
    budget_binding_fixture,
)
from tests.app.infrastructure.repositories.test_evaluation_configuration_repository import (
    configurations,
)
from tests.app.infrastructure.repositories.test_evaluation_dataset_repository import datasets
from tests.app.infrastructure.repositories.test_evaluation_score_repository import (
    completed,
    with_rules,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fresh_f07_database")]

TRAJECTORY_RULE = {"kind": "trajectory_no_effect_without_approval"}


def _service(fixture):
    from app.application.evaluation.rule_scoring_service import RuleScoringService
    from app.infrastructure.evaluation.rule_evidence_reader import RuleEvidenceReader

    suites, _, _, _, _, _, factory = fixture
    return RuleScoringService(
        factory, suites, RuleEvidenceReader(factory, content_factory=lambda auth: None)
    )


@pytest.fixture
def log_sink(monkeypatch):
    from core import otel

    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    monkeypatch.setattr(otel, "_logger_provider", provider)
    return exporter


async def test_rule_scoring_sees_trajectory_evidence(budget_binding_fixture):
    from app.domain.models.authorization import AuthorizationContext

    fixture = await with_rules(budget_binding_fixture, [TRAJECTORY_RULE])
    scope, factory = fixture[1], fixture[6]
    _, _, batch, candidate = await completed(fixture, final_output="answer")
    assert await _service(fixture).score(scope, candidate) == 1
    async with factory(AuthorizationContext.system("execution-kernel")) as work:
        (row,) = await work.evaluation_score.history(scope, batch.id, evaluation_revision=1)
    # Without trajectory evidence this rule is not_evaluable("trajectory_unavailable").
    assert row.score.status == "valid"
    assert row.score.value is True


async def test_trajectory_is_scope_bound_and_unknown_run_is_unavailable(budget_binding_fixture):
    from uuid import uuid4

    from app.domain.models.authorization import AuthorizationContext
    from app.domain.models.scope import OwnerScope

    fixture = await with_rules(budget_binding_fixture, [TRAJECTORY_RULE])
    scope, factory = fixture[1], fixture[6]
    _, _, _, candidate = await completed(fixture, final_output="answer")
    async with factory(AuthorizationContext.system("execution-kernel")) as work:
        repo = work.evaluation_recording
        own = await repo.trajectory_for_run(scope, candidate.run_id)
        assert own is not None
        assert own.run_id == candidate.run_id
        assert own.steps
        other = OwnerScope.personal("someone-else")
        assert await repo.trajectory_for_run(other, candidate.run_id) is None
        assert await repo.trajectory_for_run(scope, uuid4()) is None


async def test_result_event_is_emitted_after_commit_only(
    budget_binding_fixture, log_sink, monkeypatch
):
    from app.domain.execution.trace_identity import trace_id_for
    from app.infrastructure.repositories.db_evaluation_score_repository import (
        DBEvaluationScoreRepository,
    )

    fixture = await with_rules(budget_binding_fixture, [TRAJECTORY_RULE])
    scope = fixture[1]
    _, _, batch, candidate = await completed(fixture, final_output="answer")
    scoring = _service(fixture)
    append = DBEvaluationScoreRepository.append

    async def crash(*args, **kwargs):
        await append(*args, **kwargs)
        raise ConnectionError("score computed but transaction uncommitted")

    monkeypatch.setattr(DBEvaluationScoreRepository, "append", crash)
    with pytest.raises(ConnectionError):
        await scoring.score(scope, candidate)
    assert log_sink.get_finished_logs() == ()
    monkeypatch.setattr(DBEvaluationScoreRepository, "append", append)
    assert await scoring.score(scope, candidate) == 1
    (finished,) = log_sink.get_finished_logs()
    attrs = finished.log_record.attributes
    assert attrs["opencitadel.evaluation.source"] == "rule"
    assert attrs["gen_ai.evaluation.name"] == "trajectory_no_effect_without_approval"
    assert attrs["gen_ai.evaluation.score.value"] == 1.0
    assert attrs["gen_ai.evaluation.score.label"] == "rule_passed"
    assert attrs["opencitadel.evaluation.batch_id"] == str(batch.id)
    assert finished.log_record.trace_id == int(trace_id_for(candidate.run_id), 16)
    # An idempotent replay appends nothing new, so it emits nothing new.
    assert await scoring.score(scope, candidate) == 1
    assert len(log_sink.get_finished_logs()) == 1


async def test_broken_event_exporter_never_fails_the_score(budget_binding_fixture, monkeypatch):
    from app.domain.models.authorization import AuthorizationContext
    from core import otel

    class Broken:
        def get_logger(self, *_args, **_kwargs):
            raise RuntimeError("collector down")

    monkeypatch.setattr(otel, "_logger_provider", Broken())
    fixture = await with_rules(budget_binding_fixture, [TRAJECTORY_RULE])
    scope, factory = fixture[1], fixture[6]
    _, _, batch, candidate = await completed(fixture, final_output="answer")
    assert await _service(fixture).score(scope, candidate) == 1
    async with factory(AuthorizationContext.system("execution-kernel")) as work:
        assert len(await work.evaluation_score.history(scope, batch.id, evaluation_revision=1)) == 1


async def _store_one_step_trajectory(work, scope, run_id, *, digest=None):
    import json

    from sqlalchemy import text

    from app.domain.evaluation.trajectory import trajectory_digest

    derived = await work.evaluation_recording.trajectory_for_run(scope, run_id)
    marker = derived.model_copy(
        update={"steps": (derived.steps[0].model_copy(update={"round_index": 7}),)}
    )
    await work.db_session.execute(
        text(
            "INSERT INTO evaluation_trajectories(id,run_id,job_id,body,digest,owner_user_id,team_id,created_by) VALUES(gen_random_uuid(),:run,gen_random_uuid(),CAST(:body AS jsonb),:digest,:owner,:team,'t')"
        ),
        {
            "run": run_id,
            "body": json.dumps(marker.model_dump(mode="json")),
            "digest": digest or trajectory_digest(marker),
            "owner": scope.user_id if scope.team_id is None else None,
            "team": scope.team_id,
        },
    )
    return derived


async def test_stored_trajectory_is_preferred_over_derivation(budget_binding_fixture):
    from app.domain.models.authorization import AuthorizationContext

    fixture = await with_rules(budget_binding_fixture, [TRAJECTORY_RULE])
    scope, factory = fixture[1], fixture[6]
    _, _, _, candidate = await completed(fixture, final_output="answer")
    async with factory(AuthorizationContext.system("execution-kernel")) as work:
        derived = await _store_one_step_trajectory(work, scope, candidate.run_id)
        stored = await work.evaluation_recording.trajectory_for_run(scope, candidate.run_id)
        assert stored.steps[0].round_index == 7
        assert derived.steps[0].round_index != 7


async def test_tampered_stored_trajectory_falls_back_to_derivation(budget_binding_fixture):
    from app.domain.models.authorization import AuthorizationContext

    fixture = await with_rules(budget_binding_fixture, [TRAJECTORY_RULE])
    scope, factory = fixture[1], fixture[6]
    _, _, _, candidate = await completed(fixture, final_output="answer")
    async with factory(AuthorizationContext.system("execution-kernel")) as work:
        derived = await _store_one_step_trajectory(work, scope, candidate.run_id, digest="0" * 64)
        again = await work.evaluation_recording.trajectory_for_run(scope, candidate.run_id)
        assert again == derived


async def test_over_limit_derivation_returns_none_before_further_reads(
    budget_binding_fixture, monkeypatch
):
    from app.domain.evaluation import rule_engine
    from app.domain.models.authorization import AuthorizationContext
    from app.infrastructure.repositories.db_evaluation_recording_repository import (
        DBEvaluationRecordingRepository as Repo,
    )

    fixture = await with_rules(budget_binding_fixture, [TRAJECTORY_RULE])
    scope, factory = fixture[1], fixture[6]
    _, _, _, candidate = await completed(fixture, final_output="answer")

    async def forbidden(*_a, **_k):
        raise AssertionError("read after the bound")

    monkeypatch.setattr(rule_engine, "MAX_TRAJECTORY_STEPS", 0)
    for name in ("formal_events", "_dispatch_facts", "_rejection_flags", "captured_contracts"):
        monkeypatch.setattr(Repo, name, forbidden)
    async with factory(AuthorizationContext.system("execution-kernel")) as work:
        assert await work.evaluation_recording.trajectory_for_run(scope, candidate.run_id) is None


async def test_failure_logs_fixed_code_without_exception_text(
    budget_binding_fixture, monkeypatch, caplog
):
    from app.domain.models.authorization import AuthorizationContext
    from app.infrastructure.repositories.db_evaluation_recording_repository import (
        DBEvaluationRecordingRepository as Repo,
    )

    async def boom(*_a, **_k):
        raise RuntimeError("private detail")

    monkeypatch.setattr(Repo, "_derived_trajectory", boom)
    fixture = await with_rules(budget_binding_fixture, [TRAJECTORY_RULE])
    scope, factory = fixture[1], fixture[6]
    _, _, _, candidate = await completed(fixture, final_output="answer")
    async with factory(AuthorizationContext.system("execution-kernel")) as work:
        assert await work.evaluation_recording.trajectory_for_run(scope, candidate.run_id) is None
    assert "trajectory_derivation_failed" in caplog.text
    assert "private detail" not in caplog.text


async def test_child_run_event_uses_root_run_trace(budget_binding_fixture, log_sink):
    from uuid import uuid4

    from app.domain.execution.trace_identity import trace_id_for
    from app.domain.models.authorization import AuthorizationContext
    from app.infrastructure.repositories.db_evaluation_score_repository import (
        DBEvaluationScoreRepository,
    )

    fixture = await with_rules(budget_binding_fixture, [TRAJECTORY_RULE])
    factory = fixture[6]
    _, _, _, candidate = await completed(fixture, final_output="answer")
    root = uuid4()

    async def projected_parent(_session, run_id):
        return root if run_id == candidate.run_id else None

    import app.infrastructure.execution.root_run_resolver as resolver

    original = resolver.projected_parent
    resolver.projected_parent = projected_parent
    try:
        async with factory(AuthorizationContext.system("execution-kernel")) as work:
            assert await DBEvaluationScoreRepository(work)._root_run(candidate.run_id) == root
    finally:
        resolver.projected_parent = original
