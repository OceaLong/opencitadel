"""Private, producer-attested resource versions behind a formal context result."""

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.execution.context_models import context_digest
from app.domain.execution.definition import DefinitionValue, Digest
from app.domain.models.knowledge_citation import KnowledgeCitation


def memory_content_digest(entry):
    # Usage counters and ranking scores are mutable operational observations,
    # not revisions of the text or its authority.
    return context_digest(
        entry.model_dump(
            mode="json",
            include={
                "id",
                "scope",
                "session_id",
                "title",
                "content",
                "tags",
                "owner_user_id",
                "team_id",
                "source",
                "embedding_space_digest",
            },
        )
    )


class ContextMemoryVersion(DefinitionValue):
    entry_id: str = Field(min_length=1, max_length=255)
    content_digest: Digest
    embedding_space_digest: Digest | None = None

    @classmethod
    def from_entry(cls, entry):
        return cls(
            entry_id=entry.id,
            content_digest=memory_content_digest(entry),
            embedding_space_digest=entry.embedding_space_digest,
        )


class ContextMemoryEvidence(DefinitionValue):
    format_version: Literal[1] = 1
    query_digest: Digest
    query_embedding_space_digest: Digest | None = None
    entries: tuple[ContextMemoryVersion, ...] = Field(max_length=100)


class ContextMemoryRecall(ContextMemoryEvidence):
    content: str = Field(max_length=1048576)

    def evidence(self):
        return ContextMemoryEvidence.model_validate(self.model_dump(exclude={"content"}))


class ContextResourceEvidence(DefinitionValue):
    format_version: Literal[1] = 1
    memory: ContextMemoryEvidence | None = None
    knowledge: tuple["ContextKnowledgeVersion", ...] = Field(default=(), max_length=100)
    unresolved_sources: bool = False


class ContextKnowledgeVersion(DefinitionValue):
    knowledge_base_id: str = Field(min_length=1, max_length=255)
    version_id: str = Field(min_length=1, max_length=255)
    embedding_space_digest: Digest | None = None
    citations: tuple[KnowledgeCitation, ...] = Field(default=(), max_length=100)


class ContextSkillEvidence(DefinitionValue):
    skill_id: str = Field(min_length=1, max_length=255)
    content_digest: Digest
    rendered: str = Field(max_length=262144)


# Mirrors app.domain.models.session.MAX_SKILL_BINDINGS (no model import here).
_MAX_SKILL_BINDINGS = 16


class ContextSkillCatalogEntry(DefinitionValue):
    """One loadable (non-primary) skill frozen at admission: metadata only (P3-11)."""

    skill_id: str = Field(min_length=1, max_length=255)
    name: str = Field(max_length=255)
    # ``render_metadata`` text as listed in the platform instructions.
    rendered: str = Field(max_length=16384)


def skill_catalog_entry(skill):
    """A skill's loadable-catalog entry (its ``render_metadata`` listing)."""
    from app.domain.services.skills.skill_loader import render_metadata

    return ContextSkillCatalogEntry(
        skill_id=skill.id, name=skill.name, rendered=render_metadata(skill)
    )


def loadable_skill_ids(payload):
    """The Run input's loadable (non-primary) skill ids, validated (P3-11)."""
    ids = payload.get("skill_bindings")
    if ids is None:
        return ()
    if (
        not isinstance(ids, list)
        or not 0 < len(ids) <= _MAX_SKILL_BINDINGS
        # Skill ids enter ``skill:`` source ids, so they cannot contain ``:``.
        or any(not isinstance(item, str) or not item or ":" in item for item in ids)
        or len(set(ids)) != len(ids)
        or payload.get("skill_id") in ids
    ):
        raise ValueError("CONTEXT_RESOURCE_IDENTITY_CONFLICT")
    return tuple(ids)


def skill_catalog(payload):
    """The frozen loadable-skill catalog of a Run input, in binding order (P3-11)."""
    loadable = loadable_skill_ids(payload)
    raw = payload.get("_context_skill_catalog")
    if not loadable:
        if raw is not None:
            raise ValueError("CONTEXT_RESOURCE_IDENTITY_CONFLICT")
        return ()
    if not isinstance(raw, list):
        raise ValueError("CONTEXT_RESOURCE_IDENTITY_CONFLICT")  # noqa: TRY004 - typed context failure
    entries = tuple(ContextSkillCatalogEntry.model_validate(item) for item in raw)
    if tuple(entry.skill_id for entry in entries) != loadable:
        raise ValueError("CONTEXT_RESOURCE_IDENTITY_CONFLICT")
    return entries


def skill_content_digest(skill):
    # Include tool restrictions and ownership as well as rendered instructions.
    value = skill.model_dump(mode="json", exclude={"created_at", "updated_at"})
    # SKILL.md interop fields (P3-11) enter only when set, so a skill without
    # them keeps the digest it had before they existed.
    if value.get("metadata") == {}:
        value.pop("metadata")
    if value.get("license") is None:
        value.pop("license", None)
    return context_digest(value)


class ContextFileEvidence(DefinitionValue):
    file_id: str = Field(min_length=1, max_length=255)
    content_digest: Digest
    object_identity: UUID
    filename: str = Field(max_length=255)
    mime_type: str = Field(max_length=255)
    size: int = Field(ge=0, le=8388608)
    sandbox_path: str = Field(min_length=1, max_length=1024)
    representation: Literal["text", "image", "manifest"]
    object_ref: str | None = Field(default=None, max_length=2048)

    @model_validator(mode="after")
    def representation_reference(self):
        if (self.representation == "manifest") != (self.object_ref is None):
            raise ValueError("CONTEXT_ATTACHMENT_REFERENCE_INVALID")
        return self
