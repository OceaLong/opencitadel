"""Declarative execution metadata for agent tools."""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, model_serializer


class ToolCapability(StrEnum):
    KNOWLEDGE_READ = "knowledge_read"
    CODE_READ = "code_read"
    INTEGRATION_READ = "integration_read"
    WEB_READ = "web_read"
    GENERATION = "generation"
    EXECUTION = "execution"
    UNKNOWN = "unknown"


class ToolEffect(StrEnum):
    READ_ONLY = "read_only"
    WORKSPACE_WRITE = "workspace_write"
    EXTERNAL_WRITE = "external_write"
    INTERACTIVE = "interactive"
    IRREVERSIBLE = "irreversible"
    # Mutates only the Run's own kernel state (plan.*): approval-free like
    # read_only, but not a read for ask-mode or code-callback purposes.
    KERNEL_STATE = "kernel_state"


class ExposureTier(StrEnum):
    """Per-tool exposure: ``core`` every round, ``deferred`` after a tool.search hit."""

    CORE = "core"
    DEFERRED = "deferred"


# Activity types a tool call can dispatch to. The domain cannot import
# ``app.application.execution.activity_types`` (the single source); the
# phase-3 policy tests pin these two equal to it.
TOOL_CALL_ACTIVITY = "tool.call"
CHILD_RUN_START_ACTIVITY = "child_run.start"


# What a ``tool.preview`` dry run of a tool produces (phase 4); "none": no preview.
PreviewCapability = Literal["none", "dry_run", "diff", "plan"]


class ToolIdempotency(StrEnum):
    SAFE = "safe"
    IDEMPOTENT_WITH_KEY = "idempotent_with_key"
    NON_IDEMPOTENT = "non_idempotent"
    UNKNOWN = "unknown"


class ApprovalMode(StrEnum):
    NEVER = "never"
    POLICY = "policy"
    ALWAYS = "always"


# Omitted from the wire at their defaults (see ``_stable_wire``), so a dumped
# policy may lack them. Their JSON schema carries neither ``required`` nor a
# ``default`` (generated clients treat a defaulted property as always present).
_OMITTED_AT_DEFAULT = ("exposure_tier", "activity_type", "preview_capability")


def _optional_omitted_fields(schema: dict[str, Any]) -> None:
    required = schema.get("required")
    if isinstance(required, list):
        schema["required"] = [name for name in required if name not in _OMITTED_AT_DEFAULT]
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for name in _OMITTED_AT_DEFAULT:
            field = properties.get(name)
            if isinstance(field, dict) and "default" in field:
                field["description"] = f"Omitted from responses when {field.pop('default')}."


class ToolExecutionPolicy(BaseModel):
    model_config = ConfigDict(json_schema_extra=_optional_omitted_fields)

    capability: ToolCapability
    effect: ToolEffect
    idempotency: ToolIdempotency
    approval: ApprovalMode
    concurrency_group: str = "none"
    # Interaction metadata for the approval gate, declared by the tool instead
    # of name-based special cases anywhere in the core loops:
    # - approval_kind labels the waiting card the UI renders ("tool_effect" is
    #   the classic approve/reject gate; "clarification" renders the question +
    #   recommended-options card).
    # - approval_prompt_param names the tool argument whose value becomes the
    #   card's prompt text (falls back to the derived risk summary).
    # - approval_choices_param names the argument supplying selectable options.
    # - approval_feedback_param names the argument the reviewer's feedback (the
    #   chosen option) is injected into when the approved call executes.
    approval_kind: str = "tool_effect"
    approval_prompt_param: str | None = None
    approval_choices_param: str | None = None
    approval_feedback_param: str | None = None
    exposure_tier: ExposureTier = ExposureTier.CORE
    # Which activity executes a call of this tool (agent.delegate starts a
    # child Run); the planner routes on this, never on tool names.
    activity_type: str = TOOL_CALL_ACTIVITY
    # Phase 4: the dry run the tool implements (``preview_<tool>``). Only a
    # native tool's declaration reaches its recorded contract (v3).
    preview_capability: PreviewCapability = "none"

    @model_serializer(mode="wrap")
    def _stable_wire(self, handler):
        # Phase-3 (and the phase-4 preview) fields are omitted at their defaults so every policy that
        # predates them dumps byte-identically: recorded contracts, frozen
        # invocation/approval digests, catalog fingerprints and stored-policy
        # equality checks stay valid across the upgrade. Loading restores the
        # defaults.
        value = handler(self)
        # An explicitly declared core tier (an integration record pinning an
        # MCP tool to core) stays on the wire: it overrides the platform
        # default (deferred for MCP/A2A), see ``effective_exposure_tier``.
        if self.exposure_tier == ExposureTier.CORE and "exposure_tier" not in self.model_fields_set:
            value.pop("exposure_tier", None)
        if self.activity_type == TOOL_CALL_ACTIVITY:
            value.pop("activity_type", None)
        if self.preview_capability == "none":
            value.pop("preview_capability", None)
        return value

    def requires_approval(self) -> bool:
        """Whether an execution under this policy needs a human approval gate.

        单源推导（D10/P2-11）：任何显式审批模式之外，非只读副作用也一律
        需要审批——曾经散落在目录装配处的硬编码规则收敛到这里。
        ``kernel_state``（只改本 Run 内核状态，如 plan.*）与只读同等免审批；
        phase-4 基线 Cedar 规则 ``baseline.auto.kernel_state_never`` 与此等价。
        """
        return self.approval != ApprovalMode.NEVER or self.effect not in _APPROVAL_FREE_EFFECTS


_APPROVAL_FREE_EFFECTS = frozenset({ToolEffect.READ_ONLY, ToolEffect.KERNEL_STATE})


CONSERVATIVE_TOOL_POLICY = ToolExecutionPolicy(
    capability=ToolCapability.UNKNOWN,
    effect=ToolEffect.INTERACTIVE,
    idempotency=ToolIdempotency.UNKNOWN,
    approval=ApprovalMode.ALWAYS,
    concurrency_group="unknown",
)


@dataclass(frozen=True)
class ToolDescriptor:
    """The callable and metadata needed to govern a registered tool."""

    name: str
    schema: dict[str, Any]
    method: Callable[..., Any]
    tool_pack: str
    policy: ToolExecutionPolicy
