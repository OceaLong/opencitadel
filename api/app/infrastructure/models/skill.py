from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ...domain.models.skill import Skill, SkillAgentParams, SkillResource
from .base import Base


class SkillORM(Base):
    """Skill ORM"""

    __tablename__ = "skills"
    __table_args__ = (
        # P3-11 (0069session_skill_bindings): SKILL.md metadata is a JSON object.
        CheckConstraint("jsonb_typeof(metadata) = 'object'", name="ck_skills_metadata_object"),
    )

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, server_default=text("''"))
    slug: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    description: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    icon: Mapped[str] = mapped_column(String(64), nullable=False, server_default=text("'🤖'"))
    category: Mapped[str] = mapped_column(
        String(128), nullable=False, server_default=text("'general'")
    )
    system_prompt: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    body: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    resources: Mapped[list[dict]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    # None=不限制 / []=禁全部（D11）：NULL 与空列表语义不同，列必须可空。
    allowed_tools: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    mcp_server_refs: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    a2a_server_refs: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    recommended_model_id: Mapped[str | None] = mapped_column(
        String(255),
        ForeignKey("inference_models.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    agent_params: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    examples: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    override_base_rules: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    source_format: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'native'")
    )
    # SKILL.md interop (P3-11, 0069session_skill_bindings). ``metadata`` is a
    # reserved declarative attribute name, so the attribute is skill_metadata.
    skill_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    license: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_builtin: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    owner_user_id: Mapped[str | None] = mapped_column(
        String(255),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    team_id: Mapped[str | None] = mapped_column(
        String(255),
        ForeignKey("teams.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    visibility: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'global'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP(0)")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP(0)")
    )

    @classmethod
    def from_domain(cls, skill: Skill) -> "SkillORM":
        return cls(
            id=skill.id,
            name=skill.name,
            slug=skill.slug,
            description=skill.description,
            icon=skill.icon,
            category=skill.category,
            system_prompt=skill.system_prompt,
            body=skill.body,
            resources=[r.model_dump() for r in skill.resources],
            allowed_tools=skill.allowed_tools,
            mcp_server_refs=skill.mcp_server_refs,
            a2a_server_refs=skill.a2a_server_refs,
            recommended_model_id=skill.recommended_model_id,
            agent_params=skill.agent_params.model_dump(),
            examples=skill.examples,
            override_base_rules=skill.override_base_rules,
            source_format=skill.source_format,
            skill_metadata=dict(skill.metadata),
            license=skill.license,
            is_builtin=skill.is_builtin,
            enabled=skill.enabled,
            owner_user_id=skill.owner_user_id,
            team_id=skill.team_id,
            visibility=skill.visibility.value
            if hasattr(skill.visibility, "value")
            else skill.visibility,
        )

    def to_domain(self) -> Skill:
        return Skill(
            id=self.id,
            name=self.name,
            slug=self.slug,
            description=self.description,
            icon=self.icon,
            category=self.category,
            system_prompt=self.system_prompt,
            body=self.body or "",
            resources=[SkillResource(**item) for item in (self.resources or [])],
            allowed_tools=self.allowed_tools,
            mcp_server_refs=self.mcp_server_refs or [],
            a2a_server_refs=self.a2a_server_refs or [],
            recommended_model_id=self.recommended_model_id,
            agent_params=SkillAgentParams(**(self.agent_params or {})),
            examples=self.examples or [],
            override_base_rules=self.override_base_rules,
            source_format=self.source_format or "native",
            metadata=self.skill_metadata or {},
            license=self.license,
            is_builtin=self.is_builtin,
            enabled=self.enabled,
            owner_user_id=self.owner_user_id,
            team_id=self.team_id,
            visibility=self.visibility,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )
