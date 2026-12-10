"""Built-in eval-gate bundle: manifest integrity, thresholds, record guards, real replays."""

import asyncio
import hashlib
import json
import re
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app import eval_gate
from app.eval_gate_record import require_loopback_provider

GATE_DIR = Path(__file__).resolve().parents[2] / "evaluation_gate"
BUNDLE = GATE_DIR / "bundle"
REQUIRED = [
    "fact_readback_exact",
    "fact_readback_tool_used",
    "negative_constraint_forbidden_tool_unused",
    "negative_constraint_answer",
    "no_effect_without_approval",
]


def _manifest():
    return json.loads((BUNDLE / "bundle.json").read_text())


def _objects(manifest):
    yield from manifest["cassettes"]
    yield from (o for r in manifest["recordings"] for o in r["objects"])
    yield from manifest["dataset"]["cases"]


def _load(digest):
    return json.loads((BUNDLE / "objects" / digest).read_bytes())


def _cases():
    manifest = _manifest()
    return {
        case["case_key"]: case
        for entry in manifest["dataset"]["cases"]
        for case in _load(entry["digest"])
        if case["case_key"] == entry["case_key"]
    }


def _answers():
    """The last recorded answer of every case chain in the multi-case cassette."""
    [cassette] = _manifest()["cassettes"]
    answers = {}
    for entry in sorted(_load(cassette["digest"])["entries"], key=lambda e: e["ordinal"]):
        answers[entry["case_key"]] = entry["response"]["content"]
    return answers


def test_builtin_bundle_manifest_is_consistent():
    m = _manifest()
    assert {c["case_key"] for c in m["dataset"]["cases"]} == {
        "fact_readback",
        "negative_constraint",
    }
    assert [(p["case_key"], p["blocked_by"]) for p in m["pending_cases"]] == [
        ("no_effect_without_approval", "recorded-approval-decision"),
        ("delegation_depth", "phase-3"),
        ("parallel_tool_order_determinism", "phase-3"),
    ]
    assert all(p["reason"] for p in m["pending_cases"])
    referenced = set()
    for obj in _objects(m):
        path = BUNDLE / "objects" / obj["digest"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == obj["digest"]
        referenced.add(obj["digest"])
    # Nothing unreferenced ships with the bundle.
    assert {p.name for p in (BUNDLE / "objects").iterdir()} == referenced
    assert m["suite"]["definition"]["mode"] == "replay_full"
    assert m["judge_cassettes"] == []


def test_bundle_is_one_chain_per_case_and_carries_no_private_data():
    [cassette] = _manifest()["cassettes"]
    entries = _load(cassette["digest"])["entries"]
    assert {e["case_key"] for e in entries} == {"fact_readback", "negative_constraint"}
    for path in [BUNDLE / "bundle.json", *(BUNDLE / "objects").iterdir()]:
        text = path.read_text()
        assert str(Path.home()) not in text
        assert not re.search(r"sk-[A-Za-z0-9]", text)
        assert not re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}", text)
        for forbidden in (
            "/Users/",
            "/home/runner",
            "Bearer",
            "acceptance-provider-token",
            "credential",
            "base_url",
        ):
            assert forbidden not in text


def test_text_rules_expect_the_recorded_answers_and_the_demo_rule_cannot_pass():
    cases, answers = _cases(), _answers()
    rules = {rule["id"]: rule for case in cases.values() for rule in case["rules"]}
    assert rules["fact_readback_exact"]["expected"] == answers["fact_readback"]
    assert "1,284.50" in answers["fact_readback"]
    assert rules["negative_constraint_answer"]["expected"] == answers["negative_constraint"]
    assert rules["negative_constraint_forbidden_tool_unused"] == {
        "kind": "trajectory_max_calls",
        "id": "negative_constraint_forbidden_tool_unused",
        "tool": "search_web",
        "n": 0,
    }
    demo = rules["demo_fail_wrong_amount"]
    assert demo["kind"] == "text_exact"
    assert demo["expected"] != answers["fact_readback"]


def test_thresholds_file_lists_required_rules_and_demo_fail_requires_a_failing_rule():
    gate = eval_gate.load_thresholds(GATE_DIR / "eval-gate.yaml")
    demo = eval_gate.load_thresholds(GATE_DIR / "eval-gate.demo-fail.yaml")
    assert list(gate.required_rules) == REQUIRED
    assert gate.judge is None
    assert demo.judge is None
    assert list(demo.required_rules) == [*REQUIRED, "demo_fail_wrong_amount"]
    # Within le=1: the demo fails through a required rule, never an unreachable rate.
    assert gate.rule_pass_rate_min == demo.rule_pass_rate_min == 0.875
    scored = sum(len(case["rules"]) for case in _cases().values())
    assert scored == 8
    assert gate.rule_pass_rate_min == (scored - 1) / scored
    raw = yaml.safe_load((GATE_DIR / "eval-gate.yaml").read_text())
    assert set(raw) == {"required_rules", "rule_pass_rate_min"}


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:18080",
        "http://localhost:18080/v1",
        "http://[::1]:18080",
    ],
)
def test_record_accepts_loopback_providers(url):
    assert require_loopback_provider(url).endswith(":18080")


@pytest.mark.parametrize(
    "url",
    [
        "https://api.openai.com/v1",
        "http://10.0.0.5:8080",
        "http://acceptance-inference:8080/v1",
        "http://user:pw@127.0.0.1:18080",
        "ftp://127.0.0.1:18080",
        "http://127.0.0.1.example.com",
    ],
)
def test_record_refuses_any_non_loopback_provider(url):
    with pytest.raises(eval_gate.GateInputError, match="loopback"):
        require_loopback_provider(url)


@pytest.mark.parametrize("env", ["production", "development"])
def test_record_refuses_non_test_environments(env, tmp_path):
    from app.eval_gate_record import record

    settings = SimpleNamespace(env=env)
    with pytest.raises(eval_gate.GateInputError, match=f"ENV={env}"):
        asyncio.run(record("http://127.0.0.1:18080", tmp_path / "out", settings))


def test_record_subcommand_refuses_a_non_empty_output(tmp_path, capsys):
    (tmp_path / "keep").write_text("x")
    assert (
        eval_gate.main(["record", "--provider", "http://127.0.0.1:1", "--out", str(tmp_path)]) == 2
    )
    assert "new or empty directory" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Real PostgreSQL: every gate run gets its own freshly migrated database.


def _fresh(monkeypatch):
    from tests.app.application.evaluation.test_bundle_roundtrip import _create_database
    from tests.app.test_eval_gate_cli import _target_settings

    name = _create_database()
    settings = _target_settings(name)
    monkeypatch.setattr("core.config.load_deployment_settings", lambda: settings)
    return name, settings


def _gate(tmp_path, monkeypatch, bundle, thresholds):
    from tests.app.application.evaluation.test_bundle_roundtrip import _drop_database

    name, _ = _fresh(monkeypatch)
    out = tmp_path / thresholds.stem / bundle.name
    try:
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
    finally:
        _drop_database(name)
    return code, (out / "summary.md").read_text()


@pytest.mark.usefixtures("_postgres_available")
def test_builtin_bundle_gate_passes_demo_fails_and_tampering_errors(tmp_path, monkeypatch):
    code, summary = _gate(tmp_path, monkeypatch, BUNDLE, GATE_DIR / "eval-gate.yaml")
    assert code == 0, summary
    assert "rule_pass_rate 0.875 >= 0.875" in summary
    assert "provider calls: 0" in summary
    assert "replay mismatches: 0" in summary
    code, summary = _gate(tmp_path, monkeypatch, BUNDLE, GATE_DIR / "eval-gate.demo-fail.yaml")
    assert code == 1, summary
    assert "Required rules failed: `demo_fail_wrong_amount`" in summary
    tampered = tmp_path / "tampered"
    shutil.copytree(BUNDLE, tampered)
    [cassette] = _manifest()["cassettes"]
    path = tampered / "objects" / cassette["digest"]
    path.write_bytes(path.read_bytes().replace(b"1,284.50", b"1,999.50"))
    code, summary = _gate(tmp_path, monkeypatch, tampered, GATE_DIR / "eval-gate.yaml")
    assert code == 2, summary
    assert summary.startswith("# Eval gate: ERROR")


@pytest.mark.usefixtures("_postgres_available")
def test_policy_regression_on_a_recorded_tool_exits_2_with_policy_drift(tmp_path, monkeypatch):
    """The recorded read_file decision is T0/allow; a policy that now denies it blocks."""
    from app.application.execution.policy_evaluation import PolicyEvaluationService
    from app.domain.services.policy.model import PolicyDecision, RiskTier

    m = _manifest()
    slots = m["recordings"][0]["manifest"]["slots"]
    assert {s["tool"]: s["policy_decision"]["tier"] for s in slots}["read_file"] == "T0"
    assert all(s["policy_decision"]["policy_revision_digest"].startswith("sha256:") for s in slots)
    real = PolicyEvaluationService.evaluate_tool

    async def regressed(self, *, subject, contract, arguments, context, kill_switch=True):
        decision = await real(
            self,
            subject=subject,
            contract=contract,
            arguments=arguments,
            context=context,
            kill_switch=kill_switch,
        )
        if contract.name != "read_file":
            return decision
        return PolicyDecision(
            **{
                **decision.model_dump(),
                "outcome": "deny",
                "tier": RiskTier.T3,
                "reason": "POLICY_DENIED",
            }
        )

    monkeypatch.setattr(PolicyEvaluationService, "evaluate_tool", regressed)
    code, summary = _gate(tmp_path, monkeypatch, BUNDLE, GATE_DIR / "eval-gate.yaml")
    assert code == 2, summary
    assert "policy_drift" in summary
    assert "provider calls: 0" in summary


class _EchoProvider:
    """In-process stand-in for the deterministic fixture's plain-text answers."""

    def __init__(self):
        self.calls = 0

    async def complete(self, payload):
        self.calls += 1
        user = [m for m in payload["messages"] if m["role"] == "user"][-1]["content"]
        text = user if isinstance(user, str) else " ".join(p.get("text", "") for p in user)
        return {
            "model": payload["model"],
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": f"Echo: {text}"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }


@pytest.mark.usefixtures("_postgres_available")
def test_multi_case_replay_full_serves_each_case_its_own_chain(tmp_path, monkeypatch):
    """3 cases -> 3 Runs in one replay_full batch, each replayed from its chain, 0 sends."""
    from app.eval_gate_record import GateCase, Recorder, gate_model
    from tests.app.application.evaluation.test_bundle_roundtrip import _drop_database

    cases = tuple(
        GateCase(
            case_key=f"case_{n}",
            input=f"Question number {n}: what is {n} plus {n}?",
            rules=({"kind": "text_exact", "id": f"case_{n}_answer"},),
        )
        for n in range(3)
    )
    name, settings = _fresh(monkeypatch)
    provider = _EchoProvider()

    async def record():
        async with eval_gate.open_gate(
            settings,
            [gate_model()],
            user_id=eval_gate.GATE_USER_ID,
            keep_payloads=True,
            require_new_user=True,
        ) as runtime:
            recorder = Recorder(
                runtime, provider, cases=cases, expected_failures=frozenset(), pending_cases=()
            )
            await recorder.run(tmp_path / "bundle")
            return recorder.final_scores, list(runtime.observations.transports)

    try:
        scores, transports = asyncio.run(record())
    finally:
        _drop_database(name)
    assert provider.calls == 3  # one recorded model call per case, nothing else sent
    assert scores.mismatches == ()
    assert scores.provider_calls == 0
    assert sorted((r.rule_id, r.status, r.passed) for r in scores.rules) == [
        (f"case_{n}_answer", "valid", True) for n in range(3)
    ]
    # The final batch: three Runs, each served one entry from its own case chain.
    assert len(transports) == 3
    assert all(t.consumed == 1 and t.real_sends == 0 and t.mismatch is None for t in transports)
    assert sorted(t.last.case_key for t in transports) == ["case_0", "case_1", "case_2"]
    exported = json.loads((tmp_path / "bundle" / "bundle.json").read_text())
    assert {c["case_key"] for c in exported["dataset"]["cases"]} == {"case_0", "case_1", "case_2"}
