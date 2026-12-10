"""P4-A12: service key scopes and team binding, enforced server-side on every route.

A service key reaches exactly two surfaces: the A2A JSON-RPC facade
(``/api/a2a``) and the service approval decision
(``/api/service/approval-batches/{id}/commands/decide``). The real
``require_service_api_key`` runs here against an in-memory key store, so
scope and team checks are exercised as in production:

* A2A ``message/send``, ``message/stream`` and ``tasks/cancel`` need
  ``a2a:invoke``; ``tasks/get`` needs ``runs:read`` (or ``a2a:invoke``, whose
  caller polls the task it started).
* ``approvals:decide`` lets a key reach the decision path; the decision then
  goes through the same ``ApprovalDecisionGate`` / ``ApproverEligibilityService``
  as a human. The key decides as its own identity ``service_key:<id>`` with its
  owner's standing (decision ⑦): T0/T1 only -- a T2 is refused
  ``APPROVER_NOT_ELIGIBLE`` / ``SERVICE_KEY_TIER_NOT_ALLOWED`` and never counts
  as a quorum vote -- and a key created by the requester counts as the requester.
* A key bound to a team acts only in that team (and only while its owner is a
  member); an unbound key acts only in its owner's personal workspace.
* ``legacy_full`` keys keep the pre-upgrade behaviour.
"""

import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.domain.models.scope import OwnerScope
from app.domain.models.service_api_key import ServiceApiKey
from app.domain.models.team import TeamMember, TeamRole
from app.domain.models.user import GlobalRole, User, UserStatus
from app.domain.repositories.approver_group_repository import ApproverStanding
from app.domain.runtime_policy.execution import GovernanceExecutionPolicy
from app.interfaces.endpoints import approval_routes
from app.interfaces.endpoints.a2a_routes import a2a_router
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.service_dependencies import (
    get_a2a_server_service,
    get_agent_service,
    get_service_key_hasher,
    get_uow_factory,
)
from tests.app.application.services.test_approver_eligibility import (
    Directory,
    _decide_harness,
    _entry,
)

OWNER = "owner-1"
TEAM = "team-a"


def _key(key_id: str, *scopes: str, team_id: str | None = None, legacy: bool = False):
    return ServiceApiKey(
        id=key_id,
        owner_user_id=OWNER,
        name=key_id,
        key_hash=f"hash:{key_id}",
        prefix="oc_",
        scopes=scopes,
        team_id=team_id,
        legacy_full=legacy,
    )


KEYS = {
    key.key_hash: key
    for key in (
        _key("read-key", "runs:read"),
        _key("invoke-key", "a2a:invoke"),
        _key("read-invoke-key", "a2a:invoke", "runs:read"),
        _key("legacy-key", legacy=True),
        _key("approve-key", "approvals:decide"),
        _key("team-key", "a2a:invoke", "approvals:decide", team_id=TEAM),
        _key("gone-team-key", "a2a:invoke", team_id="team-gone"),
    )
}


SERVICE_KEYS = {key.id: key for key in KEYS.values()}


class _Hasher:
    def hash(self, plaintext: str) -> str:
        return f"hash:{plaintext}"


def _key_store_uow_factory(started: set[tuple[str, str]]):
    async def record_task(key_id, session_id):
        started.add((key_id, session_id))

    async def started_task(key_id, session_id):
        return (key_id, session_id) in started

    uow = SimpleNamespace(
        service_api_key=SimpleNamespace(
            get_by_hash=AsyncMock(side_effect=lambda key_hash: KEYS.get(key_hash)),
            save=AsyncMock(),
            record_task=AsyncMock(side_effect=record_task),
            started_task=AsyncMock(side_effect=started_task),
        ),
        user=SimpleNamespace(
            get_by_id=AsyncMock(
                return_value=User(
                    id=OWNER,
                    username="owner",
                    email="owner@example.com",
                    global_role=GlobalRole.USER,
                    status=UserStatus.ACTIVE,
                )
            )
        ),
        team=SimpleNamespace(
            get_member=AsyncMock(
                side_effect=lambda team_id, user_id: (
                    TeamMember(team_id=team_id, user_id=user_id, role=TeamRole.MEMBER)
                    if team_id == TEAM and user_id == OWNER
                    else None
                )
            )
        ),
        commit=AsyncMock(),
    )

    @asynccontextmanager
    async def factory(auth=None):
        yield uow

    return factory


def _app(*, a2a=None, agent=None) -> TestClient:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(a2a_router, prefix="/api/a2a")
    app.include_router(approval_routes.service_router, prefix="/api")
    app.dependency_overrides[get_service_key_hasher] = _Hasher
    # Tasks started by keys, shared by every request of this app.
    factory = _key_store_uow_factory(set())
    app.dependency_overrides[get_uow_factory] = lambda: factory
    app.dependency_overrides[get_a2a_server_service] = lambda: a2a or AsyncMock()
    app.dependency_overrides[get_agent_service] = lambda: agent or AsyncMock()
    return TestClient(app)


def _rpc(client, key: str, method: str, *, headers: dict | None = None):
    return client.post(
        "/api/a2a",
        headers={"X-Api-Key": key, **(headers or {})},
        json={"jsonrpc": "2.0", "id": "r1", "method": method, "params": {"id": "s1"}},
    )


def _a2a_service():
    service = AsyncMock()
    reply = {"jsonrpc": "2.0", "id": "r1", "result": {}}
    service.handle_message_send.return_value = reply
    service.handle_task_get.return_value = reply
    service.handle_task_cancel.return_value = reply
    return service


def _code(response) -> str:
    return response.json()["data"]["code"]


# ---------------------------------------------------------------------------
# A2A
# ---------------------------------------------------------------------------


def test_runs_read_key_calling_a2a_is_403_and_a2a_invoke_succeeds():  # P4-A12
    service = _a2a_service()
    client = _app(a2a=service)

    refused = _rpc(client, "read-key", "message/send")
    assert refused.status_code == 403
    assert _code(refused) == "SERVICE_KEY_SCOPE_MISSING"
    assert refused.json()["data"]["scope"] == "a2a:invoke"
    service.handle_message_send.assert_not_awaited()

    accepted = _rpc(client, "invoke-key", "message/send")
    assert accepted.status_code == 200
    service.handle_message_send.assert_awaited_once()
    kwargs = service.handle_message_send.call_args.kwargs
    assert kwargs["principal"].user_id == OWNER
    assert kwargs["scope"] == OwnerScope.personal(OWNER)


_MISSING = "SERVICE_KEY_SCOPE_MISSING"


@pytest.mark.parametrize(
    ("key", "method", "status", "code"),
    [
        ("read-key", "tasks/get", 200, None),
        ("read-key", "tasks/cancel", 403, _MISSING),
        ("read-key", "message/stream", 403, _MISSING),
        # Only tasks it started itself (see the tests below); s1 is not one.
        ("invoke-key", "tasks/get", 403, _MISSING),
        ("invoke-key", "tasks/cancel", 403, "SERVICE_KEY_TASK_NOT_STARTED"),
        ("approve-key", "tasks/get", 403, _MISSING),
        ("approve-key", "message/send", 403, _MISSING),
    ],
)
def test_every_a2a_method_is_gated_by_its_scope(key, method, status, code):
    client = _app(a2a=_a2a_service())
    response = _rpc(client, key, method)
    assert response.status_code == status
    if code is not None:
        assert _code(response) == code


def _starting_a2a_service(session_id: str = "s-mine"):
    """A2A service whose message/send creates ``session_id`` for a new task."""
    service = _a2a_service()

    async def send(payload, *, principal, scope, on_session_created):
        if not (payload.get("params") or {}).get("contextId"):
            await on_session_created(session_id)
        return {"jsonrpc": "2.0", "id": "r1", "result": {}}

    service.handle_message_send.side_effect = send
    return service


def _call(client, key: str, method: str, params: dict):
    return client.post(
        "/api/a2a",
        headers={"X-Api-Key": key},
        json={"jsonrpc": "2.0", "id": "r1", "method": method, "params": params},
    )


def test_invoke_only_key_cancels_only_tasks_it_started_and_legacy_cancels_any():
    service = _starting_a2a_service()
    client = _app(a2a=service)
    assert _rpc(client, "invoke-key", "message/send").status_code == 200

    assert _call(client, "invoke-key", "tasks/cancel", {"id": "s-mine"}).status_code == 200
    for key in ("invoke-key", "team-key"):
        # Another task of the workspace, or one another key started.
        other = _call(
            client, key, "tasks/cancel", {"id": "s-other" if key == "invoke-key" else "s-mine"}
        )
        assert other.status_code == 403
        assert _code(other) == "SERVICE_KEY_TASK_NOT_STARTED"
    # No scope grants cancelling another task, not even runs:read + a2a:invoke;
    # only a legacy_full key may.
    refused = _call(client, "read-invoke-key", "tasks/cancel", {"id": "s-other"})
    assert _code(refused) == "SERVICE_KEY_TASK_NOT_STARTED"
    assert _call(client, "legacy-key", "tasks/cancel", {"id": "s-other"}).status_code == 200
    assert service.handle_task_cancel.await_count == 2


def test_continuing_a_task_needs_its_own_task_or_runs_read():
    service = _starting_a2a_service()
    client = _app(a2a=service)
    assert _rpc(client, "invoke-key", "message/send").status_code == 200

    def cont(key: str, context_id: str, *, nested: bool = False):
        message = {"parts": [{"kind": "text", "text": "more"}]}
        if nested:
            message["contextId"] = context_id
            params = {"message": message}
        else:
            params = {"message": message, "contextId": context_id}
        return _call(client, key, "message/send", params)

    assert cont("invoke-key", "s-mine").status_code == 200
    assert cont("invoke-key", "s-mine", nested=True).status_code == 200
    for nested in (False, True):
        other = cont("invoke-key", "s-other", nested=nested)
        assert other.status_code == 403
        assert _code(other) == _MISSING
        assert other.json()["data"]["scope"] == "runs:read"
    # Streaming continuation follows the same rule.
    stream = _call(client, "invoke-key", "message/stream", {"contextId": "s-other"})
    assert stream.status_code == 403
    # runs:read + a2a:invoke (or legacy_full) continues any task of the workspace.
    assert cont("read-invoke-key", "s-other").status_code == 200
    assert cont("legacy-key", "s-other").status_code == 200
    # runs:read alone never invokes.
    read_only = cont("read-key", "s-mine")
    assert read_only.status_code == 403
    assert read_only.json()["data"]["scope"] == "a2a:invoke"
    assert service.handle_message_send.await_count == 5


def test_invoke_only_key_reads_only_tasks_it_started_runs_read_reads_any():
    service = _a2a_service()

    async def send(payload, *, principal, scope, on_session_created):
        await on_session_created("s-mine")
        return {"jsonrpc": "2.0", "id": "r1", "result": {}}

    service.handle_message_send.side_effect = send
    client = _app(a2a=service)

    def get(key: str, task_id: str):
        return client.post(
            "/api/a2a",
            headers={"X-Api-Key": key},
            json={"jsonrpc": "2.0", "id": "r1", "method": "tasks/get", "params": {"id": task_id}},
        )

    assert _rpc(client, "invoke-key", "message/send").status_code == 200
    assert get("invoke-key", "s-mine").status_code == 200
    # Another task of the same workspace (e.g. started in the UI or by another key).
    other = get("invoke-key", "s-other")
    assert other.status_code == 403
    assert _code(other) == "SERVICE_KEY_SCOPE_MISSING"
    assert other.json()["data"]["scope"] == "runs:read"
    # A task another key started is not "its own" either.
    assert get("team-key", "s-mine").status_code == 403
    # runs:read (and legacy_full) read any task of the workspace.
    for key in ("read-key", "legacy-key"):
        assert get(key, "s-other").status_code == 200
        assert get(key, "s-mine").status_code == 200
    assert service.handle_task_get.await_count == 5


def test_unknown_a2a_method_still_needs_a_valid_key():
    client = _app(a2a=_a2a_service())
    assert _rpc(client, "no-such-key", "does/notexist").status_code == 401
    assert _rpc(client, "read-key", "does/notexist").json()["error"]["code"] == -32601


def test_legacy_full_key_keeps_full_behavior_and_is_flagged():  # P4-A12
    service = _a2a_service()
    client = _app(a2a=service)
    for method in ("message/send", "tasks/get", "tasks/cancel"):
        assert _rpc(client, "legacy-key", method).status_code == 200
    # Same personal workspace as before the upgrade.
    assert service.handle_message_send.call_args.kwargs["scope"] == OwnerScope.personal(OWNER)
    # The flag itself is shown on the key listing (application test).
    assert KEYS["hash:legacy-key"].legacy_full is True


def test_team_bound_key_rejected_outside_team():
    service = _a2a_service()
    client = _app(a2a=service)

    other = _rpc(client, "team-key", "message/send", headers={"X-Workspace-Id": "team-b"})
    assert other.status_code == 403
    assert _code(other) == "SERVICE_KEY_TEAM_MISMATCH"
    # Its owner left the bound team: the key no longer acts anywhere.
    gone = _rpc(client, "gone-team-key", "message/send")
    assert gone.status_code == 403
    assert _code(gone) == "SERVICE_KEY_TEAM_MISMATCH"
    # An unbound key never acts in a team workspace.
    unbound = _rpc(client, "invoke-key", "message/send", headers={"X-Workspace-Id": TEAM})
    assert unbound.status_code == 403
    assert _code(unbound) == "SERVICE_KEY_TEAM_MISMATCH"
    service.handle_message_send.assert_not_awaited()

    for headers in ({}, {"X-Workspace-Id": TEAM}):
        assert _rpc(client, "team-key", "message/send", headers=headers).status_code == 200
        kwargs = service.handle_message_send.call_args.kwargs
        assert kwargs["scope"] == OwnerScope.team(OWNER, TEAM)
        assert kwargs["principal"].team_roles == {TEAM: TeamRole.MEMBER}


def test_missing_or_unknown_key_is_401_and_the_secret_is_never_logged(caplog):
    caplog.set_level(logging.DEBUG)
    client = _app(a2a=_a2a_service())
    assert client.post("/api/a2a", json={"method": "tasks/get"}).status_code == 401
    assert _rpc(client, "oc_super_secret_value", "tasks/get").status_code == 401
    assert _rpc(client, "read-key", "tasks/get").status_code == 200
    assert "oc_super_secret_value" not in caplog.text
    assert "read-key" not in caplog.text


# ---------------------------------------------------------------------------
# approvals:decide
# ---------------------------------------------------------------------------


def _decide(client, key: str, approval_id, decision: str = "approved", headers=None):
    return client.post(
        f"/api/service/approval-batches/{approval_id}/commands/decide",
        headers={"X-Api-Key": key, **(headers or {})},
        json={"decision": decision},
    )


def test_decide_without_approvals_decide_scope_is_403_before_any_read():
    agent = AsyncMock()
    client = _app(agent=agent)
    for key in ("read-key", "invoke-key"):
        response = _decide(client, key, "00000000-0000-0000-0000-000000000001")
        assert response.status_code == 403
        assert _code(response) == "SERVICE_KEY_SCOPE_MISSING"
    agent.decide_approval.assert_not_awaited()


def test_legacy_full_key_has_no_approval_power():
    # legacy_full keeps its pre-upgrade A2A behaviour but never approves (decision ⑦).
    agent = AsyncMock()
    client = _app(agent=agent)
    response = _decide(client, "legacy-key", "00000000-0000-0000-0000-000000000001")
    assert response.status_code == 403
    assert _code(response) == "SERVICE_KEY_SCOPE_MISSING"
    agent.decide_approval.assert_not_awaited()


def test_personal_owners_key_decides_a_t1_as_its_own_identity():
    entry = _entry(team_id=None, owner_user_id=OWNER, self_approval_permitted=True)
    directory = Directory()
    _, agent, uow, _ = _decide_harness(
        directory, service_keys=SERVICE_KEYS, entries=[entry], requester=OWNER
    )
    client = _app(agent=agent)

    response = _decide(client, "approve-key", entry.approval_id)

    assert response.status_code == 200, response.text
    # The gate ran (requester proof read); command and audit name the key.
    assert "requester" in directory.journal
    sent = uow.execution_commands.receive.call_args.args[0]
    assert sent.payload["actor_user_id"] == "service_key:approve-key"
    audit = uow.approval_audit.append.await_args.kwargs["log"]
    assert audit.actor_user_id == "service_key:approve-key"
    assert audit.metadata["approver"]["service_key_id"] == "approve-key"


@pytest.mark.parametrize(
    "governance",
    [GovernanceExecutionPolicy(), GovernanceExecutionPolicy(tiers="template")],
    ids=["baseline", "template"],
)
def test_team_key_decides_t1_with_its_owners_standing(governance):
    # The key's owner requested the Run and the policy permits self-approval of
    # this T1, so the owner's key may approve it too.
    entry = _entry(team_id=TEAM, tier="T1", self_approval_permitted=True)
    directory = Directory(**{OWNER: ApproverStanding(team_role=TeamRole.OWNER, group_member=True)})
    _, agent, uow, _ = _decide_harness(
        directory,
        service_keys=SERVICE_KEYS,
        entries=[entry],
        governance=governance,
        requester=OWNER,
    )
    client = _app(agent=agent)

    response = _decide(client, "team-key", entry.approval_id)

    assert response.status_code == 200, response.text
    # Decided in its bound team, under the approver lock, with the owner's standing.
    assert f"lock:{TEAM}:shared" in directory.journal
    assert f"standing:{TEAM}:{OWNER}" in directory.journal
    sent = uow.execution_commands.receive.call_args.args[0]
    assert sent.payload["actor_user_id"] == "service_key:team-key"


@pytest.mark.parametrize(
    "governance",
    [GovernanceExecutionPolicy(), GovernanceExecutionPolicy(tiers="template")],
    ids=["baseline", "template"],
)
def test_team_key_is_refused_a_t2_with_a_typed_reason(governance):
    entry = _entry(team_id=TEAM, tier="T2", self_approval_permitted=True)
    directory = Directory(**{OWNER: ApproverStanding(team_role=TeamRole.OWNER, group_member=True)})
    _, agent, uow, _ = _decide_harness(
        directory,
        service_keys=SERVICE_KEYS,
        entries=[entry],
        governance=governance,
        requester="someone-else",
    )
    client = _app(agent=agent)

    response = _decide(client, "team-key", entry.approval_id)

    assert response.status_code == 403
    assert response.json()["data"] == {
        "code": "APPROVER_NOT_ELIGIBLE",
        "reason": "SERVICE_KEY_TIER_NOT_ALLOWED",
    }
    uow.execution_commands.receive.assert_not_called()
    uow.approval_audit.append.assert_not_awaited()


def test_team_key_of_a_plain_member_is_refused_under_the_template():
    entry = _entry(team_id=TEAM, tier="T1")
    directory = Directory()  # OWNER is a plain member of no approver group
    directory.standings[OWNER] = ApproverStanding(team_role=TeamRole.MEMBER, group_member=False)
    _, agent, uow, _ = _decide_harness(
        directory,
        service_keys=SERVICE_KEYS,
        entries=[entry],
        governance=GovernanceExecutionPolicy(tiers="template"),
        requester="someone-else",
    )
    client = _app(agent=agent)

    response = _decide(client, "team-key", entry.approval_id)

    assert response.status_code == 403
    assert response.json()["data"]["reason"] == "SERVICE_KEY_OWNER_NOT_ELIGIBLE"
    uow.execution_commands.receive.assert_not_called()


def test_team_key_with_another_teams_approval_id_and_no_header_is_not_found():
    # The key decides only in its bound team: team B's approval is not found there.
    entry = _entry(team_id="team-b", tier="T1")
    directory = Directory()
    _, agent, uow, _ = _decide_harness(
        directory, service_keys=SERVICE_KEYS, entries=[entry], requester=OWNER
    )
    projection = agent._run_projection
    projection.pending_approval.side_effect = lambda *, approval_id, owner_scope: (
        entry if approval_id == entry.approval_id and owner_scope.team_id == entry.team_id else None
    )
    client = _app(agent=agent)

    response = _decide(client, "team-key", entry.approval_id)

    assert response.status_code == 404
    scope = projection.pending_approval.call_args.kwargs["owner_scope"]
    assert scope == OwnerScope.team(OWNER, TEAM)
    assert directory.journal == []
    uow.execution_commands.receive.assert_not_called()


def test_team_service_key_cannot_decide_in_another_team():
    agent = AsyncMock()
    client = _app(agent=agent)
    response = _decide(
        client,
        "team-key",
        "00000000-0000-0000-0000-000000000001",
        headers={"X-Workspace-Id": "team-b"},
    )
    assert response.status_code == 403
    assert _code(response) == "SERVICE_KEY_TEAM_MISMATCH"
    agent.decide_approval.assert_not_awaited()


async def test_a2a_service_reads_in_the_keys_team_workspace():
    # The route passes the key's workspace; the service no longer assumes personal.
    from app.domain.execution.run import RunStatus
    from tests.app.application.services.test_a2a_server_service import (
        _FakeRunProjection,
        _LookupSessionService,
        _task_service,
    )

    sessions = _LookupSessionService(SimpleNamespace(id="s1", active_execution_run_id=None))
    projection = _FakeRunProjection(run_id=None, status=RunStatus.WAITING)
    service = _task_service(session_service=sessions, run_projection=projection)
    team_scope = OwnerScope.team(OWNER, TEAM)

    await service.handle_task_get(
        {"id": "r1", "params": {"id": "s1"}},
        principal=SimpleNamespace(user_id=OWNER),
        scope=team_scope,
    )

    assert sessions.get_calls == [("s1", team_scope)]
    assert projection.latest_calls[0]["owner_scope"] == team_scope


def test_refused_valid_keys_and_invalid_keys_are_separate_metric_series():
    from prometheus_client import REGISTRY

    def count(reason: str) -> float:
        return (
            REGISTRY.get_sample_value("service_key_auth_failures_total", {"reason": reason}) or 0.0
        )

    client = _app(a2a=_a2a_service())
    invalid, refused = count("invalid"), count("refused")
    _rpc(client, "no-such-key", "tasks/get")
    assert (count("invalid") - invalid, count("refused") - refused) == (1.0, 0.0)
    _rpc(client, "team-key", "tasks/get", headers={"X-Workspace-Id": "team-b"})
    assert (count("invalid") - invalid, count("refused") - refused) == (1.0, 1.0)
