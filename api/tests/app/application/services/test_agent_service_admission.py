from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.application.execution.public_projection import (
    PublicEventPage,
    PublicExecutionEvent,
)
from app.application.services.agent_service import AgentService
from app.domain.models.file import File
from app.domain.models.scope import OwnerScope
from app.domain.models.session import Session
from app.domain.models.skill import Skill, SkillAgentParams


class SessionRepository:
    def __init__(self, session):
        self.session = session
        self.config_updates = []
        self.files = []

    async def get_by_id(self, session_id, scope=None):
        return self.session if session_id == self.session.id else None

    async def lock_by_id(self, session_id, scope=None):
        return await self.get_by_id(session_id, scope=scope)

    async def update_session_config(self, session_id, **values):
        self.config_updates.append((session_id, values))

    async def update_latest_message(self, *_):
        return None

    async def save(self, session):
        self.session = session

    async def add_file(self, session_id, file):
        self.files.append((session_id, file))


class UnitOfWork:
    def __init__(self, session, skill, files=()):
        self.session = SessionRepository(session)
        self.skill = SimpleNamespace(get_by_id=self.get_skill)
        self.execution_commands = object()
        self._skill = skill
        self._files = {file.id: file for file in files}
        self.file = SimpleNamespace(get_by_id=self.get_file)

    async def get_skill(self, skill_id, scope=None):
        return self._skill if self._skill and self._skill.id == skill_id else None

    async def get_file(self, file_id, scope=None):
        return self._files.get(file_id)

    async def __aenter__(self):
        return self

    async def commit(self):
        return None

    async def __aexit__(self, *_):
        return None


class Admission:
    def __init__(self, definition=None):
        self.calls = []
        self.definition = definition

    async def admit(self, **kwargs):
        if "input_adapter" in kwargs:
            kwargs["private_input"] = await kwargs["input_adapter"](
                kwargs["private_input"], self.definition
            )
        self.calls.append(kwargs)
        return UUID("10000000-0000-0000-0000-000000000001")


class Projection:
    def __init__(self, admission):
        self.admission = admission

    async def list_events(self, **_):
        if not self.admission.calls:
            return PublicEventPage(events=(), next_cursor=None, prev_cursor=None, has_earlier=False)
        event = PublicExecutionEvent(
            cursor="cursor-1",
            event_id=UUID("20000000-0000-0000-0000-000000000001"),
            event_type="done",
            run_id=UUID("10000000-0000-0000-0000-000000000001"),
            stream_id="session-1",
            stream_version=1,
            payload={"status": "completed"},
            occurred_at=datetime.now(UTC),
        )
        return PublicEventPage(
            events=(event,), next_cursor=None, prev_cursor=None, has_earlier=False
        )


@pytest.mark.asyncio
async def test_context_boundary_is_frozen_under_lock_without_public_history_reads():
    from app.domain.execution.context_models import AcceptedContextCut
    from app.domain.execution.run import RunFamily
    from tests.app.application.execution.test_context_decisions import state_for

    session = Session(id="session-1", owner_user_id="user-1")
    uow = UnitOfWork(session, None)
    admission = Admission(state_for(RunFamily.AGENT).definition_manifest)
    calls = []
    request = uuid4()

    class Catalog:
        async def freeze(self, scope, collection, *, request_id):
            calls.append((scope.user_id, collection, request_id))
            return AcceptedContextCut(
                scope_key="user:user-1", collection_id="session-1", through_position=450
            )

    class NoHistoryProjection(Projection):
        async def list_events(self, **kwargs):
            assert not (kwargs.get("latest") is True and kwargs.get("limit") == 100)
            return await super().list_events(**kwargs)

    service = AgentService(
        uow_factory=lambda: uow,
        admission_service=admission,
        command_ingress=SimpleNamespace(),
        public_projection=NoHistoryProjection(admission),
        run_projection=SimpleNamespace(),
        context_sources_factory=lambda work: Catalog(),
        poll_interval_seconds=0.001,
        idle_timeout_seconds=0.01,
    )
    events = [
        event
        async for event in service.chat(
            "session-1",
            owner_scope=OwnerScope.personal("user-1"),
            message="new question",
            request_id=request,
        )
    ]
    assert events[-1].event_type == "done"
    assert calls == [("user-1", "session-1", request)]
    private = admission.calls[0]["private_input"]
    assert private["conversation"] == []
    assert private["_context_boundary"]["through_position"] == 450


@pytest.mark.asyncio
async def test_context_adapter_keeps_legacy_history_when_the_pinned_definition_is_legacy():
    from tests.app.domain.execution.test_definition import manifest

    session = Session(id="session-1", owner_user_id="user-1")
    uow = UnitOfWork(session, None)
    admission = Admission(manifest())
    calls = []

    class Catalog:
        async def freeze(self, *_args, **_kwargs):
            pytest.fail("a legacy definition must not acquire a private context cut")

        async def legacy_conversation(self, scope, collection):
            calls.append((scope.user_id, collection))
            return [{"role": "user", "content": "old legacy question"}]

    service = AgentService(
        uow_factory=lambda: uow,
        admission_service=admission,
        command_ingress=SimpleNamespace(),
        public_projection=Projection(admission),
        run_projection=SimpleNamespace(),
        context_sources_factory=lambda work: Catalog(),
        poll_interval_seconds=0.001,
        idle_timeout_seconds=0.01,
    )
    events = [
        event
        async for event in service.chat(
            "session-1",
            owner_scope=OwnerScope.personal("user-1"),
            message="new question",
            request_id=uuid4(),
        )
    ]
    assert events[-1].event_type == "done"
    assert calls == [("user-1", "session-1")]
    private = admission.calls[0]["private_input"]
    assert private["conversation"] == [{"role": "user", "content": "old legacy question"}]
    assert "_context_boundary" not in private


@pytest.mark.asyncio
async def test_skill_profile_is_frozen_into_run_admission():
    session = Session(id="session-1", owner_user_id="user-1")
    skill = Skill(
        id="skill-1",
        name="Auditor",
        slug="auditor",
        recommended_model_id="model-recommended",
        agent_params=SkillAgentParams(
            max_iterations=25,
            max_retries=4,
            temperature_override=0.1,
        ),
    )
    uow = UnitOfWork(session, skill)
    admission = Admission()
    service = AgentService(
        uow_factory=lambda: uow,
        admission_service=admission,
        command_ingress=SimpleNamespace(),
        public_projection=Projection(admission),
        run_projection=SimpleNamespace(),
        poll_interval_seconds=0.001,
        idle_timeout_seconds=0.01,
    )

    events = [
        event
        async for event in service.chat(
            "session-1",
            owner_scope=OwnerScope.personal("user-1"),
            message="audit",
            request_id=uuid4(),
            skill_id="skill-1",
        )
    ]

    assert [event.event_type for event in events] == ["done"]
    call = admission.calls[0]
    assert call["private_input"]["skill_id"] == "skill-1"
    assert call["private_input"]["model_id"] == "model-recommended"
    assert call["private_input"]["temperature_override"] == 0.1
    assert "memory_context" not in call["private_input"]
    assert "workflow" not in call


@pytest.mark.asyncio
async def test_attachments_are_owner_checked_frozen_and_bound_to_session():
    session = Session(id="session-1", owner_user_id="user-1")
    file = File(
        id="file-1",
        filename="../Quarterly report.pdf",
        mime_type="application/pdf",
        size=1234,
        owner_user_id="user-1",
    )
    uow = UnitOfWork(session, None, files=(file,))
    admission = Admission()
    service = AgentService(
        uow_factory=lambda: uow,
        admission_service=admission,
        command_ingress=SimpleNamespace(),
        public_projection=Projection(admission),
        run_projection=SimpleNamespace(),
        poll_interval_seconds=0.001,
        idle_timeout_seconds=0.01,
    )

    _ = [
        event
        async for event in service.chat(
            "session-1",
            owner_scope=OwnerScope.personal("user-1"),
            message="summarize",
            request_id=uuid4(),
            attachments=["file-1"],
        )
    ]

    call = admission.calls[0]
    assert call["public_input"]["attachments"] == [
        {
            "file_id": "file-1",
            "filename": "../Quarterly report.pdf",
            "mime_type": "application/pdf",
            "size": 1234,
        }
    ]
    assert call["private_input"]["attachments"][0]["sandbox_path"] == (
        "/home/ubuntu/uploads/file-1-Quarterly_report.pdf"
    )
    assert uow.session.files == [("session-1", file)]


@pytest.mark.asyncio
async def test_attachments_without_a_message_are_rejected():
    session = Session(id="session-1", owner_user_id="user-1")
    file = File(
        id="file-1",
        filename="report.pdf",
        mime_type="application/pdf",
        size=1234,
        owner_user_id="user-1",
    )
    admission = Admission()
    service = AgentService(
        uow_factory=lambda: UnitOfWork(session, None, files=(file,)),
        admission_service=admission,
        command_ingress=SimpleNamespace(),
        public_projection=Projection(admission),
        run_projection=SimpleNamespace(),
        poll_interval_seconds=0.001,
        idle_timeout_seconds=0.01,
    )

    with pytest.raises(ValueError, match="attachments require a message"):
        async for _ in service.chat(
            "session-1",
            owner_scope=OwnerScope.personal("user-1"),
            attachments=["file-1"],
        ):
            pass


@pytest.mark.asyncio
async def test_direct_chat_admission_rejects_blank_message() -> None:
    session = Session(id="session-1", owner_user_id="user-1")
    admission = Admission()
    service = AgentService(
        uow_factory=lambda: UnitOfWork(session, None),
        admission_service=admission,
        command_ingress=SimpleNamespace(),
        public_projection=Projection(admission),
        run_projection=SimpleNamespace(),
        poll_interval_seconds=0.001,
        idle_timeout_seconds=0.01,
    )

    with pytest.raises(ValueError, match="message must not be blank"):
        async for _ in service.chat(
            "session-1",
            owner_scope=OwnerScope.personal("user-1"),
            message=" \n\t ",
            request_id=uuid4(),
        ):
            pass

    assert admission.calls == []


@pytest.mark.asyncio
async def test_direct_chat_resume_rejects_turn_request_id() -> None:
    session = Session(id="session-1", owner_user_id="user-1")
    admission = Admission()
    service = AgentService(
        uow_factory=lambda: UnitOfWork(session, None),
        admission_service=admission,
        command_ingress=SimpleNamespace(),
        public_projection=Projection(admission),
        run_projection=SimpleNamespace(),
        poll_interval_seconds=0.001,
        idle_timeout_seconds=0.01,
    )

    with pytest.raises(
        ValueError,
        match="request_id is only valid when message is present",
    ):
        async for _ in service.chat(
            "session-1",
            owner_scope=OwnerScope.personal("user-1"),
            request_id=uuid4(),
        ):
            pass

    assert admission.calls == []


@pytest.mark.asyncio
async def test_chat_request_id_deduplicates_admission_and_blocks_parallel_run():
    session = Session(id="session-1", owner_user_id="user-1")
    uow = UnitOfWork(session, None)
    admission = Admission()
    service = AgentService(
        uow_factory=lambda: uow,
        admission_service=admission,
        command_ingress=SimpleNamespace(),
        public_projection=Projection(admission),
        run_projection=SimpleNamespace(),
        poll_interval_seconds=0.001,
        idle_timeout_seconds=0.01,
    )
    request_id = UUID("30000000-0000-0000-0000-000000000001")

    for _ in range(2):
        _ = [
            event
            async for event in service.chat(
                "session-1",
                owner_scope=OwnerScope.personal("user-1"),
                message="one logical turn",
                request_id=request_id,
            )
        ]

    assert len(admission.calls) == 1
    assert admission.calls[0]["idempotency_key"] == (f"session:session-1:request:{request_id}")
    assert session.active_execution_request_id == request_id
    assert session.active_execution_run_id == UUID("10000000-0000-0000-0000-000000000001")

    with pytest.raises(ValueError, match="already has an active Run"):
        async for _ in service.chat(
            "session-1",
            owner_scope=OwnerScope.personal("user-1"),
            message="parallel turn",
            request_id=uuid4(),
        ):
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("passthrough", "budgets", "admitted"),
    [
        ((True, True), (2048, 1024), True),
        ((True, True), ("adaptive", 2048), True),
        ((True, False), (2048, "adaptive"), False),
        ((True, True), (2048, None), False),
        # The Run's frozen output cap (context policy main output) must hold the budget.
        ((True, True), (2048, 4096), False),
        ((), (), False),
    ],
)
async def test_p3_thinking_requires_reasoning_passthrough_on_all_candidates(
    passthrough, budgets, admitted
):
    from app.domain.execution.context_models import AcceptedContextCut
    from app.domain.execution.run import RunFamily
    from app.domain.models.inference import InferenceCapabilities
    from tests.app.application.execution.test_context_decisions import state_for

    session = Session(id="session-1", owner_user_id="user-1", model_id="model-a")
    uow = UnitOfWork(session, None)
    admission = Admission(state_for(RunFamily.AGENT).definition_manifest)
    resolved = []

    class Catalog:
        async def freeze(self, *_args, **_kwargs):
            return AcceptedContextCut(
                scope_key="user:user-1", collection_id="session-1", through_position=1
            )

    async def candidates(scope, model_id):
        resolved.append((scope.user_id, model_id))
        return tuple(
            SimpleNamespace(
                capabilities=InferenceCapabilities(reasoning_passthrough=value),
                # An int is budget mode with that budget; "adaptive" / None as named.
                thinking_mode=(
                    None if budget is None else "adaptive" if budget == "adaptive" else "budget"
                ),
                thinking_budget_tokens=budget if isinstance(budget, int) else None,
            )
            for value, budget in zip(passthrough, budgets, strict=True)
        )

    service = AgentService(
        uow_factory=lambda: uow,
        admission_service=admission,
        command_ingress=SimpleNamespace(),
        public_projection=Projection(admission),
        run_projection=SimpleNamespace(),
        context_sources_factory=lambda work: Catalog(),
        reasoning_candidates=candidates,
        poll_interval_seconds=0.001,
        idle_timeout_seconds=0.01,
    )

    async def chat(**kwargs):
        return [
            event
            async for event in service.chat(
                "session-1",
                owner_scope=OwnerScope.personal("user-1"),
                message="new question",
                request_id=uuid4(),
                **kwargs,
            )
        ]

    if admitted:
        assert (await chat(thinking_enabled=True))[-1].event_type == "done"
        assert admission.calls[0]["private_input"]["thinking_enabled"] is True
    else:
        # Rejected as a combination; no candidate is silently dropped.
        with pytest.raises(ValueError, match=r"^CONTEXT_REASONING_PASSTHROUGH_UNSUPPORTED$"):
            await chat(thinking_enabled=True)
        assert admission.calls == []
    assert resolved == [("user-1", "model-a")]
    # Without thinking the candidate capabilities are irrelevant and never resolved.
    session.active_execution_run_id = None
    resolved.clear()
    admission.calls.clear()
    assert (await chat(thinking_enabled=False))[-1].event_type == "done"
    assert resolved == []


@pytest.mark.asyncio
async def test_p3_thinking_without_a_candidate_resolver_is_rejected_for_context_runs():
    from app.domain.execution.run import RunFamily
    from tests.app.application.execution.test_context_decisions import state_for

    session = Session(id="session-1", owner_user_id="user-1")
    uow = UnitOfWork(session, None)
    admission = Admission(state_for(RunFamily.AGENT).definition_manifest)

    class Catalog:
        async def freeze(self, *_args, **_kwargs):
            pytest.fail("rejected before the context cut is frozen")

    service = AgentService(
        uow_factory=lambda: uow,
        admission_service=admission,
        command_ingress=SimpleNamespace(),
        public_projection=Projection(admission),
        run_projection=SimpleNamespace(),
        context_sources_factory=lambda work: Catalog(),
        poll_interval_seconds=0.001,
        idle_timeout_seconds=0.01,
    )
    with pytest.raises(ValueError, match="CONTEXT_REASONING_PASSTHROUGH_UNSUPPORTED"):
        async for _ in service.chat(
            "session-1",
            owner_scope=OwnerScope.personal("user-1"),
            message="q",
            request_id=uuid4(),
            thinking_enabled=True,
        ):
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
async def test_p3_reasoning_candidates_cover_primary_and_every_eligible_fallback(fallback):
    from app.application.services.reasoning_candidates import ReasoningCandidates
    from app.domain.models.inference import InferenceCapabilities, InferenceProvider
    from app.domain.runtime_policy import ExecutionPolicy
    from tests.app.infrastructure.external.llm.inference_model_factory import resolved_chat_model

    def model(name, passthrough, **kwargs):
        value = resolved_chat_model(
            model_name=name,
            capabilities=InferenceCapabilities(reasoning_passthrough=passthrough),
            **kwargs,
        )
        return value.model_copy(update={"model": value.model.model_copy(update={"id": name})})

    primary = model("primary", True)
    same = model("same", False)
    keyless = model("keyless", False, credential=" ")
    other = model("other", True, provider=InferenceProvider.ANTHROPIC)

    class Models:
        async def resolve_chat(self, model_id, *, scope):
            assert model_id == "primary"
            return primary

        async def list_resolved_chat_models(self, *, scope):
            return [primary, same, keyless, other]

    resilience = ExecutionPolicy().model_resilience.model_copy(
        update={"fallback_enabled": fallback, "fallback_on_quota_exceeded": False}
    )
    policy = ExecutionPolicy().model_copy(update={"model_resilience": resilience})

    class Reader:
        async def active_execution(self, *, require_fresh, now):
            assert require_fresh
            return SimpleNamespace(revision=SimpleNamespace(policy=policy))

    capabilities = await ReasoningCandidates(models=Models(), policy_reader=Reader())(
        OwnerScope.personal("user-1"), "primary"
    )
    expected = [True, False] if fallback else [True]
    assert [item.capabilities.reasoning_passthrough for item in capabilities] == expected


@pytest.mark.asyncio
async def test_p3_loadable_bindings_reach_run_input_and_old_skill_id_keeps_them():
    from app.domain.models.skill import SkillBinding

    session = Session(
        id="session-1",
        owner_user_id="user-1",
        skill_bindings=[
            SkillBinding(skill_id="skill-1", primary=True),
            SkillBinding(skill_id="skill-2"),
            SkillBinding(skill_id="skill-off"),
        ],
    )
    skills = {
        "skill-1": Skill(id="skill-1", name="Primary", slug="primary"),
        "skill-2": Skill(id="skill-2", name="Second", slug="second"),
        "skill-off": Skill(id="skill-off", name="Off", slug="off", enabled=False),
    }
    uow = UnitOfWork(session, None)

    async def get_skill(skill_id, scope=None):
        return skills.get(skill_id)

    uow.skill = SimpleNamespace(get_by_id=get_skill)
    admission = Admission()
    service = AgentService(
        uow_factory=lambda: uow,
        admission_service=admission,
        command_ingress=SimpleNamespace(),
        public_projection=Projection(admission),
        run_projection=SimpleNamespace(),
        poll_interval_seconds=0.001,
        idle_timeout_seconds=0.01,
    )
    events = [
        event
        async for event in service.chat(
            "session-1",
            owner_scope=OwnerScope.personal("user-1"),
            message="go",
            request_id=uuid4(),
            # Old client: re-points the primary, keeps the other bindings.
            skill_id="skill-2",
        )
    ]
    assert [event.event_type for event in events] == ["done"]
    private = admission.calls[0]["private_input"]
    assert private["skill_id"] == "skill-2"
    # The disabled binding is not listed; the old primary becomes loadable.
    assert private["skill_bindings"] == ["skill-1"]
    saved = uow.session.session
    assert saved.skill_id == "skill-2"
    assert [(item.skill_id, item.primary) for item in saved.skill_bindings] == [
        ("skill-1", False),
        ("skill-2", True),
        ("skill-off", False),
    ]


@pytest.mark.asyncio
async def test_p3_no_loadable_bindings_leave_run_input_unchanged():
    session = Session(id="session-1", owner_user_id="user-1")
    uow = UnitOfWork(session, Skill(id="skill-1", name="S", slug="s"))
    admission = Admission()
    service = AgentService(
        uow_factory=lambda: uow,
        admission_service=admission,
        command_ingress=SimpleNamespace(),
        public_projection=Projection(admission),
        run_projection=SimpleNamespace(),
        poll_interval_seconds=0.001,
        idle_timeout_seconds=0.01,
    )
    async for _event in service.chat(
        "session-1",
        owner_scope=OwnerScope.personal("user-1"),
        message="go",
        request_id=uuid4(),
        skill_id="skill-1",
    ):
        pass
    assert "skill_bindings" not in admission.calls[0]["private_input"]
