"""``tool_search`` (spec ``tool.search``): find deferred tools by lexical match.

The search itself is injected (the application layer ranks the current
catalog's deferred tools); this pack only exposes it as a governed read-only
tool. A hit changes which tools later rounds expose, never what is permitted:
the hit names travel as trusted kernel state (``kernel_state``), which the
catalog adapter attaches and the v3 planner turns into ``RecordToolExposure``.
"""

from collections.abc import Callable, Sequence
from typing import Any

from app.domain.models.tool_result import ToolResult
from app.domain.services.tools.base import BaseTool, tool
from app.domain.services.tools.capability_policy import READ_SAFE

TOOL_SEARCH_PACK = "tool_search"
TOOL_SEARCH_LIMIT = 8

# (query, limit) -> the full schemas of the matching deferred tools, best first.
ToolSearch = Callable[[str, int], Sequence[dict[str, Any]]]


class ToolSearchTool(BaseTool):
    name = TOOL_SEARCH_PACK

    def __init__(self, search: ToolSearch) -> None:
        super().__init__()
        self._search = search

    @tool(
        name="tool_search",
        description=(
            "Search the deferred tool catalog by keywords (tool name, description or "
            "parameter names). Matching tools become callable from the next turn on; "
            "returns their full schemas."
        ),
        parameters={
            "query": {"type": "string", "description": "Keywords describing the needed tool."},
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": TOOL_SEARCH_LIMIT,
                "description": "Maximum number of tools to return (1-8, default 8).",
            },
        },
        required=["query"],
        policy=READ_SAFE,
    )
    async def tool_search(self, query: str, limit: int = TOOL_SEARCH_LIMIT) -> ToolResult[dict]:
        schemas = list(self._search(query, limit))
        return ToolResult(success=True, data={"tools": schemas})

    def kernel_state(self, tool_name: str, result: ToolResult) -> dict[str, Any] | None:
        """Kernel state for the trusted adapter: the deferred tools this search hit."""
        if tool_name != "tool_search" or not isinstance(result.data, dict):
            return None
        names = [
            schema["function"]["name"]
            for schema in result.data.get("tools", ())
            if isinstance(schema, dict)
            and isinstance(schema.get("function"), dict)
            and isinstance(schema["function"].get("name"), str)
        ]
        return {"exposed_deferred_tools": names} if names else None


__all__ = ["TOOL_SEARCH_LIMIT", "TOOL_SEARCH_PACK", "ToolSearch", "ToolSearchTool"]
