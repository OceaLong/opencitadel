import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.application.services.session_service import SessionService
from app.domain.errors import NotFoundError
from app.domain.models.session_mode import SessionMode


async def _create_kb_agent_session():
    uow = MagicMock()
    uow.__aenter__ = AsyncMock(return_value=uow)
    uow.__aexit__ = AsyncMock(return_value=None)
    uow.commit = AsyncMock()
    uow.session.save = AsyncMock()
    uow.knowledge_base.get_kb = AsyncMock(return_value=MagicMock())

    service = SessionService(
        uow_factory=lambda: uow,
        sandbox_factory=MagicMock(),
        run_projection=AsyncMock(),
        session_list_publisher=AsyncMock(),
    )
    session = await service.create_session(
        knowledge_base_id="kb-1",
        mode=SessionMode.AGENT,
    )

    return session, uow


def test_create_kb_agent_session_preserves_agent_mode():
    """Catches creation silently downgrading a selected KB Agent session to Ask."""
    session, uow = asyncio.run(_create_kb_agent_session())

    assert session.mode == SessionMode.AGENT
    assert uow.session.save.await_args.args[0].mode == SessionMode.AGENT


def test_missing_session_files_are_a_controlled_not_found() -> None:
    uow = MagicMock()
    uow.__aenter__ = AsyncMock(return_value=uow)
    uow.__aexit__ = AsyncMock(return_value=None)
    uow.session.get_files = AsyncMock(return_value=None)
    service = SessionService(
        uow_factory=lambda: uow,
        sandbox_factory=MagicMock(),
        run_projection=AsyncMock(),
        session_list_publisher=AsyncMock(),
    )

    with pytest.raises(NotFoundError, match="会话不存在"):
        asyncio.run(service.get_session_files("missing-session"))


def _skill_uow(known: set[str]):
    from app.domain.models.session import Session

    uow = MagicMock()
    uow.__aenter__ = AsyncMock(return_value=uow)
    uow.__aexit__ = AsyncMock(return_value=None)
    uow.commit = AsyncMock()
    uow.session.save = AsyncMock()
    uow.session.get_by_id = AsyncMock(return_value=Session(id="s-1"))
    uow.session.update_session_config = AsyncMock()

    async def get_skill(skill_id, scope=None):
        return MagicMock() if skill_id in known else None

    uow.skill.get_by_id = get_skill
    service = SessionService(
        uow_factory=lambda: uow,
        sandbox_factory=MagicMock(),
        run_projection=AsyncMock(),
        session_list_publisher=AsyncMock(),
    )
    return service, uow


def test_p3_create_session_with_bindings_projects_the_primary_to_skill_id():
    from app.domain.models.skill import SkillBinding

    service, uow = _skill_uow({"a", "b"})
    session = asyncio.run(
        service.create_session(
            skill_bindings=[SkillBinding(skill_id="a"), SkillBinding(skill_id="b", primary=True)]
        )
    )
    saved = uow.session.save.await_args.args[0]
    assert saved.skill_id == session.skill_id == "b"
    assert [(item.skill_id, item.primary) for item in saved.skill_bindings] == [
        ("a", False),
        ("b", True),
    ]


def test_p3_old_client_skill_id_still_creates_a_primary_binding():
    service, uow = _skill_uow({"a"})
    asyncio.run(service.create_session(skill_id="a"))
    saved = uow.session.save.await_args.args[0]
    assert saved.skill_id == "a"
    assert saved.skill_bindings[0].primary is True


def test_p3_bindings_reject_unknown_skills_two_primaries_and_conflicting_skill_id():
    from app.domain.errors import BadRequestError
    from app.domain.models.skill import SkillBinding

    service, uow = _skill_uow({"a", "b"})
    with pytest.raises(NotFoundError):
        asyncio.run(service.create_session(skill_bindings=[SkillBinding(skill_id="ghost")]))
    with pytest.raises(BadRequestError, match="at most one primary"):
        asyncio.run(
            service.update_session_config(
                "s-1",
                skill_bindings=[
                    SkillBinding(skill_id="a", primary=True),
                    SkillBinding(skill_id="b", primary=True),
                ],
            )
        )
    with pytest.raises(BadRequestError, match="disagree"):
        asyncio.run(
            service.update_session_config(
                "s-1", skill_id="a", skill_bindings=[SkillBinding(skill_id="b", primary=True)]
            )
        )
    uow.session.update_session_config.assert_not_awaited()
    asyncio.run(
        service.update_session_config(
            "s-1", skill_id="a", skill_bindings=[SkillBinding(skill_id="b")]
        )
    )
    written = uow.session.update_session_config.await_args.kwargs["skill_bindings"]
    assert [(item.skill_id, item.primary) for item in written] == [("a", True), ("b", False)]


@pytest.mark.parametrize("path", ["create", "update", "import"])
def test_p3_skill_api_refuses_instructions_admission_would_refuse(path):
    from app.application.services.skill_service import SkillService
    from app.domain.errors import BadRequestError
    from app.domain.models.skill import Skill, SkillResource
    from app.domain.services.skills.skill_loader import MAX_SKILL_RENDERED_CHARS

    uow = MagicMock()
    uow.__aenter__ = AsyncMock(return_value=uow)
    uow.__aexit__ = AsyncMock(return_value=None)
    uow.skill.save = AsyncMock()
    service = SkillService(uow_factory=lambda: uow)
    # Each part fits alone; system prompt + body + resource index together do not.
    half = MAX_SKILL_RENDERED_CHARS // 2
    skill = Skill(
        name="big",
        slug="big",
        system_prompt="s" * half,
        body="b" * half,
        resources=[SkillResource(name="r.md", content="x")],
    )
    call = {
        "create": lambda: service.create_skill(skill, allow_global_mutation=True),
        "update": lambda: service.update_skill("id", skill),
        "import": lambda: service.import_from_markdown("---\nname: big\n---\n" + "b" * (2 * half)),
    }[path]
    with pytest.raises(BadRequestError, match="exceed"):
        asyncio.run(call())
    uow.skill.save.assert_not_awaited()
