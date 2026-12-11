import uuid
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

from app.domain.json_values import JsonValue
from app.domain.utils.time_utils import utc_now


class ResourceVisibility(StrEnum):
    GLOBAL = "global"
    PRIVATE = "private"


class SkillResource(BaseModel):
    name: str = ""
    kind: Literal["template", "script", "reference"] = "reference"
    path: str | None = None
    content: str | None = None


class SkillAgentParams(BaseModel):
    """Execution settings applied when admitting an Agent Run."""

    max_iterations: int | None = Field(default=None, ge=1, le=100)
    max_retries: int | None = Field(default=None, ge=0, le=10)
    temperature_override: float | None = Field(default=None, ge=0, le=2)


class Skill(BaseModel):
    """Skill技能模板领域模型"""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str = ""
    slug: str = ""
    description: str = ""
    icon: str = "🤖"
    category: str = "general"
    system_prompt: str = ""
    body: str = ""
    resources: list[SkillResource] = Field(default_factory=list)
    # 工具白名单语义显式化（D11/P1-12）：None=不限制工具；[]=禁用全部工具。
    # 导入/创建路径必须显式选择，不再用空列表暗示"未声明"。
    allowed_tools: list[str] | None = None
    mcp_server_refs: list[str] = Field(default_factory=list)
    a2a_server_refs: list[str] = Field(default_factory=list)
    recommended_model_id: str | None = None
    agent_params: SkillAgentParams = Field(default_factory=SkillAgentParams)
    examples: list[str] = Field(default_factory=list)
    # 保留字段：执行路径不消费（只有评测侧读取），见 docs/architecture/agent-capabilities.md。
    override_base_rules: bool = False
    # agentskills.io SKILL.md 互操作（P3-11）：frontmatter ``metadata`` 原样往返；
    # ``license`` 可选。二者都不影响执行，只随导入/导出保存。
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    license: str | None = Field(default=None, max_length=255)
    source_format: Literal["native", "claude_md"] = "native"
    is_builtin: bool = False
    enabled: bool = True
    owner_user_id: str | None = None
    team_id: str | None = None
    visibility: str = ResourceVisibility.GLOBAL
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class SkillBinding(BaseModel):
    """One Skill bound to a session (P3-11).

    At most one binding of a session is ``primary``: its full text is inlined
    into the platform instructions (``Session.skill_id`` is its compatibility
    projection). The others are listed by metadata and loaded on demand with
    ``skill_load``.
    """

    skill_id: str = Field(min_length=1, max_length=255)
    primary: bool = False


class SkillSummary(BaseModel):
    """Skill摘要，用于会话详情返回"""

    id: str
    name: str
    icon: str = "🤖"
    examples: list[str] = Field(default_factory=list)
