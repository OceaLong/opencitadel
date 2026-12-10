"""A loaded skill's instructions as a protected context source (P3-11).

Preparation adds one kind ``skill`` source per skill the Run loaded in earlier
rounds (the planner passes them on the ``context.prepare`` request), each
``protected=True``: the compiler places it right after the platform
instructions (with the plan) and never hands it to compaction. The text is the
skill's current ``render_active`` rendering, admitted only when the skill is
one the Run's frozen catalog lists, is still visible and enabled, and its
current content digest equals the one recorded when it was loaded -- otherwise
``CONTEXT_RESOURCE_VERSION_CHANGED`` / ``CONTEXT_RESOURCE_AUTHORIZATION_REVOKED``
(the rule for the primary skill, unchanged).

The internal ``source_id`` is ``skill:<catalog position>:<skill id>:<content
digest>:<run id>``; the model-visible handle is ``skill:<catalog position>``
(Run-independent). Source validation recomputes the same source from the
owning Run's input and the skill's current version, so a later turn of the
session that keeps an earlier answer re-checks it without that Run's state.
Skills are instruction authority by design: the text is not fenced.
"""

from __future__ import annotations

from app.domain.execution.context_models import (
    ContextMessage,
    ContextSource,
    ContextSourceRef,
    context_digest,
)
from app.domain.execution.context_resources import skill_catalog
from app.domain.services.skills.skill_loader import render_active
from app.infrastructure.execution.context_skill_authority import validate_skill_version

PREFIX = "skill:"


def skill_text(name: str, rendered: str) -> str:
    return f"Loaded skill instructions ({name}):\n\n{rendered}"


def _source(position, skill, digest, *, run_id, scope_key, epoch) -> ContextSource:
    message = ContextMessage(role="user", content=skill_text(skill.name, render_active(skill)))
    messages_digest = context_digest([message.model_dump(mode="json")])
    return ContextSource(
        ref=ContextSourceRef(
            source_id=f"{PREFIX}{position}:{skill.id}:{digest}:{run_id}",
            scope_key=scope_key,
            run_id=run_id,
            kind="skill",
            digest=messages_digest,
            formal_position=0,
            authorization_epoch=epoch,
        ),
        messages=(message,),
        messages_digest=messages_digest,
        protected=True,
    )


def _position(payload, skill_id) -> int:
    for position, entry in enumerate(skill_catalog(payload)):
        if entry.skill_id == skill_id:
            return position
    raise ValueError("CONTEXT_RESOURCE_IDENTITY_CONFLICT")


async def loaded_skill_sources(session, scope, payload, loaded, *, run_id, scope_key, epoch):
    """One protected source per loaded skill, in catalog order."""
    sources = []
    for item in sorted(loaded, key=lambda entry: _position(payload, entry.skill_id)):
        skill = await validate_skill_version(session, scope, item.skill_id, item.content_digest)
        sources.append(
            _source(
                _position(payload, item.skill_id),
                skill,
                item.content_digest,
                run_id=run_id,
                scope_key=scope_key,
                epoch=epoch,
            )
        )
    return sources


async def validate_skill_source(session, scope, payload, ref, *, scope_key, epoch) -> None:
    """Recompute a ``skill:`` source from its owning Run's input and the current skill."""
    try:
        _prefix, position, skill_id, digest, run_id = ref.source_id.split(":")
        position = int(position)
    except (ValueError, TypeError) as error:
        raise ValueError("CONTEXT_SOURCE_HANDLE_INVALID") from error
    if ref.kind != "skill" or ref.formal_position != 0 or run_id != str(ref.run_id):
        raise ValueError("CONTEXT_SOURCE_IDENTITY_CONFLICT")
    if _position(payload, skill_id) != position:
        raise ValueError("CONTEXT_SOURCE_IDENTITY_CONFLICT")
    skill = await validate_skill_version(session, scope, skill_id, digest)
    actual = _source(position, skill, digest, run_id=ref.run_id, scope_key=scope_key, epoch=epoch)
    if actual.ref != ref:
        raise ValueError("CONTEXT_SOURCE_IDENTITY_CONFLICT")


__all__ = ["PREFIX", "loaded_skill_sources", "skill_text", "validate_skill_source"]
