"""Built-in Cedar policy texts: the behaviour-equivalent baseline and the template.

* ``BASELINE_POLICY_TEXT`` (agent/ask tools) is exactly equivalent to
  ``ToolExecutionPolicy.requires_approval()``: approval-free calls are T0,
  everything else is T1; it never yields T2/T3. Only ``read_only`` (and the
  phase-3 ``kernel_state``) effects with ``approval == "never"`` are
  approval-free, so any unknown effect falls through to T1. Personal scope and
  ``approval_kind == "clarification"`` may self-approve (P4-A01).
* ``REMEDIATION_BASELINE_POLICY_TEXT``: restart/scale/rollback are all T1
  (today's single approval); self-approval only in personal scope.
* ``TEMPLATE_POLICY_TEXT`` is the recommended workspace template (shipped
  disabled). ``context.tool.capability`` there is the effect-contract
  capability (``native_safe``/``dedupe_resolve``/``dedupe_only``/
  ``manual_only``); ``irreversible`` effects (tools and the remediation
  rollback) are T2 by their own rule, and the ``external_write`` +
  ``manual_only`` T2 rule is scoped to tool actions only. T3 comes from the
  kill switch and workspace forbids, not from this text.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from app.domain.models.tool_policy import ToolExecutionPolicy
from app.domain.services.policy.model import (
    PolicyAction,
    PolicyContext,
    PolicyPrincipal,
    PolicyRequest,
    PolicyTarget,
)
from app.domain.services.tools.capability_policy import effective_exposure_tier

BASELINE_POLICY_TEXT = """
@id("baseline.invoke")
permit(principal, action, resource) when { context.stage == "invoke" };
@id("baseline.auto.read_only_never")
permit(principal, action, resource)
when { context.stage == "auto" && context.tool.effect == "read_only" && context.tool.approval == "never" };
@id("baseline.auto.kernel_state_never")
permit(principal, action, resource)
when { context.stage == "auto" && context.tool.effect == "kernel_state" && context.tool.approval == "never" };
@id("baseline.single.all")
permit(principal, action, resource) when { context.stage == "single_approval" };
@id("baseline.self_approval.personal_or_clarification")
permit(principal, action, resource)
when { context.stage == "self_approval"
    && (principal.scope_type == "personal" || context.tool.approval_kind == "clarification") };
"""

REMEDIATION_BASELINE_POLICY_TEXT = """
@id("remediation.baseline.invoke")
permit(principal, action in Remediation::Action::"__any__", resource)
when { context.stage == "invoke" };
@id("remediation.baseline.single.all")
permit(principal, action in Remediation::Action::"__any__", resource)
when { context.stage == "single_approval" };
@id("remediation.baseline.self_approval.personal")
permit(principal, action in Remediation::Action::"__any__", resource)
when { context.stage == "self_approval" && principal.scope_type == "personal" };
"""

TEMPLATE_POLICY_TEXT = """
@id("template.invoke")
permit(principal, action, resource) when { context.stage == "invoke" };
@id("template.t0.read_only_native_safe")
permit(principal, action == Tool::Action::"__any__", resource)
when { context.stage == "auto"
    && context.tool.effect == "read_only" && context.tool.capability == "native_safe" };
@id("template.t1.workspace_write_or_interactive")
permit(principal, action == Tool::Action::"__any__", resource)
when { context.stage == "single_approval"
    && (context.tool.effect == "workspace_write" || context.tool.effect == "interactive") };
@id("template.t1.external_write_dedupe")
permit(principal, action == Tool::Action::"__any__", resource)
when { context.stage == "single_approval" && context.tool.effect == "external_write"
    && (context.tool.capability == "dedupe_resolve" || context.tool.capability == "dedupe_only") };
@id("template.t1.remediation")
permit(principal, action in Remediation::Action::"__any__", resource)
when { context.stage == "single_approval" };
@id("template.self_approval.clarification")
permit(principal, action == Tool::Action::"__any__", resource)
when { context.stage == "self_approval" && context.tool.approval_kind == "clarification" };
@id("template.t2.manual_only_external_write")
forbid(principal, action == Tool::Action::"__any__", resource)
when { context.stage != "invoke"
    && context.tool.effect == "external_write" && context.tool.capability == "manual_only" };
@id("template.t2.irreversible")
forbid(principal, action, resource)
when { context.stage != "invoke" && context.tool.effect == "irreversible" };
"""

_INTEGRATION_KINDS = {"mcp": "mcp", "a2a": "a2a"}
_BASELINE_RUN_ID = UUID(int=0)
_BASELINE_NOW = datetime(1970, 1, 1, tzinfo=UTC)


def baseline_request(
    policy: ToolExecutionPolicy, *, name: str, pack: str, scope_type: str
) -> PolicyRequest:
    """Canonical policy request for a tool, carrying only its declared policy metadata.

    Run-specific fields (principal ids, target, args, time) are fixed
    placeholders: the baseline decides on tool metadata and scope alone.
    """
    if scope_type not in ("personal", "team"):
        raise ValueError(f"unknown scope_type: {scope_type}")
    digest = hashlib.sha256(f"{pack}:{name}".encode()).hexdigest()
    return PolicyRequest(
        principal=PolicyPrincipal(
            run_id=_BASELINE_RUN_ID,
            requester_user_id="baseline",
            team_id="baseline" if scope_type == "team" else None,
            scope_type=scope_type,  # type: ignore[arg-type]
            purpose="baseline",
            definition_pin_digest="sha256:" + "0" * 64,
            depth=0,
        ),
        action=PolicyAction(
            name=name,
            family="tool",
            effect=str(policy.effect),
            capability=str(policy.capability),
            idempotency=str(policy.idempotency),
            approval=str(policy.approval),
            approval_kind=policy.approval_kind,
            exposure_tier=str(effective_exposure_tier(name, tool_pack=pack, policy=policy)),
            integration_kind=_INTEGRATION_KINDS.get(pack, "native"),  # type: ignore[arg-type]
        ),
        target=PolicyTarget(
            target_digest="sha256:" + digest,
            kind="tool",
            host=None,
            path_prefix=None,
            kb_version_id=None,
            integration_id=None,
        ),
        context=PolicyContext(
            args={},
            now=_BASELINE_NOW,
            remaining_budget=None,
            is_child_run=False,
            batch_size=1,
            suspicion_score=None,
        ),
    )


def builtin_policy_text(
    *, tiers: Literal["baseline", "template"], family: Literal["tool", "remediation"]
) -> str:
    """Select a built-in policy text; the template covers both families in one text."""
    if family not in ("tool", "remediation"):
        raise ValueError(f"unknown policy family: {family}")
    if tiers == "baseline":
        return BASELINE_POLICY_TEXT if family == "tool" else REMEDIATION_BASELINE_POLICY_TEXT
    if tiers == "template":
        return TEMPLATE_POLICY_TEXT
    raise ValueError(f"unknown policy tiers: {tiers}")


def effective_policy_text(
    *,
    tiers: Literal["baseline", "template"],
    family: Literal["tool", "remediation"],
    workspace_text: str | None,
) -> str:
    """The policy set a Run evaluates: the built-in text of ``tiers`` plus the workspace text.

    The workspace text is appended, never substituted, so it can only add
    permits and forbids; a built-in forbid always stays in force. Runtime,
    simulation and the admin view all compose through this one function.
    """
    builtin = builtin_policy_text(tiers=tiers, family=family)
    if workspace_text is None:
        return builtin
    return builtin.rstrip("\n") + "\n" + workspace_text


_ID = re.compile(r'@id\("([^"]+)"\)')
# Every built-in ``@id``; workspace revisions may not reuse them.
BUILTIN_POLICY_IDS: frozenset[str] = frozenset(
    _ID.findall(BASELINE_POLICY_TEXT + REMEDIATION_BASELINE_POLICY_TEXT + TEMPLATE_POLICY_TEXT)
)


__all__ = [
    "BASELINE_POLICY_TEXT",
    "BUILTIN_POLICY_IDS",
    "REMEDIATION_BASELINE_POLICY_TEXT",
    "TEMPLATE_POLICY_TEXT",
    "baseline_request",
    "builtin_policy_text",
    "effective_policy_text",
]
