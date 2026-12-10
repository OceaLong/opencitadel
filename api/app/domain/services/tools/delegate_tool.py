"""``agent_delegate`` (spec ``agent.delegate``): hand a sub-task to an isolated child Run.

Function names cannot contain dots, so the spec name ``agent.delegate`` is
registered as ``agent_delegate`` (like ``tool_search``). The tool's policy
routes every call to the ``child_run.start`` Activity
(``DELEGATION_INTERACTIVE``): the v3 planner never sends it through
``tool.call``, so the pack method below only answers a misrouted call.
"""

from app.domain.models.tool_result import ToolResult
from app.domain.services.tools.base import BaseTool, tool
from app.domain.services.tools.capability_policy import DELEGATION_INTERACTIVE

DELEGATE_PACK = "delegate"
DELEGATE_TOOL_NAME = "agent_delegate"
# Bounds the planner and the child-Run activity enforce on the arguments.
DELEGATE_BRIEF_MAX_CHARS = 8000
DELEGATE_MAX_SOURCES = 32
DELEGATE_MAX_TOOLS = 128


class DelegateTool(BaseTool):
    name = DELEGATE_PACK

    @tool(
        name=DELEGATE_TOOL_NAME,
        description=(
            "Delegate a self-contained sub-task to a child agent. The child sees only "
            "the brief and the listed context source handles (never this conversation), "
            "may use only tools you can use (optionally narrowed by tool_allowlist), and "
            "returns a summary as this tool's result."
        ),
        parameters={
            "brief": {
                "type": "string",
                "maxLength": DELEGATE_BRIEF_MAX_CHARS,
                "description": "Complete, self-contained instructions for the child agent.",
            },
            "context_source_ids": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": DELEGATE_MAX_SOURCES,
                "description": "Source handles from the current context the child may read.",
            },
            "tool_allowlist": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": DELEGATE_MAX_TOOLS,
                "description": "Exact tool names the child may use (default: all of yours).",
            },
            "max_rounds": {
                "type": "integer",
                "minimum": 1,
                "description": (
                    "Upper bound on the child's model rounds (capped by this run's own "
                    "limit; default: that limit)."
                ),
            },
            "budget_fraction": {
                "type": "number",
                "minimum": 0.01,
                "maximum": 1,
                "description": (
                    "Share of this run's remaining token budget the child may use "
                    "(default 0.25). The shares of all children of this run must not "
                    "sum above 1; a child that runs out returns BUDGET_EXHAUSTED."
                ),
            },
        },
        required=["brief"],
        policy=DELEGATION_INTERACTIVE,
    )
    async def agent_delegate(
        self,
        brief: str,
        context_source_ids: list[str] | None = None,
        tool_allowlist: list[str] | None = None,
        max_rounds: int | None = None,
        budget_fraction: float | None = None,
    ) -> ToolResult[dict]:
        del brief, context_source_ids, tool_allowlist, max_rounds, budget_fraction
        # Only reached when a planner without child-Run routing calls the tool.
        return ToolResult(
            success=False,
            message="agent_delegate runs as a child Run and is unavailable here",
            failure_kind="DELEGATION_UNAVAILABLE",
        )


__all__ = [
    "DELEGATE_BRIEF_MAX_CHARS",
    "DELEGATE_MAX_SOURCES",
    "DELEGATE_MAX_TOOLS",
    "DELEGATE_PACK",
    "DELEGATE_TOOL_NAME",
    "DelegateTool",
]
