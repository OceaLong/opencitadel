"""P3-11 agentskills.io SKILL.md export/import: round trip and defensive parsing."""

from __future__ import annotations

import pytest

from app.domain.errors import BadRequestError
from app.domain.models.skill import Skill
from app.domain.services.skills.skill_export import render_skill_md
from app.domain.services.skills.skill_import import (
    MAX_FRONTMATTER_CHARS,
    MAX_SKILL_MD_CHARS,
    parse_skill_md,
)

SKILL = Skill(
    id="sk-1",
    name="Release notes",
    slug="release-notes",
    description="Writes release notes: concise, user facing.",
    icon="📝",
    category="writing",
    body="# Steps\n\n1. Read the changelog.\n---\nNot frontmatter: a body rule.\n",
    allowed_tools=["read_file", "search_web"],
    examples=["Summarize v1.2", "Draft notes"],
    metadata={"version": "1.0", "author": "team", "released": "2026-01-02", "tags": ["a", "b"]},
    license="Apache-2.0",
)


def test_p3_skill_md_export_import_roundtrip_fields():
    text = render_skill_md(SKILL)
    assert text.startswith("---\nname: Release notes\n")
    imported = parse_skill_md(text, slug="release-notes")
    for field in ("name", "description", "allowed_tools", "metadata", "license"):
        assert getattr(imported, field) == getattr(SKILL, field), field
    for field in ("category", "icon", "examples"):
        assert getattr(imported, field) == getattr(SKILL, field), field
    assert imported.body == SKILL.body.strip()
    # Stable: exporting the import gives the same document.
    assert render_skill_md(imported) == text


def test_export_lists_allowed_tools_only_when_restricted_and_license_optional():
    open_skill = SKILL.model_copy(update={"allowed_tools": None, "license": None})
    text = render_skill_md(open_skill)
    assert "allowed-tools" not in text
    assert "license" not in text
    imported = parse_skill_md(text)
    assert imported.allowed_tools is None
    assert imported.license is None
    deny_all = parse_skill_md(render_skill_md(SKILL.model_copy(update={"allowed_tools": []})))
    assert deny_all.allowed_tools == []


def test_export_escapes_frontmatter_values_that_look_like_yaml_structure():
    tricky = SKILL.model_copy(
        update={
            "name": "a: b\n---\nname: injected",
            "description": "line\n...\nlicense: MIT",
            "metadata": {"key": "---", "yes": "no", "number": "1.0"},
            "body": "",
        }
    )
    imported = parse_skill_md(render_skill_md(tricky))
    assert imported.name == tricky.name
    assert imported.description == tricky.description
    assert imported.license == SKILL.license
    assert imported.metadata == tricky.metadata
    assert imported.body == ""


def test_import_refuses_yaml_aliases_and_anchors():
    bomb = "---\nname: x\nmetadata:\n  a: &a [lol, lol, lol]\n  b: [*a, *a, *a]\n---\nbody"
    with pytest.raises(BadRequestError, match=r"anchors|aliases"):
        parse_skill_md(bomb)


def test_import_caps_sizes_and_rejects_non_json_values():
    with pytest.raises(BadRequestError, match="too large"):
        parse_skill_md("x" * (MAX_SKILL_MD_CHARS + 1))
    with pytest.raises(BadRequestError, match="frontmatter is too large"):
        parse_skill_md("---\nname: x\ndescription: " + "y" * MAX_FRONTMATTER_CHARS + "\n---\nb")
    with pytest.raises(BadRequestError, match="metadata is too large"):
        parse_skill_md("---\nname: x\nmetadata:\n  blob: " + "z" * 9000 + "\n---\nb")
    with pytest.raises(BadRequestError, match="JSON values"):
        parse_skill_md("---\nname: x\nmetadata:\n  raw: !!binary aGVsbG8=\n---\nb")
    tools = "\n".join(f"  - t{i}" for i in range(200))
    with pytest.raises(BadRequestError, match="allowed-tools"):
        parse_skill_md(f"---\nname: x\nallowed-tools:\n{tools}\n---\nb")


def test_import_keeps_timestamps_as_strings_and_unknown_native_metadata():
    skill = parse_skill_md(
        "---\nname: x\nmetadata:\n  released: 2026-01-02\n  category: 7\n---\nbody"
    )
    assert skill.metadata == {"released": "2026-01-02", "category": 7}
    assert skill.category == "general"
    assert skill.body == "body"


def test_frontmatter_only_document_imports_with_empty_body():
    skill = parse_skill_md("---\nname: Only\nlicense: MIT\n---")
    assert (skill.name, skill.license, skill.body) == ("Only", "MIT", "")


def test_deeply_nested_frontmatter_is_a_bad_request_not_a_crash():
    nested = "[" * 5000 + "]" * 5000
    with pytest.raises(BadRequestError):
        parse_skill_md(f"---\nname: x\nmetadata:\n  deep: {nested}\n---\nb")


def test_export_failure_is_a_typed_client_error(monkeypatch):
    from app.domain.errors import ValidationError
    from app.domain.services.skills import skill_export

    monkeypatch.setattr(skill_export.yaml, "load", lambda *_args, **_kwargs: {"changed": True})
    with pytest.raises(ValidationError) as caught:
        render_skill_md(SKILL)
    assert caught.value.status_code == 422


def test_skill_api_metadata_uses_the_import_bounds():
    from pydantic import ValidationError as SchemaError

    from app.interfaces.schemas.skill import SkillCreateRequest, SkillUpdateRequest

    with pytest.raises(SchemaError, match="too large"):
        SkillCreateRequest(name="x", metadata={"blob": "z" * 9000})
    with pytest.raises(SchemaError, match="nesting"):
        SkillUpdateRequest(metadata={"a": {"b": {"c": {"d": {"e": {"f": 1}}}}}})
    with pytest.raises(SchemaError):
        SkillCreateRequest(name="x", body="y" * 262145)
    assert SkillUpdateRequest(metadata={"version": "1"}).metadata == {"version": "1"}
