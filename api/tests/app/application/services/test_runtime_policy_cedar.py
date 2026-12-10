"""Cedar revision validation, publication and simulation (application layer)."""

import pytest
from pydantic import ValidationError

from app.application.services.policy_simulation_service import (
    PolicySimulationService,
    SimulateSubject,
)
from app.domain.errors import ForbiddenError
from app.domain.models.scope import Principal
from app.domain.models.user import GlobalRole
from app.domain.runtime_policy import (
    CEDAR_SCHEMA_DIGEST,
    CedarPolicyInvalidError,
    ExecutionPolicy,
    GovernanceExecutionPolicy,
    cedar_revision_digest,
    initial_execution_policy,
)
from app.domain.services.policy.baseline import BASELINE_POLICY_TEXT, effective_policy_text
from tests.app.runtime_policy_cedar_support import READ_ONLY_TOOL, cedar_service

ADMIN = Principal(user_id="admin-1", global_role=GlobalRole.ADMIN)
AUDITOR = Principal(user_id="auditor-1", global_role=GlobalRole.AUDITOR)
MEMBER = Principal(user_id="member-1")

CUSTOM_TEXT = """
@id("custom.invoke")
permit(principal, action, resource) when { context.stage == "invoke" };
@id("custom.single")
permit(principal, action, resource) when { context.stage == "single_approval" };
"""


def test_governance_defaults_ride_on_execution_policy_and_seed() -> None:
    governance = ExecutionPolicy().governance
    assert governance == GovernanceExecutionPolicy()
    assert (governance.tiers, governance.self_approval, governance.quorum) == (
        "baseline",
        "policy",
        2,
    )
    # Task 11 ruling: cancel_run (pre-governance behaviour) is the default.
    assert governance.on_expire == "cancel_run"
    assert governance.escalation.at_fraction == 0.75
    assert governance.escalation.chain == ("approver_group", "team_owner", "webhook")
    assert governance.escalation.webhook_url is None
    assert (governance.require_preview, governance.cedar_revision_digest) == (False, None)
    assert initial_execution_policy().governance == GovernanceExecutionPolicy()
    with pytest.raises(ValidationError):
        GovernanceExecutionPolicy(quorum=1)
    with pytest.raises(ValidationError):
        GovernanceExecutionPolicy(escalation={"at_fraction": 1.0})


async def test_publish_cedar_creates_revision_and_updates_execution_digest() -> None:
    service, repository, audit, publisher = cedar_service()
    before = repository.active_execution

    active = await service.publish_cedar(
        text=CUSTOM_TEXT,
        note="tighten tool approvals",
        actor_user_id="admin-1",
        expected_head_version=before.head.version,
        expected_active_revision_id=before.revision.id,
    )

    digest = cedar_revision_digest(CUSTOM_TEXT)
    assert active.revision.policy.governance.cedar_revision_digest == digest
    assert active.head.version == before.head.version + 1
    # Everything except the Cedar reference is carried over from the base revision.
    assert active.revision.policy.model_dump(exclude={"governance"}) == (
        before.revision.policy.model_dump(exclude={"governance"})
    )
    revision = await service.get_cedar(digest)
    assert (revision.text, revision.schema_digest) == (CUSTOM_TEXT, CEDAR_SCHEMA_DIGEST)
    assert [log.action for log in audit.logs] == ["runtime_policy.cedar.publish"]
    assert audit.logs[0].metadata["cedar_digest"] == digest
    assert publisher.calls == 1


async def test_publish_rejects_invalid_text_422_with_errors() -> None:
    service, repository, audit, _ = cedar_service()
    active = repository.active_execution
    with pytest.raises(CedarPolicyInvalidError) as raised:
        await service.publish_cedar(
            text='@id("bad") permit(principal, action, resource) when { context.nope == 1 };',
            note="broken",
            actor_user_id="admin-1",
            expected_head_version=active.head.version,
            expected_active_revision_id=active.revision.id,
        )
    assert raised.value.status_code == 422
    errors = raised.value.data["errors"]
    assert errors
    assert all("`bad`" in message for message in errors)
    assert errors == sorted(errors)
    assert repository.writes == 0
    assert audit.logs == []


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        ("permit(principal, action, resource);", "no @id"),
        (
            '@id("a") permit(principal, action, resource);\n@id("a") forbid(principal, action, resource);',
            "duplicate policy @id `a`",
        ),
        ("", "at least one policy"),
        ("permit(", "parse error"),
        ('@id("t") permit(principal == ?principal, action, resource);', "templates"),
    ],
)
async def test_validate_requires_stable_ids_and_static_policies(text: str, fragment: str) -> None:
    service, _, _, _ = cedar_service()
    errors = service.validate_cedar(text)
    assert any(fragment in message for message in errors), errors


async def test_validate_accepts_workspace_text_and_rejects_builtin_id_collisions() -> None:
    service, _, _, _ = cedar_service()
    assert service.validate_cedar(CUSTOM_TEXT) == ()
    # The workspace text is appended to the built-in text: reusing a built-in @id
    # (e.g. republishing the baseline itself) is rejected at publish.
    errors = service.validate_cedar(BASELINE_POLICY_TEXT)
    assert "policy @id `baseline.invoke` collides with a built-in policy @id" in errors


async def test_publish_rejects_text_over_256kib() -> None:
    service, repository, _, _ = cedar_service()
    active = repository.active_execution
    padding = "// " + "x" * (256 * 1024) + "\n"
    with pytest.raises(CedarPolicyInvalidError) as raised:
        await service.publish_cedar(
            text=padding + CUSTOM_TEXT,
            note="too large",
            actor_user_id="admin-1",
            expected_head_version=active.head.version,
            expected_active_revision_id=active.revision.id,
        )
    assert "262144" in raised.value.data["errors"][0]
    assert repository.writes == 0


async def test_create_execution_rejects_unknown_cedar_reference() -> None:
    service, repository, _, _ = cedar_service()
    active = repository.active_execution
    policy = ExecutionPolicy(
        governance=GovernanceExecutionPolicy(cedar_revision_digest="sha256:" + "a" * 64)
    )
    with pytest.raises(CedarPolicyInvalidError):
        await service.create_execution(
            policy=policy,
            expected_head_version=active.head.version,
            expected_active_revision_id=active.revision.id,
            note="dangling reference",
            actor_user_id="admin-1",
        )
    assert repository.writes == 0


async def test_current_cedar_falls_back_to_builtin_then_tracks_published() -> None:
    service, repository, _, _ = cedar_service()
    current = await service.get_current_cedar(actor=AUDITOR)
    assert (current.source, current.tiers, current.workspace_text, current.effective_text) == (
        "builtin",
        "baseline",
        None,
        BASELINE_POLICY_TEXT,
    )
    active = repository.active_execution
    await service.publish_cedar(
        text=CUSTOM_TEXT,
        note="custom",
        actor_user_id="admin-1",
        expected_head_version=active.head.version,
        expected_active_revision_id=active.revision.id,
    )
    current = await service.get_current_cedar(actor=ADMIN)
    effective = effective_policy_text(tiers="baseline", family="tool", workspace_text=CUSTOM_TEXT)
    assert (current.source, current.workspace_text, current.effective_text, current.digest) == (
        "published",
        CUSTOM_TEXT,
        effective,
        cedar_revision_digest(effective),
    )


async def test_member_read_of_policy_text_is_denied_and_audited() -> None:
    service, _, audit, _ = cedar_service()
    with pytest.raises(ForbiddenError):
        await service.get_current_cedar(actor=MEMBER)
    assert [log.action for log in audit.logs] == ["runtime_policy.cedar.read_denied"]
    assert audit.logs[0].actor_user_id == "member-1"


async def test_simulate_uses_builtin_baseline_without_side_effects() -> None:
    service, repository, audit, publisher = cedar_service()
    simulation = PolicySimulationService(runtime_policy=service)

    decision = await simulation.simulate(
        subject=SimulateSubject(action=READ_ONLY_TOOL), actor=ADMIN
    )

    assert decision.tier == "T0"
    assert decision.outcome == "allow"
    assert decision.matched_policy_ids == ("baseline.invoke", "baseline.auto.read_only_never")
    assert repository.writes == 0
    assert audit.logs == []
    assert publisher.calls == 0


REVIEW_SEARCH_TEXT = """
@id("custom.review_search")
forbid(principal, action, resource)
when { context.stage == "auto" && context.tool.name == "web_search" };
"""


async def test_simulate_uses_published_revision_and_draft_text() -> None:
    service, repository, _, _ = cedar_service()
    active = repository.active_execution
    await service.publish_cedar(
        text=REVIEW_SEARCH_TEXT,
        note="custom",
        actor_user_id="admin-1",
        expected_head_version=active.head.version,
        expected_active_revision_id=active.revision.id,
    )
    simulation = PolicySimulationService(runtime_policy=service)

    # The workspace forbid adds to the baseline: read-only web_search now needs approval.
    published = await simulation.simulate(
        subject=SimulateSubject(action=READ_ONLY_TOOL), actor=ADMIN
    )
    assert published.tier == "T1"
    assert "baseline.single.all" in published.matched_policy_ids
    effective = effective_policy_text(
        tiers="baseline", family="tool", workspace_text=REVIEW_SEARCH_TEXT
    )
    assert published.policy_revision_digest == cedar_revision_digest(effective)

    draft = await simulation.simulate(
        subject=SimulateSubject(action=READ_ONLY_TOOL, text=CUSTOM_TEXT),
        actor=ADMIN,
    )
    assert draft.tier == "T0"
    with pytest.raises(CedarPolicyInvalidError):
        await simulation.simulate(
            subject=SimulateSubject(action=READ_ONLY_TOOL, text="permit("), actor=ADMIN
        )
