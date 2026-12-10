"""Blocking evaluation gate (CI): replay a versioned suite bundle and apply thresholds.

Usage::

    python -m app.eval_gate --bundle <dir> --thresholds <eval-gate.yaml> --junit <path> --summary <path>
    python -m app.eval_gate record --provider http://127.0.0.1:18080 --out <dir>

``record`` (re)builds the built-in bundle against the deterministic acceptance
provider only; see ``app.eval_gate_record``.

Exit codes: 0 every threshold met; 1 thresholds not met; 2 replay mismatch, a real
provider send, a missing judge recording (when judge thresholds are set), invalid
input (thresholds, baseline, bundle) or any infrastructure failure. No exception
ever exits 0.

Judge thresholds (decision 5) are applied to recorded judgements: the Judge is never
run. Each replayed subject result's judge materials are rebuilt and their subject
digest selects a judge cassette carried by the bundle; its recorded answer is
re-validated against the current rubric. A result without a usable recording is
stale (exit 2, re-record).

Target database: the one named by the deployment settings. The gate imports the
bundle into it, so it refuses to run unless ``ENV=test`` (the CI/test convention);
development and production databases are never written by the gate.

Reports (JUnit and markdown) carry rule ids, dimension names, scores, counts and
fixed reason codes only: no subject output, prompt or free-text reason.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import sys
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import ValidationError

from app.domain.evaluation.bundle import (
    DIGEST_PATTERN,
    MANIFEST_NAME,
    MAX_CASSETTE_BYTES,
    MAX_MANIFEST_BYTES,
    object_path,
)
from app.domain.evaluation.gate import (
    EvalGateThresholds,
    GateReport,
    GateRuleScore,
    GateScores,
    evaluate_gate,
    gate_identifier,
    render_junit,
    render_markdown,
)

EXIT_PASS, EXIT_THRESHOLDS, EXIT_ERROR = 0, 1, 2
# A replayed result whose judge recording is missing or stale (exit 2, re-record).
JUDGE_RECORDING_MISSING = "judge_recording_missing"
GATE_ENVIRONMENTS = frozenset({"test"})
MAX_THRESHOLDS_BYTES = 64 * 1024

logger = logging.getLogger(__name__)


class GateInputError(Exception):
    """Invalid gate input or environment: a fixed, content-free message, exit 2."""


@dataclass(frozen=True)
class GateRun:
    """What one replay_full run of the bundle produced, as gate inputs."""

    scores: GateScores
    # Replayed native request payloads; test diagnostics only, never reported.
    payloads: list | None = None
    # Results whose dataset case could not be read: their required rules are missing.
    missing_cases: int = 0
    # Judge thresholds only: replayed results with no usable judge recording (stale).
    judge_unrecorded: int = 0


GateDriver = Callable[[Path, object], Awaitable[GateRun]]


def _read_bounded(path: Path, limit: int, what: str) -> bytes:
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except OSError as error:
        raise GateInputError(f"{what} unreadable: {path}") from error
    if len(data) > limit:
        raise GateInputError(f"{what} too large: {path}")
    return data


def load_thresholds(path: Path) -> EvalGateThresholds:
    """Strict: unknown keys, wrong types or out-of-range values reject the file."""
    try:
        payload = yaml.safe_load(_read_bounded(path, MAX_THRESHOLDS_BYTES, "thresholds file"))
    except yaml.YAMLError as error:
        raise GateInputError(f"thresholds file is not valid YAML: {path}") from error
    if not isinstance(payload, dict):
        raise GateInputError(f"thresholds file must be a mapping: {path}")
    try:
        return EvalGateThresholds.model_validate(payload)
    except ValidationError as error:
        fields = sorted(
            {".".join(str(part) for part in item["loc"]) or "<root>" for item in error.errors()}
        )
        raise GateInputError(f"thresholds file rejected ({', '.join(fields)}): {path}") from error


def load_baseline(thresholds: EvalGateThresholds, thresholds_path: Path) -> dict | None:
    """Judge baseline means by dimension; ``baseline_path`` is relative to the thresholds file."""
    judge = thresholds.judge
    if judge is None or judge.baseline_path is None:
        return None
    path = Path(judge.baseline_path)
    if not path.is_absolute():
        path = thresholds_path.parent / path
    if not path.is_file():
        raise GateInputError(f"judge baseline missing: {path}")
    try:
        payload = yaml.safe_load(_read_bounded(path, MAX_THRESHOLDS_BYTES, "judge baseline"))
    except yaml.YAMLError as error:
        raise GateInputError(f"judge baseline is not valid YAML/JSON: {path}") from error
    if not isinstance(payload, dict) or not all(
        isinstance(key, str)
        and isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
        for key, value in payload.items()
    ):
        raise GateInputError(f"judge baseline must map dimension names to means: {path}")
    return {key: float(value) for key, value in payload.items()}


def bundle_judge_cassettes(bundle: Path) -> list:
    """The bundle's recorded judgements (judge cassettes), each digest-checked."""
    import re

    from app.domain.evaluation.cassette import JudgeCassette, cassette_digest

    try:
        manifest = json.loads(_read_bounded(bundle / MANIFEST_NAME, MAX_MANIFEST_BYTES, "bundle"))
    except (ValueError, UnicodeDecodeError) as error:
        raise GateInputError(f"bundle manifest is not valid JSON: {bundle}") from error
    entries = manifest.get("judge_cassettes") if isinstance(manifest, dict) else None
    if entries is not None and not isinstance(entries, list):
        raise GateInputError(f"bundle manifest judge_cassettes invalid: {bundle}")
    cassettes = []
    for entry in entries or ():
        value = entry.get("digest") if isinstance(entry, dict) else None
        if not isinstance(value, str) or not re.fullmatch(DIGEST_PATTERN, value):
            raise GateInputError(f"bundle judge cassette entry invalid: {bundle}")
        data = _read_bounded(bundle / object_path(value), MAX_CASSETTE_BYTES, "judge cassette")
        try:
            cassette = JudgeCassette.model_validate_json(data)
        except ValidationError as error:
            raise GateInputError(f"bundle judge cassette invalid: {value}") from error
        if cassette_digest(cassette) != value:
            raise GateInputError(f"bundle judge cassette digest mismatch: {value}")
        cassettes.append(cassette)
    return cassettes


def require_gate_environment(settings) -> None:
    """Only ENV=test databases: the gate seeds and imports into the target database."""
    env = str(getattr(settings, "env", "")).lower()
    if env not in GATE_ENVIRONMENTS:
        raise GateInputError(
            f"eval-gate refuses ENV={env or '<unset>'}: it writes to the configured database"
            " and runs only with ENV=test"
        )


def exit_code(report: GateReport) -> int:
    if report.mismatches or report.provider_calls != 0:
        return EXIT_ERROR
    return EXIT_PASS if report.passed else EXIT_THRESHOLDS


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def write_error_summary(path: Path | None, message: str) -> None:
    if path is None:
        return
    try:
        _write(path, f"# Eval gate: ERROR\n\n- {message}\n")
    except OSError:
        logger.warning("eval-gate summary could not be written")


async def run_gate(args, settings, *, driver: GateDriver) -> int:
    """Validate every input before touching the database, then replay and judge."""
    require_gate_environment(settings)
    thresholds = load_thresholds(args.thresholds)
    baseline = load_baseline(thresholds, args.thresholds)
    judged = thresholds.judge is not None
    # Judge thresholds are applied to the bundle's recorded judgements (decision 5).
    run = await (
        driver(args.bundle, settings, judge=True) if judged else driver(args.bundle, settings)
    )
    scores = run.scores
    if judged and run.judge_unrecorded:
        # No usable recording for a replayed subject: stale, never a pass or a 1.
        scores = scores.model_copy(
            update={
                "mismatches": scores.mismatches
                + tuple({"reason": JUDGE_RECORDING_MISSING} for _ in range(run.judge_unrecorded))
            }
        )
    if run.missing_cases:
        # A result whose case cannot be read fails every required rule (fail closed).
        scores = scores.model_copy(
            update={
                "rules": scores.rules
                + tuple(
                    GateRuleScore(rule_id=rule, status="missing", reason_code="case_unavailable")
                    for _ in range(run.missing_cases)
                    for rule in thresholds.required_rules
                )
            }
        )
    report = evaluate_gate(scores, thresholds, judge_available=judged, baseline=baseline)
    _write(args.junit, render_junit(report))
    _write(args.summary, render_markdown(report))
    return exit_code(report)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.eval_gate")
    parser.add_argument("--bundle", required=True, type=Path)
    parser.add_argument("--thresholds", required=True, type=Path)
    parser.add_argument("--junit", required=True, type=Path)
    parser.add_argument("--summary", required=True, type=Path)
    return parser


GATE_USER_ID = "eval-gate"
GATE_ENDPOINT_ID = "eval-gate-replay"
# Never sent: replay_full serves every model call from the cassette (real_sends == 0).
GATE_DUMMY_CREDENTIAL = "eval-gate-replay-only-credential"
MAX_POLL_ROUNDS = 2000
MAX_DRIVE_SECONDS = 900
PHYSICAL_CAPS = (
    "physical_global_concurrency",
    "physical_user_concurrency",
    "physical_provider_concurrency",
)


def require_physical_policy(settings) -> None:
    """Evaluation admission needs the deployment's hard physical caps (no gate defaults).

    The kernel bootstraps the persistent physical policy head from these settings, so
    the gate must use exactly the caps every later kernel on this database will use.
    """
    unset = [key.upper() for key in PHYSICAL_CAPS if getattr(settings, key, None) is None]
    if unset:
        raise GateInputError(
            "eval-gate needs the deployment physical caps "
            + ", ".join(unset)
            + " (evaluation admission requires a hard physical policy)"
        )


def kernel_role_settings(settings):
    """Kernel lanes connect as the execution-kernel runtime role, as the kernel process does."""
    import os

    from sqlalchemy.engine import make_url

    user = os.environ.get("POSTGRES_KERNEL_USER", "").strip()
    password = os.environ.get("POSTGRES_KERNEL_PASSWORD", "")
    if not user or not password:
        raise GateInputError(
            "eval-gate needs POSTGRES_KERNEL_USER and POSTGRES_KERNEL_PASSWORD"
            " (the execution-kernel runtime role)"
        )
    url = make_url(settings.sqlalchemy_database_uri).set(username=user, password=password)
    return settings.model_copy(
        update={"sqlalchemy_database_uri": url.render_as_string(hide_password=False)}
    )


@dataclass(frozen=True)
class GateModel:
    model_id: str
    configured_model: str
    provider: str
    snapshot: dict
    endpoint_id: str
    base_url: str
    profile: str | None  # None: the opt-in acceptance fixture profile


def gate_models(manifest) -> list[GateModel]:
    """Each bundle model on an endpoint whose origin has a reviewed budget profile.

    The origin is only an identity for budget profiling: replay_full serves every
    model call from the cassette, so nothing is ever sent there (real_sends == 0).
    """
    from app.domain.evaluation.budget_capabilities import PROFILES

    configs = manifest.get("configs") if isinstance(manifest, dict) else None
    if not isinstance(configs, list) or not configs:
        raise GateInputError("bundle manifest has no configs")
    models: dict[str, GateModel] = {}
    for entry in configs:
        snapshot = entry.get("snapshot") if isinstance(entry, dict) else None
        identity = snapshot.get("identity") if isinstance(snapshot, dict) else None
        if not isinstance(identity, dict) or not all(
            isinstance(identity.get(key), str) and identity[key]
            for key in ("model_id", "configured_model", "provider")
        ):
            raise GateInputError("bundle config snapshot has no public model identity")
        provider, model = identity["provider"], identity["configured_model"]
        matches = [
            (name, value[2]) for name, value in PROFILES.items() if value[:2] == (provider, model)
        ]
        if not matches:
            raise GateInputError(f"bundle model {model} has no reviewed budget profile")
        name, origin = matches[0]
        candidate = GateModel(
            model_id=identity["model_id"],
            configured_model=model,
            provider=provider,
            # Only the model's own projection: subject and judge configs of one model
            # differ in prompt and contracts, never in the model itself.
            snapshot={
                "settings": snapshot.get("settings") or {},
                "capabilities": snapshot.get("capabilities") or {},
            },
            endpoint_id=f"{GATE_ENDPOINT_ID}-{name}",
            base_url=origin,
            profile=None if name == "acceptance-chat-v1" else name,
        )
        previous = models.setdefault(candidate.model_id, candidate)
        if previous != candidate:
            raise GateInputError(f"bundle model {candidate.model_id} has conflicting snapshots")
    return list(models.values())


def gate_inventory(models: list[GateModel]) -> dict:
    endpoints, profiles = {}, []
    for model in models:
        if model.profile is None:
            continue
        endpoints[model.endpoint_id] = {
            "provider": model.provider,
            "origin": model.base_url,
            "pool": "eval-gate-replay",
        }
        profiles.append(
            {
                "endpoint_id": model.endpoint_id,
                "model": model.configured_model,
                "profile": model.profile,
            }
        )
    return {
        "revision": "eval-gate-replay-v1",
        "acceptance_fixture": any(model.profile is None for model in models),
        "endpoints": endpoints,
        "profiles": profiles,
    }


async def _seed(runtime, models: list[GateModel], *, user_id: str, require_new_user=False):
    """Gate user, its replay endpoints and each bundle model (ENV=test only)."""
    from app.domain.models.authorization import AuthorizationContext
    from app.domain.models.inference import (
        InferenceCapabilities,
        InferenceEndpoint,
        InferenceModel,
        InferenceProvider,
        ResourceVisibility,
    )
    from app.domain.models.user import User

    async with runtime.api.uow_factory(AuthorizationContext.system("eval-gate-seed")) as work:
        exists = await work.user.get_by_id(user_id) is not None
        if exists and require_new_user:
            raise GateInputError(
                f"user {user_id} already exists: record needs a fresh ENV=test database"
            )
        if not exists:
            await work.user.save(
                User(id=user_id, email=f"{user_id}@eval-gate.invalid", username=user_id)
            )
        endpoints: set[str] = set()
        for model in models:
            if model.endpoint_id not in endpoints:
                endpoint = await work.inference_endpoint.get_by_id(model.endpoint_id)
                if endpoint is not None and (
                    endpoint.base_url != model.base_url or endpoint.owner_user_id != user_id
                ):
                    raise GateInputError(f"endpoint {model.endpoint_id} is not a gate endpoint")
                if endpoint is None:
                    await work.inference_endpoint.save(
                        InferenceEndpoint(
                            id=model.endpoint_id,
                            display_name="eval-gate replay (never contacted)",
                            provider=InferenceProvider(model.provider),
                            base_url=model.base_url,
                            owner_user_id=user_id,
                            visibility=ResourceVisibility.PRIVATE,
                        ),
                        runtime.api.secret_cipher.encrypt_versioned(GATE_DUMMY_CREDENTIAL),
                    )
                endpoints.add(model.endpoint_id)
            existing = await work.inference_model.get_by_id(model.model_id)
            if existing is not None and (
                existing.endpoint_id != model.endpoint_id or existing.owner_user_id != user_id
            ):
                raise GateInputError(f"model {model.model_id} exists and is not a gate model")
            await work.inference_model.save(
                InferenceModel(
                    id=model.model_id,
                    endpoint_id=model.endpoint_id,
                    display_name=model.model_id,
                    model_name=model.configured_model,
                    settings=model.snapshot.get("settings") or {},
                    capabilities=InferenceCapabilities.model_validate(
                        model.snapshot.get("capabilities") or {}
                    ),
                    owner_user_id=user_id,
                    visibility=ResourceVisibility.PRIVATE,
                )
            )
        await work.commit()


async def _drive(runtime, scope, batch_id) -> None:
    """Poll until every subject Run is terminal and each succeeded Run's rules are recorded.

    Judge legs are never awaited (the gate does not run the Judge; recorded judgements
    are served after the drive), so the batch itself may stay open on pending judge
    scores. Bounded by rounds and wall time: exhausting
    either is ``gate_timeout`` (exit 2).
    """
    import time
    from datetime import UTC, datetime

    from app.domain.evaluation.batch import TERMINAL_BATCH, TERMINAL_EXECUTION
    from app.domain.models.authorization import AuthorizationContext

    kernel = runtime.kernel
    deadline = time.monotonic() + MAX_DRIVE_SECONDS
    for _ in range(MAX_POLL_ROUNDS):
        if time.monotonic() > deadline:
            break
        await runtime.scheduler.tick(datetime.now(UTC))
        await kernel.run_inbox_once(limit=100)
        await kernel.run_pending_projectors_once()
        decisions = await kernel.run_decisions_once(limit=100)
        # Replayed tool calls read their parent model step from the projected view:
        # project the decisions' events before any Activity of this round runs.
        await kernel.run_pending_projectors_once()
        activities = await kernel.run_activities_once(limit=10)
        await kernel.run_timers_once(limit=100)
        await kernel.run_outbox_once(limit=100)
        # Rule scoring only: the JudgeService is never driven (Judge Runs have no
        # replay binding and would otherwise need a real provider).
        scored = await runtime.rules.score_batch(scope, batch_id, limit=100)
        async with runtime.shared.uow_factory(
            AuthorizationContext.system("execution-kernel")
        ) as work:
            batch = await work.evaluation_batch.get(scope, batch_id)
            rows = await work.evaluation_batch.results(scope, batch_id, limit=5000)
            subjects_done = bool(rows) and all(
                row["execution_status"] in TERMINAL_EXECUTION for row in rows
            )
            rules_recorded = subjects_done
            for row in rows if subjects_done else ():
                if row["execution_status"] == "succeeded" and (
                    await work.evaluation_score.settled(scope, row["id"], "rule") is None
                ):
                    rules_recorded = False
        busy = decisions.submitted or activities.claimed or scored
        if busy:
            continue
        if rules_recorded or (not rows and batch["status"] in TERMINAL_BATCH):
            return
    raise GateInputError("gate_timeout: subject Runs or rule scores did not settle")


def _rule_id(rule: dict, index: int) -> str:
    """The rule's ``id``, else its kind; anything not an identifier becomes ``rule:{i}``."""
    value = rule.get("id")
    if not (isinstance(value, str) and value.strip()):
        value = rule.get("kind")
    return value if isinstance(value, str) and gate_identifier(value) else f"rule:{index}"


async def _collect(runtime, scope, principal, batch_id, suite) -> tuple[GateScores, int]:
    from app.domain.models.authorization import AuthorizationContext

    dataset = await runtime.scheduler.suites.datasets.get_version(
        scope, principal, suite.dataset_version
    )
    cases = {case.id: case for case in dataset.cases}
    async with runtime.shared.uow_factory(AuthorizationContext.system("execution-kernel")) as work:
        rows = await work.evaluation_batch.results(scope, batch_id, limit=5000)
        revision = await work.evaluation_score.revision(scope, batch_id)
        heads = await work.evaluation_score.heads(scope, batch_id, evaluation_revision=revision)
        run_ids = [str(row["run_id"]) for row in rows if row["run_id"] is not None]
        mismatch_runs = set()
        real_dispatches = 0
        if run_ids:
            from sqlalchemy import text

            mismatch_runs = {
                str(value)
                for value in await work.db_session.scalars(
                    text(
                        "SELECT DISTINCT CAST(run_id AS text) FROM execution_activity_projection"
                        " WHERE CAST(run_id AS text) = ANY(:runs) AND failure_code='REPLAY_MISMATCH'"
                    ),
                    {"runs": run_ids},
                )
            }
            real_dispatches = await work.db_session.scalar(
                text(
                    "SELECT count(*) FROM execution_model_dispatches"
                    " WHERE CAST(run_id AS text) = ANY(:runs) AND replayed IS NOT TRUE"
                ),
                {"runs": run_ids},
            )
    rules, missing_cases = [], 0
    for row in rows:
        case = cases.get(row["case_revision_id"])
        if case is None:
            missing_cases += 1
            continue
        own = {
            head.score.dimension: head.score
            for head in heads
            if head.result_id == row["id"] and head.score.source == "rule"
        }
        for index, rule in enumerate(case.rules):
            score = own.get(f"rule:{index}")
            if score is None:
                reason = str(row["error"] or row["execution_status"]).lower()
                rules.append(
                    GateRuleScore(
                        rule_id=_rule_id(rule, index), status="missing", reason_code=reason
                    )
                )
            else:
                rules.append(
                    GateRuleScore(
                        rule_id=_rule_id(rule, index),
                        status=score.status,
                        passed=score.value if score.status == "valid" else None,
                        reason_code=score.reason,
                    )
                )
    observed = runtime.observations.all_mismatches()
    mismatches = [
        {
            "reason": error.reason,
            "first_divergent_field": (error.detail or {}).get("first_divergent_field"),
            "expected_digest": (error.detail or {}).get("expected"),
            "actual_digest": (error.detail or {}).get("actual"),
        }
        for error in observed
    ]
    # A Run failed by REPLAY_MISMATCH whose detail was not observed still blocks.
    mismatches += [
        {"reason": "replay_mismatch_unobserved"}
        for _ in range(max(0, len(mismatch_runs) - len(observed)))
    ]
    scores = GateScores(
        rules=tuple(rules),
        mismatches=tuple(mismatches),
        provider_calls=runtime.observations.real_sends + int(real_dispatches or 0),
    )
    return scores, missing_cases


async def replay_bundle(
    bundle: Path,
    settings,
    *,
    user_id: str = GATE_USER_ID,
    keep_payloads: bool = False,
    judge: bool = False,
) -> GateRun:
    """Import the bundle and drive its replay_full batch in-process to a terminal state.

    ``judge``: also serve each replayed result its recorded judgement.
    """
    require_gate_environment(settings)
    require_physical_policy(settings)
    manifest = json.loads(_read_bounded(bundle / MANIFEST_NAME, MAX_MANIFEST_BYTES, "bundle"))
    models = gate_models(manifest)
    judgements = bundle_judge_cassettes(bundle) if judge else None
    async with open_gate(settings, models, user_id=user_id, keep_payloads=keep_payloads) as runtime:
        return await _replay(runtime, bundle, user_id, keep_payloads, judgements)


@asynccontextmanager
async def open_gate(
    settings,
    models: list[GateModel],
    *,
    user_id: str,
    keep_payloads=False,
    require_new_user=False,
):
    """The gate runtime (budget inventory for the bundle models) with its user and models seeded."""
    import tempfile

    from app.composition.eval_gate import open_gate_runtime

    with tempfile.TemporaryDirectory(prefix="eval-gate-") as directory:
        inventory = Path(directory) / "budget-inventory.json"
        inventory.write_text(json.dumps(gate_inventory(models)), encoding="utf-8")
        settings = settings.model_copy(
            update={
                "evaluation_budget_inventory_path": str(inventory),
                "evaluation_acceptance_enabled": True,
            }
        )
        async with open_gate_runtime(
            settings, kernel_role_settings(settings), keep_payloads=keep_payloads
        ) as runtime:
            await _seed(runtime, models, user_id=user_id, require_new_user=require_new_user)
            yield runtime


async def _replay(runtime, bundle, user_id, keep_payloads, judgements=None) -> GateRun:
    from uuid import uuid4

    from app.application.evaluation.bundle_service import BundleService
    from app.domain.models.scope import OwnerScope, Principal

    scope, principal = OwnerScope.personal(user_id), Principal(user_id=user_id)
    suites = runtime.suites
    bundles = BundleService(runtime.api.uow_factory, suites, runtime.storage, runtime.storage)
    imported = await bundles.import_(scope, principal, bundle, request_id=str(uuid4()))
    suite = await suites.get_version(scope, principal, "suite", imported.suite_version_id)
    scores, missing_cases, batch_id = await run_suite(runtime, scope, principal, suite)
    unrecorded = 0
    if judgements is not None:
        judged, unrecorded = await recorded_judgements(
            runtime, scope, principal, batch_id, suite, judgements
        )
        scores = scores.model_copy(update={"judge": judged})
    payloads = list(runtime.observations.payloads or ()) if keep_payloads else None
    return GateRun(
        scores=scores,
        payloads=payloads,
        missing_cases=missing_cases,
        judge_unrecorded=unrecorded,
    )


async def judge_materials_by_result(runtime, scope, principal, batch_id, suite):
    """(row, case, rubric, materials | None, context digest | None) per result.

    ``materials`` are the Judge's materials as built live; the context digest binds
    a recording to the rubric, case, judge configuration and judge prompt version.
    Both are None for a result the Judge would not score (subject not succeeded).
    The Judge itself is never run or admitted.
    """
    from app.application.evaluation.judge_service import JudgeService
    from app.application.security.authorization_context import authorization_scope
    from app.domain.evaluation.judge_replay import judge_context_digest
    from app.domain.evaluation.rubric import RubricDefinition
    from app.domain.models.authorization import AuthorizationContext

    rubric = await runtime.suites.get_version(scope, principal, "rubric", suite.rubric_version)
    if rubric.judge_mode == "pairwise":
        raise GateInputError("judge thresholds need a pointwise rubric (pairwise is not replayed)")
    judge = await runtime.suites.get_version(
        scope, principal, "config", rubric.judge_config_version
    )
    definition = RubricDefinition.model_validate(
        rubric.model_dump(include=set(RubricDefinition.model_fields))
    ).model_dump(mode="json")
    selection = judge.selection.model_dump(mode="json")
    dataset = await runtime.scheduler.suites.datasets.get_version(
        scope, principal, suite.dataset_version
    )
    cases = {case.id: case for case in dataset.cases}
    judges = JudgeService(
        runtime.shared.uow_factory,
        runtime.rules.suites,
        runtime.rules.evidence,
        None,
        execution_policy=None,
    )
    result = []
    with authorization_scope(AuthorizationContext.system("execution-kernel")):
        async with runtime.shared.uow_factory(
            AuthorizationContext.system("execution-kernel")
        ) as work:
            rows = await work.evaluation_batch.results(scope, batch_id, limit=5000)
            candidates = {
                candidate.result_id: candidate
                for candidate in await work.evaluation_batch.scoring_candidates(
                    scope, batch_id, limit=5000
                )
            }
        for row in rows:
            case = cases.get(row["case_revision_id"])
            if case is None:
                continue  # already failed closed as a missing case
            candidate = candidates.get(row["id"])
            materials = (
                await judges.materials(scope, principal, candidate, case, rubric)
                if candidate is not None
                else None
            )
            context = (
                judge_context_digest(materials, definition, selection)
                if materials is not None
                else None
            )
            result.append((row, case, rubric, materials, context))
    return result


async def recorded_judgements(runtime, scope, principal, batch_id, suite, cassettes):
    """Recorded judge scores for every replayed result, and how many have no recording."""
    from app.application.evaluation.judge_service import applicable_dimensions
    from app.domain.evaluation.gate import GateJudgeScore
    from app.domain.evaluation.judge_replay import replay_judgement

    scores, unrecorded = [], 0
    for _row, case, rubric, materials, context in await judge_materials_by_result(
        runtime, scope, principal, batch_id, suite
    ):
        if materials is None:
            # A failed or unscorable subject has no judgement: its dimensions count
            # as not valid (thresholds fail, exit 1), as its rules do.
            scores += [
                GateJudgeScore(dimension=dimension.id, status="missing")
                for dimension in applicable_dimensions(case, rubric)
            ]
            continue
        served = replay_judgement(
            cassettes, materials, context_digest=context, case_key=case.case_key
        )
        if served is None:
            unrecorded += 1
            continue
        scores += served
    return tuple(scores), unrecorded


async def run_suite(runtime, scope, principal, suite) -> tuple[GateScores, int, object]:
    """Preflight and start one replay_full batch of ``suite``; drive it; collect rule scores.

    Returns (scores, missing cases, batch id).
    """
    from uuid import uuid4

    from app.application.evaluation.batch_service import BatchService
    from app.application.evaluation.preflight import PreflightService
    from app.application.evaluation.recording_authority import RecordingPreflightAuthority
    from app.application.security.authorization_context import authorization_scope
    from app.domain.models.authorization import AuthorizationContext

    if suite.mode != "replay_full":
        raise GateInputError("bundle suite is not replay_full")
    suites = runtime.suites

    def preflight(owner):
        return PreflightService(suites, owner, recordings=RecordingPreflightAuthority())

    checked = await preflight(principal).check(scope, suite.id)
    if not checked.allowed:
        raise GateInputError("bundle suite preflight rejected: " + ",".join(checked.errors))
    batch = await BatchService(suites, preflight_factory=preflight).start(
        scope,
        principal,
        str(uuid4()),
        {"suite_version": str(suite.id), "preflight_revision": checked.revision},
    )
    # Kernel lanes run under the kernel identity, as execution_kernel_main does.
    with authorization_scope(AuthorizationContext.system("execution-kernel")):
        await _drive(runtime, scope, batch.id)
        scores, missing_cases = await _collect(runtime, scope, principal, batch.id, suite)
    return scores, missing_cases, batch.id


def _discard(path: Path | None) -> None:
    """A stale passing JUnit must never accompany a failing exit code."""
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("eval-gate could not remove a previous report")


def main(argv: list[str] | None = None, *, driver: GateDriver | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["record"]:
        # Re-record the built-in bundle against the loopback deterministic provider.
        from app.eval_gate_record import main as record

        return record(argv[1:])
    args = _parser().parse_args(argv)
    _discard(args.junit)
    try:
        from core.config import load_deployment_settings

        code = asyncio.run(
            run_gate(args, load_deployment_settings(), driver=driver or replay_bundle)
        )
    except (KeyboardInterrupt, SystemExit):
        _discard(args.junit)
        raise
    except GateInputError as error:
        _discard(args.junit)
        print(f"eval-gate: {error}", file=sys.stderr)
        write_error_summary(args.summary, str(error))
        code = EXIT_ERROR
    except BaseException as error:  # noqa: BLE001 - any failure must block, never pass
        _discard(args.junit)
        # Type name only: exception text may carry stored content.
        message = f"infrastructure failure ({type(error).__name__})"
        import traceback

        # Frames (code locations) only: the exception message is never printed.
        logger.error(
            "eval-gate failed (%s)\n%s",
            type(error).__name__,
            "".join(traceback.format_tb(error.__traceback__)),
        )
        print(f"eval-gate: {message}", file=sys.stderr)
        write_error_summary(args.summary, message)
        code = EXIT_ERROR
    return code


if __name__ == "__main__":
    sys.exit(main())
