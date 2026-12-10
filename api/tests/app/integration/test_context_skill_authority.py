# ruff: noqa: F401,F811 -- owned PostgreSQL fixtures
"""Frozen selected instructions remain revocable at native dispatch and copied-content reads."""

import pytest
from sqlalchemy import text

from app.domain.models.resource_pin import ResourceIdentity, ResourceUnavailable
from tests.app.infrastructure.repositories.test_context_physical_dispatch import (
    budget_binding_fixture,
    compact_runtime,
    configurations,
    datasets,
    fresh_f07_database,
    isolated_database,
    object_sessions,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fresh_f07_database")]


@pytest.mark.parametrize("stage", ["model", "chunk"])
@pytest.mark.parametrize("change", ["none", "disable", "edit", "owner"])
@pytest.mark.parametrize(
    "compact_runtime",
    [
        {
            "ordinary": True,
            "ready": True,
            "real_preparation": True,
            "iterations": 1,
            "session_messages": 1,
            "capture_content": True,
            "skill_evidence": True,
            "context_policy": {"selected_sources": 8, "recent_units": 1},
            "provided_history": [
                {"role": "user" if i % 2 == 0 else "assistant", "content": f"Fact {i}"}
                for i in range(30)
            ],
        }
    ],
    indirect=True,
)
async def test_selected_skill_is_frozen_and_rechecked_before_native_send(
    compact_runtime, stage, change
):
    r = compact_runtime
    target = None
    for _ in range(100):
        await r.kernel.run_projector_once(r.scope, limit=100)
        decision = await r.kernel.run_decisions_once(limit=1)
        assert not decision.errors
        async with r.uow(r.auth) as work:
            target = (
                (
                    await work.db_session.execute(
                        text(
                            "SELECT activity_id,request_payload FROM execution_activity_tasks WHERE aggregate_id=:run AND status='pending' AND activity_type=:type ORDER BY created_at LIMIT 1"
                        ),
                        {
                            "run": str(r.binding.run_id),
                            "type": "model.call" if stage == "model" else "context.compact",
                        },
                    )
                )
                .mappings()
                .first()
            )
        if target:
            break
        result = await r.kernel.run_activities_once(limit=1)
        assert not result.failed
        assert not result.unknown
    assert target
    sent = len(r.sends)
    async with r.uow(r.auth) as work:
        originals = (
            (
                await work.db_session.execute(
                    text(
                        'SELECT content_id,content_digest FROM execution_public_content WHERE run_id=:run AND context_dependencies @> \'[{"kind":"skill"}]\'::jsonb'
                    ),
                    {"run": r.binding.run_id},
                )
            )
            .mappings()
            .all()
        )
        assert originals
        if change != "none":
            sql = {
                "disable": "UPDATE skills SET enabled=false WHERE id='context-skill'",
                "edit": "UPDATE skills SET body='Renew instead' WHERE id='context-skill'",
                "owner": "UPDATE skills SET owner_user_id=NULL WHERE id='context-skill'",
            }[change]
            await work.db_session.execute(text(sql))
            await work.commit()
    result = await r.kernel.run_activities_once(limit=1)
    if change == "none":
        assert result.succeeded == 1
        assert len(r.sends) == sent + 1
        if stage == "model":
            system = r.responses.main[-1]["messages"][0]["content"]
            assert "Never renew ORD83; retain amount 7341." in system
            assert "Selected instructions survive compaction." in system
    else:
        assert result.failed == 1
        assert len(r.sends) == sent
        async with r.api_uow() as work:
            for row in originals:
                with pytest.raises(
                    ResourceUnavailable, match="copied context dependency unavailable"
                ):
                    await work.resource_pins.resolve(
                        r.scope,
                        ResourceIdentity(
                            resource_kind="execution_content",
                            resource_id=str(row["content_id"]),
                            resource_version=row["content_digest"],
                        ),
                    )


# --- P3-11 listed and loaded skills ------------------------------------------


@pytest.fixture
async def bound_skills(budget_binding_fixture):
    from types import SimpleNamespace

    from app.domain.models.authorization import AuthorizationContext
    from app.domain.models.skill import Skill

    _, scope, _, _, _, _, uow = budget_binding_fixture
    auth = AuthorizationContext.system("execution-kernel")
    skills = [
        Skill(
            id=f"p3-skill-{name}",
            name=name.title(),
            slug=f"p3-skill-{name}",
            owner_user_id=scope.user_id,
            visibility="private",
            body=f"{name} instructions",
            allowed_tools=tools,
        )
        for name, tools in (("primary", None), ("second", ["read_file"]), ("third", []))
    ]
    async with uow(auth) as work:
        for skill in skills:
            await work.skill.save(skill)
        await work.commit()
    return SimpleNamespace(uow=uow, auth=auth, scope=scope, skills=skills)


async def _frozen(value):
    from app.infrastructure.execution.context_skill_authority import freeze_context_skill

    primary, second, third = value.skills
    async with value.uow(value.auth) as work:
        return await freeze_context_skill(
            work=work,
            scope=value.scope,
            payload={
                "message": "m",
                "skill_id": primary.id,
                "skill_bindings": [second.id, third.id],
            },
        )


async def _loaded_sources(value, payload, digest_of, run_id):
    from app.application.execution.loaded_skills import LoadedSkill
    from app.infrastructure.execution.context_skill_source import loaded_skill_sources

    _, second, _ = value.skills
    async with value.uow(value.auth) as work:
        return await loaded_skill_sources(
            work.db_session,
            value.scope,
            payload,
            (LoadedSkill(second.id, digest_of, ("read_file",)),),
            run_id=run_id,
            scope_key=f"user:{value.scope.user_id}",
            epoch="a" * 64,
        )


@pytest.mark.parametrize("change", ["edit_metadata", "edit_body", "disable", "delete"])
async def test_p3_unloaded_listed_skill_change_never_fails_this_or_a_later_turn(
    bound_skills, change
):
    """The catalog is frozen metadata; an unloaded listed skill that changes is
    only no longer loadable. The platform source of the Run (validated again as
    an earlier turn's dependency) re-checks the primary and nothing else."""
    from app.application.execution.context_system_prompt import context_system_prompt
    from app.infrastructure.execution.context_skill_authority import validate_context_skill

    value = bound_skills
    payload = await _frozen(value)
    system = context_system_prompt(payload, family="agent")
    assert "primary instructions" in system
    assert "Name: Second" in system
    assert "second instructions" not in system
    sql = {
        "edit_metadata": "UPDATE skills SET description='renamed' WHERE id='p3-skill-third'",
        "edit_body": "UPDATE skills SET body='edited' WHERE id='p3-skill-third'",
        "disable": "UPDATE skills SET enabled=false WHERE id='p3-skill-third'",
        "delete": "DELETE FROM skills WHERE id='p3-skill-third'",
    }[change]
    async with value.uow(value.auth) as work:
        await work.db_session.execute(text(sql))
        await work.commit()
    async with value.uow(value.auth) as work:
        await validate_context_skill(work.db_session, value.scope, payload)
    # The frozen instructions (this turn and any later re-check) are unchanged.
    assert context_system_prompt(payload, family="agent") == system


@pytest.mark.parametrize("change", ["edit", "disable"])
async def test_p3_loaded_skill_digest_change_triggers_resource_version_changed(
    bound_skills, change
):
    from uuid import uuid4

    from app.domain.execution.context_resources import skill_content_digest
    from app.infrastructure.execution.context_skill_source import validate_skill_source

    value = bound_skills
    payload = await _frozen(value)
    second = value.skills[1]
    digest = skill_content_digest(second)
    run_id = uuid4()
    (source,) = await _loaded_sources(value, payload, digest, run_id)
    assert source.protected
    assert source.ref.kind == "skill"
    assert source.ref.source_id == f"skill:0:{second.id}:{digest}:{run_id}"
    assert "second instructions" in source.messages[0].content

    async with value.uow(value.auth) as work:
        sql = {
            "edit": "UPDATE skills SET body='renewed' WHERE id='p3-skill-second'",
            "disable": "UPDATE skills SET enabled=false WHERE id='p3-skill-second'",
        }[change]
        await work.db_session.execute(text(sql))
        await work.commit()
    expected = (
        "CONTEXT_RESOURCE_VERSION_CHANGED"
        if change == "edit"
        else "CONTEXT_RESOURCE_AUTHORIZATION_REVOKED"
    )
    # Typed ValueError codes: context.prepare fails with this failure code and
    # the planner fails the Run (non-retryable), never a crash loop.
    with pytest.raises(ValueError, match=expected):
        await _loaded_sources(value, payload, digest, run_id)
    async with value.uow(value.auth) as work:
        with pytest.raises(ValueError, match=expected):
            await validate_skill_source(
                work.db_session,
                value.scope,
                payload,
                source.ref,
                scope_key=source.ref.scope_key,
                epoch=source.ref.authorization_epoch,
            )


async def test_p3_earlier_turn_skill_source_revalidates_from_its_own_run_input(bound_skills):
    """A later turn keeps an earlier answer that loaded a skill: its source re-checks
    from the earlier Run's input and the current skill, whatever Run validates it."""
    from uuid import uuid4

    from app.application.execution.context_handles import local_handle
    from app.domain.execution.context_resources import skill_content_digest
    from app.infrastructure.execution.context_skill_source import validate_skill_source

    value = bound_skills
    payload = await _frozen(value)
    digest = skill_content_digest(value.skills[1])
    earlier, later = uuid4(), uuid4()
    (source,) = await _loaded_sources(value, payload, digest, earlier)
    (again,) = await _loaded_sources(value, payload, digest, later)
    # Run-specific ids, Run-independent model-visible handles and text.
    assert source.ref.source_id != again.ref.source_id
    assert local_handle(None, source.ref) == local_handle(None, again.ref) == "skill:0"
    assert source.messages == again.messages
    async with value.uow(value.auth) as work:
        await validate_skill_source(
            work.db_session,
            value.scope,
            payload,
            source.ref,
            scope_key=source.ref.scope_key,
            epoch=source.ref.authorization_epoch,
        )
        forged = source.ref.model_copy(
            update={"source_id": source.ref.source_id.replace("skill:0:", "skill:1:")}
        )
        with pytest.raises(ValueError, match="CONTEXT_SOURCE_IDENTITY_CONFLICT"):
            await validate_skill_source(
                work.db_session,
                value.scope,
                payload,
                forged,
                scope_key=source.ref.scope_key,
                epoch=source.ref.authorization_epoch,
            )
