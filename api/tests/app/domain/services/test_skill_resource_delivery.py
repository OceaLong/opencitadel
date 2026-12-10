"""Skill resources are placed at stable sandbox paths and delivered idempotently."""

from __future__ import annotations

import pytest

from app.domain.models.skill import Skill, SkillResource
from app.domain.models.tool_result import ToolResult
from app.domain.services.skills.skill_loader import render_active
from app.domain.services.skills.skill_resources import (
    SKILL_RESOURCE_ROOT,
    deliver_skill_resources,
    place_resources,
    resource_digest,
)


class _FakeSandbox:
    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.writes: list[str] = []
        self.exists_checks: list[str] = []
        self.fail_on: set[str] = set()

    async def check_file_exists(self, filepath: str) -> ToolResult:
        self.exists_checks.append(filepath)
        exists = filepath in self.files
        return ToolResult(
            success=True,
            message="文件存在" if exists else "文件不存在",
            data={"filepath": filepath, "exists": exists},
        )

    async def write_file(self, filepath: str, content: str, **_kwargs) -> ToolResult:
        self.writes.append(filepath)
        if filepath in self.fail_on:
            return ToolResult(success=False, message="disk full", data=None)
        self.files[filepath] = content
        return ToolResult(success=True, message="ok", data={"filepath": filepath})


def _skill(*resources: SkillResource, slug: str = "report-writer") -> Skill:
    return Skill(
        id="skill-1",
        name="Report writer",
        slug=slug,
        system_prompt="Write reports.",
        resources=list(resources),
    )


def test_content_resource_maps_to_stable_sandbox_path() -> None:
    skill = _skill(SkillResource(name="outline.md", kind="template", content="# Outline"))

    placements = place_resources(skill)

    assert len(placements) == 1
    assert placements[0].path == f"{SKILL_RESOURCE_ROOT}/report-writer/outline.md"
    assert placements[0].content == "# Outline"
    assert placements[0].reason is None


def test_root_is_inside_sandbox_home() -> None:
    assert SKILL_RESOURCE_ROOT.startswith("/home/ubuntu/")


@pytest.mark.parametrize("name", ["", ".", "..", "../etc/passwd", "a/b", "a\\b", ".hidden", "x\0y"])
def test_unsafe_resource_name_is_unavailable(name: str) -> None:
    skill = _skill(SkillResource(name=name, content="x"))

    (placement,) = place_resources(skill)

    assert placement.path is None
    assert placement.reason is not None
    assert "name" in placement.reason


def test_duplicate_resource_name_is_unavailable_once() -> None:
    skill = _skill(
        SkillResource(name="a.txt", content="first"),
        SkillResource(name="a.txt", content="second"),
    )

    first, second = place_resources(skill)

    assert first.path is not None
    assert second.path is None
    assert "duplicate" in (second.reason or "")


def test_path_only_resource_is_unavailable_with_reason() -> None:
    skill = _skill(SkillResource(name="spec", kind="reference", path="s3://bucket/spec.pdf"))

    (placement,) = place_resources(skill)

    assert placement.path is None
    assert placement.content is None
    assert "s3://bucket/spec.pdf" in (placement.reason or "")


def test_content_wins_over_path_when_both_present() -> None:
    skill = _skill(SkillResource(name="spec.md", path="s3://x", content="inline body"))

    (placement,) = place_resources(skill)

    assert placement.path == f"{SKILL_RESOURCE_ROOT}/report-writer/spec.md"


def test_unsafe_slug_falls_back_to_skill_id() -> None:
    skill = _skill(SkillResource(name="a.md", content="x"), slug="../escape")

    (placement,) = place_resources(skill)

    assert placement.path == f"{SKILL_RESOURCE_ROOT}/skill-1/a.md"


def test_render_active_lists_real_paths_and_no_inline_marker() -> None:
    skill = _skill(
        SkillResource(name="outline.md", kind="template", content="# Outline"),
        SkillResource(name="spec", kind="reference", path="s3://bucket/spec.pdf"),
    )

    rendered = render_active(skill)

    assert "inline:" not in rendered
    assert f"- [template] outline.md: {SKILL_RESOURCE_ROOT}/report-writer/outline.md" in rendered
    assert "- [reference] spec: unavailable (" in rendered
    assert "s3://bucket/spec.pdf" in rendered


def test_render_active_without_resources_has_no_index() -> None:
    rendered = render_active(_skill())

    assert "skill resources" not in rendered.lower()


async def test_delivery_writes_once_and_second_call_performs_no_writes() -> None:
    skill = _skill(
        SkillResource(name="outline.md", kind="template", content="# Outline"),
        SkillResource(name="run.sh", kind="script", content="echo hi"),
        SkillResource(name="spec", kind="reference", path="s3://bucket/spec.pdf"),
    )
    sandbox = _FakeSandbox()

    written = await deliver_skill_resources(sandbox, skill)

    assert written == 2
    base = f"{SKILL_RESOURCE_ROOT}/report-writer"
    assert sandbox.files[f"{base}/outline.md"] == "# Outline"
    assert sandbox.files[f"{base}/run.sh"] == "echo hi"
    marker = f"{base}/.delivered-{resource_digest(skill)}"
    assert marker in sandbox.files
    # Marker is written last so a partial delivery never looks complete.
    assert sandbox.writes[-1] == marker

    sandbox.writes.clear()
    assert await deliver_skill_resources(sandbox, skill) == 0
    assert sandbox.writes == []


async def test_changed_content_yields_new_marker_and_rewrites() -> None:
    sandbox = _FakeSandbox()
    first = _skill(SkillResource(name="a.md", content="v1"))
    second = _skill(SkillResource(name="a.md", content="v2"))

    await deliver_skill_resources(sandbox, first)
    sandbox.writes.clear()

    assert await deliver_skill_resources(sandbox, second) == 1
    assert sandbox.files[f"{SKILL_RESOURCE_ROOT}/report-writer/a.md"] == "v2"
    assert resource_digest(first) != resource_digest(second)


async def test_skill_without_deliverable_resources_touches_no_sandbox() -> None:
    sandbox = _FakeSandbox()
    skill = _skill(SkillResource(name="spec", path="s3://bucket/spec.pdf"))

    assert await deliver_skill_resources(sandbox, skill) == 0
    assert sandbox.writes == []
    assert sandbox.exists_checks == []


async def test_failed_write_raises_and_leaves_no_marker() -> None:
    skill = _skill(SkillResource(name="a.md", content="x"))
    sandbox = _FakeSandbox()
    sandbox.fail_on.add(f"{SKILL_RESOURCE_ROOT}/report-writer/a.md")

    with pytest.raises(RuntimeError, match=r"a\.md"):
        await deliver_skill_resources(sandbox, skill)

    assert not any(".delivered-" in path for path in sandbox.files)
