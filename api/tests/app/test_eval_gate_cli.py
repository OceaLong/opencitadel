"""eval-gate CLI: exit codes, input validation before any database work, safe reports."""

import json
from pathlib import Path

import pytest

from app import eval_gate
from app.domain.evaluation.gate import GateRuleScore, GateScores
from tests.app.alembic.test_execution_view_migration import isolated_database  # noqa: F401
from tests.app.execution_database_fixture import isolated_execution_database  # noqa: F401

REQUIRED = ("fact_readback_exact", "no_effect_without_approval")


class Settings:
    def __init__(self, env="test"):
        self.env = env


def _bundle(tmp_path, *, judge=False):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    manifest = {"schema_version": 1, "judge_cassettes": [{"digest": "0" * 64}] if judge else []}
    (bundle / "bundle.json").write_text(json.dumps(manifest))
    return bundle


def _thresholds(tmp_path, text=None, name="eval-gate.yaml"):
    path = tmp_path / name
    path.write_text(
        text
        if text is not None
        else "required_rules: [fact_readback_exact, no_effect_without_approval]\n"
        "rule_pass_rate_min: 1.0\n"
    )
    return path


def _driver(*, passed=True, mismatches=(), provider_calls=0, calls=None):
    async def drive(bundle, settings):
        if calls is not None:
            calls.append(bundle)
        return eval_gate.GateRun(
            scores=GateScores(
                rules=tuple(
                    GateRuleScore(rule_id=rule, status="valid", passed=passed or index == 0)
                    for index, rule in enumerate(REQUIRED)
                ),
                mismatches=mismatches,
                provider_calls=provider_calls,
            )
        )

    return drive


def _run(tmp_path, monkeypatch, *, driver, thresholds=None, env="test", bundle=None):
    monkeypatch.setattr("core.config.load_deployment_settings", lambda: Settings(env))
    junit, summary = tmp_path / "out" / "junit.xml", tmp_path / "out" / "summary.md"
    code = eval_gate.main(
        [
            "--bundle",
            str(bundle or _bundle(tmp_path)),
            "--thresholds",
            str(thresholds or _thresholds(tmp_path)),
            "--junit",
            str(junit),
            "--summary",
            str(summary),
        ],
        driver=driver,
    )
    return code, junit, summary


def test_exit_codes_with_injected_replay(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    code, junit, summary = _run(tmp_path / "a", monkeypatch, driver=_driver())
    assert code == 0
    assert summary.read_text().startswith("# Eval gate: PASS")
    assert 'name="fact_readback_exact"' in junit.read_text()
    (tmp_path / "b").mkdir()
    code, _, summary = _run(tmp_path / "b", monkeypatch, driver=_driver(passed=False))
    assert code == 1
    assert "no_effect_without_approval" in summary.read_text()
    (tmp_path / "c").mkdir()
    mismatch = {"reason": "cassette_payload_mismatch", "first_divergent_field": "/messages/0"}
    code, _, summary = _run(tmp_path / "c", monkeypatch, driver=_driver(mismatches=(mismatch,)))
    assert code == 2
    text = summary.read_text()
    assert "cassette out of date — re-record required" in text
    assert "/messages/0" in text
    (tmp_path / "d").mkdir()
    code, _, _ = _run(tmp_path / "d", monkeypatch, driver=_driver(provider_calls=1))
    assert code == 2


@pytest.mark.parametrize(
    "text",
    [
        "required_rules: [a]\nrule_pass_rate_min: 1.0\nsurprise: 1\n",
        "required_rules: [a]\nrule_pass_rate_min: 2\n",
        "- not a mapping\n",
        "required_rules: [a\n",
        (
            "required_rules: [a]\nrule_pass_rate_min: 1.0\njudge:\n  dimension_min_mean: {}\n"
            "  max_regression: {accuracy: 0.5}\n  baseline_path: missing-baseline.json\n"
        ),
    ],
)
def test_invalid_thresholds_or_missing_baseline_exit_2_before_replay(tmp_path, monkeypatch, text):
    calls = []
    code, junit, summary = _run(
        tmp_path,
        monkeypatch,
        driver=_driver(calls=calls),
        thresholds=_thresholds(tmp_path, text),
    )
    assert code == 2
    assert calls == []
    assert not junit.exists()
    assert summary.read_text().startswith("# Eval gate: ERROR")


@pytest.mark.parametrize("env", ["production", "development"])
def test_refuses_non_test_environment_before_replay(tmp_path, monkeypatch, env):
    calls = []
    code, _, summary = _run(tmp_path, monkeypatch, driver=_driver(calls=calls), env=env)
    assert code == 2
    assert calls == []
    assert f"ENV={env}" in summary.read_text()


def test_any_driver_exception_exits_2_without_leaking_its_text(tmp_path, monkeypatch, capsys):
    stored = "private subject output".upper()  # data, not source text

    async def broken(bundle, settings):
        raise RuntimeError(stored)

    code, _, summary = _run(tmp_path, monkeypatch, driver=broken)
    assert code == 2
    assert "PRIVATE" not in summary.read_text()
    assert "PRIVATE" not in capsys.readouterr().err


JUDGE_THRESHOLDS = (
    "required_rules: [fact_readback_exact, no_effect_without_approval]\n"
    "rule_pass_rate_min: 1.0\n"
    "judge:\n  dimension_min_mean: {correctness: 3.0}\n  max_regression: {}\n"
)


def _judged_driver(values, *, unrecorded=0, calls=None):
    from app.domain.evaluation.gate import GateJudgeScore

    async def drive(bundle, settings, **kwargs):
        if calls is not None:
            calls.append(kwargs)
        run = await _driver()(bundle, settings)
        return eval_gate.GateRun(
            scores=run.scores.model_copy(
                update={
                    "judge": tuple(
                        GateJudgeScore(dimension="correctness", value=value) for value in values
                    )
                }
            ),
            judge_unrecorded=unrecorded,
        )

    return drive


def test_decision5_judge_thresholds_apply_to_recorded_judgements(tmp_path, monkeypatch):
    calls = []
    (tmp_path / "a").mkdir()
    code, junit, summary = _run(
        tmp_path / "a",
        monkeypatch,
        driver=_judged_driver([4, 3], calls=calls),
        thresholds=_thresholds(tmp_path / "a", JUDGE_THRESHOLDS),
    )
    assert code == 0, summary.read_text()
    assert calls == [{"judge": True}]
    assert "| `correctness` | 3.500 | 3.000 |" in summary.read_text()
    assert 'classname="eval-gate.judge" name="correctness"' in junit.read_text()
    (tmp_path / "b").mkdir()
    code, _, summary = _run(
        tmp_path / "b",
        monkeypatch,
        driver=_judged_driver([3, 2]),
        thresholds=_thresholds(tmp_path / "b", JUDGE_THRESHOLDS),
    )
    assert code == 1
    assert "judge correctness mean 2.500 < 3.000" in summary.read_text()


def test_decision5_missing_judge_recording_is_stale_exit_2(tmp_path, monkeypatch):
    code, junit, summary = _run(
        tmp_path,
        monkeypatch,
        driver=_judged_driver([4], unrecorded=1),
        thresholds=_thresholds(tmp_path, JUDGE_THRESHOLDS),
    )
    assert code == 2
    text = summary.read_text()
    assert "cassette out of date — re-record required: reason `judge_recording_missing`" in text
    assert "<failure" in junit.read_text()


def test_decision5_no_judge_thresholds_never_reads_judge_recordings(tmp_path, monkeypatch):
    calls = []

    async def drive(bundle, settings, **kwargs):
        calls.append(kwargs)
        return await _driver()(bundle, settings)

    code, _, summary = _run(tmp_path, monkeypatch, driver=drive)
    assert code == 0
    assert calls == [{}]
    assert "judge" not in summary.read_text().lower()


def test_junit_is_removed_on_every_error_path(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    (out / "junit.xml").write_text("<testsuites/>")

    async def cancelled(bundle, settings):
        import asyncio

        raise asyncio.CancelledError

    code, junit, summary = _run(tmp_path, monkeypatch, driver=cancelled)
    assert code == 2
    assert not junit.exists()
    assert summary.read_text().startswith("# Eval gate: ERROR")
    second = tmp_path / "second"
    (second / "out").mkdir(parents=True)
    (second / "out" / "junit.xml").write_text("<testsuites/>")
    code, junit, _ = _run(second, monkeypatch, driver=_driver(), env="production")
    assert code == 2
    assert not junit.exists()


def test_missing_case_fails_its_required_rules(tmp_path, monkeypatch):
    async def drive(bundle, settings):
        run = await _driver()(bundle, settings)
        return eval_gate.GateRun(scores=run.scores, missing_cases=1)

    code, _, summary = _run(tmp_path, monkeypatch, driver=drive)
    assert code == 1
    assert "case_unavailable" in summary.read_text()


def test_rule_ids_fall_back_to_kind_then_index():
    assert eval_gate._rule_id({"id": "fact_readback_exact", "kind": "text_exact"}, 0) == (
        "fact_readback_exact"
    )
    assert eval_gate._rule_id({"kind": "text_exact"}, 1) == "text_exact"
    assert eval_gate._rule_id({"id": "has space <b>", "kind": "text_exact"}, 2) == "rule:2"


def test_physical_caps_are_required_not_defaulted():
    import asyncio
    from types import SimpleNamespace

    settings = SimpleNamespace(
        env="test",
        physical_global_concurrency=4,
        physical_user_concurrency=None,
        physical_provider_concurrency=None,
    )
    with pytest.raises(eval_gate.GateInputError, match="PHYSICAL_USER_CONCURRENCY"):
        asyncio.run(eval_gate.replay_bundle(Path("unused"), settings))


@pytest.mark.asyncio
async def test_gate_refuses_any_send_not_served_by_the_replay_transport():
    """A Run without a replay binding fails closed; the provider is never reached."""
    from types import SimpleNamespace

    from app.composition.eval_gate import CapturingReplayRuntime, ReplayObservations
    from app.domain.evaluation.errors import ReplayMismatch

    class Unbound:
        async def transport(self, context, *, request):
            return None  # ReplayRuntime: no binding -> real send

        async def active(self, context):
            return False

    provider_sends = []

    async def model_call(runtime):
        # model_call.py order: the replay transport is resolved before any send.
        transport = await runtime.transport(SimpleNamespace(), request=SimpleNamespace())
        if transport is None:
            provider_sends.append("real")

    observations = ReplayObservations()
    runtime = CapturingReplayRuntime(Unbound(), observations)
    with pytest.raises(ReplayMismatch, match="gate_unreplayed_send"):
        await model_call(runtime)
    with pytest.raises(ReplayMismatch, match="gate_unreplayed_send"):
        await runtime.active(SimpleNamespace())
    assert provider_sends == []
    assert observations.real_sends == 0
    assert [e.reason for e in observations.all_mismatches()] == ["gate_unreplayed_send"] * 2


# ---------------------------------------------------------------------------
# Real PostgreSQL: export a replay_full suite from an owned source database, then
# let the gate import and replay it in the target database named by settings.


QUESTION = "Order A-20931 totals 1,284.50. What is the amount?"


def _gate_cassette(run_id, digest, content):
    from app.domain.evaluation.cassette import CassetteEntry, CassetteResponse, ModelCassette

    return ModelCassette(
        run_id=run_id,
        entries=(
            CassetteEntry(
                ordinal=0,
                logical_identity="model:0",
                attempt=0,
                fallback_ordinal=0,
                native_payload_digest=digest,
                provider="openai",
                request_model="acceptance-chat",
                response=CassetteResponse(content=content, finish_reason="stop"),
            ),
        ),
    )


async def _gate_suite(world, *, digest, answer, expected, key):
    """replay_full ask suite: one case, one required exact rule, a one-call cassette."""
    from uuid import uuid4

    from app.domain.evaluation.configuration import ConfigSelection, SuiteDefinition, SuiteSettings
    from app.domain.evaluation.dataset import CaseRevision
    from app.domain.evaluation.recording import RecordingJob, RecordingManifest
    from app.domain.evaluation.rubric import RubricDefinition
    from app.domain.models.authorization import AuthorizationContext
    from tests.app.application.evaluation.test_bundle_roundtrip import _publish

    scope, principal, ds = world.scope, world.principal, world.datasets
    subject = await _publish(world, "config", ConfigSelection(model_id="bundle-model", mode="ask"))
    judge = await _publish(
        world,
        "config",
        ConfigSelection(model_id="bundle-model", purpose="evaluation_judge", mode="ask"),
    )
    rubric = await _publish(world, "rubric", RubricDefinition(judge_config_version=judge.id))
    draft = await ds.create_draft(
        scope, principal, request_id=str(uuid4()), expected_revision=0, name=key
    )
    draft = await ds.update_case(
        scope,
        principal,
        dataset_id=draft.id,
        request_id=str(uuid4()),
        expected_revision=1,
        case=CaseRevision(
            case_key=key,
            input=QUESTION,
            rules=({"kind": "text_exact", "id": "fact_readback_exact", "expected": expected},),
        ),
    )
    dataset = await ds.publish(
        scope,
        principal,
        dataset_id=draft.id,
        expected_revision=draft.revision,
        request_id=str(uuid4()),
    )
    from app.application.evaluation.recording_worker import retrieval_contract
    from app.domain.evaluation.recording import (
        MatchRule,
        RecordedPolicyDecision,
        RecordingSlot,
        canonical,
        recording_key,
    )
    from app.domain.services.policy.model import RiskTier

    auth = AuthorizationContext.for_principal(principal, scope=scope)
    job = RecordingJob(id=uuid4(), source_run_id=uuid4())
    async with world.uow(auth) as work:
        await work.evaluation_recording.create(scope, job, [], principal)
        token = await work.evaluation_recording.claim(scope, job.id)
        await work.commit()
    # The recorded retrieval step every ask Run performs: no sources.
    contract = retrieval_contract()
    object_id, result_digest, size = await world.recording_objects.put(
        auth, job_id=job.id, claim_token=token, body=canonical({"sources": []})
    )
    retrieval = RecordingSlot(
        id=uuid4(),
        tool=contract.name,
        contract_digest=contract.digest,
        match_key=recording_key(
            contract.name,
            contract.digest,
            {"query": QUESTION},
            "root",
            0,
            parallel_group="retrieval",
        ),
        rule=MatchRule(),
        branch="root",
        parallel_group="retrieval",
        ordinal=0,
        object_id=object_id,
        result_digest=result_digest,
        result_bytes=size,
        simulated_effect=False,
        policy_decision=RecordedPolicyDecision(tier=RiskTier.T0, policy_revision_digest="policy"),
    )
    async with world.uow(auth) as work:
        cassette_id, cassette_digest = await work.evaluation_recording.publish_cassette(
            scope, _gate_cassette(job.source_run_id, digest, answer), job.id
        )
        manifest = RecordingManifest(
            id=uuid4(),
            job_id=job.id,
            source_run_id=job.source_run_id,
            schema_version=2,
            catalog_fingerprint="empty-tools",
            contracts=(contract,),
            slots=(retrieval,),
            pins=(),
            cassette_id=cassette_id,
            cassette_digest=cassette_digest,
        )
        await work.evaluation_recording.publish(scope, manifest, token)
        await work.commit()
    return await _publish(
        world,
        "suite",
        SuiteDefinition(
            dataset_version=dataset.id,
            config_versions=(subject.id,),
            rubric_version=rubric.id,
            mode="replay_full",
            recording_versions=(manifest.id,),
            settings=SuiteSettings(token_budget=400000),
        ),
    )


def _export_bundles(tmp_path, specs):
    """One owned source database; each spec exported to its own bundle directory."""
    import asyncio

    import sqlalchemy as sa

    from tests.app.application.evaluation.test_bundle_roundtrip import _admin, _world

    async def export():
        paths = {}
        async with _world() as world:
            # The deterministic acceptance model: the one budget profile CI may replay.
            async with _admin(world.name) as db:
                await db.execute(
                    sa.text(
                        "UPDATE inference_models SET model_name='acceptance-chat',"
                        " settings=jsonb_set(settings,'{max_output_tokens}','4096')"
                    )
                )
                await db.commit()
            for name, spec in specs.items():
                suite = await _gate_suite(world, key=name, **spec)
                paths[name] = tmp_path / name
                await world.bundles.export(world.scope, world.principal, suite.id, paths[name])
        return paths

    return asyncio.run(export())


def _target_settings(name):
    """Runtime and migration URLs of one owned database, seeded as `app.migrate` does."""
    import asyncio

    import sqlalchemy as sa

    from app.migrate import run_data_migrations
    from core.config import load_deployment_settings, sqlalchemy_sync_migration_database_uri

    settings = load_deployment_settings()
    url = sa.engine.make_url(settings.sqlalchemy_database_uri).set(database=name)
    migration = sa.engine.make_url(sqlalchemy_sync_migration_database_uri(settings))
    settings = settings.model_copy(
        update={
            **GATE_CAPS,
            "sqlalchemy_database_uri": url.render_as_string(hide_password=False),
            "sqlalchemy_migration_database_uri": migration.set(database=name).render_as_string(
                hide_password=False
            ),
        }
    )
    asyncio.run(run_data_migrations(settings))
    return settings


PLACEHOLDER = "a" * 64
# The deployment's hard physical caps; the gate bootstraps the policy from them.
GATE_CAPS = {
    "physical_global_concurrency": 4,
    "physical_user_concurrency": 4,
    "physical_provider_concurrency": 4,
}


def _deployment_caps(monkeypatch):
    for key, value in GATE_CAPS.items():
        monkeypatch.setenv(key.upper(), str(value))


def test_cli_stale_cassette_exits_2_with_re_record_advice(
    isolated_execution_database,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    import asyncio

    from app.migrate import run_data_migrations
    from core.config import load_deployment_settings

    _deployment_caps(monkeypatch)
    asyncio.run(run_data_migrations(load_deployment_settings()))
    bundle = _export_bundles(
        tmp_path, {"stale": {"digest": "b" * 64, "answer": "1284.50", "expected": "1284.50"}}
    )["stale"]
    thresholds = _thresholds(
        tmp_path, "required_rules: [fact_readback_exact]\nrule_pass_rate_min: 1.0\n"
    )
    out = tmp_path / "out"
    code = eval_gate.main(
        [
            "--bundle",
            str(bundle),
            "--thresholds",
            str(thresholds),
            "--junit",
            str(out / "junit.xml"),
            "--summary",
            str(out / "summary.md"),
        ]
    )
    summary = (out / "summary.md").read_text()
    assert code == 2, summary
    assert "cassette out of date — re-record required" in summary
    assert "first_divergent_field `unavailable`" in summary
    assert "provider calls: 0" in summary
    assert "Required rules failed: `fact_readback_exact`" in summary
    assert QUESTION not in summary
    assert QUESTION not in (out / "junit.xml").read_text()


@pytest.mark.usefixtures("_postgres_available")
def test_replay_request_digests_are_stable_across_databases(tmp_path):
    """Gating check: the digest ReplayTransport compares has no DB/run/scope/time input."""
    import asyncio

    from tests.app.application.evaluation.test_bundle_roundtrip import (
        _create_database,
        _drop_database,
    )

    bundle = _export_bundles(
        tmp_path, {"probe": {"digest": PLACEHOLDER, "answer": "1284.50", "expected": "1284.50"}}
    )["probe"]
    observed = []
    for user in ("eval-gate", "eval-gate-other-scope"):
        name = _create_database()
        try:
            run = asyncio.run(
                eval_gate.replay_bundle(
                    bundle, _target_settings(name), user_id=user, keep_payloads=True
                )
            )
        finally:
            _drop_database(name)
        assert [m["reason"] for m in run.scores.mismatches] == ["cassette_payload_mismatch"]
        assert run.scores.mismatches[0]["first_divergent_field"] is None  # no source requests
        assert run.scores.provider_calls == 0
        observed.append((run.scores.mismatches[0]["actual_digest"], run.payloads))
    (first, first_payloads), (second, second_payloads) = observed
    from app.domain.evaluation.payload_diff import first_divergent_field

    assert first_divergent_field(first_payloads[0], second_payloads[0]) is None
    assert first == second


def test_cli_exit_codes(isolated_execution_database, tmp_path, monkeypatch):  # noqa: F811
    """0 pass; 1 thresholds; 2 mismatch."""
    import asyncio

    _deployment_caps(monkeypatch)

    from core.config import load_deployment_settings

    probe = _export_bundles(
        tmp_path / "probe",
        {"probe": {"digest": PLACEHOLDER, "answer": "1284.50", "expected": "1284.50"}},
    )["probe"]
    from app.migrate import run_data_migrations

    asyncio.run(run_data_migrations(load_deployment_settings()))  # as `python -m app.migrate`
    # Bootstrap: the gate's own mismatch report names the current request digest.
    run = asyncio.run(eval_gate.replay_bundle(probe, load_deployment_settings()))
    digest = run.scores.mismatches[0]["actual_digest"]
    bundles = _export_bundles(
        tmp_path / "bundles",
        {
            "fact_readback": {"digest": digest, "answer": "1284.50", "expected": "1284.50"},
            "fact_readback_wrong": {"digest": digest, "answer": "1200.00", "expected": "1284.50"},
            "fact_readback_stale": {"digest": "b" * 64, "answer": "1284.50", "expected": "1284.50"},
        },
    )
    thresholds = _thresholds(
        tmp_path, "required_rules: [fact_readback_exact]\nrule_pass_rate_min: 1.0\n"
    )

    def gate(name):
        out = tmp_path / "out" / name
        code = eval_gate.main(
            [
                "--bundle",
                str(bundles[name]),
                "--thresholds",
                str(thresholds),
                "--junit",
                str(out / "junit.xml"),
                "--summary",
                str(out / "summary.md"),
            ]
        )
        return code, (out / "summary.md").read_text(), (out / "junit.xml")

    code, summary, junit = gate("fact_readback")
    assert code == 0, summary
    assert "rule_pass_rate 1.000 >= 1.000" in summary
    assert "provider calls: 0" in summary
    assert 'name="fact_readback_exact"' in junit.read_text()
    code, summary, _ = gate("fact_readback_wrong")
    assert code == 1, summary
    assert "Required rules failed: `fact_readback_exact`" in summary
    assert "1200.00" not in summary
    assert "1200.00" not in (tmp_path / "out" / "fact_readback_wrong" / "junit.xml").read_text()
    code, summary, _ = gate("fact_readback_stale")
    assert code == 2, summary
    assert "cassette out of date — re-record required" in summary
    assert "first_divergent_field `unavailable`" in summary
