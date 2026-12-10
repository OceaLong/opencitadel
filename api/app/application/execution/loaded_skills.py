"""Skills a Run loaded with ``skill_load`` (P3-11), as the kernel carries them.

A successful ``skill_load`` call's trusted kernel state
(``kernel_state.skill_loaded``: ``skill_id``, ``content_digest`` and the
skill's ``allowed_tools`` when loaded) is read by the v3 planner from the
settled outcomes. The planner passes the skills loaded in earlier rounds to a
round's ``context.prepare``, ``model.call`` and ``tool.call`` requests
(``input_payload.loaded_skills``, absent when none), so every Activity of a
round sees the same set. Those Activities copy it into the catalog payload
under ``LOADED_SKILLS_INPUT``; a Run input never carries that key through.

A loaded skill only narrows: its ``allowed_tools`` intersect the Run's
catalog (``None`` leaves it as is); its text becomes a protected ``skill``
context source checked against ``content_digest``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from app.domain.execution.context_resources import skill_catalog
from app.domain.json_values import JsonValue
from app.domain.services.skills.skill_loader import SKILL_LOAD_TOOL
from app.domain.services.tools.plan_tool import PLAN_PACK, PLAN_UPDATE, PLAN_WRITE
from app.domain.services.tools.skill_load_tool import MAX_SKILL_ALLOWED_TOOLS, SKILL_LOAD_PACK
from app.domain.services.tools.tool_search_tool import TOOL_SEARCH_PACK

CONTEXT_READ_SOURCE = "context_read_source"
# Kernel tools no allow-list removes -- a loaded skill's, the primary skill's,
# or a delegation's ``tool_allowlist``: they drive the Run itself (plan,
# context paging, tool discovery, loading) and never widen external capability.
NARROWING_EXEMPT_TOOLS = frozenset(
    {PLAN_WRITE, PLAN_UPDATE, CONTEXT_READ_SOURCE, TOOL_SEARCH_PACK, SKILL_LOAD_TOOL}
)
# The kernel pack each exempt tool comes from: send-time skill checks exempt
# the exact (tool, pack) pair, never a same-named tool of another pack.
KERNEL_TOOL_PACKS = {
    PLAN_WRITE: PLAN_PACK,
    PLAN_UPDATE: PLAN_PACK,
    CONTEXT_READ_SOURCE: "context",
    TOOL_SEARCH_PACK: TOOL_SEARCH_PACK,
    SKILL_LOAD_TOOL: SKILL_LOAD_PACK,
}


def is_kernel_tool(name: str, pack: str | None) -> bool:
    """``name`` is one of the allow-list-exempt kernel tools, from its own pack."""
    return KERNEL_TOOL_PACKS.get(name) == pack


# Read-only preparation a plan-gated round may do instead of planning (P3-08 gate
# stays on for the next round, bounded by max_iterations).
PLAN_GATE_PREPARATORY_TOOLS = frozenset({SKILL_LOAD_TOOL, CONTEXT_READ_SOURCE, TOOL_SEARCH_PACK})

# Catalog-payload key (``_``-prefixed: kernel-only, stripped from Run input).
LOADED_SKILLS_INPUT = "_loaded_skills"
# Request ``input_payload`` key the planner sets.
LOADED_SKILLS_REQUEST = "loaded_skills"
MAX_LOADED_SKILLS = 16
_DIGEST = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class LoadedSkill:
    skill_id: str
    content_digest: str
    allowed_tools: tuple[str, ...] | None

    def as_json(self) -> dict[str, JsonValue]:
        return {
            "skill_id": self.skill_id,
            "content_digest": self.content_digest,
            "allowed_tools": list(self.allowed_tools) if self.allowed_tools is not None else None,
        }


def parse_loaded_skill(raw: object) -> LoadedSkill | None:
    """One ``skill_loaded`` kernel-state entry, or ``None`` when malformed."""
    if not isinstance(raw, Mapping):
        return None
    skill_id, digest, tools = (
        raw.get("skill_id"),
        raw.get("content_digest"),
        raw.get("allowed_tools"),
    )
    if not isinstance(skill_id, str) or not 0 < len(skill_id) <= 255:
        return None
    if not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None:
        return None
    if tools is not None and (
        not isinstance(tools, list | tuple)
        or len(tools) > MAX_SKILL_ALLOWED_TOOLS
        or any(not isinstance(item, str) or not 0 < len(item) <= 255 for item in tools)
    ):
        return None
    return LoadedSkill(skill_id, digest, tuple(tools) if tools is not None else None)


def accumulate(loaded: Sequence[LoadedSkill], kernel_state: object) -> tuple[LoadedSkill, ...]:
    """``loaded`` plus a call's ``skill_loaded`` (first load of a skill wins)."""
    entry = parse_loaded_skill(
        kernel_state.get("skill_loaded") if isinstance(kernel_state, Mapping) else None
    )
    if entry is None or any(item.skill_id == entry.skill_id for item in loaded):
        return tuple(loaded)
    if len(loaded) >= MAX_LOADED_SKILLS:
        return tuple(loaded)
    return (*loaded, entry)


def request_field(loaded: Sequence[LoadedSkill]) -> dict[str, JsonValue]:
    """The ``input_payload`` entry for a round's requests (empty when none loaded)."""
    return {LOADED_SKILLS_REQUEST: [item.as_json() for item in loaded]} if loaded else {}


def with_loaded_skills(payload, input_payload) -> dict:
    """The catalog payload: the Run input plus the request's loaded skills (kernel only)."""
    if not isinstance(payload, dict):
        return payload
    result = {key: value for key, value in payload.items() if key != LOADED_SKILLS_INPUT}
    raw = input_payload.get(LOADED_SKILLS_REQUEST) if isinstance(input_payload, Mapping) else None
    if raw:
        result[LOADED_SKILLS_INPUT] = raw
    return result


def loaded_skills(payload: Mapping[str, JsonValue]) -> tuple[LoadedSkill, ...]:
    """The catalog payload's loaded skills; each must be one of the Run's listed skills.

    Fails closed (``ValueError``) on a malformed entry or a skill the Run's
    frozen catalog does not list.
    """
    raw = payload.get(LOADED_SKILLS_INPUT)
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > MAX_LOADED_SKILLS:
        raise ValueError("SKILL_LOADED_STATE_INVALID")
    listed = {entry.skill_id for entry in skill_catalog(payload)}
    result = []
    for item in raw:
        entry = parse_loaded_skill(item)
        if entry is None or entry.skill_id not in listed:
            raise ValueError("SKILL_LOADED_STATE_INVALID")
        if any(other.skill_id == entry.skill_id for other in result):
            raise ValueError("SKILL_LOADED_STATE_INVALID")
        result.append(entry)
    return tuple(result)


__all__ = [
    "CONTEXT_READ_SOURCE",
    "KERNEL_TOOL_PACKS",
    "LOADED_SKILLS_INPUT",
    "LOADED_SKILLS_REQUEST",
    "MAX_LOADED_SKILLS",
    "NARROWING_EXEMPT_TOOLS",
    "PLAN_GATE_PREPARATORY_TOOLS",
    "LoadedSkill",
    "accumulate",
    "is_kernel_tool",
    "loaded_skills",
    "parse_loaded_skill",
    "request_field",
    "with_loaded_skills",
]
