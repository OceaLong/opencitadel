"""Progressive skill prompt rendering."""

from __future__ import annotations

from collections.abc import Sequence

from app.domain.models.skill import Skill
from app.domain.services.skills.skill_resources import render_resource_index

# Name of the tool that loads a listed skill (spec ``skill.load``; dots are
# not valid in provider tool names).
SKILL_LOAD_TOOL = "skill_load"
# Upper bound of a skill's rendered instructions (the frozen primary's cap too).
MAX_SKILL_RENDERED_CHARS = 262144
_ALLOWED_TOOLS_SUMMARY = 20


def render_metadata(skill: Skill) -> str:
    """Lightweight metadata: the loadable-skill catalog entry (P3-11)."""
    lines = [
        f"Name: {skill.name}",
        f"Description: {skill.description}",
    ]
    if skill.allowed_tools is not None:
        tools = list(skill.allowed_tools)
        summary = ", ".join(tools[:_ALLOWED_TOOLS_SUMMARY]) or "(none)"
        if len(tools) > _ALLOWED_TOOLS_SUMMARY:
            summary += f", ... ({len(tools)} total)"
        lines.append(f"Allowed tools: {summary}")
    if skill.examples:
        lines.append("Examples:")
        lines.extend(f"- {example}" for example in skill.examples[:5])
    return "\n".join(lines)


def render_skill_catalog(entries: Sequence[str]) -> str:
    """The loadable-skill catalog block of the platform instructions, or ``""``.

    ``entries`` are frozen ``render_metadata`` texts in binding order. A
    loaded skill only narrows the tools the Run may call.
    """
    if not entries:
        return ""
    blocks = "\n\n".join(entry.strip() for entry in entries)
    return (
        "Loadable skills (not active yet). To follow one, call "
        f"{SKILL_LOAD_TOOL} with its exact name; its instructions apply from the "
        "next step, and its allowed tools narrow the tools you may call.\n\n"
        f"{blocks}"
    )


def render_active(skill: Skill) -> str:
    """Full skill instructions after a skill is selected."""
    parts: list[str] = []
    if skill.system_prompt.strip():
        parts.append(skill.system_prompt.strip())
    if skill.body.strip():
        parts.append(skill.body.strip())
    # Paths are the real sandbox locations written by deliver_skill_resources, so the
    # frozen rendered text (and its digest) covers where the model is told to look.
    resource_index = render_resource_index(skill)
    if resource_index:
        parts.append(resource_index)
    return "\n\n".join(parts)
