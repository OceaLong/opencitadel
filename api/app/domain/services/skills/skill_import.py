"""Import Claude/Cursor/agentskills.io SKILL.md into OpenCitadel Skill model.

Parsing is defensive (P3-11): the document and its frontmatter are size
capped, YAML is read with a safe loader that refuses anchors/aliases (no
alias "billion laughs"), keeps timestamps as strings and accepts only JSON
values; ``metadata`` is bounded. A document over a cap or with aliases is
refused (``BadRequestError``); merely malformed YAML degrades to a body-only
import as before.
"""

from __future__ import annotations

import json
import math
import re

import yaml

from app.domain.errors import BadRequestError
from app.domain.models.skill import Skill
from app.domain.utils.slug import slugify

_FRONTMATTER_RE = re.compile(r"^---[ \t]*\n(.*?)\n---[ \t]*(?:\n(.*))?$", re.DOTALL)

MAX_SKILL_MD_CHARS = 512 * 1024
MAX_FRONTMATTER_CHARS = 16 * 1024
MAX_METADATA_BYTES = 8 * 1024
MAX_METADATA_DEPTH = 4
MAX_ALLOWED_TOOLS = 128
_MAX_NAME = 255
_MAX_DESCRIPTION = 4096
_MAX_LICENSE = 255
# metadata keys that map onto native Skill fields (export writes them there).
NATIVE_METADATA_KEYS = ("category", "icon", "examples")


class _NoAliasSafeLoader(yaml.SafeLoader):
    """SafeLoader without anchors/aliases and without implicit timestamps."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise BadRequestError("SKILL.md frontmatter must not use YAML aliases")
        event = self.peek_event()
        if getattr(event, "anchor", None) is not None:
            raise BadRequestError("SKILL.md frontmatter must not use YAML anchors")
        return super().compose_node(parent, index)


# Timestamps stay strings: frontmatter values must be JSON values.
_NoAliasSafeLoader.yaml_implicit_resolvers = {
    key: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _json_value(value: object, depth: int = 0) -> bool:
    if depth > MAX_METADATA_DEPTH:
        return False
    if value is None or isinstance(value, bool | int | str):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, list):
        return all(_json_value(item, depth + 1) for item in value)
    if isinstance(value, dict):
        return all(
            isinstance(key, str) and _json_value(item, depth + 1) for key, item in value.items()
        )
    return False


def _parse_frontmatter_block(block: str) -> dict[str, object]:
    """真 YAML 解析（D11）：支持列表等标量以外的声明，坏 YAML 视为无 frontmatter。"""
    if len(block) > MAX_FRONTMATTER_CHARS:
        raise BadRequestError("SKILL.md frontmatter is too large")
    try:
        data = yaml.load(block, Loader=_NoAliasSafeLoader)
    except yaml.YAMLError:
        return {}
    except RecursionError as error:
        raise BadRequestError("SKILL.md frontmatter is nested too deeply") from error
    if not isinstance(data, dict):
        return {}
    if not _json_value(data):
        raise BadRequestError("SKILL.md frontmatter must contain JSON values only")
    return data


def _parse_allowed_tools(raw: object) -> list[str] | None:
    """显式白名单语义：无声明 → None（不限制）；声明列表 → 逐项字符串化。

    也接受 Claude 风格的逗号分隔字符串（``allowed-tools: a, b``）。
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        items = [item.strip() for item in raw.split(",")]
        tools = [item for item in items if item]
    elif isinstance(raw, list):
        tools = [str(item).strip() for item in raw if str(item).strip()]
    else:
        return None
    if len(tools) > MAX_ALLOWED_TOOLS or any(len(tool) > _MAX_NAME for tool in tools):
        raise BadRequestError("SKILL.md allowed-tools is too large")
    return tools


def metadata_problem(raw: object) -> str | None:
    """Why ``raw`` is not acceptable skill metadata (shared by import and the API), or None."""
    if not isinstance(raw, dict):
        return "metadata must be a mapping"
    if not _json_value(raw):
        return "metadata must contain JSON values only (bounded nesting)"
    encoded = json.dumps(raw, ensure_ascii=False, sort_keys=True).encode()
    if len(encoded) > MAX_METADATA_BYTES:
        return "metadata is too large"
    return None


def _parse_metadata(raw: object) -> dict[str, object]:
    if raw is None:
        return {}
    problem = metadata_problem(raw)
    if problem is not None:
        raise BadRequestError(f"SKILL.md {problem}")
    return dict(raw)


def _text(meta: dict[str, object], key: str, limit: int) -> str:
    value = meta.get(key)
    if value is None:
        return ""
    text = str(value)
    if len(text) > limit:
        raise BadRequestError(f"SKILL.md {key} is too long")
    return text


def parse_skill_md(content: str, *, slug: str = "") -> Skill:
    """Parse SKILL.md with optional YAML frontmatter."""
    if len(content) > MAX_SKILL_MD_CHARS:
        raise BadRequestError("SKILL.md is too large")
    name = ""
    description = ""
    license_value: str | None = None
    allowed_tools: list[str] | None = None
    metadata: dict[str, object] = {}
    native: dict[str, object] = {}
    body = content.strip()
    match = _FRONTMATTER_RE.match(content.strip())
    if match:
        meta = _parse_frontmatter_block(match.group(1))
        name = _text(meta, "name", _MAX_NAME)
        description = _text(meta, "description", _MAX_DESCRIPTION)
        raw_tools = meta.get("allowed_tools", meta.get("allowed-tools"))
        allowed_tools = _parse_allowed_tools(raw_tools)
        license_value = _text(meta, "license", _MAX_LICENSE) or None
        metadata = _parse_metadata(meta.get("metadata"))
        native = _native_fields(metadata)
        metadata = {key: value for key, value in metadata.items() if key not in native}
        body = (match.group(2) or "").strip()
    return Skill(
        name=name or slug or "Imported Skill",
        slug=slug,
        description=description,
        system_prompt=name or description or "Imported skill instructions",
        body=body,
        allowed_tools=allowed_tools,
        source_format="claude_md",
        metadata=metadata,
        license=license_value,
        **native,
    )


def _native_fields(metadata: dict[str, object]) -> dict[str, object]:
    """``category`` / ``icon`` / ``examples`` metadata that fit the native fields."""
    native: dict[str, object] = {}
    category, icon, examples = (metadata.get(key) for key in NATIVE_METADATA_KEYS)
    if isinstance(category, str) and 0 < len(category) <= 64:
        native["category"] = category
    if isinstance(icon, str) and 0 < len(icon) <= 64:
        native["icon"] = icon
    if (
        isinstance(examples, list)
        and len(examples) <= 20
        and all(isinstance(item, str) for item in examples)
    ):
        native["examples"] = list(examples)
    return native


def import_skill_md(content: str, *, slug: str | None = None) -> Skill:
    skill = parse_skill_md(content, slug=slug or "")
    if not skill.slug:
        skill.slug = slugify(skill.name, fallback="skill")
    return skill
