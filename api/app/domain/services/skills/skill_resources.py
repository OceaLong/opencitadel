"""Stable sandbox placement and idempotent delivery of skill resources.

Skill resources are advertised to the model inside the rendered skill text, so the
advertised location must be a path the file tools can actually open. Inline
``content`` resources are written under ``SKILL_RESOURCE_ROOT``; ``path`` resources
have no resolver in this deployment and are rendered as unavailable instead of
pretending a location exists.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from app.domain.models.skill import Skill, SkillResource

# Inside the sandbox home: the only root the sandbox image guarantees writable by
# the sandbox user (attachments already live under /home/ubuntu/uploads).
SKILL_RESOURCE_ROOT = "/home/ubuntu/.skills"
_MARKER_PREFIX = ".delivered-"


@dataclass(frozen=True)
class ResourcePlacement:
    """Where one declared resource ends up, or why it cannot be delivered."""

    name: str
    kind: str
    path: str | None = None
    content: str | None = None
    reason: str | None = None


def _safe_segment(value: str) -> str | None:
    """A single path component that cannot escape or hide inside its directory."""
    if not value or value in {".", ".."} or value.startswith("."):
        return None
    if any(ch in value for ch in ("/", "\\", "\0")) or value != value.strip():
        return None
    return value


def skill_resource_dir(skill: Skill) -> str:
    segment = _safe_segment(skill.slug) or _safe_segment(skill.id) or "skill"
    return f"{SKILL_RESOURCE_ROOT}/{segment}"


def place_resources(skill: Skill) -> list[ResourcePlacement]:
    base = skill_resource_dir(skill)
    seen: set[str] = set()
    return [_place(item, base=base, seen=seen) for item in skill.resources]


def _place(item: SkillResource, *, base: str, seen: set[str]) -> ResourcePlacement:
    segment = _safe_segment(item.name)
    if segment is None:
        return ResourcePlacement(
            item.name, item.kind, reason="resource name must be a plain file name"
        )
    if segment in seen:
        return ResourcePlacement(item.name, item.kind, reason="duplicate resource name")
    seen.add(segment)
    if item.content is not None:
        return ResourcePlacement(
            item.name, item.kind, path=f"{base}/{segment}", content=item.content
        )
    if item.path:
        return ResourcePlacement(
            item.name,
            item.kind,
            reason=f'external path "{item.path}" cannot be delivered to the sandbox',
        )
    return ResourcePlacement(item.name, item.kind, reason="resource has no content")


def deliverable(skill: Skill) -> list[ResourcePlacement]:
    return [item for item in place_resources(skill) if item.path is not None]


def resource_digest(skill: Skill) -> str:
    """Digest of exactly the bytes that delivery would write."""
    body = json.dumps(
        [[item.path, item.content] for item in deliverable(skill)],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def render_resource_index(skill: Skill) -> str:
    placements = place_resources(skill)
    if not placements:
        return ""
    lines = ["Available skill resources (read via file tools when needed):"]
    for item in placements:
        location = item.path if item.path is not None else f"unavailable ({item.reason})"
        lines.append(f"- [{item.kind}] {item.name}: {location}")
    return "\n".join(lines)


def _marker_present(result) -> bool:
    if not getattr(result, "success", False):
        return False
    data = getattr(result, "data", None)
    if isinstance(data, dict):
        return data.get("exists") is True
    return data is True


async def deliver_skill_resources(sandbox, skill: Skill) -> int:
    """Write deliverable resources once per (sandbox, content digest).

    Returns the number of resource files written. A marker file carrying the content
    digest is written last, so an interrupted delivery is redone on the next call and
    a completed one costs a single existence check.
    """
    items = deliverable(skill)
    if not items:
        return 0
    marker = f"{skill_resource_dir(skill)}/{_MARKER_PREFIX}{resource_digest(skill)}"
    if _marker_present(await sandbox.check_file_exists(marker)):
        return 0
    for item in items:
        assert item.path is not None
        assert item.content is not None
        result = await sandbox.write_file(item.path, item.content)
        if not result.success:
            raise RuntimeError(
                f"skill resource delivery failed for {item.name}: {result.message or 'write failed'}"
            )
    result = await sandbox.write_file(marker, resource_digest(skill))
    if not result.success:
        raise RuntimeError(
            f"skill resource delivery marker failed: {result.message or 'write failed'}"
        )
    return len(items)
