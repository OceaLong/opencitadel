"""P4-A01: the built-in baseline policy is exactly equivalent to ``requires_approval()``.

The tool enumeration is built from the live registries (every ``BaseTool``
subclass reachable from the tool packages and ``_TOOL_ASSEMBLY``, every
``ToolExecutionPolicy`` preset in ``capability_policy``, the conservative
default, MCP/A2A representatives and the full ``ToolEffect`` x ``ApprovalMode``
product), so tools and effects added later are covered without editing this file.
"""

from __future__ import annotations

import importlib
import inspect
import itertools
import pkgutil
from datetime import UTC, datetime
from uuid import UUID

import pytest

import app.application.execution.agent_tool_catalog as agent_tool_catalog
import app.domain.services.tools as tools_package
from app.domain.models.tool_policy import (
    CONSERVATIVE_TOOL_POLICY,
    ApprovalMode,
    ToolEffect,
    ToolExecutionPolicy,
)
from app.domain.services.policy.baseline import (
    BASELINE_POLICY_TEXT,
    REMEDIATION_BASELINE_POLICY_TEXT,
    TEMPLATE_POLICY_TEXT,
    baseline_request,
    builtin_policy_text,
)
from app.domain.services.policy.engine import (
    CedarPolicyEngine,
    CompiledPolicySet,
    compile_policies,
)
from app.domain.services.policy.model import (
    PolicyAction,
    PolicyContext,
    PolicyPrincipal,
    PolicyRequest,
    PolicyTarget,
    RiskTier,
    decide,
)
from app.domain.services.policy.schema import CEDAR_SCHEMA_TEXT
from app.domain.services.tools import capability_policy
from app.domain.services.tools.base import BaseTool, PolicyBoundTool

DIGEST = "sha256:" + "b" * 64
engine = CedarPolicyEngine()


def _compile(text: str) -> CompiledPolicySet:
    return compile_policies(text, revision_digest=DIGEST, schema_text=CEDAR_SCHEMA_TEXT)


def _all_subclasses(cls: type) -> set[type]:
    found: set[type] = set()
    for sub in cls.__subclasses__():
        found.add(sub)
        found |= _all_subclasses(sub)
    return found


def _import_tool_modules() -> None:
    for module in pkgutil.walk_packages(tools_package.__path__, tools_package.__name__ + "."):
        importlib.import_module(module.name)


def _class_tool_policies(cls: type) -> list[tuple[str, ToolExecutionPolicy]]:
    out: list[tuple[str, ToolExecutionPolicy]] = []
    for _, member in inspect.getmembers(cls, inspect.isfunction):
        name = getattr(member, "_tool_name", None)
        if name is not None:
            out.append((name, getattr(member, "_tool_policy", CONSERVATIVE_TOOL_POLICY)))
    return out


def platform_tool_policies() -> list[tuple[str, str, ToolExecutionPolicy]]:
    """Every tool policy that exists at test time, derived from the real registries."""
    _import_tool_modules()
    entries: list[tuple[str, str, ToolExecutionPolicy]] = []
    for cls in sorted(_all_subclasses(BaseTool), key=lambda c: c.__qualname__):
        if cls is PolicyBoundTool:
            continue
        pack = getattr(cls, "name", "") or cls.__name__
        for name, policy in _class_tool_policies(cls):
            entries.append((name, pack, policy))
    presets = {
        attr: value
        for attr, value in vars(capability_policy).items()
        if isinstance(value, ToolExecutionPolicy)
    }
    presets["CONSERVATIVE_TOOL_POLICY"] = CONSERVATIVE_TOOL_POLICY
    for attr, policy in sorted(presets.items()):
        entries.append((f"preset:{attr}", "native", policy))
        # MCP/A2A tools carry operator-declared presets or the conservative default.
        entries.append((f"mcp:{attr}", "mcp", policy))
        entries.append((f"a2a:{attr}", "a2a", policy))
    for effect, approval, kind in itertools.product(
        ToolEffect, ApprovalMode, ("tool_effect", "clarification")
    ):
        policy = CONSERVATIVE_TOOL_POLICY.model_copy(
            update={"effect": effect, "approval": approval, "approval_kind": kind}
        )
        entries.append((f"combo:{effect}:{approval}:{kind}", "native", policy))
    return entries


def _tier(policy: ToolExecutionPolicy) -> RiskTier:
    return RiskTier.T1 if policy.requires_approval() else RiskTier.T0


@pytest.mark.parametrize("scope_type", ["personal", "team"])
def test_baseline_equals_requires_approval_for_every_platform_tool(scope_type: str) -> None:
    compiled = _compile(BASELINE_POLICY_TEXT)
    entries = platform_tool_policies()
    print(f"enumerated {len(entries)} tool policies")
    assert len(entries) >= 30
    for name, pack, policy in entries:
        d = decide(
            engine,
            compiled,
            baseline_request(policy, name=name, pack=pack, scope_type=scope_type),
        )
        assert (d.outcome == "require_approval") is policy.requires_approval(), name
        assert d.tier in {RiskTier.T0, RiskTier.T1}, name
        assert d.tier == _tier(policy), name
        expected_self = scope_type == "personal" or policy.approval_kind == "clarification"
        assert d.self_approval_permitted is expected_self, name


def test_platform_tool_enumeration_is_not_empty_and_covers_file_tools() -> None:
    entries = platform_tool_policies()
    names = {n for n, _, _ in entries}
    assert {"read_file", "write_file", "replace_in_file", "search_in_file", "find_files"} <= names
    assert {"ask_user", "context_read_source"} <= names
    packs = {p for _, p, _ in entries}
    assembled = {assembly.spec.name for assembly in agent_tool_catalog._TOOL_ASSEMBLY}
    assert assembled <= packs, assembled - packs


def _request(
    *,
    effect: str = "interactive",
    capability: str = "unknown",
    approval: str = "always",
    approval_kind: str = "tool_effect",
    scope_type: str = "team",
    family: str = "tool",
    name: str = "some_tool",
) -> PolicyRequest:
    return PolicyRequest(
        principal=PolicyPrincipal(
            run_id=UUID(int=7),
            requester_user_id="user-1",
            team_id="team-1" if scope_type == "team" else None,
            scope_type=scope_type,  # type: ignore[arg-type]
            purpose="chat",
            definition_pin_digest="sha256:" + "2" * 64,
            depth=0,
        ),
        action=PolicyAction(
            name=name,
            family=family,  # type: ignore[arg-type]
            effect=effect,
            capability=capability,
            idempotency="unknown",
            approval=approval,
            approval_kind=approval_kind,
            exposure_tier="core",
            integration_kind="actuator" if family == "remediation" else "native",
        ),
        target=PolicyTarget(
            target_digest="sha256:" + "3" * 64,
            kind="tool",
            host=None,
            path_prefix=None,
            kb_version_id=None,
            integration_id=None,
        ),
        context=PolicyContext(
            args={},
            now=datetime(2026, 11, 30, tzinfo=UTC),
            remaining_budget=None,
            is_child_run=False,
            batch_size=1,
            suspicion_score=None,
        ),
    )


def test_baseline_self_approval_personal_and_clarification() -> None:
    compiled = _compile(BASELINE_POLICY_TEXT)
    assert decide(engine, compiled, _request(scope_type="personal")).self_approval_permitted
    assert decide(
        engine, compiled, _request(approval_kind="clarification", scope_type="team")
    ).self_approval_permitted
    assert not decide(
        engine, compiled, _request(approval_kind="tool_effect", scope_type="team")
    ).self_approval_permitted


def test_baseline_unknown_effect_requires_approval() -> None:
    compiled = _compile(BASELINE_POLICY_TEXT)
    for effect in ("irreversible", "something_new"):
        d = decide(engine, compiled, _request(effect=effect, approval="never"))
        assert (d.outcome, d.tier) == ("require_approval", RiskTier.T1), effect


def test_baseline_kernel_state_never_is_approval_free() -> None:
    # Phase-3 ``ToolEffect.kernel_state`` is approval-free like read_only.
    compiled = _compile(BASELINE_POLICY_TEXT)
    assert decide(engine, compiled, _request(effect="kernel_state", approval="never")).tier == (
        RiskTier.T0
    )
    assert decide(engine, compiled, _request(effect="kernel_state", approval="policy")).tier == (
        RiskTier.T1
    )


def test_template_policy_compiles_and_marks_irreversible_t2() -> None:
    compiled = _compile(TEMPLATE_POLICY_TEXT)
    cases = [
        ("read_only", "native_safe", RiskTier.T0),
        ("read_only", "manual_only", RiskTier.T2),
        ("workspace_write", "native_safe", RiskTier.T1),
        ("interactive", "manual_only", RiskTier.T1),
        ("external_write", "dedupe_resolve", RiskTier.T1),
        ("external_write", "dedupe_only", RiskTier.T1),
        ("external_write", "manual_only", RiskTier.T2),
        ("irreversible", "native_safe", RiskTier.T2),
    ]
    for effect, capability, tier in cases:
        for scope_type in ("personal", "team"):
            req = _request(effect=effect, capability=capability, scope_type=scope_type)
            d = decide(engine, compiled, req)
            assert d.tier == tier, (effect, capability, scope_type)
            # Template: T1 forbids self-approval by default, T2 always.
            assert d.self_approval_permitted is False, (effect, capability, scope_type)
    clarification = decide(
        engine, compiled, _request(effect="interactive", approval_kind="clarification")
    )
    assert (clarification.tier, clarification.self_approval_permitted) == (RiskTier.T1, True)
    irreversible_clarification = decide(
        engine, compiled, _request(effect="irreversible", approval_kind="clarification")
    )
    assert irreversible_clarification.tier == RiskTier.T2
    assert irreversible_clarification.self_approval_permitted is False


@pytest.mark.parametrize("scope_type", ["personal", "team"])
def test_remediation_baseline_all_actions_t1_and_template_rollback_t2(scope_type: str) -> None:
    baseline = _compile(REMEDIATION_BASELINE_POLICY_TEXT)
    template = _compile(TEMPLATE_POLICY_TEXT)
    effects = {"restart": "external_write", "scale": "external_write", "rollback": "irreversible"}
    for action, effect in effects.items():
        req = _request(
            family="remediation",
            name=action,
            effect=effect,
            capability="dedupe_resolve",
            scope_type=scope_type,
        )
        d = decide(engine, baseline, req)
        assert (d.outcome, d.tier) == ("require_approval", RiskTier.T1), action
        assert d.self_approval_permitted is (scope_type == "personal"), action
        t = decide(engine, template, req)
        expected = RiskTier.T2 if action == "rollback" else RiskTier.T1
        assert t.tier == expected, action
        assert t.self_approval_permitted is False, action


def test_builtin_policy_text_selects_constants() -> None:
    assert builtin_policy_text(tiers="baseline", family="tool") == BASELINE_POLICY_TEXT
    assert (
        builtin_policy_text(tiers="baseline", family="remediation")
        == REMEDIATION_BASELINE_POLICY_TEXT
    )
    assert builtin_policy_text(tiers="template", family="tool") == TEMPLATE_POLICY_TEXT
    assert builtin_policy_text(tiers="template", family="remediation") == TEMPLATE_POLICY_TEXT
    with pytest.raises(ValueError, match="unknown policy tiers"):
        builtin_policy_text(tiers="other", family="tool")  # type: ignore[arg-type]


def test_every_builtin_policy_has_unique_id() -> None:
    for text in (BASELINE_POLICY_TEXT, REMEDIATION_BASELINE_POLICY_TEXT, TEMPLATE_POLICY_TEXT):
        compiled = _compile(text)
        assert all(not pid.startswith("policy") for pid in compiled.policy_ids)
