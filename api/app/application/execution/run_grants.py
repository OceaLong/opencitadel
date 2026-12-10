"""Issue a Run's principal and delegated grant inside its admission transaction.

The grant is derived from what the requester can reach at admission and never
from caller-supplied input:

* tools / integrations: the requester's Skill (read in the requester's scope)
  -- its allow-list and MCP / A2A server refs; an invisible or disabled Skill
  grants none. Without a Skill the grant is ``*``: the requester's own
  authority, which every send re-checks. The other bound skills (P3-11) only
  narrow once loaded. A restricted allow-list (the primary skill's, or a
  delegation's) never removes the kernel tools (plan, context paging,
  tool_search, skill_load): they drive the Run, not external capability.
* kb_versions: the knowledge-base versions the Run is bound to.
* budget: the Run's frozen policy limits (Agent / Ask families).

A delegated child Run (``delegated=True``) inherits its parent's requester and
team, has depth ``parent + 1`` (bounded by the frozen delegation policy) and a
grant narrowed to the parent's grant; a revoked, expired or missing parent
grant refuses the child.
"""

import hashlib
from datetime import datetime, timedelta
from uuid import UUID

from app.application.execution.loaded_skills import NARROWING_EXEMPT_TOOLS
from app.application.ports.run_principals import RunPrincipalStore
from app.domain.execution.principal import (
    ANY,
    UNPINNED_DEFINITION,
    DelegatedGrant,
    RunPrincipal,
    grant_id_for,
    narrow_scope,
)
from app.domain.execution.run import RunFamily
from app.domain.execution.serialization import canonical_json_bytes
from app.domain.models.scope import OwnerScope
from app.domain.runtime_policy.snapshot import RunPolicySnapshot
from app.domain.services.tools.tool_names import expand_tool_patterns

DEFAULT_GRANT_TTL = timedelta(days=30)


def _pin_digest(pin) -> str:
    if pin is None:
        return UNPINNED_DEFINITION
    return "sha256:" + hashlib.sha256(canonical_json_bytes(pin.model_dump(mode="json"))).hexdigest()


async def _skill_scope(
    work, scope: OwnerScope, skill_id, *, loadable: bool = False
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    del loadable  # skill_load is exempt like every kernel tool (below)
    if not skill_id:
        return (ANY,), (ANY,)
    skills = getattr(work, "skill", None)
    skill = await skills.get_by_id(str(skill_id), scope) if skills is not None else None
    if skill is None or not skill.enabled:
        return (), ()
    tools = (
        (ANY,)
        if skill.allowed_tools is None
        else tuple(expand_tool_patterns(list(skill.allowed_tools)) or ())
    )
    if ANY not in tools:
        # Kernel tools (plan, context paging, tool_search, skill_load) are
        # exempt from a restricted allow-list: they never widen capability.
        tools = (*tools, *(name for name in sorted(NARROWING_EXEMPT_TOOLS) if name not in tools))
    integrations = (
        *(f"mcp:{ref}" for ref in skill.mcp_server_refs or ()),
        *(f"a2a:{ref}" for ref in skill.a2a_server_refs or ()),
    )
    return tools, integrations


def _kb_versions(family: RunFamily, private_input: dict, workflow: dict) -> tuple[str, ...]:
    versions = [
        f"{binding['resource_id']}@{binding['version_id']}"
        for binding in private_input.get("resource_bindings") or ()
        if isinstance(binding, dict)
        and binding.get("resource_kind") == "knowledge_base"
        and binding.get("resource_id")
        and binding.get("version_id")
    ]
    if family == RunFamily.KB_INGEST and workflow.get("resource_id") and workflow.get("version_id"):
        versions.append(f"{workflow['resource_id']}@{workflow['version_id']}")
    return tuple(versions)


def _budget(snapshot: RunPolicySnapshot) -> dict[str, int]:
    agent = getattr(snapshot.family_policy, "agent", None)
    if agent is None:
        return {}
    return {"run_tokens": agent.run_token_cap, "max_iterations": agent.max_iterations}


def _max_depth(snapshot: RunPolicySnapshot) -> int:
    agent = getattr(snapshot.family_policy, "agent", None)
    return agent.delegation.max_depth if agent is not None else 1


async def issue_run_grant(
    store: RunPrincipalStore,
    *,
    work,
    run_id: UUID,
    family: RunFamily,
    owner_scope: OwnerScope,
    purpose: str,
    pin,
    private_input: dict,
    workflow: dict,
    policy_snapshot: RunPolicySnapshot,
    parent_run_id: UUID | None,
    delegated: bool,
    now: datetime,
    ttl: timedelta = DEFAULT_GRANT_TTL,
) -> tuple[RunPrincipal, DelegatedGrant]:
    requester, team_id, depth, parent_grant = owner_scope.user_id, owner_scope.team_id, 0, None
    if delegated:
        if parent_run_id is None:
            raise ValueError("delegated admission requires a parent Run")
        status = await store.grant_status(parent_run_id, lock=True)
        parent = await store.principal_for(parent_run_id)
        if status is None or parent is None:
            raise PermissionError("PARENT_GRANT_REQUIRED")
        parent_grant, revoked = status
        if revoked or parent_grant.expires_at <= now:
            raise PermissionError("PARENT_GRANT_REVOKED")
        if parent.team_id != owner_scope.team_id:
            raise PermissionError("PARENT_SCOPE_MISMATCH")
        requester, team_id, depth = parent.requester_user_id, parent.team_id, parent.depth + 1
        if depth > _max_depth(policy_snapshot):
            raise PermissionError("DELEGATION_DEPTH_EXCEEDED")
    tools, integrations = await _skill_scope(
        work,
        owner_scope,
        private_input.get("skill_id"),
        loadable=bool(private_input.get("skill_bindings")),
    )
    grant = DelegatedGrant(
        grant_id=grant_id_for(run_id),
        run_id=run_id,
        tools=tools,
        kb_versions=_kb_versions(family, private_input, workflow),
        integrations=integrations,
        budget=_budget(policy_snapshot),
        expires_at=now + ttl,
        issuer=requester,
        epoch=1,
    )
    if delegated:
        # P3-07: the delegate call's tool allow-list (parent catalog ∩ requested,
        # exact names) narrows the child's grant before the parent bound.
        allowlist = workflow.get("tool_allowlist")
        if isinstance(allowlist, list) and all(isinstance(name, str) for name in allowlist):
            # Kernel tools are exempt from the delegation allow-list too.
            names = (*allowlist, *sorted(NARROWING_EXEMPT_TOOLS - set(allowlist)))
            grant = grant.model_copy(update={"tools": narrow_scope(names, grant.tools)})
        # P3-07: the child's frozen token cap (its fraction of the parent's
        # remaining tokens) and rounds bound its grant budget, then the parent's.
        budget = dict(grant.budget)
        for key, field in (("run_tokens", "run_token_cap"), ("max_iterations", "max_rounds")):
            value = workflow.get(field)
            if key in budget and type(value) is int and value >= 0:
                budget[key] = min(budget[key], value)
        grant = grant.model_copy(update={"budget": budget})
    if parent_grant is not None:
        grant = grant.narrowed_to(parent_grant)
    principal = RunPrincipal(
        run_id=run_id,
        requester_user_id=requester,
        team_id=team_id,
        purpose=purpose,
        definition_pin_digest=_pin_digest(pin),
        depth=depth,
    )
    await store.create(principal, grant)
    return principal, grant


__all__ = ["DEFAULT_GRANT_TTL", "issue_run_grant"]
