"""Mode-scoped capability policy interfaces."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from app.domain.models.session_mode import SessionMode
from app.domain.models.tool_policy import (
    CHILD_RUN_START_ACTIVITY,
    ApprovalMode,
    ExposureTier,
    ToolCapability,
    ToolEffect,
    ToolExecutionPolicy,
    ToolIdempotency,
)
from app.domain.services.tools.tool_names import is_tool_allowed

READ_SAFE = ToolExecutionPolicy(
    capability=ToolCapability.KNOWLEDGE_READ,
    effect=ToolEffect.READ_ONLY,
    idempotency=ToolIdempotency.SAFE,
    approval=ApprovalMode.NEVER,
)
WORKSPACE_WRITE = ToolExecutionPolicy(
    capability=ToolCapability.EXECUTION,
    effect=ToolEffect.WORKSPACE_WRITE,
    idempotency=ToolIdempotency.NON_IDEMPOTENT,
    approval=ApprovalMode.POLICY,
    concurrency_group="filesystem",
)
EXTERNAL_WRITE = ToolExecutionPolicy(
    capability=ToolCapability.EXECUTION,
    effect=ToolEffect.EXTERNAL_WRITE,
    idempotency=ToolIdempotency.UNKNOWN,
    approval=ApprovalMode.ALWAYS,
    concurrency_group="integration",
)
INTERACTIVE_BROWSER = ToolExecutionPolicy(
    capability=ToolCapability.EXECUTION,
    effect=ToolEffect.INTERACTIVE,
    idempotency=ToolIdempotency.NON_IDEMPOTENT,
    approval=ApprovalMode.POLICY,
    concurrency_group="browser",
)
CODE_READ = READ_SAFE.model_copy(update={"capability": ToolCapability.CODE_READ})
INTEGRATION_READ = READ_SAFE.model_copy(update={"capability": ToolCapability.INTEGRATION_READ})
WEB_READ = READ_SAFE.model_copy(update={"capability": ToolCapability.WEB_READ})
SHELL_INTERACTIVE = INTERACTIVE_BROWSER.model_copy(update={"concurrency_group": "shell"})
GENERATION_WRITE = ToolExecutionPolicy(
    capability=ToolCapability.GENERATION,
    effect=ToolEffect.EXTERNAL_WRITE,
    idempotency=ToolIdempotency.UNKNOWN,
    approval=ApprovalMode.POLICY,
    concurrency_group="generation",
)
# ask_user: the model pauses the Run with a clarifying question and recommended
# options; the human's choice IS the approval feedback, injected back into the
# tool call on resume. approval=ALWAYS routes it through the standard waiting
# gate — no name-based special case exists anywhere in the loops.
CLARIFICATION_INTERACTIVE = ToolExecutionPolicy(
    capability=ToolCapability.UNKNOWN,
    effect=ToolEffect.INTERACTIVE,
    idempotency=ToolIdempotency.SAFE,
    approval=ApprovalMode.ALWAYS,
    concurrency_group="none",
    approval_kind="clarification",
    approval_prompt_param="question",
    approval_choices_param="options",
    approval_feedback_param="resolved_choice",
)

# plan.write / plan.update: only the Run's own plan changes (kernel state), so
# approval-free; the "plan" group keeps plan edits of one round serial.
PLAN_KERNEL_STATE = ToolExecutionPolicy(
    capability=ToolCapability.UNKNOWN,
    effect=ToolEffect.KERNEL_STATE,
    idempotency=ToolIdempotency.SAFE,
    approval=ApprovalMode.NEVER,
    concurrency_group="plan",
)
SKILL_LOAD_READ = READ_SAFE.model_copy(update={"capability": ToolCapability.UNKNOWN})
# agent.delegate: executed by the child-Run activity, not tool.call.
DELEGATION_INTERACTIVE = ToolExecutionPolicy(
    capability=ToolCapability.EXECUTION,
    effect=ToolEffect.INTERACTIVE,
    idempotency=ToolIdempotency.IDEMPOTENT_WITH_KEY,
    approval=ApprovalMode.POLICY,
    concurrency_group="none",
    activity_type=CHILD_RUN_START_ACTIVITY,
)
CODE_EXECUTE_INTERACTIVE = SHELL_INTERACTIVE.model_copy(
    update={"capability": ToolCapability.EXECUTION}
)

# Platform default exposure tier per registered platform tool (spec §P3-06),
# keyed by the real tool names. Spec names map as: file.read -> read_file,
# file.list -> find_files, context.read_source -> context_read_source,
# shell -> shell_*, browser.* -> browser_*, image_generation -> generate_image,
# vision -> analyze_image (+ inspect_image_region), skill.load -> skill_load.
# Integration records may override per tool; MCP/A2A tools default to deferred.
_CORE_PLATFORM_TOOLS = (
    "ask_user",
    "context_read_source",
    # tool.search (spec name) -> tool_search
    "tool_search",
    # agent.delegate (spec name) -> agent_delegate
    "agent_delegate",
    # plan.write / plan.update (spec names) -> plan_write / plan_update
    "plan_write",
    "plan_update",
    # skill.load (spec name) -> skill_load
    "skill_load",
    "kb_search",
    # file pack
    "read_file",
    "find_files",
    "search_in_file",
    "write_file",
    "replace_in_file",
    # shell pack
    "shell_execute",
    "shell_read_output",
    "shell_wait_process",
    "shell_write_input",
    "shell_kill_process",
    # browser pack
    "browser_view",
    "browser_screenshot",
    "browser_navigate",
    "browser_restart",
    "browser_click",
    "browser_input",
    "browser_move_mouse",
    "browser_press_key",
    "browser_select_option",
    "browser_scroll_up",
    "browser_scroll_down",
    "browser_console_exec",
    "browser_console_view",
    "search_web",
    "artifact_write",
    "artifact_finalize",
    # code.execute (spec name) -> code_execute; shell-like, so core like shell.
    "code_execute",
)
_DEFERRED_PLATFORM_TOOLS = (
    "graph_search",
    "get_document",
    "generate_image",
    "analyze_image",
    "inspect_image_region",
    "memory_save",
)
PLATFORM_EXPOSURE_TIERS: Mapping[str, ExposureTier] = MappingProxyType(
    {
        **dict.fromkeys(_CORE_PLATFORM_TOOLS, ExposureTier.CORE),
        **dict.fromkeys(_DEFERRED_PLATFORM_TOOLS, ExposureTier.DEFERRED),
    }
)
_DEFERRED_BY_DEFAULT_PACKS = frozenset({"mcp", "a2a"})


def platform_exposure_tier(tool_name: str, *, tool_pack: str) -> ExposureTier:
    """Platform default tier: the explicit entry, else deferred for MCP/A2A, else core.

    Every registered platform tool has an explicit entry (pinned by
    test_tool_policy_phase3); the core fallback only covers ad-hoc tools.
    """
    tier = PLATFORM_EXPOSURE_TIERS.get(tool_name)
    if tier is not None:
        return tier
    if tool_pack in _DEFERRED_BY_DEFAULT_PACKS:
        return ExposureTier.DEFERRED
    return ExposureTier.CORE


def effective_exposure_tier(
    tool_name: str, *, tool_pack: str, policy: ToolExecutionPolicy
) -> ExposureTier:
    """The tier a tool is exposed under: an explicitly declared tier, else the platform default.

    A tier is declared by the ``@tool`` decorator override or an integration
    record's ``tool_policies`` entry; an undeclared policy (whose wire omits
    the field) falls back to ``platform_exposure_tier``. Deriving it here keeps
    the recorded policies (contract digests, catalog fingerprints) unchanged.
    """
    if "exposure_tier" in policy.model_fields_set:
        return policy.exposure_tier
    return platform_exposure_tier(tool_name, tool_pack=tool_pack)


_ASK_CAPABILITIES = frozenset(
    {
        ToolCapability.KNOWLEDGE_READ,
        ToolCapability.CODE_READ,
        ToolCapability.INTEGRATION_READ,
    }
)


class CapabilityDeniedError(PermissionError):
    """Raised when assembly, exposure, or execution exceeds policy."""

    def __init__(
        self,
        message: str,
        *,
        layer: str = "execution",
        tool_name: str | None = None,
    ) -> None:
        super().__init__(message)
        self.layer = layer
        self.tool_name = tool_name


@dataclass(frozen=True)
class CapabilityPolicy:
    mode: SessionMode
    allowed_tool_names: frozenset[str] | None = None
    # P3-11: each loaded skill's allow-list further narrows (intersection only).
    narrowed_by: tuple[frozenset[str], ...] = ()

    @classmethod
    def for_mode(
        cls,
        mode: SessionMode,
        allowed_tool_names: Iterable[str] | None = None,
        narrowed_by: Iterable[Iterable[str]] = (),
    ) -> "CapabilityPolicy":
        names = frozenset(allowed_tool_names) if allowed_tool_names is not None else None
        return cls(
            mode=mode,
            allowed_tool_names=names,
            narrowed_by=tuple(frozenset(item) for item in narrowed_by),
        )

    def allows(
        self,
        execution_policy: ToolExecutionPolicy,
        *,
        tool_name: str | None = None,
    ) -> bool:
        if (
            tool_name is not None
            and self.allowed_tool_names is not None
            and not is_tool_allowed(tool_name, list(self.allowed_tool_names))
        ):
            return False
        if tool_name is not None and any(
            not is_tool_allowed(tool_name, list(patterns)) for patterns in self.narrowed_by
        ):
            return False
        if self.mode == SessionMode.AGENT:
            return True
        return (
            execution_policy.effect == ToolEffect.READ_ONLY
            and execution_policy.capability in _ASK_CAPABILITIES
        )

    def allows_integration(
        self,
        execution_policy: ToolExecutionPolicy,
        *,
        tool_name: str | None = None,
    ) -> bool:
        """Require integration declarations to use their dedicated read capability."""
        if self.mode == SessionMode.ASK and (
            execution_policy.capability != ToolCapability.INTEGRATION_READ
        ):
            return False
        return self.allows(execution_policy, tool_name=tool_name)
