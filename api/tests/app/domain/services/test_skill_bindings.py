"""P3-11 multi-skill bindings: primary projection, frozen catalog, skill_load, narrowing."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.application.execution.context_system_prompt import context_system_prompt
from app.application.execution.loaded_skills import (
    LOADED_SKILLS_INPUT,
    LoadedSkill,
    accumulate,
    loaded_skills,
    request_field,
    with_loaded_skills,
)
from app.application.execution.system_prompt import platform_system_prompt
from app.domain.execution.context_resources import (
    ContextSkillCatalogEntry,
    ContextSkillEvidence,
    skill_catalog,
    skill_content_digest,
)
from app.domain.models.session import Session
from app.domain.models.session_mode import SessionMode
from app.domain.models.skill import Skill, SkillBinding
from app.domain.services.skills.skill_loader import (
    SKILL_LOAD_TOOL,
    render_active,
    render_metadata,
)
from app.domain.services.tools.capability_policy import (
    PLATFORM_EXPOSURE_TIERS,
    READ_SAFE,
    SKILL_LOAD_READ,
    CapabilityPolicy,
)
from app.domain.services.tools.errors import ToolInvocationError
from app.domain.services.tools.skill_load_tool import LoadableSkill, SkillLoadTool
from app.infrastructure.models.session import SessionModel

PRIMARY = Skill(id="sk-primary", name="Primary", slug="primary", body="Primary body.")
SECOND = Skill(
    id="sk-second",
    name="Second",
    slug="second",
    description="second skill",
    body="Second body: only after loading.",
    allowed_tools=["kb_search", "shell"],
)
THIRD = Skill(id="sk-third", name="Third", slug="third", body="Third.", allowed_tools=["kb_search"])


def _payload(*listed: Skill, primary: Skill | None = PRIMARY) -> dict:
    payload: dict = {"session_id": "s-1", "mode": "agent"}
    if primary is not None:
        payload["skill_id"] = primary.id
        payload["_context_skill"] = ContextSkillEvidence(
            skill_id=primary.id,
            content_digest=skill_content_digest(primary),
            rendered=render_active(primary),
        ).model_dump(mode="json")
    if listed:
        payload["skill_bindings"] = [skill.id for skill in listed]
        payload["_context_skill_catalog"] = [
            ContextSkillCatalogEntry(
                skill_id=skill.id, name=skill.name, rendered=render_metadata(skill)
            ).model_dump(mode="json")
            for skill in listed
        ]
    return payload


# --- Session: skill_id is the primary binding's projection -----------------


def test_old_client_skill_id_becomes_the_single_primary_binding():
    session = Session(skill_id="a")
    assert session.skill_bindings == [SkillBinding(skill_id="a", primary=True)]

    session.set_skill_bindings([SkillBinding(skill_id="b"), SkillBinding(skill_id="c")])
    assert session.skill_id is None
    session.set_primary_skill("c")
    assert session.skill_id == "c"
    assert [(item.skill_id, item.primary) for item in session.skill_bindings] == [
        ("b", False),
        ("c", True),
    ]
    session.set_primary_skill("d")
    assert [(item.skill_id, item.primary) for item in session.skill_bindings] == [
        ("d", True),
        ("b", False),
        ("c", False),
    ]
    session.set_primary_skill(None)
    assert session.skill_id is None
    assert not any(item.primary for item in session.skill_bindings)
    assert session.loadable_skill_ids() == ["d", "b", "c"]


def test_new_client_bindings_fill_skill_id_and_allow_one_primary_only():
    session = Session(
        skill_bindings=[SkillBinding(skill_id="x"), SkillBinding(skill_id="y", primary=True)]
    )
    assert session.skill_id == "y"
    with pytest.raises(ValueError, match="at most one primary"):
        Session(
            skill_bindings=[
                SkillBinding(skill_id="x", primary=True),
                SkillBinding(skill_id="y", primary=True),
            ]
        )
    with pytest.raises(ValueError, match="repeat"):
        Session(skill_bindings=[SkillBinding(skill_id="x"), SkillBinding(skill_id="x")])


def test_orm_null_skill_id_leaves_no_primary_behind():
    # FK SET NULL (skill deleted) or an old client clearing skill_id.
    row = SessionModel(
        id="s-1",
        title="t",
        unread_message_count=0,
        latest_message="",
        skill_id=None,
        skill_bindings=[{"skill_id": "gone", "primary": True}, {"skill_id": "b", "primary": False}],
        thinking_enabled=False,
        mode="agent",
        operator_domains=[],
        status="pending",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    session = row.to_domain()
    assert session.skill_id is None
    assert [item.primary for item in session.skill_bindings] == [False, False]


# --- frozen catalog in the platform instructions ---------------------------


def test_p3_a26_primary_full_text_others_metadata_only():
    payload = _payload(SECOND, THIRD)
    system = context_system_prompt(payload, family="agent")
    assert render_active(PRIMARY) in system
    assert render_metadata(SECOND) in system
    assert render_metadata(THIRD) in system
    assert render_active(SECOND) not in system
    assert "Second body" not in system
    assert SKILL_LOAD_TOOL in system
    assert "Allowed tools: kb_search, shell" in render_metadata(SECOND)


def test_no_listed_skills_keeps_the_platform_prompt_byte_identical():
    single = _payload()
    assert context_system_prompt(single, family="agent") == (
        platform_system_prompt("agent") + "\n\n" + render_active(PRIMARY)
    )
    assert context_system_prompt({}, family="agent") == platform_system_prompt("agent")


def test_catalog_must_match_the_listed_ids_in_order():
    payload = _payload(SECOND, THIRD)
    assert [entry.skill_id for entry in skill_catalog(payload)] == [SECOND.id, THIRD.id]
    payload["_context_skill_catalog"].reverse()
    with pytest.raises(ValueError, match="CONTEXT_RESOURCE_IDENTITY_CONFLICT"):
        skill_catalog(payload)
    with pytest.raises(ValueError, match="CONTEXT_RESOURCE_IDENTITY_CONFLICT"):
        skill_catalog({**_payload(), "_context_skill_catalog": []})
    with pytest.raises(ValueError, match="CONTEXT_RESOURCE_IDENTITY_CONFLICT"):
        # The primary is never also listed.
        skill_catalog({**_payload(SECOND), "skill_bindings": [PRIMARY.id]})


def test_interop_fields_at_default_keep_the_skill_digest():
    plain = Skill(id="d", name="n", slug="n", body="b")
    legacy = plain.model_dump(
        mode="json", exclude={"created_at", "updated_at", "metadata", "license"}
    )
    from app.domain.execution.context_models import context_digest

    assert skill_content_digest(plain) == context_digest(legacy)
    assert skill_content_digest(
        plain.model_copy(update={"license": "MIT"})
    ) != skill_content_digest(plain)


# --- skill_load -------------------------------------------------------------


def _tool(skills: dict[str, Skill]) -> SkillLoadTool:
    async def lookup(skill_id):
        return skills.get(skill_id)

    return SkillLoadTool(
        (
            LoadableSkill(skill_id=SECOND.id, name=SECOND.name),
            LoadableSkill(skill_id=THIRD.id, name=THIRD.name),
        ),
        lookup,
    )


@pytest.mark.asyncio
async def test_skill_load_returns_full_text_and_trusted_kernel_state():
    tool = _tool({SECOND.id: SECOND, THIRD.id: THIRD})
    descriptor = tool.get_tool_descriptor(SKILL_LOAD_TOOL)
    assert descriptor.policy == SKILL_LOAD_READ
    assert PLATFORM_EXPOSURE_TIERS[SKILL_LOAD_TOOL].value == "core"

    result = await tool.invoke(SKILL_LOAD_TOOL, name="Second")
    # A short deterministic acknowledgement: the text enters later rounds as a
    # protected context source, not as tool output.
    assert result.data == {
        "name": "Second",
        "status": "loaded",
        "note": "Its instructions apply from the next step.",
        "content_digest": skill_content_digest(SECOND),
        "allowed_tools": ["kb_search", "shell"],
    }
    assert "Second body" not in str(result.data)
    assert tool.kernel_state(SKILL_LOAD_TOOL, result) == {
        "skill_loaded": {
            "skill_id": SECOND.id,
            "content_digest": skill_content_digest(SECOND),
            "allowed_tools": ["kb_search", "shell"],
        }
    }
    # Model-visible output never names the internal skill id.
    assert SECOND.id not in str(result.data)


@pytest.mark.asyncio
async def test_skill_load_refuses_unlisted_ambiguous_and_revoked_skills():
    tool = _tool({SECOND.id: SECOND})
    with pytest.raises(ToolInvocationError, match="SKILL_NOT_LISTED"):
        await tool.invoke(SKILL_LOAD_TOOL, name="Primary")
    with pytest.raises(ToolInvocationError, match="SKILL_NOT_LISTED"):
        await tool.invoke(SKILL_LOAD_TOOL, name="Third")  # disabled/revoked since admission

    async def lookup(skill_id):
        return SECOND

    twins = SkillLoadTool(
        (LoadableSkill(skill_id="a", name="Same"), LoadableSkill(skill_id="b", name="Same")),
        lookup,
    )
    with pytest.raises(ToolInvocationError, match="SKILL_NAME_AMBIGUOUS"):
        await twins.invoke(SKILL_LOAD_TOOL, name="Same")


@pytest.mark.asyncio
async def test_skill_load_refuses_instructions_over_the_primary_cap():
    from app.domain.services.skills.skill_loader import MAX_SKILL_RENDERED_CHARS

    huge = SECOND.model_copy(update={"body": "x" * (MAX_SKILL_RENDERED_CHARS + 1)})
    tool = _tool({SECOND.id: huge})
    with pytest.raises(ToolInvocationError, match="SKILL_TOO_LARGE"):
        await tool.invoke(SKILL_LOAD_TOOL, name="Second")
    assert tool.kernel_state(SKILL_LOAD_TOOL, None) is None


# --- loaded skills carried by the planner -----------------------------------


def _loaded(skill: Skill) -> dict:
    return {
        "skill_loaded": {
            "skill_id": skill.id,
            "content_digest": skill_content_digest(skill),
            "allowed_tools": skill.allowed_tools,
        }
    }


def test_accumulate_keeps_first_load_and_ignores_malformed_state():
    loaded = accumulate((), _loaded(SECOND))
    loaded = accumulate(loaded, _loaded(SECOND.model_copy(update={"body": "changed"})))
    loaded = accumulate(loaded, {"skill_loaded": {"skill_id": "x", "content_digest": "nope"}})
    loaded = accumulate(loaded, {"exposed_deferred_tools": ["y"]})
    assert loaded == (LoadedSkill(SECOND.id, skill_content_digest(SECOND), ("kb_search", "shell")),)
    assert request_field(()) == {}


def test_catalog_payload_takes_loaded_skills_only_from_the_planner_request():
    payload = _payload(SECOND, THIRD)
    smuggled = {**payload, LOADED_SKILLS_INPUT: [{"skill_id": SECOND.id}]}
    assert LOADED_SKILLS_INPUT not in with_loaded_skills(smuggled, {})
    loaded = accumulate(accumulate((), _loaded(SECOND)), _loaded(THIRD))
    merged = with_loaded_skills(payload, request_field(loaded))
    assert loaded_skills(merged) == loaded
    with pytest.raises(ValueError, match="SKILL_LOADED_STATE_INVALID"):
        # A loaded skill the Run never listed fails closed.
        loaded_skills(with_loaded_skills(_payload(THIRD), request_field(loaded)))


def test_loaded_allowlists_only_narrow():
    policy = CapabilityPolicy.for_mode(
        SessionMode.AGENT,
        allowed_tool_names=None,
        narrowed_by=[("kb_search", "shell", SKILL_LOAD_TOOL), ("kb_search", SKILL_LOAD_TOOL)],
    )
    assert policy.allows(READ_SAFE, tool_name="kb_search")
    assert not policy.allows(READ_SAFE, tool_name="shell")
    assert not policy.allows(READ_SAFE, tool_name="read_file")
    assert policy.allows(READ_SAFE, tool_name=SKILL_LOAD_TOOL)
    primary = CapabilityPolicy.for_mode(
        SessionMode.AGENT,
        allowed_tool_names=["read_file"],
        narrowed_by=[("read_file", "kb_search")],
    )
    assert not primary.allows(READ_SAFE, tool_name="kb_search")


@pytest.mark.parametrize(("version", "expected"), [(1, False), (2, False), (3, True), (4, True)])
def test_only_loading_pins_keep_listed_skills_at_admission(version, expected):
    from app.application.execution.admission import _loads_skills
    from tests.app.application.execution.test_agent_v3_decisions import _manifest

    manifest = _manifest(version)
    assert _loads_skills(manifest.pin, manifest) is expected
    assert _loads_skills(None, None) is False


@pytest.mark.asyncio
async def test_skill_load_shares_one_budget_with_primary_and_loaded_skills():
    from app.domain.services.skills.skill_loader import MAX_SKILL_RENDERED_CHARS
    from app.domain.services.tools.skill_load_tool import SKILL_BUDGET_EXCEEDED

    async def lookup(skill_id):
        return {SECOND.id: SECOND, THIRD.id: THIRD}[skill_id]

    entries = (
        LoadableSkill(skill_id=SECOND.id, name="Second"),
        LoadableSkill(skill_id=THIRD.id, name="Third"),
    )
    second = len(render_active(SECOND))
    full = SkillLoadTool(
        entries,
        lookup,
        budget_used=MAX_SKILL_RENDERED_CHARS - second + 1,
        already_loaded=frozenset({THIRD.id}),
    )
    with pytest.raises(ToolInvocationError, match=SKILL_BUDGET_EXCEEDED.split(":")[0]):
        await full.invoke(SKILL_LOAD_TOOL, name="Second")
    # Re-loading a skill already counted adds nothing.
    assert (await full.invoke(SKILL_LOAD_TOOL, name="Third")).success is True
    fits = SkillLoadTool(entries, lookup, budget_used=MAX_SKILL_RENDERED_CHARS - second)
    assert (await fits.invoke(SKILL_LOAD_TOOL, name="Second")).success is True
