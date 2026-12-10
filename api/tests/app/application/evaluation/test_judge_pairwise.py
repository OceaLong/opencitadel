# ruff: noqa: F401,F811
"""P5-A14: pairwise Judge preferences are stored apart from pointwise scores (real PostgreSQL)."""

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from tests.app.alembic.test_execution_view_migration import isolated_database
from tests.app.application.services.test_execution_usage_postgres import fresh_f07_database
from tests.app.execution_test_support import with_current_test_claim
from tests.app.infrastructure.repositories.test_evaluation_batch_repository import (
    actual_handler,
    scheduled_batch,
)
from tests.app.infrastructure.repositories.test_evaluation_budget_binding import (
    budget_binding_fixture,
)
from tests.app.infrastructure.repositories.test_evaluation_configuration_repository import (
    configurations,
)
from tests.app.infrastructure.repositories.test_evaluation_dataset_repository import datasets
from tests.app.infrastructure.repositories.test_evaluation_judge_repository import finish_judge

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fresh_f07_database")]


def _kernel():
    from app.domain.models.authorization import AuthorizationContext

    return AuthorizationContext.system("execution-kernel")


async def _pairwise_suite(fixture, *, swapped):
    """Two subject configurations under a pairwise rubric; the seed fixes the A/B order."""
    from app.domain.evaluation.configuration import ConfigSelection, SuiteDefinition
    from app.domain.evaluation.pairwise import presentation_swapped
    from app.domain.evaluation.rubric import RubricDefinition

    suites, scope, principal, suite, config, *tail = fixture

    async def publish(kind, definition):
        draft = await suites.create(
            scope,
            principal,
            kind=kind,
            name=kind,
            definition=definition.model_dump(mode="json"),
            request_id=str(uuid4()),
        )
        return await suites.publish(
            scope,
            principal,
            kind=kind,
            entity_id=draft.id,
            expected_revision=1,
            request_id=str(uuid4()),
        )

    challenger = await publish(
        "config", ConfigSelection(model_id="e02-model", prompt="Answer briefly.")
    )
    pointwise = await suites.get_version(scope, principal, "rubric", suite.rubric_version)
    rubric = await publish(
        "rubric",
        RubricDefinition(
            judge_config_version=pointwise.judge_config_version, judge_mode="pairwise"
        ),
    )
    dataset = await suites.datasets.get_version(scope, principal, suite.dataset_version)
    case = dataset.cases[0].id
    seed = next(
        s
        for s in range(64)
        if presentation_swapped(s, case, suite.config_versions[0], challenger.id, 0) is swapped
    )
    definition = SuiteDefinition(**{k: getattr(suite, k) for k in SuiteDefinition.model_fields})
    definition = definition.model_copy(
        update={
            "config_versions": (suite.config_versions[0], challenger.id),
            "rubric_version": rubric.id,
            "settings": definition.settings.model_copy(update={"seed": seed}),
        }
    )
    suite = await publish("suite", definition)
    return (suites, scope, principal, suite, config, *tail), challenger


async def _complete(fixture, scheduler, row, output):
    """Drive one subject Run to completion with a recorded final answer."""
    from app.domain.execution.commands import CommandEnvelope
    from app.domain.models.artifact_provenance import ArtifactProducer
    from app.infrastructure.execution.postgres_activity_store import PostgresActivityStore
    from app.infrastructure.execution.postgres_execution_content import ExecutionContentWriter

    _, scope, *_ = fixture
    handler = actual_handler(fixture, scheduler.execution_policy)
    create = CommandEnvelope.model_validate(row["envelope"])
    assert (await handler.handle(create)).status == "accepted"

    async def command(kind, payload, version=1, command_id=None):
        result = await handler.handle(
            await with_current_test_claim(
                handler,
                create.model_copy(
                    update={
                        "command_id": command_id or uuid4(),
                        "command_type": kind,
                        "command_schema_version": version,
                        "expected_stream_version": None,
                        "payload": payload,
                    }
                ),
            )
        )
        assert result.status == "accepted", result

    await command("StartRun", {})
    activity = uuid4()
    await command(
        "RequestActivity",
        {
            "activity_id": str(activity),
            "activity_type": "model.call",
            "timeout_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            "input_ref": "p5a14/input",
            "input_digest": "a" * 64,
        },
        2,
    )
    store = PostgresActivityStore(session_factory=handler._session_factory, authorization=_kernel())
    claim = (
        await store.claim(
            now=datetime.now(UTC), limit=1, worker_id="p5a14", claim_ttl=timedelta(minutes=5)
        )
    )[0]
    assert await store.mark_call_started(claim, now=datetime.now(UTC))
    await command(
        "MarkActivityCallStarted",
        {"activity_id": str(activity), "generation": 0, "claim_generation": claim.claim_generation},
        2,
    )
    command_id = uuid4()
    await ExecutionContentWriter(
        session_factory=handler._session_factory, authorization=_kernel(), objects=None
    ).record(
        ArtifactProducer(
            scope=scope,
            run_id=row["run_id"],
            activity_id=activity,
            generation=0,
            claim_generation=claim.claim_generation,
        ),
        command_id=command_id,
        phase="output",
        value={"kind": "model", "message": {"role": "assistant", "content": output}},
    )
    await command(
        "CompleteActivity",
        {
            "activity_id": str(activity),
            "generation": 0,
            "claim_generation": claim.claim_generation,
            "result_ref": "p5a14/final",
            "result_summary": "truncated preview",
        },
        2,
        command_id,
    )
    await command("CompleteRun", {"result_ref": "p5a14/final"})


def _envelope(score):
    return json.dumps(
        {
            "status": "complete",
            "dimensions": [
                {"name": "preference", "score": score, "reason": "A is better", "evidence": []}
            ],
            "unavailable_reason": None,
        }
    )


@pytest.mark.parametrize("swapped", [False, True])
async def test_pairwise_results_stored_separately_and_summarized(
    budget_binding_fixture, swapped
):  # P5-A14
    import httpx
    from fastapi import FastAPI

    from app.application.evaluation.batch_service import BatchService
    from app.application.evaluation.judge_service import JudgeService
    from app.application.evaluation.rule_scoring_service import RuleScoringService
    from app.domain.models.scope import WorkspaceContext
    from app.infrastructure.evaluation.rule_evidence_reader import RuleEvidenceReader
    from app.infrastructure.execution.postgres_formal_projector import PostgresFormalProjector
    from app.interfaces.auth_dependencies import get_workspace_context
    from app.interfaces.endpoints.evaluation_summary_routes import router
    from app.interfaces.errors.exception_handlers import register_exception_handlers
    from app.interfaces.service_dependencies import get_batch_service

    fixture, challenger = await _pairwise_suite(budget_binding_fixture, swapped=swapped)
    suites, scope, principal, suite, _config, _pair, factory = fixture
    baseline = suite.config_versions[0]
    _, scheduler, batch = await scheduled_batch(fixture)
    await scheduler.tick(datetime.now(UTC))
    async with factory(_kernel()) as work:
        rows = await work.evaluation_batch.results(scope, batch.id)
    assert {r["config_version_id"] for r in rows} == {baseline, challenger.id}
    answers = {baseline: "answer from config A", challenger.id: "answer from config B"}
    for row in rows:
        await _complete(fixture, scheduler, row, answers[row["config_version_id"]])
    handler = actual_handler(fixture, scheduler.execution_policy)
    await PostgresFormalProjector(
        session_factory=handler._session_factory, authorization=_kernel()
    ).run_once(scope, limit=100)
    await scheduler.tick(datetime.now(UTC))
    case_count = len({r["case_revision_id"] for r in rows})

    reader = RuleEvidenceReader(factory, content_factory=lambda auth: None)
    await RuleScoringService(factory, suites, reader).score_batch(scope, batch.id)
    judge = JudgeService(
        factory,
        suites,
        reader,
        scheduler.admission,
        execution_policy=scheduler.execution_policy,
    )
    assert await judge.score_batch(scope, batch.id) == case_count
    async with factory(_kernel()) as work:
        intents = await work.evaluation_judge.active(scope, batch.id)
    assert len(intents) == case_count
    intent = intents[0]
    materials = intent["materials"]
    assert materials["mode"] == "pairwise"
    assert "subject" not in materials
    assert intent["pairing"]["swapped"] is swapped
    assert intent["pairing"]["config_a"] == str(baseline)
    # Position bias: the Judge request body is exactly the materials JSON. It must not
    # reveal the swap or which configuration/result is on which side.
    body = json.dumps(materials, ensure_ascii=False)
    assert "pairing" not in materials
    assert "swapped" not in body
    for hidden in (baseline, challenger.id, *(r["id"] for r in rows), *(r["run_id"] for r in rows)):
        assert str(hidden) not in body
    presented = [json.dumps(materials[k]) for k in ("subject_a", "subject_b")]
    first, second = ("B", "A") if swapped else ("A", "B")
    assert f"answer from config {first}" in presented[0]
    assert f"answer from config {second}" in presented[1]
    # Idempotent: an existing pair is never scheduled twice.
    assert await judge.score_batch(scope, batch.id) == 0

    # The Judge prefers the answer it saw first (presented "A").
    await finish_judge(fixture, scheduler, intent, _envelope(0))
    assert await judge.reconcile_batch(scope, batch.id) == case_count

    async with factory(_kernel()) as work:
        s = work.db_session
        assert (
            await s.scalar(
                text("SELECT count(*) FROM evaluation_pairwise_results WHERE batch_id=:b"),
                {"b": batch.id},
            )
            == case_count
        )
        assert (
            await s.scalar(
                text(
                    "SELECT count(*) FROM evaluation_scores s JOIN evaluation_score_sets v ON v.scope_key=s.scope_key AND v.id=s.set_id WHERE v.batch_id=:b AND v.source='model'"
                ),
                {"b": batch.id},
            )
            == 0
        )
        (stored,) = await work.evaluation_score.pairwise(scope, batch.id)
        # Stored in canonical (config_a, config_b) orientation, never presentation order.
        assert (stored.config_a, stored.config_b) == (baseline, challenger.id)
        assert stored.preference == ("b" if swapped else "a")
        assert stored.swapped is swapped
        assert stored.judge_run_id == intent["run_id"]
        # Idempotent replay returns the stored row; a different preference conflicts.
        replay = {
            "batch_id": stored.batch_id,
            "case_revision_id": stored.case_revision_id,
            "repetition": stored.repetition,
            "config_a": stored.config_a,
            "config_b": stored.config_b,
            "result_a": UUID(intent["pairing"]["result_a"]),
            "result_b": UUID(intent["pairing"]["result_b"]),
            "reason": stored.reason,
            "swapped": stored.swapped,
            "judge_run_id": stored.judge_run_id,
        }
        assert (
            await work.evaluation_score.append_pairwise(
                scope, principal, preference=stored.preference, **replay
            )
            == stored
        )
        other = "tie" if stored.preference != "tie" else "a"
        with pytest.raises(ValueError, match="pairwise_request_conflict"):
            await work.evaluation_score.append_pairwise(
                scope, principal, preference=other, **replay
            )
        settled = await work.evaluation_judge.get(scope, intent["run_id"])
        assert settled["status"] == "settled"
        assert settled["error"] is None
    assert await judge.reconcile_batch(scope, batch.id) == 0
    # Both legs of the pair are closed: the batch can complete without pointwise scores.
    async with factory(_kernel()) as work:
        statuses = {
            r["config_version_id"]: r["scoring_status"]
            for r in await work.evaluation_batch.results(scope, batch.id)
        }
    assert statuses == {baseline: "complete", challenger.id: "complete"}
    await scheduler.tick(datetime.now(UTC))
    async with factory(_kernel()) as work:
        assert (await work.evaluation_batch.get(scope, batch.id))["status"] == "completed"

    # A pairwise batch is never rescored or scheduled per result with pointwise scores.
    from app.domain.evaluation.batch import ScoringCandidate
    from app.domain.evaluation.judge_protocol import RescoreRequest

    async with factory(_kernel()) as work:
        row = next(
            r
            for r in await work.evaluation_batch.results(scope, batch.id)
            if r["config_version_id"] == challenger.id
        )
        revision = await work.evaluation_score.revision(scope, batch.id)
    candidate = ScoringCandidate(
        batch_id=batch.id,
        result_id=row["id"],
        result_revision=row["revision"],
        run_id=row["run_id"],
        run_revision=max(row["run_revision"], 1),
        suite_version_id=suite.id,
        case_revision_id=row["case_revision_id"],
        config_version_id=row["config_version_id"],
    )
    rubric = await suites.get_version(scope, principal, "rubric", suite.rubric_version)
    request = RescoreRequest(
        rubric_version=rubric.id,
        judge_config_version=rubric.judge_config_version,
        expected_evaluation_revision=revision,
        expected_result_revision=row["revision"],
        token_budget=1000,
        money_budget=None,
    )
    with pytest.raises(ValueError, match="judge_rescore_pairwise_unsupported"):
        await judge.rescore(scope, candidate, request, "pairwise-rescore", principal=principal)
    with pytest.raises(ValueError, match="judge_pairwise_rubric"):
        await judge.schedule(scope, candidate, rubric.id, "pairwise-pointwise")
    async with factory(_kernel()) as work:
        assert (
            await work.db_session.scalar(
                text(
                    "SELECT count(*) FROM evaluation_score_sets WHERE batch_id=:b AND source='model'"
                ),
                {"b": batch.id},
            )
            == 0
        )
        assert len(await work.evaluation_judge.active(scope, batch.id)) == 0

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router)
    app.dependency_overrides[get_workspace_context] = lambda: WorkspaceContext(
        scope=scope, principal=principal
    )
    app.dependency_overrides[get_batch_service] = lambda: BatchService(
        suites, preflight_factory=None
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get(f"/evaluation/batches/{batch.id}/pairwise")
        assert response.status_code == 200, response.text
        page = response.json()["data"]
    assert "ci_low" in page["pairs"][0]
    pair = page["pairs"][0]
    assert (pair["config_a"], pair["config_b"]) == (str(baseline), str(challenger.id))
    assert (pair["wins"], pair["losses"]) == ((0, 1) if swapped else (1, 0))
    assert page["results"][0]["preference"] == stored.preference
    assert "A is better" not in response.text


async def test_pairwise_judge_cassette_binds_both_subjects_and_order(monkeypatch):
    from types import SimpleNamespace

    from app.application.evaluation import trajectory_builder
    from app.application.evaluation.judge_service import record_judge_cassette
    from app.domain.evaluation.cassette import (
        CassetteEntry,
        CassetteResponse,
        ModelCassette,
        judge_subject_digest,
    )
    from app.domain.evaluation.pairwise import pairwise_subject_digest

    run_id = uuid4()
    cassette = ModelCassette(
        run_id=run_id,
        entries=(
            CassetteEntry(
                ordinal=0,
                logical_identity="m0",
                attempt=0,
                fallback_ordinal=1,
                native_payload_digest="a" * 64,
                provider="openai",
                request_model="m",
                response=CassetteResponse(content="{}", finish_reason="stop"),
            ),
        ),
    )
    monkeypatch.setattr(trajectory_builder, "build_cassette", lambda *a, **k: cassette)
    published = []

    class Recording:
        async def dispatches_for_run(self, *_):
            return [object()]

        async def formal_events(self, *_):
            return []

        async def responses_for_run(self, *_):
            return []

        async def publish_cassette(self, _scope, judge, _job):
            published.append(judge)

    work = SimpleNamespace(evaluation_recording=Recording())
    pairing = {"swapped": False, "config_a": "x", "config_b": "y"}
    # Identical presented materials: only the intent's recorded order differs.
    same = {"mode": "pairwise", "subject_a": "A", "subject_b": "A"}
    pair = {"mode": "pairwise", "subject_a": "A", "subject_b": "B"}
    flipped = {"mode": "pairwise", "subject_a": "B", "subject_b": "A"}
    cases = [
        (pair, pairing),
        (flipped, {**pairing, "swapped": True}),
        (same, pairing),
        (same, {**pairing, "swapped": True}),
    ]
    for materials, recorded in cases:
        await record_judge_cassette(
            work,
            None,
            {"id": uuid4(), "run_id": run_id, "materials": materials, "pairing": recorded},
        )
    await record_judge_cassette(
        work, None, {"id": uuid4(), "run_id": run_id, "materials": {"subject": "A"}}
    )
    digests = [c.subject_output_digest for c in published]
    assert digests[0] == pairwise_subject_digest(*cases[0])
    assert digests[1] == pairwise_subject_digest(*cases[1]) != digests[0]
    assert digests[2] != digests[3]
    assert len(set(digests[:4])) == 4
    # Pointwise materials keep their existing digest.
    assert digests[4] == judge_subject_digest("A")
