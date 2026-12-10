"""Export an OpenCitadel Skill as an agentskills.io ``SKILL.md`` (P3-11).

Frontmatter: ``name``, ``description``, ``allowed-tools`` (a list; omitted
when unrestricted), ``metadata`` (the skill's own metadata plus the native
``category`` / ``icon`` / ``examples``) and an optional ``license``. The body
is the skill ``body``. The frontmatter is written with ``yaml.safe_dump`` and
checked to parse back to the same values (no line of it can close the block
early); the body follows the closing ``---`` verbatim, and the importer only
ever reads the first frontmatter block, so body text cannot reopen it.
"""

from __future__ import annotations

import yaml

from app.domain.errors import ValidationError
from app.domain.models.skill import Skill
from app.domain.services.skills.skill_import import _NoAliasSafeLoader


def skill_md_frontmatter(skill: Skill) -> dict[str, object]:
    metadata: dict[str, object] = dict(skill.metadata)
    metadata["category"] = skill.category
    metadata["icon"] = skill.icon
    if skill.examples:
        metadata["examples"] = list(skill.examples)
    frontmatter: dict[str, object] = {"name": skill.name, "description": skill.description}
    if skill.allowed_tools is not None:
        frontmatter["allowed-tools"] = list(skill.allowed_tools)
    frontmatter["metadata"] = metadata
    if skill.license:
        frontmatter["license"] = skill.license
    return frontmatter


def render_skill_md(skill: Skill) -> str:
    frontmatter = skill_md_frontmatter(skill)
    block = yaml.safe_dump(
        frontmatter,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=1_000_000,
    ).rstrip("\n")
    lines = block.split("\n")
    if any(line.rstrip() == "---" or line.startswith("...") for line in lines):
        raise ValidationError("this skill cannot be exported as SKILL.md (frontmatter)")
    if yaml.load(block, Loader=_NoAliasSafeLoader) != frontmatter:
        raise ValidationError("this skill cannot be exported as SKILL.md (round trip)")
    body = skill.body.strip()
    return f"---\n{block}\n---\n{body}\n" if body else f"---\n{block}\n---\n"


__all__ = ["render_skill_md", "skill_md_frontmatter"]
