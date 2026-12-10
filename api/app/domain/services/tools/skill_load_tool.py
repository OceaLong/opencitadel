"""``skill_load`` (spec ``skill.load``): load a listed skill's full instructions (P3-11).

The Run's loadable skills are the non-primary skills frozen into its
platform instructions at admission (by metadata only). Loading one returns a
short acknowledgement (its full text enters later rounds as a protected
context source, once) and changes what later rounds see, never what is permitted
beyond the Run: the loaded skill travels as trusted kernel state
(``kernel_state.skill_loaded``) that the catalog adapter attaches and the
v3 planner carries into later rounds, where its instructions become a
protected ``skill`` context source and its ``allowed_tools`` narrow the
catalog (intersection only).

The lookup is injected (the application layer resolves a listed name against
the skill's current, visible and enabled version); a name that is not listed
is a model-correctable tool failure.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from app.domain.execution.context_resources import skill_content_digest
from app.domain.models.skill import Skill
from app.domain.models.tool_result import ToolResult
from app.domain.services.skills.skill_loader import (
    MAX_SKILL_RENDERED_CHARS,
    SKILL_LOAD_TOOL,
    render_active,
)
from app.domain.services.tools.base import BaseTool, tool
from app.domain.services.tools.capability_policy import SKILL_LOAD_READ
from app.domain.services.tools.errors import ToolInvocationError

SKILL_LOAD_PACK = "skill_load"
SKILL_NOT_LISTED = "SKILL_NOT_LISTED: no loadable skill has that name"
SKILL_NAME_AMBIGUOUS = "SKILL_NAME_AMBIGUOUS: several loadable skills share that name"
SKILL_TOO_MANY_TOOLS = "SKILL_ALLOWED_TOOLS_TOO_LARGE: this skill cannot be loaded"
SKILL_TOO_LARGE = "SKILL_TOO_LARGE: this skill's instructions are too long to load"
SKILL_BUDGET_EXCEEDED = (
    "SKILL_BUDGET_EXCEEDED: loading this skill would exceed the instruction budget "
    "shared with the active and already loaded skills"
)
# Bound on the allowed-tool patterns a loaded skill carries in kernel state.
MAX_SKILL_ALLOWED_TOOLS = 256


@dataclass(frozen=True)
class LoadableSkill:
    """One catalog entry: the frozen name and the skill it resolves to."""

    skill_id: str
    name: str


# skill_id -> the skill's current version (visible and enabled), or None.
SkillLookup = Callable[[str], Awaitable[Skill | None]]


class SkillLoadTool(BaseTool):
    name = SKILL_LOAD_PACK

    def __init__(
        self,
        catalog: tuple[LoadableSkill, ...],
        lookup: SkillLookup,
        *,
        budget_used: int = 0,
        already_loaded: frozenset[str] = frozenset(),
    ) -> None:
        """``budget_used``: rendered characters of the primary and the skills
        already loaded (``already_loaded`` ids); a new load must fit the shared
        ``MAX_SKILL_RENDERED_CHARS`` budget with them."""
        super().__init__()
        self._catalog = catalog
        self._lookup = lookup
        self._budget_used = budget_used
        self._already_loaded = already_loaded
        self._loaded: dict[str, str] = {}

    @tool(
        name=SKILL_LOAD_TOOL,
        description=(
            "Load one of the loadable skills listed in your instructions by its exact "
            "name. Its full instructions are added to your context from the next step, "
            "and the skill's allowed tools narrow the tools you may call."
        ),
        parameters={
            "name": {
                "type": "string",
                "minLength": 1,
                "maxLength": 255,
                "description": "The skill name exactly as listed.",
            },
        },
        required=["name"],
        policy=SKILL_LOAD_READ,
    )
    async def skill_load(self, name: str) -> ToolResult[dict]:
        matches = [entry for entry in self._catalog if entry.name == name]
        if not matches:
            raise ToolInvocationError(SKILL_NOT_LISTED, kind="invalid_arguments")
        if len(matches) > 1:
            raise ToolInvocationError(SKILL_NAME_AMBIGUOUS, kind="invalid_arguments")
        skill = await self._lookup(matches[0].skill_id)
        if skill is None:
            # Revoked, disabled or deleted since admission.
            raise ToolInvocationError(SKILL_NOT_LISTED, kind="not_found")
        if skill.allowed_tools is not None and len(skill.allowed_tools) > MAX_SKILL_ALLOWED_TOOLS:
            raise ToolInvocationError(SKILL_TOO_MANY_TOOLS, kind="invalid_arguments")
        size = len(render_active(skill))
        if size > MAX_SKILL_RENDERED_CHARS:
            raise ToolInvocationError(SKILL_TOO_LARGE, kind="invalid_arguments")
        # A skill already loaded adds nothing (its first load stands).
        if (
            skill.id not in self._already_loaded
            and self._budget_used + size > MAX_SKILL_RENDERED_CHARS
        ):
            raise ToolInvocationError(SKILL_BUDGET_EXCEEDED, kind="invalid_arguments")
        digest = skill_content_digest(skill)
        self._loaded[name] = skill.id
        # A short, deterministic acknowledgement: the full instructions enter the
        # next rounds once, as a protected ``skill`` context source.
        return ToolResult(
            success=True,
            data={
                "name": name,
                "status": "loaded",
                "note": "Its instructions apply from the next step.",
                "content_digest": digest,
                "allowed_tools": skill.allowed_tools,
            },
        )

    def kernel_state(self, tool_name: str, result: ToolResult | None) -> dict[str, Any] | None:
        """Kernel state for the trusted adapter: the skill this call loaded."""
        if tool_name != SKILL_LOAD_TOOL or result is None or result.success is not True:
            return None
        data = result.data if isinstance(result.data, dict) else {}
        skill_id = self._loaded.get(data.get("name"))
        digest = data.get("content_digest")
        if skill_id is None or not isinstance(digest, str):
            return None
        tools = data.get("allowed_tools")
        return {
            "skill_loaded": {
                "skill_id": skill_id,
                "content_digest": digest,
                # As loaded: later rounds narrow with exactly these patterns.
                "allowed_tools": list(tools) if tools is not None else None,
            }
        }


__all__ = [
    "MAX_SKILL_ALLOWED_TOOLS",
    "SKILL_BUDGET_EXCEEDED",
    "SKILL_LOAD_PACK",
    "SKILL_NAME_AMBIGUOUS",
    "SKILL_NOT_LISTED",
    "SKILL_TOO_LARGE",
    "LoadableSkill",
    "SkillLoadTool",
    "SkillLookup",
]
