from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from app.domain.json_values import JsonValue
from app.domain.models.skill import SkillAgentParams, SkillResource
from app.domain.services.skills.skill_import import metadata_problem
from app.domain.services.skills.skill_loader import MAX_SKILL_RENDERED_CHARS


def _checked_metadata(value):
    """Same metadata bounds as SKILL.md import (JSON values, nesting, 8 KiB)."""
    if value is None:
        return value
    problem = metadata_problem(value)
    if problem is not None:
        raise ValueError(problem)
    return value


class SkillCreateRequest(BaseModel):
    name: str
    slug: str = ""
    description: str = ""
    icon: str = "🤖"
    category: str = "general"
    system_prompt: str = Field(default="", max_length=MAX_SKILL_RENDERED_CHARS)
    body: str = Field(default="", max_length=MAX_SKILL_RENDERED_CHARS)
    resources: list[SkillResource] = Field(default_factory=list)
    # None=不限制 / []=禁全部（D11）
    allowed_tools: list[str] | None = None
    mcp_server_refs: list[str] = Field(default_factory=list)
    a2a_server_refs: list[str] = Field(default_factory=list)
    recommended_model_id: str | None = None
    agent_params: SkillAgentParams = Field(default_factory=SkillAgentParams)
    examples: list[str] = Field(default_factory=list)
    # 保留字段：执行路径不消费（P3-11 文档标注）。
    override_base_rules: bool = False
    source_format: str = "native"
    enabled: bool = True
    # agentskills.io SKILL.md 互操作字段（P3-11），不影响执行。
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    license: str | None = Field(default=None, max_length=255)

    _metadata_bounds = field_validator("metadata")(_checked_metadata)


class SkillUpdateRequest(BaseModel):
    name: str | None = None
    slug: str | None = None
    description: str | None = None
    icon: str | None = None
    category: str | None = None
    system_prompt: str | None = Field(default=None, max_length=MAX_SKILL_RENDERED_CHARS)
    body: str | None = Field(default=None, max_length=MAX_SKILL_RENDERED_CHARS)
    resources: list[SkillResource] | None = None
    allowed_tools: list[str] | None = None
    mcp_server_refs: list[str] | None = None
    a2a_server_refs: list[str] | None = None
    recommended_model_id: str | None = None
    agent_params: SkillAgentParams | None = None
    examples: list[str] | None = None
    override_base_rules: bool | None = None
    source_format: str | None = None
    enabled: bool | None = None
    metadata: dict[str, JsonValue] | None = None
    license: str | None = Field(default=None, max_length=255)

    _metadata_bounds = field_validator("metadata")(_checked_metadata)


class SkillResponse(BaseModel):
    id: str
    name: str
    slug: str
    description: str
    icon: str
    category: str
    system_prompt: str
    body: str = ""
    resources: list[SkillResource] = Field(default_factory=list)
    # None=不限制 / []=禁全部（D11）；UI 据此提示"未限制工具"。
    allowed_tools: list[str] | None = None
    mcp_server_refs: list[str] = Field(default_factory=list)
    a2a_server_refs: list[str] = Field(default_factory=list)
    recommended_model_id: str | None
    agent_params: SkillAgentParams
    examples: list[str]
    override_base_rules: bool = False
    source_format: str = "native"
    is_builtin: bool
    enabled: bool
    visibility: str = "global"
    owner_user_id: str | None = None
    team_id: str | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    license: str | None = None
    created_at: datetime
    updated_at: datetime


class SkillListResponse(BaseModel):
    skills: list[SkillResponse]


class SkillSummaryResponse(BaseModel):
    id: str
    name: str
    icon: str
    examples: list[str] = Field(default_factory=list)


class SkillImportRequest(BaseModel):
    content: str = Field(max_length=512 * 1024)
    slug: str = ""
