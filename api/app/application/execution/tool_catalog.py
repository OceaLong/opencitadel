"""Fail-closed tool catalog contract used by conversational Activities."""

from collections.abc import Awaitable, Callable
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from app.application.execution import activity_types
from app.application.execution.round_scheduler import SERIAL_GROUPS
from app.application.execution.tool_exposure import ExposurePlan
from app.domain.execution.activity import ActivityContext
from app.domain.execution.commands import JsonValue
from app.domain.execution.preview import PreviewBody
from app.domain.execution.tool_contract import RecordedContract, ToolApprovalSubject
from app.domain.models.tool_policy import ToolEffect, ToolExecutionPolicy

# workspace_write calls of one round run serially (spec §4.2), and the round
# scheduler serialises only SERIAL_GROUPS: a workspace_write policy declaring
# any other group (integration records may) is pinned to this one.
_WORKSPACE_WRITE_GROUP = "filesystem"


class ToolDefinition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    tool_schema: dict[str, JsonValue]
    requires_approval: bool
    risk_summary: str
    # Declarative approval-card metadata (see ToolExecutionPolicy): which card
    # the UI renders, and which tool arguments supply the card's prompt text
    # and selectable choices. Data-driven — nothing matches on tool names.
    approval_kind: str = "tool_effect"
    approval_prompt_param: str | None = None
    approval_choices_param: str | None = None
    approval_feedback_param: str | None = None
    # Round-scheduling metadata (see policy_definition_fields): which activity
    # executes the call, the exposure tier, the serialisation group, the effect.
    activity_type: str = activity_types.TOOL_CALL
    exposure_tier: str = "core"
    concurrency_group: str = "none"
    effect: str = "read_only"
    contract: RecordedContract | None = None
    # Approval card (P4-03): ``{integration_name, scope}`` of each credential
    # the credential proxy would inject for this tool -- names, never values.
    credential_scopes: tuple[dict[str, str], ...] = ()


def policy_definition_fields(policy: ToolExecutionPolicy) -> dict[str, str]:
    """The ``ToolDefinition`` scheduling fields derived from one tool policy."""
    group = policy.concurrency_group
    if policy.effect == ToolEffect.WORKSPACE_WRITE and group not in SERIAL_GROUPS:
        group = _WORKSPACE_WRITE_GROUP
    return {
        "activity_type": policy.activity_type,
        "exposure_tier": str(policy.exposure_tier),
        "concurrency_group": group,
        "effect": str(policy.effect),
    }


class CatalogSnapshot(BaseModel):
    """One build's immutable view of the exposed tool catalog (D9).

    ``fingerprint`` digests the tool roster, per-tool policies, and the skill
    authorization so a later ``invoke`` can detect catalog drift between the
    model decision and tool execution.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    definitions: tuple[ToolDefinition, ...]
    fingerprint: str
    authority: dict | None = None
    # Run-bound policy evaluator ``(subject, contract, arguments) -> PolicyDecision``
    # used by ``freeze_calls``; None for replay/isolated catalogs.
    policy: Callable[..., Awaitable[object]] | None = Field(default=None, exclude=True)
    # The round's exposure plan (P3-06) when ``definitions`` were filtered by it.
    exposure: ExposurePlan | None = None

    @property
    def tool_names(self) -> tuple[str, ...]:
        return tuple(definition.name for definition in self.definitions)


class ExecutionToolCatalog(Protocol):
    async def definitions(
        self,
        payload: dict[str, JsonValue],
        context: ActivityContext,
    ) -> CatalogSnapshot: ...

    async def invoke(
        self,
        payload: dict[str, JsonValue],
        context: ActivityContext,
        *,
        name: str,
        arguments: dict[str, JsonValue],
        expected_fingerprint: str | None = None,
        approval_feedback: str | None = None,
        invocation: ToolApprovalSubject | None = None,
        contract: RecordedContract | None = None,
        execute=None,
        policy_decision=None,
    ) -> dict[str, JsonValue]: ...

    async def retrieve(
        self,
        payload: dict[str, JsonValue],
        context: ActivityContext,
        *,
        query: str,
    ) -> dict[str, JsonValue]: ...

    async def preview(
        self,
        payload: dict[str, JsonValue],
        context: ActivityContext,
        *,
        name: str,
        arguments: dict[str, JsonValue],
        invocation: ToolApprovalSubject,
        contract: RecordedContract,
    ) -> PreviewBody:
        """Read-only dry run of one bound intent (P4-04); never sends."""
        ...


__all__ = [
    "CatalogSnapshot",
    "ExecutionToolCatalog",
    "ToolDefinition",
    "policy_definition_fields",
]
