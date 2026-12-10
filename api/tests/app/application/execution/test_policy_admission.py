from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.application.execution.admission import RunAdmissionService
from app.domain.execution.commands import CommandEnvelope
from app.domain.execution.run import RunAggregate, RunFamily
from app.domain.models.scope import OwnerScope
from app.domain.runtime_policy import (
    ActiveExecutionPolicy,
    ActivityExecutionPolicy,
    AgentExecutionPolicy,
    ExecutionPolicy,
    ExecutionPolicyRevision,
    RuntimePolicyHead,
    policy_digest,
)

NOW = datetime(2026, 8, 26, 2, 0, tzinfo=UTC)


class _Objects:
    def __init__(self) -> None:
        self.payloads = []

    async def put_input(self, run_id, payload, **_ownership):
        del run_id
        self.payloads.append(payload)
        return "object://input", "sha256:" + "1" * 64


class _Commands:
    def __init__(self) -> None:
        self.commands = []
        self.contexts = []

    async def submit(self, command, context, *, sink=None) -> None:
        del sink
        self.commands.append(command)
        self.contexts.append(context)


class _PolicyHeads:
    def __init__(self, active: ActiveExecutionPolicy) -> None:
        self.active = active
        self.calls = []

    async def active_execution(self, *, require_fresh, now):
        self.calls.append((require_fresh, now))
        return self.active


def _active_execution() -> ActiveExecutionPolicy:
    policy = ExecutionPolicy(
        agent=AgentExecutionPolicy(max_iterations=8, max_retries=4),
        activity=ActivityExecutionPolicy(
            tool_timeout_seconds=17,
            mcp_connect_timeout_seconds=6,
        ),
    )
    execution_id = uuid4()
    operations_id = uuid4()
    head = RuntimePolicyHead(
        version=3,
        execution_revision_id=execution_id,
        operations_revision_id=operations_id,
        updated_by="admin-1",
        updated_at=NOW,
    )
    return ActiveExecutionPolicy(
        head=head,
        revision=ExecutionPolicyRevision(
            id=execution_id,
            sequence=3,
            schema_version=1,
            policy=policy,
            digest=policy_digest(1, policy),
            created_by="admin-1",
            note="admission test",
            created_at=NOW,
        ),
    )


@pytest.mark.asyncio
async def test_input_strategy_uses_the_same_pinned_definition_as_configuration_and_createrun():
    from tests.app.application.execution.test_context_decisions import state_for

    definition = state_for(RunFamily.AGENT).definition_manifest
    order, commands, objects = [], _Commands(), _Objects()

    async def resolve(**_kwargs):
        order.append("pin")
        return definition.pin, definition

    async def adapt(payload, selected):
        order.append("input")
        assert selected is definition
        return {**payload, "conversation": [], "strategy": selected.digest}

    async def configuration(_scope, _run, _policy, payload, _purpose, **_kwargs):
        order.append("configuration")
        assert payload["strategy"] == definition.digest
        assert payload["_execution_definition"] == definition.pin.model_dump(mode="json")

    admission = RunAdmissionService(
        command_ingress=commands,
        activity_objects=objects,
        policy_heads=_PolicyHeads(_active_execution()),
        definition_resolver=resolve,
        configuration_resolver=configuration,
        clock=lambda: NOW,
    )
    await admission.admit(
        family=RunFamily.AGENT,
        source_entity_type="session",
        source_entity_id="session-1",
        owner_scope=OwnerScope.personal("user-1"),
        private_input={"message": "question"},
        public_input={"message": "question"},
        input_adapter=adapt,
    )
    assert order == ["pin", "input", "configuration"]
    assert commands.commands[0].payload["definition_pin"] == definition.pin.model_dump(mode="json")
    assert objects.payloads[0]["strategy"] == definition.digest


@pytest.mark.asyncio
async def test_admission_injects_policy_snapshot_not_caller_input() -> None:
    commands = _Commands()
    policy_heads = _PolicyHeads(_active_execution())
    objects = _Objects()
    admission = RunAdmissionService(
        command_ingress=commands,
        activity_objects=objects,
        policy_heads=policy_heads,
        clock=lambda: NOW,
    )

    await admission.admit(
        family=RunFamily.AGENT,
        source_entity_type="session",
        source_entity_id="session-1",
        owner_scope=OwnerScope.personal("user-1"),
        private_input={"policy_snapshot": "caller-controlled"},
        public_input={"message": "hello"},
    )

    command = commands.commands[0]
    snapshot = command.payload["policy_snapshot"]
    assert snapshot["family"] == "agent"
    assert snapshot["snapshot_digest"].startswith("sha256:")
    assert snapshot["execution_revision_id"] == str(policy_heads.active.revision.id)
    assert "timeout_seconds" not in command.payload["semantic_payload"]
    assert "max_retries" not in command.payload["semantic_payload"]
    # Bind to the registry, not a literal: the orchestrator rejects any
    # submission that is not the latest registered version, so a pinned number
    # here would go green while every real CreateRun is refused (the exact
    # regression the 2026-09 baseline reset shipped once).
    assert command.command_schema_version == RunAggregate().command_registry.latest_version(
        "CreateRun"
    )
    # And the payload must actually parse at that version.
    RunAggregate().decide(
        RunAggregate().initial_state(str(command.run_id)),
        CommandEnvelope(
            command_id=command.command_id,
            command_type=command.command_type,
            command_schema_version=command.command_schema_version,
            stream_type="run",
            stream_id=str(command.run_id),
            expected_stream_version=0,
            owner_user_id="user-1",
            team_id=None,
            correlation_id=command.command_id,
            causation_id=None,
            issued_at=NOW,
            payload=command.payload,
        ),
    )
    assert policy_heads.calls == [(True, NOW)]
    assert objects.payloads == [
        {"policy_snapshot": "caller-controlled", "_execution_usage": {"purpose": "production"}}
    ]


@pytest.mark.asyncio
async def test_private_input_factory_uses_the_same_policy_as_the_run_snapshot() -> None:
    commands = _Commands()
    active = _active_execution()
    policy_heads = _PolicyHeads(active)
    objects = _Objects()
    admission = RunAdmissionService(
        command_ingress=commands,
        activity_objects=objects,
        policy_heads=policy_heads,
        clock=lambda: NOW,
    )
    seen = []

    async def private_input(policy: ExecutionPolicy):
        seen.append(policy)
        return {"max_iterations": policy.agent.max_iterations}

    await admission.admit(
        family=RunFamily.AGENT,
        source_entity_type="session",
        source_entity_id="session-1",
        owner_scope=OwnerScope.personal("user-1"),
        private_input=None,
        private_input_factory=private_input,
        public_input={"message": "hello"},
    )

    assert seen == [active.revision.policy]
    assert objects.payloads == [
        {"max_iterations": 8, "_execution_usage": {"purpose": "production"}}
    ]
    assert commands.commands[0].payload["policy_snapshot"]["family_policy"]["agent"] == {
        "max_iterations": 8,
        "max_retries": 4,
        "parallel_tool_calls": 4,
        "max_tool_calls_per_round": 16,
        "retrieval_mode": "on_demand",
        "plan_required": False,
        "plan_threshold_rounds": 6,
        "tool_schema_budget_tokens": 8192,
        "tool_search_threshold": 12,
        "code_tool_callbacks_max": 50,
        "run_token_cap": 2_000_000,
        "max_attempts": 3,
        "stream_reasoning_summary": False,
        "delegation": {"max_depth": 1, "max_fanout": 4, "default_budget_fraction": 0.25},
    }
    assert policy_heads.calls == [(True, NOW)]


@pytest.mark.asyncio
async def test_admission_passes_hard_ceiling_to_transactional_command_sink():
    from app.application.execution.command_ingress import CommandIngress

    class Sink:
        def __init__(self):
            self.limits = []

        async def receive(self, command, *, max_active_runs=0):
            self.limits.append(max_active_runs)
            return True

    sink = Sink()
    service = RunAdmissionService(
        command_ingress=CommandIngress(writer=sink),
        activity_objects=_Objects(),
        policy_heads=_PolicyHeads(_active_execution()),
        max_active_runs_per_scope=1,
    )
    await service.admit(
        family=RunFamily.AGENT,
        source_entity_type="session",
        source_entity_id="s",
        owner_scope=OwnerScope.personal("u"),
        private_input={},
        public_input={},
        command_sink=sink,
    )
    assert sink.limits == [1]


@pytest.mark.asyncio
async def test_p3_explicit_definition_pin_skips_the_head_resolver():
    """A delegated child Run is admitted under its parent's exact pin (P3-07)."""
    from tests.app.application.execution.test_agent_v3_decisions import _manifest

    parent = _manifest(3)
    commands, lookups = _Commands(), []

    async def head_resolver(**_kwargs):
        raise AssertionError("an explicit pin never reads the definition head")

    async def lookup(pin, **kwargs):
        lookups.append((pin, kwargs))
        return parent

    service = RunAdmissionService(
        command_ingress=commands,
        activity_objects=_Objects(),
        policy_heads=_PolicyHeads(_active_execution()),
        definition_resolver=head_resolver,
        definition_lookup=lookup,
        clock=lambda: NOW,
    )
    run_id = await service.admit(
        family=RunFamily.AGENT,
        source_entity_type="delegation",
        source_entity_id="d-1",
        owner_scope=OwnerScope.personal("user-1"),
        private_input={"message": "brief"},
        public_input={},
        idempotency_key="child:parent:invocation",
        definition_pin=parent.pin,
    )

    ((pin, kwargs),) = lookups
    assert pin == parent.pin
    # The lookup receipts the pin in the admission transaction of this Run.
    assert kwargs["run_id"] == run_id
    assert kwargs["scope"] == OwnerScope.personal("user-1")
    payload = commands.commands[0].payload
    assert payload["definition_pin"] == parent.pin.model_dump(mode="json")
    assert payload["definition_manifest"]["definition_version"] == 3

    with pytest.raises(ValueError, match="family mismatch"):
        await service.admit(
            family=RunFamily.ASK,
            source_entity_type="delegation",
            source_entity_id="d-2",
            owner_scope=OwnerScope.personal("user-1"),
            private_input={"message": "brief"},
            public_input={},
            definition_pin=parent.pin,
        )
    without_lookup = RunAdmissionService(
        command_ingress=_Commands(),
        activity_objects=_Objects(),
        policy_heads=_PolicyHeads(_active_execution()),
    )
    with pytest.raises(ValueError, match="requires a definition lookup"):
        await without_lookup.admit(
            family=RunFamily.AGENT,
            source_entity_type="delegation",
            source_entity_id="d-3",
            owner_scope=OwnerScope.personal("user-1"),
            private_input={"message": "brief"},
            public_input={},
            definition_pin=parent.pin,
        )


def _revision_with(active: ActiveExecutionPolicy, policy: ExecutionPolicy, sequence: int):
    revision_id = uuid4()
    head = active.head.model_copy(
        update={"version": active.head.version + 1, "execution_revision_id": revision_id}
    )
    revision = active.revision.model_copy(
        update={
            "id": revision_id,
            "sequence": sequence,
            "policy": policy,
            "digest": policy_digest(1, policy),
        }
    )
    return ActiveExecutionPolicy(head=head, revision=revision)


@pytest.mark.asyncio
async def test_p3_delegated_child_keeps_the_parents_frozen_policy_after_a_head_change():
    """Spec §5: a child Run inherits its parent's snapshot, not the current head."""
    from app.domain.runtime_policy import derive_run_policy_snapshot

    parent_active = _active_execution()
    parent_snapshot = derive_run_policy_snapshot(parent_active, RunFamily.AGENT)
    # An administrator publishes a new head after the parent was admitted.
    newer = _revision_with(
        parent_active,
        ExecutionPolicy(agent=AgentExecutionPolicy(max_iterations=3, max_retries=0)),
        sequence=4,
    )
    heads = _PolicyHeads(newer)
    revisions = {parent_active.revision.id: parent_active.revision}
    loaded, configured, commands = [], [], _Commands()

    async def load_revision(revision_id):
        loaded.append(revision_id)
        return revisions[revision_id]

    async def configuration(_scope, _run, revision_id, _payload, _purpose, **_kwargs):
        configured.append(revision_id)

    service = RunAdmissionService(
        command_ingress=commands,
        activity_objects=_Objects(),
        policy_heads=heads,
        configuration_resolver=configuration,
        execution_revisions=load_revision,
        clock=lambda: NOW,
    )
    await service.admit(
        family=RunFamily.AGENT,
        source_entity_type="delegation",
        source_entity_id="d-1",
        owner_scope=OwnerScope.personal("user-1"),
        private_input={"message": "brief"},
        public_input={},
        parent_policy_snapshot=parent_snapshot,
    )

    frozen = commands.commands[0].payload["policy_snapshot"]
    assert frozen == parent_snapshot.model_dump(mode="json")
    assert frozen["family_policy"]["agent"]["max_iterations"] == 8
    assert loaded == [parent_active.revision.id]
    # The configuration snapshot names the parent's revision, never the head.
    assert configured == [parent_active.revision.id]
    assert heads.calls == []

    # A root admission still takes the current head.
    await service.admit(
        family=RunFamily.AGENT,
        source_entity_type="session",
        source_entity_id="s-1",
        owner_scope=OwnerScope.personal("user-1"),
        private_input={"message": "root"},
        public_input={},
    )
    root = commands.commands[1].payload["policy_snapshot"]
    assert root["family_policy"]["agent"]["max_iterations"] == 3


@pytest.mark.asyncio
async def test_p3_inherited_snapshot_fails_closed_on_mismatch_or_missing_lookup():
    from app.domain.runtime_policy import derive_run_policy_snapshot

    parent_active = _active_execution()
    parent_snapshot = derive_run_policy_snapshot(parent_active, RunFamily.AGENT)
    tampered = parent_active.revision.model_copy(update={"digest": "sha256:" + "0" * 64})

    async def load_tampered(_revision_id):
        return tampered

    kwargs = {
        "family": RunFamily.AGENT,
        "source_entity_type": "delegation",
        "source_entity_id": "d-1",
        "owner_scope": OwnerScope.personal("user-1"),
        "private_input": {"message": "brief"},
        "public_input": {},
        "parent_policy_snapshot": parent_snapshot,
    }
    service = RunAdmissionService(
        command_ingress=_Commands(),
        activity_objects=_Objects(),
        policy_heads=_PolicyHeads(parent_active),
        execution_revisions=load_tampered,
    )
    with pytest.raises(ValueError, match="does not match its revision"):
        await service.admit(**kwargs)
    with pytest.raises(ValueError, match="family mismatch"):
        await service.admit(**{**kwargs, "family": RunFamily.ASK})
    without = RunAdmissionService(
        command_ingress=_Commands(),
        activity_objects=_Objects(),
        policy_heads=_PolicyHeads(parent_active),
    )
    with pytest.raises(ValueError, match="requires an execution revision lookup"):
        await without.admit(**kwargs)
