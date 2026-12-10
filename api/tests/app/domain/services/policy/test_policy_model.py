from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.domain.services.policy.engine import (
    CedarPolicyEngine,
    CompiledPolicySet,
    PolicyEngineUnavailable,
    compile_policies,
)
from app.domain.services.policy.model import (
    PolicyAction,
    PolicyContext,
    PolicyPrincipal,
    PolicyRequest,
    PolicyTarget,
    RiskTier,
    args_view,
    decide,
)
from app.domain.services.policy.schema import CEDAR_SCHEMA_TEXT

DIGEST = "sha256:" + "1" * 64
RUN_ID = UUID("00000000-0000-0000-0000-000000000001")
# Every request is admitted at the invoke stage unless a forbid says otherwise.
BASELINE = '\n@id("baseline-invoke") permit(principal, action, resource) when { context.stage == "invoke" };'

engine = CedarPolicyEngine()


def compiled(text: str) -> CompiledPolicySet:
    return compile_policies(text, revision_digest=DIGEST, schema_text=CEDAR_SCHEMA_TEXT)


def req(*, args: dict | None = None, suspicion_score: float | None = 0.25) -> PolicyRequest:
    return PolicyRequest(
        principal=PolicyPrincipal(
            run_id=RUN_ID,
            requester_user_id="user-1",
            team_id=None,
            scope_type="personal",
            purpose="chat",
            definition_pin_digest="sha256:" + "2" * 64,
            depth=0,
        ),
        action=PolicyAction(
            name="web_search",
            family="tool",
            effect="read_only",
            capability="web_read",
            idempotency="safe",
            approval="policy",
            approval_kind="tool_effect",
            exposure_tier="standard",
            integration_kind="native",
        ),
        target=PolicyTarget(
            target_digest="sha256:" + "3" * 64,
            kind="web",
            host="example.com",
            path_prefix=None,
            kb_version_id=None,
            integration_id=None,
        ),
        context=PolicyContext(
            args=args or {},
            now=datetime(2026, 11, 30, tzinfo=UTC),
            remaining_budget=100,
            is_child_run=False,
            batch_size=1,
            suspicion_score=suspicion_score,
        ),
    )


def test_invoke_denied_maps_to_t3_policy_denied() -> None:
    text = (
        '@id("no-invoke") forbid(principal, action, resource) when { context.stage == "invoke" };'
    )
    d = decide(engine, compiled(text + BASELINE), req())
    assert (d.outcome, d.tier, d.reason) == ("deny", RiskTier.T3, "POLICY_DENIED")
    assert d.matched_policy_ids == ("no-invoke",)
    assert d.policy_revision_digest == DIGEST
    assert d.self_approval_permitted is False


def test_auto_allowed_maps_to_t0_allow() -> None:
    text = (
        '@id("auto-read") permit(principal, action, resource) when '
        '{ context.stage == "auto" && context.tool.effect == "read_only" };'
    )
    d = decide(engine, compiled(text + BASELINE), req())
    assert (d.outcome, d.tier, d.reason) == ("allow", RiskTier.T0, None)
    assert d.matched_policy_ids == ("baseline-invoke", "auto-read")


def test_single_only_maps_to_t1() -> None:
    text = '@id("single") permit(principal, action, resource) when { context.stage == "single_approval" };'
    d = decide(engine, compiled(text + BASELINE), req())
    assert (d.outcome, d.tier) == ("require_approval", RiskTier.T1)
    assert d.matched_policy_ids == ("baseline-invoke", "single")


def test_neither_auto_nor_single_maps_to_t2() -> None:
    d = decide(engine, compiled(BASELINE), req())
    assert (d.outcome, d.tier, d.reason) == ("require_approval", RiskTier.T2, None)
    assert d.self_approval_permitted is False


def test_self_approval_stage_sets_flag() -> None:
    text = (
        '@id("self") permit(principal, action, resource) when '
        '{ context.stage == "self_approval" && principal.scope_type == "personal" };'
    )
    d = decide(engine, compiled(text + BASELINE), req())
    assert d.self_approval_permitted is True
    assert d.tier == RiskTier.T2


def test_engine_unavailable_is_deny_policy_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(*_a: object, **_k: object) -> None:
        raise PolicyEngineUnavailable("boom")

    monkeypatch.setattr(engine, "authorize_stages", _raise)
    d = decide(engine, compiled(BASELINE), req())
    assert (d.outcome, d.tier, d.reason) == ("deny", RiskTier.T3, "POLICY_UNAVAILABLE")
    assert d.self_approval_permitted is False


def test_stage_evaluation_error_is_deny_policy_unavailable() -> None:
    # Passes schema validation but overflows Long at evaluation time.
    text = (
        '@id("overflow") forbid(principal, action, resource) when '
        "{ context.batch_size + 9223372036854775807 > 0 };"
    )
    d = decide(engine, compiled(text + BASELINE), req())
    assert (d.outcome, d.tier, d.reason) == ("deny", RiskTier.T3, "POLICY_UNAVAILABLE")


def test_policy_can_read_decimal_suspicion_score() -> None:
    text = (
        '@id("calm") permit(principal, action, resource) when { context.stage == "auto" '
        '&& context has suspicion_score && context.suspicion_score.lessThan(decimal("0.5")) };'
    )
    assert decide(engine, compiled(text + BASELINE), req(suspicion_score=0.25)).tier == RiskTier.T0
    assert decide(engine, compiled(text + BASELINE), req(suspicion_score=0.75)).tier == RiskTier.T2
    assert decide(engine, compiled(text + BASELINE), req(suspicion_score=None)).tier == RiskTier.T2


def test_input_digest_changes_with_policy_visible_args() -> None:
    base = req(args={"path": "/a"})
    assert base.input_digest.startswith("sha256:")
    assert base.input_digest == req(args={"path": "/a"}).input_digest
    assert base.input_digest != req(args={"path": "/b"}).input_digest


def test_cedar_entities_contain_principal_and_target() -> None:
    request = req()
    entities = {(e["uid"]["type"], e["uid"]["id"]): e for e in request.cedar_entities()}
    principal = entities[("RunPrincipal", f"agent:{RUN_ID}")]
    assert principal["attrs"]["scope_type"] == "personal"
    assert "team_id" not in principal["attrs"]
    target = entities[("Target", "sha256:" + "3" * 64)]
    assert target["attrs"] == {"kind": "web", "host": "example.com"}
    stages = [r["context"]["stage"] for r in request.cedar_requests()]
    assert stages == ["invoke", "auto", "single_approval", "self_approval"]


def test_remediation_uses_declared_action_and_tool_uses_shared_action() -> None:
    text = (
        '@id("restart-auto") permit(principal, action == Remediation::Action::"restart", resource) '
        'when { context.stage == "auto" };'
    )
    remediation = req().model_copy(
        update={
            "action": PolicyAction(
                name="restart",
                family="remediation",
                effect="external_write",
                capability="execution",
                idempotency="idempotent_with_key",
                approval="policy",
                approval_kind="tool_effect",
                exposure_tier="standard",
                integration_kind="actuator",
            )
        }
    )
    assert decide(engine, compiled(text + BASELINE), remediation).tier == RiskTier.T0
    assert decide(engine, compiled(text + BASELINE), req()).tier == RiskTier.T2
    with pytest.raises(ValueError, match="remediation"):
        PolicyAction(**{**remediation.action.model_dump(), "name": "delete_everything"})


_AMOUNT_LIMIT = (
    '@id("amount-limit") forbid(principal, action, resource) when '
    "{ context.args_view has amount && context.args_view.amount > 1000 };"
)


def test_args_view_amount_rule_denies_above_threshold() -> None:
    policy = compiled(_AMOUNT_LIMIT + BASELINE)
    denied = decide(engine, policy, req(args={"amount": 5000}))
    assert (denied.outcome, denied.reason) == ("deny", "POLICY_DENIED")
    assert denied.matched_policy_ids == ("amount-limit",)
    assert decide(engine, policy, req(args={"amount": 10})).outcome == "require_approval"


def test_args_view_absent_slots_still_authorize() -> None:
    decision = decide(engine, compiled(_AMOUNT_LIMIT + BASELINE), req(args={}))
    assert (decision.outcome, decision.tier) == ("require_approval", RiskTier.T2)
    assert req().cedar_requests()[0]["context"]["args_view"] == {}


def test_args_view_omits_wrong_types_and_unknown_names() -> None:
    args = {"amount": "5000", "currency": "USD", "namespace": 3, "query": "x"}
    assert args_view(args) == {"currency": "USD"}
    assert args_view({"amount": True}) == {}
    assert args_view({"amount": 10.5}) == {}
    assert args_view({"amount": 2**63}) == {}
    decision = decide(engine, compiled(_AMOUNT_LIMIT + BASELINE), req(args={"amount": "5000"}))
    assert decision.outcome == "require_approval"
    # Unslotted / mistyped args are invisible to Cedar but still change the digest.
    assert req(args={"query": "x"}).input_digest != req(args={"query": "y"}).input_digest
