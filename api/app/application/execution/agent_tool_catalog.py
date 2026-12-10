"""Production tool catalog rebuilt per Activity from immutable Run input.

The assembly is spec-table driven (D10): ``_TOOL_ASSEMBLY`` pairs each domain
``ToolSpec`` with its application-layer builder. Adding a tool pack means one
spec entry plus one builder — no imperative branching inside ``_build``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime

from pydantic_core import to_jsonable_python

from app.application.evaluation.contract_capture import ContractCapture
from app.application.execution import activity_types
from app.application.execution.code_callbacks import CatalogCallbackTools, CodeCallbackBridge
from app.application.execution.context_read_tool import ContextReadTool
from app.application.execution.invocation_contracts import (
    contract_integrations,
    verify_authority,
)
from app.application.execution.loaded_skills import (
    NARROWING_EXEMPT_TOOLS,
    LoadedSkill,
    loaded_skills,
)
from app.application.execution.policy_evaluation import (
    BUILTIN_ONLY_POLICY_EVALUATION,
    KILL_SWITCH,
    SafetyAssessment,
    contract_integration_ids,
    policy_drifted,
)
from app.application.execution.tool_catalog import (
    CatalogSnapshot,
    ToolDefinition,
    policy_definition_fields,
)
from app.application.execution.tool_exposure import (
    expose_snapshot,
    not_exposed_message,
    plan_gate_active,
    records_exposure,
    search_tools,
)
from app.application.ports.inference_dispatch import close_inference_adapters
from app.application.ports.mcp_ports import (
    MCP_TASK_RECEIPT,
    McpNegotiation,
    current_mcp_invocation,
)
from app.application.ports.run_principals import RunGrantGuard
from app.application.services.artifact_service import ArtifactService
from app.application.services.credential_proxy import record_credential_leak_blocked
from app.application.services.inference_model_service import InferenceModelService
from app.application.services.integration_server_service import (
    A2AIntegrationService,
    MCPServerService,
)
from app.application.services.memory_service import MemoryService
from app.application.services.runtime_policy_reader import OperationsPolicyReader
from app.domain.evaluation.configuration import digest as _authority_digest
from app.domain.evaluation.errors import ReplayMismatch
from app.domain.evaluation.recording import validate_typed
from app.domain.execution.activity import ActivityContext
from app.domain.execution.commands import JsonValue
from app.domain.execution.context_resources import (
    ContextKnowledgeVersion,
    ContextResourceEvidence,
    skill_catalog,
    skill_catalog_entry,
)
from app.domain.execution.preview import PreviewBody, PreviewUnavailable
from app.domain.execution.principal import grant_permits
from app.domain.execution.run_plan import RunPlanStore
from app.domain.execution.tool_contract import ToolContractChanged, ToolPreparationFailed
from app.domain.external.connection_pool import (
    A2AConnectionPoolPort,
    MCPConnectionPoolPort,
)
from app.domain.external.file_storage import FileStorage
from app.domain.external.image_generation import ImageGenerator
from app.domain.external.llm import LLM
from app.domain.external.sandbox import Sandbox, SandboxFactoryPort
from app.domain.external.sandbox_fault import SandboxFault
from app.domain.external.search import SearchEngine
from app.domain.models.artifact_provenance import ArtifactProducer
from app.domain.models.inference import ResolvedInferenceModel
from app.domain.models.resource_bindings import ResourceKind
from app.domain.models.scope import OwnerScope
from app.domain.models.session_mode import SessionMode
from app.domain.models.skill import Skill
from app.domain.models.tool_policy import ExposureTier, ToolEffect
from app.domain.repositories.execution_usage_repository import AuthorityUnavailable
from app.domain.repositories.uow import IUnitOfWork
from app.domain.runtime_policy import (
    RuntimePolicyIntegrityError,
    RuntimePolicyStaleError,
    RuntimePolicyUnavailableError,
)
from app.domain.services.policy.model import RiskTier
from app.domain.services.skills.skill_loader import render_active
from app.domain.services.skills.skill_resources import deliver_skill_resources
from app.domain.services.tools.a2a import A2ATool
from app.domain.services.tools.artifact import ArtifactTool
from app.domain.services.tools.ask_user import AskUserTool
from app.domain.services.tools.base import BaseTool, PolicyBoundTool
from app.domain.services.tools.browser import BrowserTool
from app.domain.services.tools.capability_policy import (
    CapabilityPolicy,
    effective_exposure_tier,
)
from app.domain.services.tools.code_execute_tool import (
    CODE_EXECUTE_TOOL_NAME,
    CodeExecuteTool,
    script_timeout_cap,
)
from app.domain.services.tools.credential_patterns import (
    credential_kinds,
    scan_for_credentials,
)
from app.domain.services.tools.delegate_tool import DELEGATE_TOOL_NAME, DelegateTool
from app.domain.services.tools.errors import ToolInvocationError
from app.domain.services.tools.file import FileTool
from app.domain.services.tools.image_generation import ImageGenerationTool
from app.domain.services.tools.knowledge_base_tools import KnowledgeBaseTool
from app.domain.services.tools.mcp import MCPTool
from app.domain.services.tools.memory import MemoryTool
from app.domain.services.tools.plan_tool import PLAN_CALL_INPUT, PLAN_PACK, PLAN_WRITE, PlanTool
from app.domain.services.tools.search import SearchTool
from app.domain.services.tools.shell import ShellTool
from app.domain.services.tools.skill_load_tool import LoadableSkill, SkillLoadTool
from app.domain.services.tools.tool_names import is_tool_allowed
from app.domain.services.tools.tool_registry import ToolRegistry
from app.domain.services.tools.tool_search_tool import ToolSearchTool
from app.domain.services.tools.tool_specs import AGENT_ONLY, ALL_MODES, ToolSpec
from app.domain.services.tools.vision import VisionTool
from app.domain.services.tools.vision_grounding import VisionGroundingTool
from app.domain.vector_port import EmbeddingPort

logger = logging.getLogger(__name__)
DELEGATION_AUTO_APPROVE_ID = "operations.delegation.auto_approve_read_only"


def _trusted(pack: BaseTool) -> BaseTool:
    """The trusted tool behind its per-run capability-policy wrapper."""
    return pack._wrapped if isinstance(pack, PolicyBoundTool) else pack


def _kernel_state(pack: BaseTool, name: str, result) -> dict[str, JsonValue] | None:
    """Kernel state a built-in pack declares for one result (e.g. tool_search hits)."""
    declare = getattr(_trusted(pack), "kernel_state", None)
    return declare(name, result) if callable(declare) else None


def _exposed(snapshot: CatalogSnapshot, context: ActivityContext) -> CatalogSnapshot:
    """Filter the snapshot to this round's exposure plan (P3-06).

    Only Runs whose pinned planner records exposure tier the catalog.
    """
    agent = context.run.policy_snapshot.family_policy.agent
    return expose_snapshot(
        snapshot,
        exposed_hits=context.run.exposed_deferred_tools,
        budget_tokens=agent.tool_schema_budget_tokens,
        threshold=agent.tool_search_threshold,
        tiered=records_exposure(context.run),
    )


def _mcp_task_marker(pack: BaseTool, name: str, result) -> dict[str, str] | None:
    """The journal receipt of an MCP Task the call left running (trusted MCP pack only)."""
    declare = getattr(_trusted(pack), "pending_task", None)
    receipt = declare(name, result) if callable(declare) else None
    return receipt if isinstance(receipt, dict) else None


def _mcp_negotiation(packs: Sequence[BaseTool]) -> dict[str, McpNegotiation]:
    """Every MCP server session's negotiation the catalog's MCP packs were built on."""
    negotiated: dict[str, McpNegotiation] = {}
    for pack in packs:
        if not isinstance(_trusted(pack), MCPTool):
            continue
        for server, value in _trusted(pack).negotiation.items():
            if isinstance(value, McpNegotiation):
                negotiated[str(server)] = value
    return negotiated


def _withheld_deferred(pack: BaseTool, name: str, context: ActivityContext) -> bool:
    """A deferred tool the Run has not exposed yet (only exposure-recording Runs)."""
    if not records_exposure(context.run) or name in context.run.exposed_deferred_tools:
        return False
    descriptor = pack.get_tool_descriptor(name)
    tier = effective_exposure_tier(name, tool_pack=descriptor.tool_pack, policy=descriptor.policy)
    return tier == ExposureTier.DEFERRED


def _is_knowledge_base_tool(pack: BaseTool) -> bool:
    """Check the trusted tool behind its per-run capability-policy wrapper."""
    return isinstance(pack, KnowledgeBaseTool) or (
        isinstance(pack, PolicyBoundTool) and isinstance(pack._wrapped, KnowledgeBaseTool)
    )


def _knowledge_base_targets(pack: BaseTool) -> tuple[str, ...]:
    """The ``kb@version`` a knowledge-base tool reads (P4-05 grant check)."""
    if not _is_knowledge_base_tool(pack):
        return ()
    tool = pack._wrapped if isinstance(pack, PolicyBoundTool) else pack
    return (f"{tool._kb_id}@{tool._version_id}",)


@dataclass
class _AssemblySite:
    """Per-build dependency bundle consumed by the spec builders."""

    payload: dict[str, JsonValue]
    context: ActivityContext
    mode: SessionMode
    scope: OwnerScope
    skill: Skill | None
    session_id: str
    bindings: list[dict[str, str]]
    sandbox: Sandbox
    browser: object
    model: ResolvedInferenceModel | None
    vision_llm: LLM | None
    rerank_llm: LLM | None
    # Packs assembled so far (in table order); tool_search reads it lazily.
    packs: list[BaseTool] = field(default_factory=list)
    # P3-11: the Run's listed (loadable) skills available now.
    loadable: tuple[Skill, ...] = ()
    # P3-11: skills earlier rounds loaded (planner-carried).
    loaded: tuple[LoadedSkill, ...] = ()


_Builder = Callable[["AgentToolCatalog", _AssemblySite], Awaitable[Sequence[BaseTool]]]


@dataclass(frozen=True)
class _ToolAssembly:
    spec: ToolSpec
    build: _Builder


@dataclass
class _BuiltCatalog:
    packs: list[BaseTool]
    # (kind, pack, retrieval tool name) triples selected by ToolSpec.retrieval_tool.
    retrieval: list[tuple[str, BaseTool, str]] = field(default_factory=list)
    fingerprint: str = ""
    clients: list = field(default_factory=list)


async def _assemble_mcp(catalog: AgentToolCatalog, site: _AssemblySite) -> Sequence[BaseTool]:
    mcp = MCPTool(catalog._mcp_pool)
    await mcp.initialize(
        await catalog._mcp_servers.resolve_mcp_runtime(
            site.scope,
            server_refs=(tuple(site.skill.mcp_server_refs) if site.skill else None),
        ),
        policy=site.context.run.policy_snapshot.common.activity,
    )
    return [mcp]


async def _assemble_a2a(catalog: AgentToolCatalog, site: _AssemblySite) -> Sequence[BaseTool]:
    a2a = A2ATool(catalog._a2a_pool)
    await a2a.initialize(
        await catalog._a2a_servers.resolve_a2a_runtime(
            site.scope,
            server_refs=(tuple(site.skill.a2a_server_refs) if site.skill else None),
        ),
        policy=site.context.run.policy_snapshot.common.activity,
    )
    return [a2a]


async def _assemble_search(catalog: AgentToolCatalog, site: _AssemblySite) -> Sequence[BaseTool]:
    # SEARCH_PROVIDER=none 时不注册搜索工具：显式缺席优于静默空结果。
    if catalog._search_engine is None:
        return []
    return [SearchTool(search_engine=catalog._search_engine)]


async def _assemble_file(catalog: AgentToolCatalog, site: _AssemblySite) -> Sequence[BaseTool]:
    return [FileTool(sandbox=site.sandbox)]


async def _assemble_shell(catalog: AgentToolCatalog, site: _AssemblySite) -> Sequence[BaseTool]:
    return [ShellTool(sandbox=site.sandbox)]


async def _assemble_browser(catalog: AgentToolCatalog, site: _AssemblySite) -> Sequence[BaseTool]:
    return [BrowserTool(browser=site.browser)]


async def _assemble_image_generation(
    catalog: AgentToolCatalog,
    site: _AssemblySite,
) -> Sequence[BaseTool]:
    assert site.model is not None
    return [
        ImageGenerationTool(
            inference_model=site.model,
            image_generator=catalog._image_generator,
            file_storage=catalog._file_storage,
            owner_user_id=site.context.owner_user_id,
            team_id=site.context.team_id,
        )
    ]


async def _assemble_vision(catalog: AgentToolCatalog, site: _AssemblySite) -> Sequence[BaseTool]:
    if site.vision_llm is None:
        return []
    return [
        VisionTool(sandbox=site.sandbox, llm=site.vision_llm),
        VisionGroundingTool(sandbox=site.sandbox, llm=site.vision_llm),
    ]


async def _assemble_ask_user(catalog: AgentToolCatalog, site: _AssemblySite) -> Sequence[BaseTool]:
    del catalog, site
    return [AskUserTool()]


async def _assemble_memory(catalog: AgentToolCatalog, site: _AssemblySite) -> Sequence[BaseTool]:
    return [catalog._memory_tool(session_id=site.session_id, context=site.context)]


async def _assemble_artifact(catalog: AgentToolCatalog, site: _AssemblySite) -> Sequence[BaseTool]:
    return [
        catalog._artifact_tool(
            session_id=site.session_id, sandbox=site.sandbox, context=site.context
        )
    ]


async def _assemble_knowledge_base(
    catalog: AgentToolCatalog,
    site: _AssemblySite,
) -> Sequence[BaseTool]:
    family_policy = site.context.run.policy_snapshot.family_policy
    packs: list[BaseTool] = []
    for binding in site.bindings:
        if binding["resource_kind"] != ResourceKind.KNOWLEDGE_BASE.value:
            continue
        packs.append(
            KnowledgeBaseTool(
                uow_factory=catalog._uow_factory,
                kb_id=str(binding["resource_id"]),
                version_id=str(binding["version_id"]),
                policy=family_policy.knowledge_retrieval,
                llm=site.rerank_llm,
                embeddings=catalog._embeddings,
                owner_scope=site.scope,
            )
        )
    return packs


async def _assemble_context(catalog, site):
    definition = site.context.run.definition_manifest
    if definition is None or not any(
        item.activity_type == activity_types.CONTEXT_PREPARE for item in definition.handlers
    ):
        return []
    reader = getattr(catalog, "_context_sources", None)
    if reader is None:
        raise ValueError("CONTEXT_SOURCE_READER_UNAVAILABLE")
    return [ContextReadTool(lambda **args: reader.read_for_activity(site.context, **args))]


async def _assemble_tool_search(
    catalog: AgentToolCatalog, site: _AssemblySite
) -> Sequence[BaseTool]:
    """``tool_search`` over this build's other packs (their deferred tools, P3-06).

    While the plan gate is on (P3-08) it finds read-only tools only, so a gated
    round never records a hit for a tool that round could not call.
    """
    del catalog
    context = getattr(site, "context", None)
    gated = context is not None and plan_gate_active(context.run, site.payload)

    def search(query: str, limit: int) -> list[dict]:
        candidates = [
            (pack, descriptor)
            for pack in site.packs
            if not isinstance(_trusted(pack), ToolSearchTool)
            for descriptor in pack.get_tool_descriptors()
        ]
        # Without plan_write in the roster the gate is off (plan_required_snapshot).
        read_only = gated and any(
            descriptor.name == PLAN_WRITE and getattr(_trusted(pack), "name", None) == PLAN_PACK
            for pack, descriptor in candidates
        )
        descriptors = [
            descriptor
            for _pack, descriptor in candidates
            if not read_only or descriptor.policy.effect == ToolEffect.READ_ONLY
        ]
        schemas = {descriptor.name: descriptor.schema for descriptor in descriptors}
        return [schemas[name] for name in search_tools(descriptors, query, limit=limit)]

    return [ToolSearchTool(search)]


def _delegation(payload: dict[str, JsonValue]) -> dict[str, JsonValue] | None:
    """The trusted ``_delegation`` block admission wrote into a child Run's input."""
    value = payload.get("_delegation")
    return value if isinstance(value, dict) else None


async def _assemble_delegate(catalog: AgentToolCatalog, site: _AssemblySite) -> Sequence[BaseTool]:
    """``agent_delegate`` (P3-07): only for pins whose planner routes ``child_run.start``.

    A child at ``max_depth`` is never offered the tool (the child-Run
    activity also refuses a too-deep delegation).
    """
    del catalog
    return [DelegateTool()] if _delegate_offered(site.payload, site.context) else []


def _delegate_offered(payload: dict[str, JsonValue], context: ActivityContext) -> bool:
    """Whether this Run's pin, family and delegation depth offer ``agent_delegate``."""
    definition = getattr(context.run, "definition_manifest", None)
    if definition is None:
        return False
    policy = context.run.policy_snapshot.family_policy
    if policy.kind != "agent" or not any(
        item.activity_type == activity_types.CHILD_RUN_START for item in definition.handlers
    ):
        return False
    delegation = _delegation(payload) or {}
    depth = delegation.get("depth", 0)
    return isinstance(depth, int) and depth < policy.agent.delegation.max_depth


def _isolated_delegate_offered(payload: dict[str, JsonValue], context: ActivityContext) -> bool:
    """``agent_delegate`` in an isolated evaluation catalog (decision 13).

    The same pin/depth rule as the live catalog; a delegated child keeps it only
    when its delegation allow-list names it (its other tools are narrowed by its
    own environment binding).
    """
    if not _delegate_offered(payload, context):
        return False
    delegation = _delegation(payload)
    if delegation is None:
        return True
    allowed = delegation.get("tool_allowlist")
    return isinstance(allowed, list) and DELEGATE_TOOL_NAME in allowed


async def _assemble_plan(catalog: AgentToolCatalog, site: _AssemblySite) -> Sequence[BaseTool]:
    """``plan_write`` / ``plan_update`` (P3-08): only for pins whose planner records plans.

    The v3 planner (Agent v3/v4, the same pins that record exposure) turns a
    plan call's kernel state into ``RecordPlanVersion``; other pins never
    see the tools. A catalog without a plan store (unit harness) has none.
    """
    store = getattr(catalog, "_run_plans", None)
    if store is None or not records_exposure(site.context.run):
        return []
    # tool.call fills PLAN_CALL_INPUT (round, expected base) for plan calls; a
    # build without it (model.call, previews) lists the tools but never
    # produces a version: invoking fails closed.
    return [
        PlanTool(
            store=store,
            scope=site.context.run.owner_scope,
            run_id=site.context.run.run_id,
            committed=getattr(site.context.run, "plan_head", None),
            call_input=site.payload.get(PLAN_CALL_INPUT),
            activity_id=site.context.activity_id,
        )
    ]


async def _assemble_skill_load(
    catalog: AgentToolCatalog, site: _AssemblySite
) -> Sequence[BaseTool]:
    """``skill_load`` (P3-11): only for Runs with listed skills on loading pins.

    The listed skills are the Run input's frozen catalog (admission keeps it
    only for Agent v3/v4 prepared-context pins); each load reads the skill's
    current version, visible and enabled in the Run's scope.
    """
    del catalog
    if not records_exposure(site.context.run) or not site.loadable:
        return []
    current = {skill.id: skill for skill in site.loadable}
    entries = tuple(
        LoadableSkill(skill_id=entry.skill_id, name=entry.name)
        for entry in skill_catalog(site.payload)
    )

    async def lookup(skill_id: str) -> Skill | None:
        return current.get(skill_id)

    # P3-11: the primary and every loaded skill share one instruction budget.
    loaded = {item.skill_id for item in site.loaded}
    used = (len(render_active(site.skill)) if site.skill is not None else 0) + sum(
        len(render_active(current[skill_id])) for skill_id in loaded if skill_id in current
    )
    return [SkillLoadTool(entries, lookup, budget_used=used, already_loaded=frozenset(loaded))]


async def _code_callback_contracts(catalog: AgentToolCatalog, site: _AssemblySite):
    """Current contracts of the tools a script may call back (P3-09).

    Candidates are this build's read-only tools the Run can see now. That
    excludes withheld deferred tools, remote packs (never native_safe),
    ``tool_search`` (its hits are kernel state) and ``code_execute`` itself.
    Tools outside the Run's delegated grant (P4-05) are not callable from code
    either, so a grant miss reads as TOOL_NOT_CALLABLE_FROM_CODE, not as a
    revoked authority. The bridge keeps only the native_safe ones.
    """
    packs: list[BaseTool] = []
    names: list[str] = []
    owners: dict[str, BaseTool] = {}
    for pack in site.packs:
        trusted = _trusted(pack)
        if pack.name in {"mcp", "a2a"} or isinstance(
            trusted, (CodeExecuteTool, ToolSearchTool, SkillLoadTool)
        ):
            continue
        selected = [
            descriptor.name
            for descriptor in pack.get_tool_descriptors()
            if descriptor.policy.effect == ToolEffect.READ_ONLY
            and not _withheld_deferred(pack, descriptor.name, site.context)
        ]
        if selected:
            packs.append(pack)
            names.extend(selected)
            owners.update(dict.fromkeys(selected, pack))
    if not names:
        return {}
    capture = getattr(catalog, "_contract_capture", None) or ContractCapture(catalog._uow_factory)
    contracts = await capture.describe(site.context, _BuiltCatalog(packs=packs), names=tuple(names))
    async with catalog._uow_factory() as uow:
        authority = await uow.execution_usage.invocation_authority(
            site.context.run.owner_scope, site.context.run.run_id
        )
    grant = authority.get("grant")
    return {
        contract.name: contract
        for contract in contracts
        if contract.name in owners
        and grant_permits(
            grant,
            tool_name=contract.name,
            integrations=contract_integrations(contract),
            kb_versions=_knowledge_base_targets(owners[contract.name]),
        )
    }


async def _code_authority_lost(catalog: AgentToolCatalog, site: _AssemblySite, invocation):
    """``(failure_kind, message)`` once the Run's authority for code_execute ended.

    Checked periodically while a script runs (with or without callbacks):
    the live kill switch, the frozen scope/epoch, the grant for code_execute
    and the database's grant guard. An unreadable source is skipped (the
    next callback's own preflight fails closed).
    """
    context = site.context
    try:
        await catalog._verify_kill_switch(context, CODE_EXECUTE_TOOL_NAME, None)
        async with catalog._uow_factory() as uow:
            authority = await uow.execution_usage.invocation_authority(
                context.run.owner_scope, context.run.run_id
            )
        if (
            _authority_digest(authority["scope"]) != invocation.scope_digest
            or authority["authorization_epoch"] != invocation.authorization_epoch
            or not grant_permits(authority.get("grant"), tool_name=CODE_EXECUTE_TOOL_NAME)
        ):
            return ("TOOL_AUTHORIZATION_CHANGED", "run authorization changed")
        guard = getattr(catalog, "_run_grants", None)
        if guard is not None:
            async with guard.hold(context.run.run_id):
                pass
    except ToolContractChanged as error:
        if error.reason == "kill_switch":
            return ("KILL_SWITCH", "kill switch turned on")
        if error.reason == "policy_unavailable":
            return ("POLICY_UNAVAILABLE", "operations policy unavailable")
        return ("TOOL_AUTHORIZATION_CHANGED", "run authorization changed")
    except PermissionError:
        return ("TOOL_AUTHORIZATION_CHANGED", "run authorization changed")
    except (OSError, RuntimeError):
        logger.warning("code_execute authority check unavailable", exc_info=True)
    return None


async def _assemble_code_execute(
    catalog: AgentToolCatalog, site: _AssemblySite
) -> Sequence[BaseTool]:
    """``code_execute`` (P3-09): only for Agent pins that record exposure (v3/v4).

    Each send gets its own callback bridge. Callbacks run through this
    catalog's ``invoke`` under the Run's frozen policy, so a callback passes
    the same send-time gates as a direct call.
    """
    policy = site.context.run.policy_snapshot.family_policy
    if policy.kind != "agent" or not records_exposure(site.context.run):
        return []
    agent = policy.agent
    # The script must end inside its tool.call Activity (P3-09).
    max_timeout_s = script_timeout_cap(
        site.context.run.policy_snapshot.common.activity.tool_timeout_seconds
    )
    if max_timeout_s < 1:
        return []

    # Callback results never reach the model: their citations are not
    # recorded on the code_execute Activity (sub_invocations carry the digests).
    callback_context = site.context.model_copy(update={"record_citations": None})

    def bridge(invocation) -> CodeCallbackBridge:
        async def invoke(**call):
            return await catalog.invoke(site.payload, callback_context, **call)

        async def authority():
            return await _code_authority_lost(catalog, site, invocation)

        tools = CatalogCallbackTools(
            parent=invocation,
            contracts=lambda: _code_callback_contracts(catalog, site),
            evaluate=catalog._policy_evaluator(site.context),
            invoke=invoke,
            authority=authority,
        )
        return CodeCallbackBridge(
            tools,
            sandbox=site.sandbox,
            code_invocation_id=invocation.invocation_id,
            parallel_limit=agent.parallel_tool_calls,
            callbacks_max=agent.code_tool_callbacks_max,
        )

    return [CodeExecuteTool(site.sandbox, bridge, max_timeout_s=max_timeout_s)]


_TOOL_ASSEMBLY: tuple[_ToolAssembly, ...] = (
    _ToolAssembly(ToolSpec("context", modes=AGENT_ONLY), _assemble_context),
    _ToolAssembly(ToolSpec("mcp", modes=ALL_MODES), _assemble_mcp),
    _ToolAssembly(ToolSpec("a2a", modes=ALL_MODES), _assemble_a2a),
    _ToolAssembly(ToolSpec("search", modes=AGENT_ONLY), _assemble_search),
    _ToolAssembly(ToolSpec("file", modes=AGENT_ONLY), _assemble_file),
    _ToolAssembly(ToolSpec("shell", modes=AGENT_ONLY), _assemble_shell),
    _ToolAssembly(ToolSpec("browser", modes=AGENT_ONLY), _assemble_browser),
    _ToolAssembly(
        ToolSpec("image_generation", modes=AGENT_ONLY),
        _assemble_image_generation,
    ),
    _ToolAssembly(ToolSpec("vision", modes=AGENT_ONLY), _assemble_vision),
    _ToolAssembly(ToolSpec("memory", modes=AGENT_ONLY), _assemble_memory),
    # 澄清选项卡片：模型需求不清时经审批等待机制向用户发起选择（AGENT 专属，
    # ASK 模式只读问答不暂停）。
    _ToolAssembly(ToolSpec("ask_user", modes=AGENT_ONLY), _assemble_ask_user),
    _ToolAssembly(ToolSpec("artifact", modes=AGENT_ONLY), _assemble_artifact),
    _ToolAssembly(
        ToolSpec("knowledge_base", modes=ALL_MODES, retrieval_tool="kb_search"),
        _assemble_knowledge_base,
    ),
    # Last: appending keeps every earlier tool's catalog order unchanged.
    _ToolAssembly(ToolSpec("tool_search", modes=AGENT_ONLY), _assemble_tool_search),
    _ToolAssembly(ToolSpec("delegate", modes=AGENT_ONLY), _assemble_delegate),
    _ToolAssembly(ToolSpec("plan", modes=AGENT_ONLY), _assemble_plan),
    _ToolAssembly(ToolSpec("code_execute", modes=AGENT_ONLY), _assemble_code_execute),
    _ToolAssembly(ToolSpec("skill_load", modes=AGENT_ONLY), _assemble_skill_load),
)


def _credential_scopes(pack, name: str) -> tuple[dict[str, str], ...]:
    """The pack's credential scope names for ``name`` (only integration packs have any)."""
    scopes = getattr(pack, "credential_scopes", None)
    return tuple(scopes(name)) if callable(scopes) else ()


class AgentToolCatalog:
    """Single fail-closed source for model exposure and tool execution."""

    def __init__(
        self,
        *,
        uow_factory: Callable[[], IUnitOfWork],
        sandbox_factory: SandboxFactoryPort,
        search_engine: SearchEngine | None,
        mcp_connection_pool: MCPConnectionPoolPort,
        a2a_connection_pool: A2AConnectionPoolPort,
        mcp_servers: MCPServerService,
        a2a_servers: A2AIntegrationService,
        file_storage: FileStorage,
        models: InferenceModelService,
        image_generator: ImageGenerator,
        artifacts: ArtifactService,
        memories: MemoryService,
        replay=None,
        isolated=None,
        contract_capture=None,
        context_sources=None,
        embeddings: EmbeddingPort | None = None,
        llm_factory: Callable[..., LLM] | None = None,
        policy_evaluation=None,
        operations: OperationsPolicyReader | None = None,
        run_grants: RunGrantGuard | None = None,
        run_plans: RunPlanStore | None = None,
    ) -> None:
        # P3-08: content-addressed plan versions; None leaves plan tools out.
        self._run_plans = run_plans
        self._policy_evaluation = policy_evaluation
        # P4-05: the database checks the Run's grant in the send preflight and
        # holds it against revocation until the physical send returns. None
        # (unit harnesses) leaves the application-side checks alone.
        self._run_grants = run_grants
        # Live Operations Policy (delegation.auto_approve_read_only); None keeps
        # every delegation on the frozen Cedar verdict.
        self._operations = operations
        self._replay = replay
        self._isolated = isolated
        self._contract_capture = contract_capture
        self._context_sources = context_sources
        self._uow_factory = uow_factory
        self._sandbox_factory = sandbox_factory
        self._search_engine = search_engine
        self._mcp_pool = mcp_connection_pool
        self._a2a_pool = a2a_connection_pool
        self._mcp_servers = mcp_servers
        self._a2a_servers = a2a_servers
        self._file_storage = file_storage
        self._models = models
        self._image_generator = image_generator
        self._artifacts = artifacts
        self._memories = memories
        self._embeddings = embeddings
        self._llm_factory = llm_factory

    async def definitions(
        self,
        payload: dict[str, JsonValue],
        context: ActivityContext,
    ) -> CatalogSnapshot:
        # Replayed and isolated catalogs are returned as recorded/bound: the
        # exposure plan below applies to live catalogs only (P3-06).
        if getattr(self, "_replay", None) is not None and await self._replay.active(context):
            return await self._replay.definitions(context)
        isolated = getattr(self, "_isolated", None)
        if isolated is not None and await isolated.active(context):
            # Isolated evaluation Runs are governed by the same frozen policy.
            snapshot = await isolated.definitions(context)
            if _isolated_delegate_offered(payload, context):
                # Decision 13: the kernel delegate tool, bound to this environment
                # lease; its child is admitted only into the same environment.
                snapshot = snapshot.model_copy(
                    update={
                        "definitions": (
                            *snapshot.definitions,
                            await isolated.delegate_definition(context),
                        )
                    }
                )
            return snapshot.model_copy(update={"policy": self._policy_evaluator(context)})
        if getattr(context.run, "source_entity_type", None) == "evaluation_isolated_case":
            raise ValueError("environment_binding_missing")
        built = await self._build(payload, context)
        try:
            capture = getattr(self, "_contract_capture", None) or ContractCapture(self._uow_factory)
            contracts = await capture.describe(context, built)
            async with self._uow_factory() as uow:
                authority = await uow.execution_usage.invocation_authority(
                    context.run.owner_scope, context.run.run_id
                )
            by_name = {contract.name: contract for contract in contracts}
            if getattr(self, "_contract_capture", None) is not None:
                await self._contract_capture.capture(context, built, contracts=contracts)
            snapshot = CatalogSnapshot(
                definitions=tuple(
                    ToolDefinition(
                        name=descriptor.name,
                        tool_schema=descriptor.schema,
                        requires_approval=descriptor.policy.requires_approval(),
                        risk_summary=(f"{descriptor.policy.effect.value}: {descriptor.name}"),
                        approval_kind=descriptor.policy.approval_kind,
                        approval_prompt_param=descriptor.policy.approval_prompt_param,
                        approval_choices_param=descriptor.policy.approval_choices_param,
                        approval_feedback_param=descriptor.policy.approval_feedback_param,
                        **policy_definition_fields(descriptor.policy),
                        contract=by_name[descriptor.name],
                        credential_scopes=_credential_scopes(pack, descriptor.name),
                    )
                    for pack in built.packs
                    for descriptor in pack.get_tool_descriptors()
                ),
                fingerprint=built.fingerprint,
                authority=authority,
                policy=self._delegation_auto_approval(self._policy_evaluator(context), built.packs),
            )
            return _exposed(snapshot, context)
        finally:
            await _cleanup(built)

    def _policy_service(self):
        # Every AgentToolCatalog evaluates: without an injected service the
        # built-in tiers apply and a published workspace revision fails closed.
        service = getattr(self, "_policy_evaluation", None)
        return service if service is not None else BUILTIN_ONLY_POLICY_EVALUATION

    def _policy_evaluator(self, context: ActivityContext):
        service = self._policy_service()

        async def evaluate(subject, contract, arguments):
            return await service.evaluate_tool(
                subject=subject, contract=contract, arguments=arguments, context=context
            )

        return evaluate

    def _delegation_auto_approval(self, evaluate, packs: Sequence[BaseTool]):
        """Operations ``delegation.auto_approve_read_only`` over the first evaluation."""
        if getattr(self, "_operations", None) is None:
            return evaluate
        read_only = _read_only_names(packs)

        async def evaluate_with_delegation(subject, contract, arguments):
            decision = await evaluate(subject, contract, arguments)
            return await self._lower_delegation(decision, contract, arguments, read_only)

        return evaluate_with_delegation

    async def _lower_delegation(self, decision, contract, arguments, read_only):
        """A delegate call whose (explicit) ``tool_allowlist`` names only read-only
        tools of this catalog is released without approval when the live
        Operations Policy says so. Only a plain T1 approval is lowered: deny,
        T2 and safety-bumped verdicts stand, and an unreadable policy keeps the
        approval. Applied to both evaluations, so the send-time comparison sees
        the same lowering (or drifts when the flag was turned off since)."""
        operations = getattr(self, "_operations", None)
        names = arguments.get("tool_allowlist") if isinstance(arguments, dict) else None
        if (
            operations is None
            or contract.name != DELEGATE_TOOL_NAME
            or decision.outcome != "require_approval"
            or decision.tier != RiskTier.T1
            or decision.tier_bumped_by_safety
            or not isinstance(names, list)
            or not names
            or any(name not in read_only for name in names)
        ):
            return decision
        try:
            active = await operations.active_operations(require_fresh=True, now=datetime.now(UTC))
        except (
            RuntimePolicyUnavailableError,
            RuntimePolicyStaleError,
            RuntimePolicyIntegrityError,
            OSError,
        ):
            logger.warning("operations policy unavailable; delegation keeps its approval")
            return decision
        if not active.revision.policy.delegation.auto_approve_read_only:
            return decision
        return decision.model_copy(
            update={
                "outcome": "allow",
                "tier": RiskTier.T0,
                "reason": DELEGATION_AUTO_APPROVE_ID,
                "matched_policy_ids": (*decision.matched_policy_ids, DELEGATION_AUTO_APPROVE_ID),
            }
        )

    async def authorize_delegation(
        self,
        payload: dict[str, JsonValue],
        context: ActivityContext,
        *,
        name: str,
        arguments: dict[str, JsonValue],
        invocation,
        contract,
        policy_decision,
    ) -> None:
        """tool.call's send-time gate chain for an ``agent_delegate`` call, without a send.

        The child-Run activity admits the child only after this passes:
        frozen contract still current, ``verify_authority`` (scope, epoch and
        the Run grant for this tool), live kill switch, frozen-verdict drift,
        and the live Skill authorization -- in one locked transaction. Raises
        exactly what ``invoke`` raises (``ToolContractChanged`` and friends).
        """
        if getattr(self, "_replay", None) is not None and await self._replay.active(context):
            # Recorded evaluation Runs never start child Runs: replay serves the
            # recorded delegate result.
            raise ToolContractChanged("delegation_unsupported")
        isolated = getattr(self, "_isolated", None)
        if isolated is not None and await isolated.active(context):
            # Decision 13: an isolated evaluation subject delegates only into an
            # isolated child (the binder shares this environment lease); anything
            # else would admit a child that reaches real integrations.
            usage = payload.get("_execution_usage")
            if not isinstance(usage, dict) or usage.get("purpose") != "evaluation_subject":
                raise ToolContractChanged("delegation_unsupported")
            _refuse_credential_arguments(name, arguments)
            # Like isolated tool calls: the kill switch, not the frozen verdict.
            await self._verify_kill_switch(context, name, contract)
            await isolated.authorize_delegation(
                context, arguments=arguments, invocation=invocation, contract=contract
            )
            return
        if getattr(context.run, "source_entity_type", None) == "evaluation_isolated_case":
            raise ToolContractChanged("delegation_unsupported")

        async def gate(send, preflight):
            del send
            async with self._uow_factory() as uow:
                await preflight(uow)
                await uow.commit()
            return {"success": True}

        await self.invoke(
            payload,
            context,
            name=name,
            arguments=arguments,
            invocation=invocation,
            contract=contract,
            execute=gate,
            policy_decision=policy_decision,
        )

    async def _bind_run_grant(self, uow, context) -> None:
        """The send preflight's transaction carries the signed grant envelope."""
        guard = getattr(self, "_run_grants", None)
        if guard is None:
            return
        try:
            await guard.bind(uow, context.run.run_id)
        except PermissionError as error:
            raise ToolContractChanged("authorization_changed") from error

    async def _hold_run_grant(self, stack: AsyncExitStack, context) -> None:
        """Hold the Run's grant (shared lock, own connection) for the send."""
        guard = getattr(self, "_run_grants", None)
        if guard is None:
            return
        try:
            await stack.enter_async_context(guard.hold(context.run.run_id))
        except PermissionError as error:
            raise ToolContractChanged("authorization_changed") from error
        except (OSError, RuntimeError) as error:
            raise ToolPreparationFailed("run_grant_guard_unavailable") from error

    async def delegation_admission_guard(self, uow, *, context, invocation) -> None:
        """Re-check an ``agent_delegate`` gate inside the child's admission transaction.

        ``authorize_delegation`` ran in its own transaction; this repeats the
        Run's authority (scope, epoch, grant -- under the shared grant lock a
        revocation must wait for) and the live kill switch in the transaction
        that writes the child's CreateRun, so nothing that lands between the
        two admits the child. Raises what ``invoke`` raises.
        """
        isolated = getattr(self, "_isolated", None)
        if isolated is not None and await isolated.active(context):
            # Isolated parent: its environment authority (lease, generation, scope)
            # under lock in this transaction, then the live kill switch.
            await isolated.authorize_delegation(
                context, arguments=None, invocation=invocation, contract=None, uow=uow
            )
            await self._verify_kill_switch(context, invocation.tool_name, None)
            return
        try:
            authority = await uow.execution_usage.invocation_authority(
                context.run.owner_scope, context.run.run_id, lock=True
            )
        except PermissionError as error:
            raise ToolContractChanged("authorization_changed") from error
        if (
            _authority_digest(authority["scope"]) != invocation.scope_digest
            or authority["authorization_epoch"] != invocation.authorization_epoch
            or not grant_permits(authority.get("grant"), tool_name=invocation.tool_name)
        ):
            raise ToolContractChanged("authorization_changed")
        await self._verify_kill_switch(context, invocation.tool_name, None)

    async def _resume_authority_lost(self, context, name: str, invocation, contract) -> str | None:
        """Why a resumed MCP Task may no longer be polled (None: it may).

        The live kill switch (incl. the ancestor chain) and the Run's frozen
        scope / authorization epoch / grant, read without any lock. An
        unreadable authority defers the resume (``ToolPreparationFailed``).
        """
        try:
            await self._verify_kill_switch(context, name, contract)
            async with self._uow_factory() as uow:
                authority = await uow.execution_usage.invocation_authority(
                    context.run.owner_scope, context.run.run_id
                )
        except ToolContractChanged as error:
            return error.reason
        except PermissionError:
            return "authorization_changed"
        except (AuthorityUnavailable, OSError, TimeoutError, RuntimeError) as error:
            # Unreadable (storage fault): defer the resume, never a denial.
            raise ToolPreparationFailed("resume_authority_unavailable") from error
        if (
            _authority_digest(authority["scope"]) != invocation.scope_digest
            or authority["authorization_epoch"] != invocation.authorization_epoch
            or not grant_permits(authority.get("grant"), tool_name=name)
        ):
            return "authorization_changed"
        return None

    async def _verify_kill_switch(self, context, name: str, contract) -> None:
        """Live kill switch at send time: a hit or an unreadable switch never sends.

        Checked apart from the frozen-verdict comparison so a switch turned on
        after the call was frozen (or approved) reads as ``KILL_SWITCH``, not as
        ``POLICY_DRIFT``.
        """
        reason = await self._policy_service().kill_switch_reason(
            tool_name=name,
            integration_ids=contract_integration_ids(contract),
            run_id=context.run.run_id,
            # A killed ancestor stops its delegated descendants too (P3-07).
            ancestor_run_ids=getattr(context.run, "ancestor_run_ids", ()),
        )
        if reason is not None:
            raise ToolContractChanged(
                "kill_switch" if reason == KILL_SWITCH else "policy_unavailable"
            )

    async def _verify_policy(
        self, context, invocation, contract, arguments, recorded, packs=()
    ) -> None:
        """Second evaluation (send permission): must equal the frozen verdict."""
        service = self._policy_service()
        await self._verify_kill_switch(context, contract.name, contract)
        if recorded is None:
            # Only Runs admitted before policy evaluation existed (persisted
            # marker) keep the legacy requires_approval() gate; a governed Run
            # never sends an invocation without its frozen verdict.
            if context.run.policy_snapshot.common.policy_governed:
                raise ToolContractChanged("policy_drift")
            return
        # The suspicion (and safety raise) the call was frozen with (P4-07).
        safety = SafetyAssessment.recorded(recorded)
        current = await service.evaluate_tool(
            subject=invocation,
            contract=contract,
            arguments=arguments,
            context=context,
            kill_switch=False,
            **({"safety": safety} if safety is not None else {}),
        )
        current = await self._lower_delegation(
            current, contract, arguments, _read_only_names(packs)
        )
        if policy_drifted(recorded, current) or current.outcome == "deny":
            raise ToolContractChanged("policy_drift")

    async def capture_disabled(self, context: ActivityContext) -> None:
        if self._contract_capture is not None:
            await self._contract_capture.capture_disabled(context)

    async def invoke(
        self,
        payload: dict[str, JsonValue],
        context: ActivityContext,
        *,
        name: str,
        arguments: dict[str, JsonValue],
        expected_fingerprint: str | None = None,
        approval_feedback: str | None = None,
        invocation=None,
        contract=None,
        execute=None,
        policy_decision=None,
    ) -> dict[str, JsonValue]:
        # P4-06: credentials are injected by the kernel proxy at physical send,
        # never carried in arguments. A credential (or ``secret://`` reference)
        # in the arguments refuses the send before any catalog build or I/O.
        _refuse_credential_arguments(name, arguments)
        if getattr(self, "_replay", None) is not None and await self._replay.active(context):
            raise ReplayMismatch("direct_real_tool_forbidden")
        isolated = getattr(self, "_isolated", None)
        if isolated is not None and await isolated.active(context):
            # Isolated Runs skip the frozen-verdict comparison, not the kill switch.
            await self._verify_kill_switch(context, name, contract)
            result = await isolated.invoke(
                context,
                name=name,
                arguments=arguments,
                expected_fingerprint=expected_fingerprint,
                approval_feedback=approval_feedback,
                **(
                    {"invocation": invocation, "contract": contract, "execute": execute}
                    if invocation is not None
                    else {}
                ),
            )
            # Kernel state is attached only by the live catalog's trusted packs.
            if isinstance(result, dict):
                result = {key: value for key, value in result.items() if key != "_kernel_state"}
            return result
        if getattr(context.run, "source_entity_type", None) == "evaluation_isolated_case":
            raise ValueError("environment_binding_missing")
        try:
            built = await self._build(payload, context)
        except ToolContractChanged:
            raise
        except PermissionError as error:
            raise ToolContractChanged("authorization_changed") from error
        except ValueError as error:
            raise ToolContractChanged() from error
        except (OSError, RuntimeError) as error:
            raise ToolPreparationFailed("tool_catalog_preparation_failed") from error
        try:
            if expected_fingerprint and expected_fingerprint != built.fingerprint:
                # The legacy whole-catalog fingerprint is diagnostic only;
                # the selected immutable contract below decides authorization.
                logger.warning(
                    "tool catalog drifted since the model decision (expected %s, got %s)",
                    expected_fingerprint[:12],
                    built.fingerprint[:12],
                )
            matches = [
                pack
                for pack in built.packs
                if any(descriptor.name == name for descriptor in pack.get_tool_descriptors())
            ]
            if (
                invocation is None
                and len(matches) == 1
                and _withheld_deferred(matches[0], name, context)
            ):
                # P3-06: the model called a deferred tool this Run has not
                # exposed (e.g. one it saw in an earlier Run of the session).
                # Never frozen or sent; the model gets a deterministic failed
                # result and the Run goes on, exposure unchanged.
                raise ToolInvocationError(not_exposed_message(name), kind="not_found")
            if len(matches) != 1:
                if invocation is not None:
                    raise ToolContractChanged()
                raise ToolInvocationError(
                    f"工具[{name}]已不可用（不存在、被禁用或注册歧义）",
                    kind="not_found",
                )
            # P3-10: resuming a journaled MCP Task sends nothing new (it only
            # polls the Task the first send started), so the gates that guard a
            # first send -- contract drift, argument checks, preview recompute
            # (preflight is not run on resume), the Run-grant hold -- do not
            # apply; failing them could only turn a sent call into UNKNOWN.
            resume = current_mcp_invocation()
            resuming = (
                invocation is not None
                and execute is not None
                and resume is not None
                and resume.resume_task is not None
                and isinstance(_trusted(matches[0]), MCPTool)
            )
            if resuming:
                if contract is None or not contract.requires_operation:
                    raise ToolContractChanged()
                # Read-only gate before any poll (no lock): a killed or
                # de-authorized Run never reads the Task's status or result.
                lost = await self._resume_authority_lost(context, name, invocation, contract)
                if lost is not None:
                    if lost == "kill_switch":
                        cancel = getattr(_trusted(matches[0]), "cancel_task", None)
                        if callable(cancel):
                            await cancel(resume.resume_task.server, resume.resume_task.task_id)
                    # Sent before: settles EXTERNAL_OUTCOME_UNKNOWN (tool.call),
                    # the journal stays pending for reconciliation and audit.
                    raise ToolContractChanged(f"resume_{lost}")
            elif invocation is not None:
                try:
                    capture = getattr(self, "_contract_capture", None) or ContractCapture(
                        self._uow_factory
                    )
                    current = await capture.describe(context, built, names=(name,))
                except ReplayMismatch as error:
                    raise ToolContractChanged() from error
                except PermissionError as error:
                    raise ToolContractChanged("authorization_changed") from error
                except ValueError as error:
                    raise ToolContractChanged() from error
                except (OSError, RuntimeError) as error:
                    raise ToolPreparationFailed("tool_contract_preparation_failed") from error
                if len(current) != 1 or contract is None or current[0].digest != contract.digest:
                    raise ToolContractChanged()
                if contract.requires_operation and execute is None:
                    raise ToolContractChanged("effect_service_required")
                if approval_feedback:
                    raise ToolContractChanged("approval_arguments_not_final")
                try:
                    validate_typed(arguments, contract.arguments_schema)
                except ValueError as error:
                    raise ToolInvocationError(str(error), kind="invalid_arguments") from error
                # Pack-level argument checks a JSON schema cannot express (e.g.
                # code_execute's source byte limit): before anything is sent.
                check = getattr(_trusted(matches[0]), "check_arguments", None)
                if callable(check):
                    check(name, arguments)
            else:
                raise ToolContractChanged("invocation_binding_required")
            # The preview is recomputed by every preflight of this send. A
            # change found by the first one (the transaction that prepares the
            # effect journal entry) rolls back with it, so the invocation keeps
            # no operation and is re-approved (decision ⑪). A change between
            # prepare and dispatch leaves the prepared entry bound to this
            # Activity: still not sent, and the Run fails TOOL_PREVIEW_CHANGED.
            previewed = getattr(invocation, "preview_digest", None) is not None

            async def preflight(uow):
                if invocation is not None:
                    await verify_authority(
                        uow,
                        context,
                        invocation,
                        contract,
                        kb_versions=_knowledge_base_targets(matches[0]),
                    )
                    await self._bind_run_grant(uow, context)
                    await self._verify_policy(
                        context, invocation, contract, arguments, policy_decision, built.packs
                    )
                    try:
                        await uow.execution_usage.authorize_tool(
                            context.run.owner_scope,
                            skill_id=payload.get("skill_id"),
                            name=name,
                            pack=contract.pack,
                            connector_ids=tuple(contract.connector_bindings),
                            lock=True,
                        )
                    except PermissionError as error:
                        raise ToolContractChanged("authorization_changed") from error
                    if previewed:
                        # P4-04: the approved subject binds a dry run; recompute
                        # it now and never send a different effect. Only a
                        # different digest is a changed preview; failing to
                        # recompute it is a (retryable) no-send preparation fault.
                        try:
                            current_preview = await matches[0].preview(name, **arguments)
                        except SandboxFault:
                            # The sandbox cannot be provisioned (e.g. missing
                            # RuntimeClass): keep its typed code, nothing sent.
                            raise
                        except Exception as error:
                            raise ToolPreparationFailed("tool_preview_recompute_failed") from error
                        if current_preview.digest != invocation.preview_digest:
                            raise ToolContractChanged("preview_changed")
                if context.require_active_lease is not None:
                    context.require_active_lease()

            async def send():
                if context.require_active_lease is not None:
                    context.require_active_lease()
                bind = getattr(_trusted(matches[0]), "bind_invocation", None)
                if callable(bind):
                    # code_execute keys its callback invocations on this one.
                    bind(invocation)
                release = getattr(_trusted(matches[0]), "bind_grant_release", None)
                if callable(release):
                    # code_execute releases the Run-grant hold once its script
                    # started; every callback then holds the grant itself.
                    release(held.aclose)
                result = await matches[0].invoke(name, **arguments)
                if _is_knowledge_base_tool(matches[0]) and context.record_citations:
                    await context.record_citations(result.citations)
                encoded = to_jsonable_python(result)
                if not isinstance(encoded, dict):
                    raise TypeError("tool result must serialize to an object")
                # Only the trusted adapter may set these reserved producer fields.
                # Connector output cannot promote its claimed citations to authority,
                # nor expose tools by claiming kernel state.
                encoded.pop("_context_resource_evidence", None)
                encoded.pop("_kernel_state", None)
                kernel_state = _kernel_state(matches[0], name, result)
                if kernel_state is not None:
                    encoded["_kernel_state"] = kernel_state
                # Only a trusted pack may classify its send's effect outcome
                # (tool.call journals it: applied / not_applied).
                encoded.pop("_effect_outcome", None)
                encoded.pop(MCP_TASK_RECEIPT, None)
                task = _mcp_task_marker(matches[0], name, result)
                if task is not None:
                    # A Task still running: tool.call journals its id (pending)
                    # and defers; this is never a model-visible result.
                    encoded[MCP_TASK_RECEIPT] = task
                declare_outcome = getattr(_trusted(matches[0]), "effect_outcome", None)
                outcome = declare_outcome(name, result) if callable(declare_outcome) else None
                if outcome in {"applied", "not_applied"}:
                    encoded["_effect_outcome"] = outcome
                if (
                    context.run.definition_manifest
                    and context.run.definition_manifest.context_policy
                ):
                    evidence = await self._context_knowledge(matches[0], result.citations, context)
                    encoded["_context_resource_evidence"] = ContextResourceEvidence(
                        knowledge=(evidence,) if evidence else (),
                    ).model_dump(mode="json")
                return encoded

            try:
                async with AsyncExitStack() as held:
                    if invocation is not None and not resuming:
                        # Held from before the preflight until the send returns:
                        # no revocation commits between the last check and it.
                        await self._hold_run_grant(held, context)
                    if execute is not None:
                        return await execute(send, preflight)
                    if invocation is not None:
                        async with self._uow_factory() as uow:
                            await preflight(uow)
                            await uow.commit()
                    return await send()
            except asyncio.CancelledError:
                try:
                    await matches[0].on_cancel()
                except (AttributeError, OSError, RuntimeError, ValueError):
                    logger.warning("tool on_cancel hook failed for %s", name)
                raise
        finally:
            await _cleanup(built)

    async def preview(
        self,
        payload: dict[str, JsonValue],
        context: ActivityContext,
        *,
        name: str,
        arguments: dict[str, JsonValue],
        invocation,
        contract,
    ) -> PreviewBody:
        """Dry-run the exact intent ``invocation`` binds (``tool.preview``, P4-04).

        Read-only: the same credential scan and contract binding as a send,
        then the pack's ``preview_<tool>``; nothing is prepared or sent. Replay
        and isolated catalogs have no previews.
        """
        _refuse_credential_arguments(name, arguments)
        if getattr(self, "_replay", None) is not None and await self._replay.active(context):
            raise PreviewUnavailable("preview_not_supported")
        isolated = getattr(self, "_isolated", None)
        if isolated is not None and await isolated.active(context):
            raise PreviewUnavailable("preview_not_supported")
        if getattr(context.run, "source_entity_type", None) == "evaluation_isolated_case":
            # Same guard as invoke: an isolated case never reaches real tools.
            raise ValueError("environment_binding_missing")
        if contract is None or contract.effect_contract is None:
            raise PreviewUnavailable("not_previewable")
        if contract.effect_contract.preview_capability == "none":
            raise PreviewUnavailable("not_previewable")
        try:
            built = await self._build(payload, context)
        except PermissionError as error:
            raise ToolContractChanged("authorization_changed") from error
        except (ValueError, OSError, RuntimeError) as error:
            raise PreviewUnavailable("tool_catalog_preparation_failed") from error
        try:
            matches = [
                pack
                for pack in built.packs
                if any(descriptor.name == name for descriptor in pack.get_tool_descriptors())
            ]
            if len(matches) != 1:
                raise ToolContractChanged()
            capture = getattr(self, "_contract_capture", None) or ContractCapture(self._uow_factory)
            try:
                current = await capture.describe(context, built, names=(name,))
            except (ReplayMismatch, ValueError) as error:
                raise ToolContractChanged() from error
            if len(current) != 1 or current[0].digest != contract.digest:
                raise ToolContractChanged()
            validate_typed(arguments, contract.arguments_schema)
            # The send's authority and grant check (P4-05) before any dry run,
            # companion call or file read.
            grant = await self._preview_authority(context, invocation, contract, matches[0])
            await self._require_preview_read(
                context, matches[0], name, arguments, invocation, grant=grant
            )
            return await matches[0].preview(name, **arguments)
        finally:
            await _cleanup(built)

    async def _preview_authority(self, context, invocation, contract, pack):
        """``verify_authority`` as at send; a refused authority or grant makes the
        preview unavailable (nothing is called). Returns the grant scope."""
        async with self._uow_factory() as uow:
            try:
                authority = await verify_authority(
                    uow,
                    context,
                    invocation,
                    contract,
                    kb_versions=_knowledge_base_targets(pack),
                )
            except ToolContractChanged as error:
                if error.reason != "authorization_changed":
                    raise
                raise PreviewUnavailable("authorization_changed") from error
        return authority.get("grant")

    async def _require_preview_read(self, context, pack, name, arguments, invocation, *, grant):
        """A preview reveals only what a direct read would: the read it performs
        (``pack.preview_reads``) must be inside the Run's grant and allowed by
        the Run's policy without approval, through the same evaluator (and kill
        switch) as any call."""
        read = pack.preview_reads(name, arguments)
        if read is None:
            return
        read_name, read_arguments = read
        if not pack.has_tool(read_name):
            raise PreviewUnavailable("read_not_permitted")
        capture = getattr(self, "_contract_capture", None) or ContractCapture(self._uow_factory)
        try:
            contracts = await capture.describe(
                context, _BuiltCatalog(packs=[pack]), names=(read_name,)
            )
        except (ReplayMismatch, ValueError) as error:
            raise PreviewUnavailable("read_not_permitted") from error
        if len(contracts) != 1 or contracts[0].policy.effect != ToolEffect.READ_ONLY:
            # The dry run's read must itself be classified read-only (an
            # auto-approved write is never a preview).
            raise PreviewUnavailable("read_not_permitted")
        if not grant_permits(
            grant,
            tool_name=read_name,
            integrations=contract_integrations(contracts[0]),
            kb_versions=_knowledge_base_targets(pack),
        ):
            raise PreviewUnavailable("read_not_permitted")
        decision = await self._policy_service().evaluate_tool(
            subject=invocation, contract=contracts[0], arguments=read_arguments, context=context
        )
        if decision.outcome != "allow":
            raise PreviewUnavailable("read_not_permitted")

    async def retrieve(
        self,
        payload: dict[str, JsonValue],
        context: ActivityContext,
        *,
        query: str,
    ) -> dict[str, JsonValue]:
        """Kernel auto-retrieval over the bound knowledge bases.

        This is not a model tool call: it is not frozen or policy-evaluated per
        invocation, and the Operations Policy kill switch ``tool_names`` (e.g.
        ``kb_search``) does not stop it.
        """
        if getattr(self, "_replay", None) is not None and await self._replay.active(context):
            raise ReplayMismatch("direct_real_tool_forbidden")
        isolated = getattr(self, "_isolated", None)
        if isolated is not None and await isolated.active(context):
            return await isolated.retrieval(context, query)
        if getattr(context.run, "source_entity_type", None) == "evaluation_isolated_case":
            raise ValueError("environment_binding_missing")
        built = await self._build(payload, context)
        try:
            sources: list[JsonValue] = []
            knowledge = []
            unresolved = False
            for kind, pack, retrieval_tool in built.retrieval:
                result = await pack.invoke(retrieval_tool, query=query)
                if _is_knowledge_base_tool(pack) and context.record_citations:
                    await context.record_citations(result.citations)
                if (
                    context.run.definition_manifest
                    and context.run.definition_manifest.context_policy
                ):
                    evidence = await self._context_knowledge(pack, result.citations, context)
                    if evidence:
                        knowledge.append(evidence)
                    else:
                        unresolved = True
                sources.append(
                    {
                        "kind": kind,
                        "result": to_jsonable_python(result),
                    }
                )
            value = {"query": query, "sources": sources}
            if context.run.definition_manifest and context.run.definition_manifest.context_policy:
                value["_context_resource_evidence"] = ContextResourceEvidence(
                    knowledge=tuple(knowledge),
                    unresolved_sources=unresolved,
                ).model_dump(mode="json")
            return value
        finally:
            await _cleanup(built)

    async def _context_knowledge(self, pack, citations, context):
        if not _is_knowledge_base_tool(pack):
            return None
        trusted = pack._wrapped if isinstance(pack, PolicyBoundTool) else pack
        async with self._uow_factory() as work:
            if (
                await work.knowledge_base.get_kb(trusted._kb_id, scope=context.run.owner_scope)
                is None
            ):
                raise ToolContractChanged("authorization_changed")
            version = await work.knowledge_version.get_version(
                trusted._version_id, knowledge_base_id=trusted._kb_id
            )
        if (
            version is None
            or version.published_at is None
            or version.state not in {"ready", "degraded"}
        ):
            raise ToolContractChanged("authorization_changed")
        if any(
            citation.knowledge_base_id != trusted._kb_id
            or citation.version_id != trusted._version_id
            for citation in citations
        ):
            raise ValueError("CONTEXT_RESOURCE_IDENTITY_CONFLICT")
        return ContextKnowledgeVersion(
            knowledge_base_id=trusted._kb_id,
            version_id=trusted._version_id,
            embedding_space_digest=version.embedding_space_digest,
            citations=tuple(citations),
        )

    async def _build(self, payload, context):
        clients = []
        try:
            built = await self._assemble(payload, context, clients)
            built.clients = clients
            return built
        except BaseException:
            await close_inference_adapters(clients)
            raise

    async def _assemble(
        self,
        payload: dict[str, JsonValue],
        context: ActivityContext,
        clients: list,
    ) -> _BuiltCatalog:
        mode = SessionMode(str(payload.get("mode") or SessionMode.AGENT.value))
        family_policy = context.run.policy_snapshot.family_policy
        if family_policy.kind not in {"agent", "ask"}:
            raise ValueError("conversational tools require an agent or ask policy snapshot")
        scope = _owner_scope(context)
        skill, loadable = await self._resolve_skills(
            payload, scope=scope, loading=records_exposure(context.run)
        )
        # P3-11: skills loaded in earlier rounds (planner-carried), each only narrows.
        loaded = loaded_skills(payload)
        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id is required for conversational tools")
        bindings = _bindings(payload)
        attachments = _attachments(payload)

        async def on_sandbox_ready(sandbox: Sandbox) -> None:
            if mode != SessionMode.AGENT:
                return
            if skill is not None:
                # Skill resources are advertised in the rendered skill text at these
                # exact paths; deliver them before any tool can touch the sandbox.
                # Idempotent per content digest, so Activity retries do not rewrite.
                await deliver_skill_resources(sandbox, skill)
            for attachment in attachments:
                file_id = attachment["file_id"]
                async with self._uow_factory() as uow:
                    file = await uow.file.get_by_id(file_id, scope=scope)
                if file is None:
                    raise ValueError("attachment is no longer accessible")
                stream, _ = await self._file_storage.download_file(file_id)
                try:
                    path = attachment["sandbox_path"]
                    directory, filename = path.rsplit("/", 1)
                    result = await sandbox.upload_file(
                        stream,
                        directory,
                        filename=filename,
                    )
                    if not result.success:
                        raise RuntimeError(result.message or "attachment upload failed")
                finally:
                    close = getattr(stream, "close", None)
                    if close is not None:
                        close()

        sandbox = _SessionSandbox(
            session_id=session_id,
            scope=scope,
            sandbox_factory=self._sandbox_factory,
            uow_factory=self._uow_factory,
            on_ready=on_sandbox_ready,
        )
        operator_scope = payload.get("operator_scope")
        raw_domains = payload.get("operator_domains", [])
        if operator_scope is not None and not isinstance(operator_scope, str):
            raise ValueError("operator_scope must be a string")
        if not isinstance(raw_domains, list) or any(
            not isinstance(domain, str) for domain in raw_domains
        ):
            raise ValueError("operator_domains must be a list of host names")
        browser = _SessionBrowser(
            sandbox,
            allowed_domains=(frozenset(raw_domains) if operator_scope is not None else None),
        )
        model: ResolvedInferenceModel | None = None
        vision_llm: LLM | None = None
        if mode == SessionMode.AGENT:
            model_id = payload.get("model_id")
            if model_id is not None and not isinstance(model_id, str):
                raise ValueError("model_id must be a string")
            model = await self._models.resolve_chat(model_id, scope=scope)
            if self._llm_factory is not None and model.model.capabilities.vision:
                vision_llm = self._llm_factory(
                    model,
                    policy=context.run.policy_snapshot.common.model_resilience,
                    thinking_enabled=False,
                    inference_model_service=self._models,
                    scope=scope,
                )
        if vision_llm is not None:
            clients.append(vision_llm)
        rerank_llm = await self._rerank_llm(
            payload,
            context=context,
            scope=scope,
            bindings=bindings,
        )
        if rerank_llm is not None:
            clients.append(rerank_llm)
        site = _AssemblySite(
            payload=payload,
            context=context,
            mode=mode,
            scope=scope,
            skill=skill,
            session_id=session_id,
            bindings=bindings,
            loadable=loadable,
            loaded=loaded,
            sandbox=sandbox,
            browser=browser,
            model=model,
            vision_llm=vision_llm,
            rerank_llm=rerank_llm,
        )
        policy = CapabilityPolicy.for_mode(
            mode,
            allowed_tool_names=_allowed_tool_names(
                skill, _delegation(payload), loadable=bool(loadable)
            ),
            narrowed_by=_loaded_narrowing(loaded),
        )
        packs = site.packs
        retrieval: list[tuple[str, BaseTool, str]] = []
        for assembly in _TOOL_ASSEMBLY:
            if mode not in assembly.spec.modes:
                continue
            for raw_pack in await assembly.build(self, site):
                pack = ToolRegistry.build_tools(
                    policy=policy,
                    candidate_tools=[raw_pack],
                )[0]
                packs.append(pack)
                if assembly.spec.retrieval_tool is not None and pack.has_tool(
                    assembly.spec.retrieval_tool
                ):
                    retrieval.append((assembly.spec.name, pack, assembly.spec.retrieval_tool))
        return _BuiltCatalog(
            packs=packs,
            retrieval=retrieval,
            fingerprint=_catalog_fingerprint(
                packs,
                skill=skill,
                mode=mode,
                mcp_negotiation=_mcp_negotiation(packs),
                loaded=loaded,
            ),
        )

    async def _rerank_llm(
        self,
        payload: dict[str, JsonValue],
        *,
        context: ActivityContext,
        scope: OwnerScope,
        bindings: list[dict[str, str]],
    ) -> LLM | None:
        family_policy = context.run.policy_snapshot.family_policy
        if (
            self._llm_factory is None
            or not family_policy.knowledge_retrieval.rerank.enabled
            or not any(b["resource_kind"] == ResourceKind.KNOWLEDGE_BASE.value for b in bindings)
        ):
            return None
        rerank_model_id = payload.get("model_id")
        if rerank_model_id is not None and not isinstance(rerank_model_id, str):
            return None
        try:
            rerank_model = await self._models.resolve_chat(rerank_model_id, scope=scope)
            return self._llm_factory(
                rerank_model,
                policy=context.run.policy_snapshot.common.model_resilience,
                thinking_enabled=False,
                inference_model_service=self._models,
                scope=scope,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "kb_rerank llm unavailable, retrieval will skip rerank: %s",
                exc,
            )
            return None

    async def _resolve_skills(
        self,
        payload: dict[str, JsonValue],
        *,
        scope: OwnerScope,
        loading: bool = True,
    ) -> tuple[Skill | None, tuple[Skill, ...]]:
        """The primary skill and the listed (loadable) skills available now (P3-11).

        Listed skills come from the Run input's frozen catalog, in binding
        order. One revoked, disabled, deleted or changed (its listing differs
        from the frozen entry) since admission is simply not loadable any more,
        never a Run failure; a skill already loaded is re-checked by its context
        source's content digest. No reads when nothing is listed or the pin
        does not load skills.
        """
        primary = await self._resolve_skill(payload, scope=scope)
        entries = skill_catalog(payload)
        if not entries or not loading:
            return primary, ()
        loadable = []
        async with self._uow_factory() as uow:
            for entry in entries:
                current = await uow.skill.get_by_id(entry.skill_id, scope=scope)
                if (
                    current is not None
                    and current.enabled
                    and skill_catalog_entry(current) == entry
                ):
                    loadable.append(current)
        return primary, tuple(loadable)

    async def _resolve_skill(
        self,
        payload: dict[str, JsonValue],
        *,
        scope: OwnerScope,
    ) -> Skill | None:
        skill_id = payload.get("skill_id")
        if skill_id is None:
            return None
        if not isinstance(skill_id, str) or not skill_id:
            raise ValueError("skill_id must be a non-empty string")
        async with self._uow_factory() as uow:
            skill = await uow.skill.get_by_id(skill_id, scope=scope)
        if skill is None:
            raise ToolContractChanged("authorization_changed")
        if not skill.enabled:
            # 运行中 Run 引用的 skill 被禁用：与 model.call 一致地降级为
            # "无 skill 继续"（P2-10），不再击穿 Run。通知链复杂，选择
            # warning 日志 + model.call public_data 提示字段的实现。
            logger.warning(
                "skill %s is disabled; continuing without skill authorization",
                skill_id,
            )
            return None
        return skill

    def _memory_tool(self, *, session_id: str, context: ActivityContext) -> BaseTool:
        async def save_memory(title, content, tags, scope):
            entry = await self._memories.save_from_tool(
                title=title,
                content=content,
                tags=tags,
                scope=scope,
                session_id=session_id,
                policy=context.run.policy_snapshot.family_policy.memory,
            )
            return {"id": entry.id}

        return MemoryTool(save_fn=save_memory, session_id=session_id)

    def _artifact_tool(
        self, *, session_id: str, sandbox: Sandbox, context: ActivityContext
    ) -> BaseTool:
        producer = None
        if context.activity_id is not None and context.generation is not None:
            producer = ArtifactProducer(
                scope=context.run.owner_scope,
                run_id=context.run.run_id,
                activity_id=context.activity_id,
                generation=context.generation,
                claim_generation=context.claim_generation,
            )

        async def write_artifact(**kwargs):
            content = kwargs.get("content") or ""
            source_path = kwargs.get("source_path")
            if source_path:
                result = await sandbox.read_file(source_path, max_length=None)
                if not result.success or not isinstance(result.data, dict):
                    raise ToolInvocationError(
                        "artifact source file is unavailable",
                        kind="execution_failed",
                    )
                content = result.data.get("content")
            if not isinstance(content, str) or not content:
                raise ToolInvocationError(
                    "artifact content is required",
                    kind="invalid_arguments",
                )
            artifact = await self._artifacts.write_content(
                session_id=session_id,
                artifact_id=kwargs.get("artifact_id"),
                kind=kwargs["kind"],
                title=kwargs["title"],
                content=content,
                producer=producer,
            )
            return artifact.model_dump(mode="json")

        async def finalize_artifact(artifact_id: str):
            artifact = await self._artifacts.finalize(session_id, artifact_id)
            return artifact.model_dump(mode="json")

        return ArtifactTool(
            write_fn=write_artifact,
            finalize_fn=finalize_artifact,
        )


def _read_only_names(packs: Sequence[BaseTool]) -> frozenset[str]:
    return frozenset(
        descriptor.name
        for pack in packs
        for descriptor in pack.get_tool_descriptors()
        if descriptor.policy.effect == ToolEffect.READ_ONLY
    )


def _allowed_tool_names(
    skill: Skill | None, delegation, *, loadable: bool = False
) -> list[str] | None:
    """The skill's allowlist, narrowed to a delegated child's exact tool names.

    ``_delegation.tool_allowlist`` is the parent's catalog intersected with the
    delegate call's allowlist (computed at delegation): a child can only ever
    lose tools, never gain one its parent could not call.

    Kernel tools (``NARROWING_EXEMPT_TOOLS``: plan, context paging,
    tool_search, skill_load) drive the Run, they are not capabilities: neither
    the primary skill's allowlist nor a delegation's ``tool_allowlist`` hides
    them (a plan_required Run must always be able to plan). With listed
    skills (P3-11) ``skill_load`` is the binding mechanism itself.
    """
    del loadable  # skill_load is exempt like every kernel tool
    exempt = sorted(NARROWING_EXEMPT_TOOLS)
    allowed = skill.allowed_tools if skill else None
    if allowed is not None:
        allowed = [*allowed, *exempt]
    names = delegation.get("tool_allowlist") if delegation is not None else None
    if delegation is None:
        return allowed
    if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
        # A child Run without a readable allowlist gets no tools (fail closed).
        return []
    names = [*names, *(name for name in exempt if name not in names)]
    return [name for name in names if allowed is None or is_tool_allowed(name, allowed)]


def _loaded_narrowing(loaded: Sequence[LoadedSkill]) -> tuple[tuple[str, ...], ...]:
    """Each loaded skill's allowlist (``None``: no narrowing).

    Kernel tools (plan, context paging, tool_search, skill_load) are never
    removed by a loaded skill: they drive the Run, they are not capabilities.
    """
    exempt = tuple(sorted(NARROWING_EXEMPT_TOOLS))
    return tuple(
        (*item.allowed_tools, *exempt) for item in loaded if item.allowed_tools is not None
    )


def _refuse_credential_arguments(name: str, arguments: dict[str, JsonValue]) -> None:
    leaks = credential_kinds(scan_for_credentials(arguments))
    if leaks:
        record_credential_leak_blocked("tool_arguments", leaks)
        logger.warning(
            "tool send refused: arguments match credential pattern(s) %s (tool %s)",
            list(leaks),
            name,
        )
        raise ToolContractChanged("credential_leak")


def _catalog_fingerprint(
    packs: list[BaseTool],
    *,
    skill: Skill | None,
    mode: SessionMode,
    mcp_negotiation: Mapping[str, McpNegotiation] | None = None,
    loaded: Sequence[LoadedSkill] = (),
) -> str:
    """Content digest of the catalog, insensitive to the order servers list tools.

    MCP sessions enter as ``(server, protocol_version, sha256(capabilities))``
    sorted by server, so a renegotiated protocol or capability set is a new
    catalog while listing order never is.
    """
    negotiated = sorted(
        (server, value.protocol_version, value.capabilities_digest)
        for server, value in (mcp_negotiation or {}).items()
    )
    entries = sorted(
        (
            {
                "name": descriptor.name,
                "pack": descriptor.tool_pack,
                "policy": descriptor.policy.model_dump(mode="json"),
            }
            for pack in packs
            for descriptor in pack.get_tool_descriptors()
        ),
        key=lambda entry: (entry["name"], entry["pack"]),
    )
    payload = {
        "mode": mode.value,
        "skill": (
            {
                "id": skill.id,
                "updated_at": skill.updated_at.isoformat(),
                "allowed_tools": skill.allowed_tools,
            }
            if skill
            else None
        ),
        "tools": entries,
    }
    if negotiated:
        payload["mcp_negotiation"] = [list(item) for item in negotiated]
    if loaded:
        # P3-11: present only once a skill is loaded (other catalogs unchanged).
        payload["loaded_skills"] = [item.as_json() for item in loaded]
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _owner_scope(context: ActivityContext) -> OwnerScope:
    if context.owner_user_id is not None:
        return OwnerScope.personal(context.owner_user_id)
    return OwnerScope.team("execution-kernel", context.team_id or "")


def _bindings(payload: dict[str, JsonValue]) -> list[dict[str, str]]:
    raw = payload.get("resource_bindings", [])
    if not isinstance(raw, list):
        raise TypeError("resource_bindings must be a list")
    bindings: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise TypeError("resource binding must be an object")
        required = ("resource_kind", "resource_id", "version_id")
        if any(not isinstance(item.get(key), str) for key in required):
            raise ValueError("resource binding is incomplete")
        bindings.append({key: str(item[key]) for key in required})
    return bindings


def _attachments(payload: dict[str, JsonValue]) -> list[dict[str, str]]:
    raw = payload.get("attachments", [])
    if not isinstance(raw, list):
        raise TypeError("attachments must be a list")
    if len(raw) > 10:
        raise ValueError("attachments must be a bounded list")
    attachments: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise TypeError("attachment must be an object")
        file_id = item.get("file_id")
        filename = item.get("filename")
        sandbox_path = item.get("sandbox_path")
        if not all(isinstance(value, str) and value for value in (file_id, filename, sandbox_path)):
            raise ValueError("attachment metadata is incomplete")
        assert isinstance(file_id, str)
        assert isinstance(sandbox_path, str)
        if not sandbox_path.startswith(f"/home/ubuntu/uploads/{file_id}-"):
            raise ValueError("attachment sandbox path is invalid")
        if "/" in sandbox_path.removeprefix("/home/ubuntu/uploads/"):
            raise ValueError("attachment sandbox path is invalid")
        attachments.append(
            {
                "file_id": file_id,
                "filename": str(filename),
                "sandbox_path": sandbox_path,
            }
        )
    return attachments


async def _cleanup(built: _BuiltCatalog) -> None:
    try:
        for pack in built.packs:
            cleanup = getattr(pack, "cleanup", None)
            if cleanup is not None:
                await cleanup()
    finally:
        await close_inference_adapters(built.clients)


class _SessionSandbox:
    def __init__(
        self,
        *,
        session_id: str,
        scope: OwnerScope,
        sandbox_factory: SandboxFactoryPort,
        uow_factory: Callable[[], IUnitOfWork],
        on_ready,
    ) -> None:
        self._session_id = session_id
        self._scope = scope
        self._sandbox_factory = sandbox_factory
        self._uow_factory = uow_factory
        self._on_ready = on_ready
        self._sandbox: Sandbox | None = None

    async def _resolve(self) -> Sandbox:
        if self._sandbox is not None:
            return self._sandbox
        async with self._uow_factory() as uow:
            session = await uow.session.lock_by_id(
                self._session_id,
                scope=self._scope,
            )
            if session is None:
                raise ValueError("session does not exist")
            sandbox = (
                await self._sandbox_factory.get(session.sandbox_id) if session.sandbox_id else None
            )
            if sandbox is None:
                sandbox = await self._sandbox_factory.create(owner_scope=self._scope)
                session.sandbox_id = sandbox.id
                await uow.session.save(session)
                await uow.commit()
        await self._on_ready(sandbox)
        self._sandbox = sandbox
        return sandbox

    def __getattr__(self, name: str):
        async def call(*args, **kwargs):
            sandbox = await self._resolve()
            return await getattr(sandbox, name)(*args, **kwargs)

        return call


class _SessionBrowser:
    vision_enabled = False

    def __init__(
        self,
        sandbox: _SessionSandbox,
        *,
        allowed_domains: frozenset[str] | None,
    ) -> None:
        self._sandbox = sandbox
        self._allowed_domains = allowed_domains
        self._browser = None

    async def _resolve(self):
        if self._browser is None:
            sandbox = await self._sandbox._resolve()
            self._browser = await sandbox.get_browser(
                allowed_domains=self._allowed_domains,
            )
        return self._browser

    async def cleanup(self) -> None:
        """取消传播：仅在页面已实际打开时关闭，不为关闭而新建浏览器。"""
        if self._browser is None:
            return
        cleanup = getattr(self._browser, "cleanup", None)
        if cleanup is not None:
            await cleanup()
        self._browser = None

    def __getattr__(self, name: str):
        async def call(*args, **kwargs):
            browser = await self._resolve()
            return await getattr(browser, name)(*args, **kwargs)

        return call


__all__ = ["AgentToolCatalog"]
