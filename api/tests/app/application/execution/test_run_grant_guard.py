"""P4-05 send-time run-grant guard: ordering, refusal mapping, delegated admission."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.domain.evaluation.configuration import digest
from app.domain.execution.tool_contract import ToolContractChanged
from tests.app.application.execution import test_delegation_activity as delegation
from tests.app.application.execution.test_kill_switch import governed, send
from tests.app.application.execution.test_policy_evaluation import _kb_pack, _plan
from tests.runtime_policy_support import MutablePolicyReader


class _Guard:
    """RunGrantGuard double recording when the grant is held, bound or refused."""

    def __init__(self, log, *, hold_error=None, bind_error=None) -> None:
        self.log, self.hold_error, self.bind_error = log, hold_error, bind_error

    async def bind(self, uow, run_id):
        self.log.append("bind")
        if self.bind_error is not None:
            raise self.bind_error

    @asynccontextmanager
    async def hold(self, run_id):
        if self.hold_error is not None:
            raise self.hold_error
        self.log.append("hold")
        try:
            yield
        finally:
            self.log.append("release")


async def _setup(log, **guard):
    pack = _kb_pack()
    setup = await governed(pack, {"query": "q"}, operations=MutablePolicyReader())
    _, _, payload = _plan(setup)
    setup.catalog._run_grants = _Guard(log, **guard)
    original = pack.invoke

    async def invoke(name, **arguments):
        log.append("send")
        return await original(name, **arguments)

    pack.invoke = invoke
    return pack, setup, payload


@pytest.mark.asyncio
async def test_grant_is_held_from_before_the_preflight_until_the_send_returns():
    log: list[str] = []
    pack, setup, payload = await _setup(log)
    outcome = await send(setup, payload)
    assert outcome.status == "succeeded"
    assert log == ["hold", "bind", "send", "release"]
    assert len(pack.sends) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["hold", "bind"])
async def test_refused_grant_is_authorization_changed_and_sends_nothing(where):
    log: list[str] = []
    error = PermissionError("run_grant_revoked")
    pack, setup, payload = await _setup(log, **{f"{where}_error": error})
    outcome = await send(setup, payload)
    assert (outcome.status, outcome.failure_code) == ("failed", "TOOL_AUTHORIZATION_CHANGED")
    assert outcome.public_data["status"] == "not_sent"
    assert "send" not in log
    assert pack.sends == []


@pytest.mark.asyncio
async def test_unavailable_guard_is_a_no_send_preparation_failure():
    log: list[str] = []
    pack, setup, payload = await _setup(log, hold_error=RuntimeError("run_grant_guard_unavailable"))
    outcome = await send(setup, payload)
    assert (outcome.status, outcome.failure_code) == ("failed", "TOOL_PREPARATION_FAILED")
    assert pack.sends == []


# --- delegate gate re-checked in the child's admission transaction ----------


def _authority(subject, *, epoch=None, grant=None):
    return {
        "scope": {"stand_in": "scope"},
        "authorization_epoch": epoch or subject.authorization_epoch,
        "grant": grant,
    }


async def _recheck(authority, *, kill_switch=None):
    from app.application.execution.agent_tool_catalog import AgentToolCatalog

    subject = delegation._subject(delegation.INVOCATION)
    subject = subject.model_copy(update={"scope_digest": digest({"stand_in": "scope"})})
    catalog = object.__new__(AgentToolCatalog)
    catalog._verify_kill_switch = AsyncMock(side_effect=kill_switch)
    usage = SimpleNamespace(
        invocation_authority=AsyncMock(
            side_effect=authority if isinstance(authority, Exception) else None,
            return_value=None if isinstance(authority, Exception) else authority(subject),
        )
    )
    context = delegation._context()
    await catalog.delegation_admission_guard(
        SimpleNamespace(execution_usage=usage), context=context, invocation=subject
    )
    # The parent's authority is read under the shared grant lock.
    usage.invocation_authority.assert_awaited_once_with(
        context.run.owner_scope, context.run.run_id, lock=True
    )
    catalog._verify_kill_switch.assert_awaited_once()


@pytest.mark.asyncio
async def test_admission_guard_passes_for_an_unchanged_authority():
    await _recheck(lambda subject: _authority(subject))
    await _recheck(
        lambda subject: _authority(
            subject, grant={"tools": ["agent_delegate"], "integrations": [], "kb_versions": []}
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "authority",
    [
        PermissionError("run_grant_revoked"),
        lambda subject: _authority(subject, epoch="0" * 64),
        lambda subject: _authority(
            subject, grant={"tools": ["kb_search"], "integrations": [], "kb_versions": []}
        ),
    ],
    ids=["revoked", "epoch_changed", "outside_grant"],
)
async def test_admission_guard_refuses_a_changed_authority(authority):
    with pytest.raises(ToolContractChanged, match="authorization_changed"):
        await _recheck(authority)


@pytest.mark.asyncio
async def test_admission_guard_applies_the_live_kill_switch():
    with pytest.raises(ToolContractChanged, match="kill_switch"):
        await _recheck(
            lambda subject: _authority(subject), kill_switch=ToolContractChanged("kill_switch")
        )


class _GuardedGate(delegation._Gate):
    """The delegate gate passes; the re-check in the admission transaction fails."""

    def __init__(self, error) -> None:
        super().__init__()
        self.recheck_error, self.rechecks = error, []

    async def delegation_admission_guard(self, work, *, context, invocation):
        self.rechecks.append((work, invocation.invocation_id))
        raise self.recheck_error


class _TransactionalAdmission(delegation._Admission):
    """Runs the caller's guard in its transaction before writing CreateRun."""

    def __init__(self, delegations) -> None:
        super().__init__(delegations)
        self.work = object()

    async def admit(self, **kwargs):
        await kwargs["admission_guard"](self.work)
        return await super().admit(**kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("kill_switch", ("result", "policy_denied", "KILL_SWITCH")),
        ("authorization_changed", ("failed", "TOOL_AUTHORIZATION_CHANGED", None)),
    ],
)
async def test_change_between_gate_and_admission_admits_no_child(reason, expected, monkeypatch):
    """Window (b): the gate passed in its own transaction; a revocation or
    kill switch landing before the child's admission commits admits nothing."""
    from app.application.execution.activities import child_run
    from app.application.execution.activities.child_run import ChildRunActivityHandler

    async def load_contract(objects, subject, *, call, request, **_):
        return delegation.CONTRACT

    monkeypatch.setattr(child_run, "load_contract", load_contract)

    objects = delegation._Objects()
    delegations = delegation._Delegations()
    admission = _TransactionalAdmission(delegations)
    gate = _GuardedGate(ToolContractChanged(reason))
    handler = ChildRunActivityHandler(
        objects=objects,
        admission=admission,
        runs=SimpleNamespace(),
        delegations=delegations,
        tools=gate,
    )

    outcome = await handler.execute(
        delegation._request(decision=delegation._decision()), delegation._context()
    )

    assert len(gate.calls) == 1  # the gate itself passed
    assert gate.rechecks == [(admission.work, delegation.INVOCATION)]
    assert delegations.admitted == set()
    kind, code, message = expected
    if kind == "result":
        content = delegation._tool_result(objects, outcome)
        assert (content["failure_kind"], content["message"]) == (code, message)
    else:
        assert (outcome.status, outcome.failure_code) == ("failed", code)
        assert outcome.public_data["status"] == "not_sent"


@pytest.mark.asyncio
async def test_admission_runs_the_guard_in_its_transaction_before_create_run():
    from tests.app.application.execution.test_admission_grants import (
        _admit,
        _service,
        _skill,
        _Store,
        _Work,
    )

    log: list = []
    work = _Work(log, _skill())
    service, _ = _service(log, _Store(log), work)

    async def guard(bound):
        log.append(("guard", bound is work))

    await _admit(service, admission_guard=guard)
    steps = [entry[0] for entry in log]
    assert steps.index("guard") < steps.index("submit") < steps.index("commit")
    assert ("guard", True) in log

    log.clear()

    async def refuse(_bound):
        raise ToolContractChanged("kill_switch")

    with pytest.raises(ToolContractChanged):
        await _admit(service, admission_guard=refuse, idempotency_key=str(uuid4()))
    assert not any(entry[0] in {"submit", "commit"} for entry in log)


# --- user revocation: only the requester or a team owner/admin -------------


async def _revocation(principal_id, *, role=None, busy=False, auditor=False):
    from app.application.ports.run_principals import RunGrantBusyError
    from app.application.services.agent_service import AgentService
    from app.domain.models.scope import OwnerScope, Principal
    from app.domain.models.team import TeamRole
    from app.domain.models.user import GlobalRole
    from tests.app.application.execution.test_admission_grants import (
        _Commands,
        _parent,
        _Store,
        _Uow,
    )

    log: list = []
    store = _Store(log)
    run_id, _ = await _parent(store)  # requester alice, team-1
    if busy:

        async def grant_for(*_args, **_kwargs):
            raise RunGrantBusyError("run_grant_send_in_flight")

        store.grant_for = grant_for
    uow = _Uow(log)
    uow.team = SimpleNamespace(
        get_member=AsyncMock(
            return_value=SimpleNamespace(role=TeamRole(role)) if role is not None else None
        )
    )
    commands = _Commands(log)
    service = AgentService(
        uow_factory=lambda: uow,
        admission_service=None,
        command_ingress=commands,
        public_projection=None,
        run_projection=None,
        run_principals=store.bind,
    )
    principal = Principal(
        user_id=principal_id,
        global_role=GlobalRole.AUDITOR if auditor else GlobalRole.USER,
    )
    revoked = await service.revoke_grant(
        run_id,
        owner_scope=OwnerScope.team(principal_id, "team-1"),
        principal=principal,
    )
    return revoked, store.grants[run_id], commands.commands


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("principal_id", "role"), [("alice", None), ("bob", "owner"), ("carol", "admin")]
)
async def test_requester_or_team_admin_revokes_the_grant(principal_id, role):
    revoked, (_, is_revoked), commands = await _revocation(principal_id, role=role)
    assert revoked
    assert is_revoked
    assert [command.command_type for command, _ in commands] == ["RevokeGrant"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("principal_id", "role", "auditor"),
    [("dave", "member", False), ("erin", None, False), ("alice", None, True)],
)
async def test_other_members_and_auditors_cannot_revoke(principal_id, role, auditor):
    from app.domain.errors import ForbiddenError

    with pytest.raises(ForbiddenError):
        await _revocation(principal_id, role=role, auditor=auditor)


@pytest.mark.asyncio
async def test_revocation_while_a_send_holds_the_grant_is_a_conflict():
    from app.domain.errors import ConflictError

    with pytest.raises(ConflictError):
        await _revocation("alice", busy=True)


# --- PostgresRunGrantGuard: failures before and after the send --------------


class _Session:
    def __init__(self, *, rollback_error=None) -> None:
        self.rollback_error, self.rollbacks = rollback_error, 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def rollback(self):
        self.rollbacks += 1
        if self.rollback_error is not None:
            raise self.rollback_error


def _guard(monkeypatch, session, *, bind_error=None):
    from app.domain.models.authorization import AuthorizationContext
    from app.infrastructure.security import db_authorization, run_grant_authorization

    async def configure(*_args, **_kwargs):
        return None

    async def bind(*_args, **_kwargs):
        if bind_error is not None:
            raise bind_error
        return True

    monkeypatch.setattr(db_authorization, "configure_session_authorization", configure)
    monkeypatch.setattr(run_grant_authorization, "bind_run_grant", bind)
    return run_grant_authorization.PostgresRunGrantGuard(
        lambda: session, authorization=AuthorizationContext.system("t"), signing_secret="s"
    )


@pytest.mark.asyncio
async def test_guard_pool_exhaustion_is_unavailable_not_sent(monkeypatch):
    from sqlalchemy.exc import TimeoutError as PoolTimeoutError

    guard = _guard(monkeypatch, _Session(), bind_error=PoolTimeoutError("pool exhausted"))
    with pytest.raises(RuntimeError, match="run_grant_guard_unavailable"):
        async with guard.hold(uuid4()):
            pytest.fail("the send must not run")


@pytest.mark.asyncio
async def test_guard_rollback_failure_never_replaces_the_send_result(monkeypatch, caplog):
    session = _Session(rollback_error=OSError("connection reset"))
    guard = _guard(monkeypatch, session)
    result = None
    async with guard.hold(uuid4()):
        result = "sent"
    assert result == "sent"
    assert session.rollbacks == 1
    assert "run grant guard rollback failed" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["transfer_to_owner", "cascade"])
async def test_team_deletion_takes_the_member_rows_before_any_resource(strategy):
    """N1: the bounded membership lock is the deletion's first statement, so a
    busy deletion fails holding no resource or approver lock."""
    from app.application.services import team_service
    from app.domain.errors import ConflictError

    calls: list[str] = []

    class _Team:
        async def lock_members_against_sends(self, team_id):
            calls.append("lock_members")
            raise ConflictError("busy")

        async def transfer_resources_to_owner(self, *_args):
            calls.append("transfer")

        async def delete_resources(self, *_args):
            calls.append("delete_resources")

        async def delete_by_id(self, *_args):
            calls.append("delete_team")

    service = object.__new__(team_service.TeamService)
    with pytest.raises(ConflictError):
        await service._dispose_and_delete_team(
            SimpleNamespace(team=_Team()),
            team_id="team-1",
            strategy=strategy,
            transfer_target_user_id="owner",
        )
    assert calls == ["lock_members"]
