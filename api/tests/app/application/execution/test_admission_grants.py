"""Admission issues the Run principal and its delegated grant (P4-05)."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.application.execution.admission import RunAdmissionService
from app.domain.evaluation.configuration import digest
from app.domain.execution.principal import (
    ANY,
    UNPINNED_DEFINITION,
    DelegatedGrant,
    RunPrincipal,
    authority_proof,
    grant_id_for,
)
from app.domain.execution.run import RunFamily
from app.domain.models.scope import OwnerScope
from tests.app.application.execution.test_policy_admission import (
    NOW,
    _active_execution,
    _Objects,
    _PolicyHeads,
)

TTL = timedelta(hours=6)


class _Store:
    """In-memory RunPrincipalStore; records which unit of work it was bound to."""

    def __init__(self, log) -> None:
        self.log = log
        self.principals: dict[UUID, RunPrincipal] = {}
        self.grants: dict[UUID, tuple[DelegatedGrant, bool]] = {}
        self.bound_to = []

    def bind(self, work):
        self.bound_to.append(work)
        return self

    async def create(self, principal, grant):
        self.log.append(("create", principal.run_id))
        self.principals.setdefault(principal.run_id, principal)
        self.grants.setdefault(grant.run_id, (grant, False))

    async def principal_for(self, run_id):
        return self.principals.get(run_id)

    async def grant_status(self, run_id, *, lock=False, for_update=False):
        self.log.append(("grant_status", run_id, "update" if for_update else lock))
        return self.grants.get(run_id)

    async def grant_for(self, run_id, *, lock=False, for_update=False):
        status = await self.grant_status(run_id, lock=lock, for_update=for_update)
        return status[0] if status else None

    async def revoke(self, grant_id, reason):
        for run_id, (grant, revoked) in self.grants.items():
            if grant.grant_id == grant_id and not revoked:
                self.grants[run_id] = (grant, True)
                return True
        return False


class _Commands:
    def __init__(self, log, *, fail=False) -> None:
        self.log, self.fail, self.commands = log, fail, []

    async def submit(self, command, context, *, sink=None):
        self.log.append(("submit", command.run_id, sink))
        if self.fail:
            raise RuntimeError("inbox write failed")
        self.commands.append((command, context))


class _Skills:
    def __init__(self, skill) -> None:
        self.skill = skill

    async def get_by_id(self, skill_id, scope=None):
        return self.skill if self.skill is not None and self.skill.id == skill_id else None


class _Work:
    def __init__(self, log, skill=None) -> None:
        self.log = log
        self.execution_commands = object()
        self.skill = _Skills(skill)

    async def commit(self):
        self.log.append(("commit",))


def _service(log, store, work, *, fail=False):
    commands = _Commands(log, fail=fail)

    @asynccontextmanager
    async def transaction():
        yield work

    service = RunAdmissionService(
        command_ingress=commands,
        activity_objects=_Objects(),
        policy_heads=_PolicyHeads(_active_execution()),
        clock=lambda: NOW,
        transaction_factory=transaction,
        run_principals=store.bind,
        grant_ttl=TTL,
    )
    return service, commands


def _skill():
    return SimpleNamespace(
        id="skill-1",
        enabled=True,
        allowed_tools=["read_file", "a2a"],
        mcp_server_refs=["jira"],
        a2a_server_refs=["remote-1"],
    )


async def _admit(service, **changes):
    values = {
        "family": RunFamily.AGENT,
        "source_entity_type": "session",
        "source_entity_id": "session-1",
        "owner_scope": OwnerScope.team("user-1", "team-1"),
        "private_input": {
            "message": "hi",
            "skill_id": "skill-1",
            "resource_bindings": [
                {
                    "resource_kind": "knowledge_base",
                    "resource_id": "kb-1",
                    "version_id": "v3",
                    "is_current": True,
                }
            ],
        },
        "public_input": {"message": "hi"},
    }
    return await service.admit(**{**values, **changes})


@pytest.mark.asyncio
async def test_admission_creates_principal_and_grant_in_same_transaction():
    log = []
    store, work = _Store(log), _Work(log, _skill())
    service, _ = _service(log, store, work)

    run_id = await _admit(service, usage_purpose="production")

    # One unit of work: the store is bound to it, both rows precede the
    # CreateRun inbox write in it, and the transaction commits after both.
    assert store.bound_to == [work]
    assert [entry[0] for entry in log] == ["create", "submit", "commit"]
    assert log[1][2] is work.execution_commands
    principal = store.principals[run_id]
    assert principal.principal_id == f"agent:{run_id}"
    assert principal.requester_user_id == "user-1"
    assert principal.team_id == "team-1"
    assert principal.purpose == "production"
    assert principal.definition_pin_digest == UNPINNED_DEFINITION
    assert principal.depth == 0
    grant, revoked = store.grants[run_id]
    assert not revoked
    assert grant.grant_id == grant_id_for(run_id)
    # The skill's allow-list plus the exempt kernel tools (final review I2).
    assert grant.tools == (
        "call_remote_agent",
        "context_read_source",
        "get_remote_agent_cards",
        "plan_update",
        "plan_write",
        "read_file",
        "skill_load",
        "tool_search",
    )
    assert grant.integrations == ("a2a:remote-1", "mcp:jira")
    assert grant.kb_versions == ("kb-1@v3",)
    policy = _active_execution().revision.policy
    assert grant.budget == {
        "max_iterations": policy.agent.max_iterations,
        "run_tokens": policy.agent.run_token_cap,
    }
    assert grant.expires_at == NOW + TTL
    assert grant.issuer == "user-1"
    assert grant.epoch == 1


@pytest.mark.asyncio
async def test_failed_command_write_commits_neither_row():
    log = []
    store, work = _Store(log), _Work(log, _skill())
    service, _ = _service(log, store, work, fail=True)

    with pytest.raises(RuntimeError, match="inbox write failed"):
        await _admit(service)

    assert [entry[0] for entry in log] == ["create", "submit"]
    assert ("commit",) not in log


@pytest.mark.asyncio
async def test_grant_never_exceeds_what_the_requester_can_reach():
    log = []
    # The skill is not visible in the requester's scope: nothing it names is granted.
    store, work = _Store(log), _Work(log, skill=None)
    service, _ = _service(log, store, work)

    run_id = await _admit(service)

    grant, _ = store.grants[run_id]
    assert grant.tools == ()
    assert grant.integrations == ()

    # Without a skill the grant is the requester's own authority, re-checked per send.
    run_id = await _admit(
        service,
        source_entity_id="session-2",
        private_input={"message": "hi"},
    )
    grant, _ = store.grants[run_id]
    assert grant.tools == (ANY,)
    assert grant.integrations == (ANY,)
    assert grant.kb_versions == ()


async def _parent(store, *, revoked=False, depth=0, tools=("read_file",), kb=("kb-1@v3",)):
    parent_id = uuid4()
    principal = RunPrincipal(
        run_id=parent_id,
        requester_user_id="alice",
        team_id="team-1",
        purpose="production",
        definition_pin_digest=UNPINNED_DEFINITION,
        depth=depth,
    )
    grant = DelegatedGrant(
        grant_id=grant_id_for(parent_id),
        run_id=parent_id,
        tools=tools,
        kb_versions=kb,
        integrations=("mcp:jira",),
        budget={"run_tokens": 5000},
        expires_at=NOW + timedelta(hours=1),
        issuer="alice",
    )
    store.principals[parent_id] = principal
    store.grants[parent_id] = (grant, revoked)
    return parent_id, grant


@pytest.mark.asyncio
async def test_child_run_grant_is_subset_of_parent_and_depth_increments():
    log = []
    store, work = _Store(log), _Work(log, _skill())
    service, _ = _service(log, store, work)
    parent_id, parent_grant = await _parent(store)

    # The child_run activity admits in the parent's scope as the kernel.
    child_id = await _admit(
        service,
        owner_scope=OwnerScope.team("execution-kernel", "team-1"),
        source_entity_type="child",
        source_entity_id="child-1",
        parent_run_id=parent_id,
        delegated=True,
    )

    child = store.principals[child_id]
    assert child.requester_user_id == "alice"
    assert child.team_id == "team-1"
    assert child.depth == 1
    grant, _ = store.grants[child_id]
    assert grant.is_within(parent_grant)
    assert grant.tools == ("read_file",)
    assert grant.integrations == ("mcp:jira",)
    assert grant.kb_versions == ("kb-1@v3",)
    assert grant.budget["run_tokens"] == 5000
    assert grant.expires_at == parent_grant.expires_at
    assert grant.issuer == "alice"
    # The parent grant is read under lock (a concurrent revocation serialises).
    assert ("grant_status", parent_id, True) in log


@pytest.mark.asyncio
async def test_child_admission_fails_closed_on_revoked_missing_or_too_deep_parent():
    log = []
    store, work = _Store(log), _Work(log, _skill())
    service, commands = _service(log, store, work)
    child_scope = OwnerScope.team("execution-kernel", "team-1")

    revoked_parent, _ = await _parent(store, revoked=True)
    with pytest.raises(PermissionError, match="PARENT_GRANT_REVOKED"):
        await _admit(service, owner_scope=child_scope, parent_run_id=revoked_parent, delegated=True)
    with pytest.raises(PermissionError, match="PARENT_GRANT_REQUIRED"):
        await _admit(service, owner_scope=child_scope, parent_run_id=uuid4(), delegated=True)
    # The default policy allows one delegation level.
    deep_parent, _ = await _parent(store, depth=1)
    with pytest.raises(PermissionError, match="DELEGATION_DEPTH_EXCEEDED"):
        await _admit(service, owner_scope=child_scope, parent_run_id=deep_parent, delegated=True)
    other_team, _ = await _parent(store)
    with pytest.raises(PermissionError, match="PARENT_SCOPE_MISMATCH"):
        await _admit(
            service,
            owner_scope=OwnerScope.team("execution-kernel", "team-2"),
            parent_run_id=other_team,
            delegated=True,
        )
    assert commands.commands == []


@pytest.mark.asyncio
async def test_linked_run_that_is_not_delegated_keeps_its_own_requester():
    """A remediation Run links its patrol Run but acts for the proposing user."""
    log = []
    store, work = _Store(log), _Work(log, _skill())
    service, _ = _service(log, store, work)
    parent_id, _ = await _parent(store)

    run_id = await _admit(
        service, owner_scope=OwnerScope.team("bob", "team-1"), parent_run_id=parent_id
    )

    assert store.principals[run_id].requester_user_id == "bob"
    assert store.principals[run_id].depth == 0


@pytest.mark.asyncio
async def test_authorization_epoch_changes_when_grant_revoked(monkeypatch):
    from app.infrastructure.repositories import db_execution_usage_repository as module

    run_id = uuid4()
    proof = {"kind": "system", "actor": "scheduler"}
    grant = DelegatedGrant(
        grant_id=grant_id_for(run_id),
        run_id=run_id,
        tools=(ANY,),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        issuer="alice",
    )
    store = _Store([])

    class _Session:
        async def execute(self, *_args, **_kwargs):
            row = {"body": {"physical_requester": {"sealed": True}}}
            return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: row))

    monkeypatch.setattr(
        module.DBPhysicalRequesterRepository, "verify", lambda self, *_a, **_k: proof
    )
    monkeypatch.setattr(module, "PostgresRunPrincipalStore", lambda session: store)
    repository = module.DBExecutionUsageRepository(_Session(), signing_secret="s")
    scope = OwnerScope.personal("alice")

    # A Run admitted before grants existed keeps its epoch.
    legacy = await repository.invocation_authority(scope, run_id, lock=True)
    assert legacy["authorization_epoch"] == digest(proof)

    store.grants[run_id] = (grant, False)
    active = await repository.invocation_authority(scope, run_id, lock=True)
    assert active["authorization_epoch"] == digest(authority_proof(proof, grant, revoked=False))
    assert active["authorization_epoch"] != legacy["authorization_epoch"]
    assert ("grant_status", run_id, True) in store.log

    # Revoked: the epoch every frozen invocation carries no longer verifies and
    # no new invocation can freeze one (fail closed, send=0).
    await store.revoke(grant.grant_id, "requested_by_user")
    with pytest.raises(PermissionError, match="run_grant_revoked"):
        await repository.invocation_authority(scope, run_id, lock=True)
    assert digest(authority_proof(proof, grant, revoked=True)) != active["authorization_epoch"]

    # Expired grants fail closed the same way.
    store.grants[run_id] = (
        grant.model_copy(update={"expires_at": datetime.now(UTC) - timedelta(seconds=1)}),
        False,
    )
    with pytest.raises(PermissionError, match="run_grant_expired"):
        await repository.invocation_authority(scope, run_id, lock=True)


def test_revoke_grant_records_grant_revoked_once_and_is_absorbed_after_termination():
    from app.application.execution.decisions.base import command
    from tests.app.application.execution.test_agent_v3_decisions import _apply, _run_to_model
    from tests.app.application.execution.test_agent_v3_decisions import _state as v3_state

    state, _ = _run_to_model(v3_state(), {})
    grant_id = grant_id_for(state.run_id)

    def revoke(current, grant=grant_id):
        return command(
            current, "RevokeGrant", {"grant_id": str(grant), "reason": "requested_by_user"}
        )

    revoked = _apply(state, revoke(state))
    assert revoked.revoked_grants == (grant_id,)
    assert revoked.stream_version == state.stream_version + 1
    # A repeated revocation is an idempotent no-op.
    assert _apply(revoked, revoke(revoked)).stream_version == revoked.stream_version
    cancelled = _apply(revoked, command(revoked, "CancelRun", {"reason": "requested_by_user"}))
    after = _apply(cancelled, revoke(cancelled, grant_id_for(state.run_id, 2)))
    assert after.stream_version == cancelled.stream_version


def test_grant_revoked_event_carries_only_identity_and_reason():
    from pydantic import ValidationError

    from app.domain.execution.run import RevokeGrantPayload

    payload = RevokeGrantPayload(grant_id=uuid4(), reason="run_cancelled")
    assert set(payload.model_dump()) == {"grant_id", "epoch", "reason"}
    for reason in ("", "Has Spaces", "x" * 65):
        with pytest.raises(ValidationError):
            RevokeGrantPayload(grant_id=uuid4(), reason=reason)


class _Uow:
    def __init__(self, log) -> None:
        self.log = log
        self.execution_commands = object()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def commit(self):
        self.log.append(("commit",))


@pytest.mark.asyncio
async def test_cancel_and_user_revocation_revoke_the_grant_with_the_command():
    from app.application.services.agent_service import AgentService

    log = []
    store = _Store(log)
    parent_id, grant = await _parent(store)
    uow = _Uow(log)
    commands = _Commands(log)

    class _Runs:
        async def latest_active_run_id(self, **_kwargs):
            return parent_id

    service = AgentService(
        uow_factory=lambda: uow,
        admission_service=None,
        command_ingress=commands,
        public_projection=None,
        run_projection=_Runs(),
        run_principals=store.bind,
    )
    scope = OwnerScope.team("alice", "team-1")

    await service.stop_session("session-1", owner_scope=scope)

    assert store.bound_to == [uow]
    assert store.grants[parent_id] == (grant, True)
    # Revocation takes the grant row exclusively (no shared-then-update upgrade).
    assert ("grant_status", parent_id, "update") in log
    revoke, cancel = (command for command, _ in commands.commands)
    assert revoke.command_type == "RevokeGrant"
    assert revoke.payload == {
        "grant_id": str(grant.grant_id),
        "epoch": 1,
        "reason": "run_cancelled",
    }
    assert cancel.command_type == "CancelRun"
    # The revocation command is written in the transaction that revoked the row.
    assert [entry[0] for entry in log if entry[0] != "grant_status"] == [
        "submit",
        "commit",
        "submit",
    ]
    assert log[1][2] is uow.execution_commands
    # Already revoked: nothing more to record.
    assert not await service.revoke_grant(parent_id, owner_scope=scope)
    assert len(commands.commands) == 2


# --- Per-call grant enforcement at send (P4-05) -------------------------------

_KB_PAYLOAD = {
    "session_id": "session-1",
    "mode": "ask",
    "resource_bindings": [
        {"resource_kind": "knowledge_base", "resource_id": "kb-1", "version_id": "v1"}
    ],
}


def _scope(tools, kb_versions=("kb-1@v1",), integrations=()):
    from app.domain.execution.principal import grant_scope

    grant = DelegatedGrant(
        grant_id=grant_id_for(uuid4()),
        run_id=uuid4(),
        tools=tools,
        kb_versions=kb_versions,
        integrations=integrations,
        expires_at=NOW + TTL,
        issuer="user-1",
    )
    return grant_scope(grant)


async def _send_kb_search(monkeypatch, scope):
    """Bind and send one ``kb_search`` call under an authority carrying ``scope``."""
    from app.domain.models.tool_result import ToolResult
    from app.domain.services.tools.knowledge_base_tools import KnowledgeBaseTool
    from tests.app.application.execution import test_agent_tool_catalog as catalog_tests

    sends = []

    async def invoke(_self, _name, **arguments):
        sends.append(arguments)
        return ToolResult(data="public result")

    class _GrantUow(catalog_tests._Uow):
        def __init__(self, skill) -> None:
            super().__init__(skill)
            authority = self.execution_usage.invocation_authority.return_value
            self.execution_usage.invocation_authority.return_value = {
                **authority,
                "grant": scope,
            }

    monkeypatch.setattr(KnowledgeBaseTool, "invoke", invoke)
    monkeypatch.setattr(catalog_tests, "_Uow", _GrantUow)
    catalog, _, _ = catalog_tests._catalog(None)
    context = catalog_tests.CONTEXT
    arguments = {"query": "beacon"}
    bound = await catalog_tests._bound(catalog, _KB_PAYLOAD, context, "kb_search", arguments)
    await catalog.invoke(_KB_PAYLOAD, context, name="kb_search", arguments=arguments, **bound)
    return sends


@pytest.mark.asyncio
async def test_tool_inside_the_grant_sends(monkeypatch):
    assert await _send_kb_search(monkeypatch, _scope(("kb_search",))) == [{"query": "beacon"}]
    assert await _send_kb_search(monkeypatch, _scope((ANY,))) == [{"query": "beacon"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope",
    [
        _scope(("search_web",)),  # tool outside the grant
        _scope((ANY,), kb_versions=("kb-1@v2",)),  # bound KB version outside the grant
        _scope(()),
    ],
)
async def test_call_outside_the_grant_fails_closed_without_send(monkeypatch, scope):
    from app.domain.execution.tool_contract import ToolContractChanged

    with pytest.raises(ToolContractChanged, match="authorization_changed"):
        await _send_kb_search(monkeypatch, scope)


@pytest.mark.asyncio
async def test_child_narrowed_grant_denies_a_parent_only_tool(monkeypatch):
    from app.domain.execution.principal import grant_permits, grant_scope
    from app.domain.execution.tool_contract import ToolContractChanged

    log = []
    store, work = _Store(log), _Work(log, _skill())
    service, _ = _service(log, store, work)
    parent_id, _ = await _parent(store, tools=("kb_search", "read_file"), kb=("kb-1@v1",))
    # The child's own Skill allows read_file (not kb_search).
    child_id = await _admit(
        service,
        owner_scope=OwnerScope.team("execution-kernel", "team-1"),
        parent_run_id=parent_id,
        delegated=True,
    )
    parent_grant, _ = store.grants[parent_id]
    child_grant, _ = store.grants[child_id]
    assert child_grant.tools == ("read_file",)
    # Denied for the tool itself, not only for the KB version.
    assert grant_permits(grant_scope(parent_grant), tool_name="kb_search")
    assert not grant_permits(grant_scope(child_grant), tool_name="kb_search")

    assert await _send_kb_search(monkeypatch, grant_scope(parent_grant)) == [{"query": "beacon"}]
    with pytest.raises(ToolContractChanged, match="authorization_changed"):
        await _send_kb_search(monkeypatch, grant_scope(child_grant))


def test_integration_calls_must_name_a_granted_connector():
    from app.domain.execution.principal import grant_permits

    scope = _scope(("mcp_jira_*",), integrations=("mcp:jira",))
    assert grant_permits(scope, tool_name="mcp_jira_search", integrations=("mcp:jira",))
    assert not grant_permits(scope, tool_name="mcp_jira_search", integrations=("mcp:mail",))
    assert not grant_permits(scope, tool_name="mcp_mail_send", integrations=("mcp:jira",))
    # Runs admitted before grants existed: the requester checks alone apply.
    assert grant_permits(None, tool_name="anything", integrations=("mcp:mail",))


# --- Previews run the send's authority + grant check first (P4-05 / I2) --------


async def _mcp_preview(authority_change):
    from tests.app.application.execution import test_mcp_tool_preview as mcp

    server = mcp._Server()
    setup = await mcp._frozen(server)
    async with setup.factory() as uow:
        authority_change(uow.execution_usage.invocation_authority)
    server.calls.clear()
    _, outcome, _ = await mcp._previewed(setup)
    return server, outcome, mcp


def _with_grant(tools, integrations=("mcp:srv-tickets",)):
    def change(authority):
        authority.return_value = {
            **authority.return_value,
            "grant": _scope(tools, kb_versions=(), integrations=integrations),
        }

    return change


@pytest.mark.asyncio
async def test_mcp_preview_inside_the_grant_calls_the_companion():
    server, outcome, mcp = await _mcp_preview(_with_grant((ANY,)))
    assert outcome.status == "succeeded"
    assert server.calls == [mcp.COMPANION]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        # The tool itself is outside the grant.
        _with_grant(("mcp_other_*",)),
        # The tool is granted, its companion read is not.
        _with_grant(("mcp_tickets_close",)),
        # The tool's integration is outside the grant.
        _with_grant((ANY,), integrations=("mcp:srv-other",)),
        # Revoked grant: invocation_authority fails closed.
        lambda authority: setattr(authority, "side_effect", PermissionError("run_grant_revoked")),
    ],
)
async def test_mcp_preview_outside_the_grant_makes_no_companion_call(change):
    server, outcome, _ = await _mcp_preview(change)
    assert outcome.status == "failed"
    assert outcome.public_data["status"] == "preview_unavailable"
    assert server.calls == []


@pytest.mark.asyncio
async def test_failed_revocation_still_cancels_the_run():
    from app.application.services.agent_service import AgentService

    log = []
    store = _Store(log)
    parent_id, _ = await _parent(store)

    async def broken(*_args):
        raise RuntimeError("grant row unavailable")

    store.revoke = broken
    commands = _Commands(log)

    class _Runs:
        async def latest_active_run_id(self, **_kwargs):
            return parent_id

    service = AgentService(
        uow_factory=lambda: _Uow(log),
        admission_service=None,
        command_ingress=commands,
        public_projection=None,
        run_projection=_Runs(),
        run_principals=store.bind,
    )

    await service.stop_session("session-1", owner_scope=OwnerScope.team("alice", "team-1"))

    assert [command.command_type for command, _ in commands.commands] == ["CancelRun"]


def test_revoke_grant_for_another_runs_grant_is_rejected():
    from app.application.execution.decisions.base import command
    from app.domain.execution.run import InvalidRunTransitionError
    from tests.app.application.execution.test_agent_v3_decisions import _apply, _run_to_model
    from tests.app.application.execution.test_agent_v3_decisions import _state as v3_state

    state, _ = _run_to_model(v3_state(), {})
    foreign = command(
        state, "RevokeGrant", {"grant_id": str(grant_id_for(uuid4())), "reason": "requested"}
    )
    with pytest.raises(InvalidRunTransitionError, match="does not belong to this Run"):
        _apply(state, foreign)
    second_epoch = command(
        state,
        "RevokeGrant",
        {"grant_id": str(grant_id_for(state.run_id, 2)), "epoch": 2, "reason": "requested"},
    )
    assert _apply(state, second_epoch).revoked_grants == (grant_id_for(state.run_id, 2),)


@pytest.mark.asyncio
async def test_only_a_delegated_admission_keeps_the_delegation_block():
    log = []
    store, work = _Store(log), _Work(log, _skill())
    service, _ = _service(log, store, work)
    objects = service._objects
    forged = {"message": "hi", "_delegation": {"tools": ["*"]}}

    await _admit(service, private_input=forged)
    assert "_delegation" not in objects.payloads[-1]

    parent_id, _ = await _parent(store)
    await _admit(
        service,
        owner_scope=OwnerScope.team("execution-kernel", "team-1"),
        private_input=forged,
        parent_run_id=parent_id,
        delegated=True,
    )
    assert objects.payloads[-1]["_delegation"] == {"tools": ["*"]}
