"""P3-02: POST /approval-batches/{batch_id}/commands/decide-batch.

A bare FastAPI app with the real approval router and the real AgentService;
only the projection read port, the command sink and auth are doubles.
"""

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.execution.command_ingress import CommandIngress
from app.application.ports.queries import ApprovalInboxEntry
from app.application.services.agent_service import AgentService
from app.application.services.approver_eligibility import ApprovalDecisionGate
from app.domain.models.scope import OwnerScope, Principal, WorkspaceContext
from app.domain.models.user import GlobalRole
from app.domain.runtime_policy.execution import GovernanceExecutionPolicy
from app.interfaces.auth_dependencies import get_workspace_context, require_non_auditor
from app.interfaces.endpoints import approval_routes
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.service_dependencies import (
    get_agent_service,
    get_approval_inbox_service,
)


def _entry(run_id, batch_id, *, digest, invocation_id=None, **extra) -> ApprovalInboxEntry:
    return ApprovalInboxEntry(
        approval_id=uuid4(),
        run_id=run_id,
        source_entity_type="session",
        source_entity_id="session-1",
        approval_kind="tool_effect",
        subject_activity_id=uuid4(),
        subject_label="write_order",
        risk_summary="Write to an external system",
        status="pending",
        decision=None,
        decided_by_user_id=None,
        requested_at=datetime(2026, 11, 30, tzinfo=UTC),
        decided_at=None,
        batch_id=batch_id,
        invocation_id=invocation_id or uuid4(),
        subject_digest=digest,
        **{"owner_user_id": "caller-1", **extra},
    )


@pytest.fixture
def seeded_batch():
    run_id, batch_id, foreign_run = uuid4(), uuid4(), uuid4()
    entries = [
        _entry(run_id, batch_id, digest="a" * 64),
        _entry(run_id, batch_id, digest="b" * 64),
        _entry(run_id, batch_id, digest="c" * 64),
    ]
    # A pending approval of another Run (same reviewer scope, different batch).
    foreign = _entry(foreign_run, uuid4(), digest="d" * 64)
    sink = SimpleNamespace(receive=AsyncMock())
    projection = SimpleNamespace(
        pending_approvals_for_batch=AsyncMock(
            side_effect=lambda *, batch_id, owner_scope: tuple(
                item for item in (*entries, foreign) if item.batch_id == batch_id
            )
        ),
        run_id_for_pending_approval=AsyncMock(return_value=run_id),
        pending_approval=AsyncMock(
            side_effect=lambda *, approval_id, owner_scope: replace(
                _entry(run_id, None, digest="a" * 64), approval_id=approval_id
            )
        ),
    )
    usage = SimpleNamespace(
        approval_subject=AsyncMock(return_value="a" * 64),
        # The personal workspace owner requested the Run (self-approval allowed).
        run_requester=AsyncMock(return_value="caller-1"),
    )
    approvers = SimpleNamespace(lock_team_approvers=AsyncMock(), approver_standing=AsyncMock())
    # The decision's audit outbox, written in the decision's own unit of work.
    audit = SimpleNamespace(append=AsyncMock(return_value=True))
    commit = AsyncMock()

    @asynccontextmanager
    async def uow_factory(auth=None):
        yield SimpleNamespace(
            execution_usage=usage,
            execution_commands=sink,
            approver_groups=approvers,
            approval_audit=audit,
            commit=commit,
        )

    governance = {"current": GovernanceExecutionPolicy()}

    async def governance_for_run(run, owner_scope):
        return governance["current"]

    agent = AgentService(
        uow_factory=uow_factory,
        admission_service=None,
        command_ingress=CommandIngress(writer=sink),
        public_projection=None,
        run_projection=projection,
        approval_gate=ApprovalDecisionGate(governance_for_run=governance_for_run),
    )
    return SimpleNamespace(
        run_id=run_id,
        batch_id=batch_id,
        entries=entries,
        foreign=foreign,
        sink=sink,
        projection=projection,
        agent=agent,
        audit=audit,
        commit=commit,
        governance=governance,
        approvers=approvers,
    )


@pytest.fixture
def client(seeded_batch):
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(approval_routes.router)
    app.include_router(approval_routes.inbox_router)

    async def ctx() -> WorkspaceContext:
        return WorkspaceContext(
            principal=Principal(user_id="caller-1", global_role=GlobalRole.USER),
            scope=OwnerScope.personal("caller-1"),
        )

    inbox = SimpleNamespace(
        list_approvals=AsyncMock(
            return_value=(
                _entry(
                    seeded_batch.run_id,
                    seeded_batch.batch_id,
                    digest="a" * 64,
                    lineage={
                        "root_run_id": str(seeded_batch.run_id),
                        "parent_run_id": None,
                        "delegation_id": None,
                    },
                ),
            )
        )
    )
    app.dependency_overrides[get_workspace_context] = ctx
    app.dependency_overrides[require_non_auditor] = lambda: Principal(user_id="caller-1")
    app.dependency_overrides[get_agent_service] = lambda: seeded_batch.agent
    app.dependency_overrides[get_approval_inbox_service] = lambda: inbox
    with TestClient(app) as test_client:
        yield test_client


def _decide(client, batch_id, decisions):
    return client.post(
        f"/approval-batches/{batch_id}/commands/decide-batch", json={"decisions": decisions}
    )


def test_p3_decide_batch_partial_and_review_foreign_invocation_not_pending(client, seeded_batch):
    batch = seeded_batch.batch_id
    first, second, _ = seeded_batch.entries
    inv0, inv1 = str(first.invocation_id), str(second.invocation_id)
    other_run_inv = str(seeded_batch.foreign.invocation_id)
    resp = _decide(
        client,
        batch,
        [
            {"invocation_id": inv0, "expected_subject_digest": "a" * 64, "decision": "approved"},
            {"invocation_id": inv1, "expected_subject_digest": "0" * 64, "decision": "approved"},
            {
                "invocation_id": other_run_inv,
                "expected_subject_digest": None,
                "decision": "rejected",
            },
        ],
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    statuses = {r["invocation_id"]: r["status"] for r in data["results"]}
    assert statuses == {inv0: "applied", inv1: "subject_changed", other_run_inv: "not_pending"}
    foreign = next(r for r in data["results"] if r["invocation_id"] == other_run_inv)
    # Nothing about the other Run leaks: no approval id, no run id.
    assert foreign["approval_id"] is None
    assert str(seeded_batch.foreign.run_id) not in resp.text
    assert str(seeded_batch.foreign.approval_id) not in resp.text
    assert data["run_id"] == str(seeded_batch.run_id)
    assert data["batch_id"] == str(batch)
    # Results keep request order.
    assert [r["invocation_id"] for r in data["results"]] == [inv0, inv1, other_run_inv]

    sent = seeded_batch.sink.receive.call_args.args[0]
    assert seeded_batch.sink.receive.await_count == 1
    assert sent.command_type == "DecideApprovalBatch"
    assert sent.stream_id == str(seeded_batch.run_id)
    assert sent.payload == {
        "batch_id": str(batch),
        "actor_user_id": "caller-1",
        "decisions": [
            {
                "approval_id": str(first.approval_id),
                "expected_subject_digest": "a" * 64,
                "decision": "approved",
                "feedback": "",
                # Phase 4 quorum: earlier voters found ineligible (none for a T1).
                "revoked_approvers": [],
            }
        ],
    }
    assert sent.command_schema_version == 2
    # One audit outbox entry, keyed by the command, in the decision's unit of work.
    appended = seeded_batch.audit.append.call_args.kwargs
    assert appended["dedupe_key"] == str(sent.command_id)
    audit = appended["log"]
    assert audit.action == "agent_approval_batch_decided"
    assert audit.resource_id == str(seeded_batch.run_id)
    assert audit.actor_user_id == "caller-1"
    assert audit.metadata == {
        "batch_id": str(batch),
        "decisions": [
            {
                "approval_id": str(first.approval_id),
                "decision": "approved",
                "tier": None,
                "quorum": None,
                "feedback_provided": False,
            }
        ],
    }


def test_p3_decide_batch_mixed_verdicts_submit_one_atomic_command(client, seeded_batch):
    entries = seeded_batch.entries
    body = [
        {
            "invocation_id": str(entries[0].invocation_id),
            "expected_subject_digest": "a" * 64,
            "decision": "approved",
        },
        {
            "invocation_id": str(entries[1].invocation_id),
            "expected_subject_digest": "b" * 64,
            "decision": "approved",
        },
        {
            "invocation_id": str(entries[2].invocation_id),
            "expected_subject_digest": "c" * 64,
            "decision": "declined_with_feedback",
            "feedback": "Use the staging endpoint instead.",
        },
    ]
    first = _decide(client, seeded_batch.batch_id, body)
    again = _decide(client, seeded_batch.batch_id, body)
    assert first.status_code == again.status_code == 200
    assert {r["status"] for r in first.json()["data"]["results"]} == {"applied"}
    sent = [call.args[0] for call in seeded_batch.sink.receive.call_args_list]
    assert len(sent) == 2
    # A retried identical request is the same command (idempotent ingress).
    assert sent[0].command_id == sent[1].command_id
    decisions = sent[0].payload["decisions"]
    assert [item["decision"] for item in decisions] == [
        "approved",
        "approved",
        "declined_with_feedback",
    ]
    assert decisions[2]["feedback"] == "Use the staging endpoint instead."


def test_p3_decide_batch_without_valid_items_submits_nothing(client, seeded_batch):
    entries = seeded_batch.entries
    resp = _decide(
        client,
        seeded_batch.batch_id,
        [
            {
                "invocation_id": str(entries[0].invocation_id),
                "expected_subject_digest": "f" * 64,
                "decision": "approved",
            },
            {
                "invocation_id": str(uuid4()),
                "expected_subject_digest": None,
                "decision": "approved",
            },
        ],
    )
    assert resp.status_code == 200
    assert [r["status"] for r in resp.json()["data"]["results"]] == [
        "subject_changed",
        "not_pending",
    ]
    seeded_batch.sink.receive.assert_not_awaited()
    seeded_batch.audit.append.assert_not_awaited()


def test_p3_decide_batch_unknown_batch_is_not_found(client, seeded_batch):
    resp = _decide(
        client,
        uuid4(),
        [{"invocation_id": str(uuid4()), "expected_subject_digest": None, "decision": "approved"}],
    )
    assert resp.status_code == 404
    seeded_batch.sink.receive.assert_not_awaited()


def test_p3_decide_batch_rejects_repeated_invocation_and_bad_verdict(client, seeded_batch):
    inv = str(seeded_batch.entries[0].invocation_id)
    item = {"invocation_id": inv, "expected_subject_digest": "a" * 64, "decision": "approved"}
    assert _decide(client, seeded_batch.batch_id, [item, item]).status_code == 422
    assert (
        _decide(client, seeded_batch.batch_id, [{**item, "decision": "cancelled"}]).status_code
        == 422
    )
    assert (
        _decide(client, seeded_batch.batch_id, [{**item, "feedback": "x" * 2049}]).status_code
        == 422
    )
    assert _decide(client, seeded_batch.batch_id, []).status_code == 422
    seeded_batch.sink.receive.assert_not_awaited()


def test_p3_single_decide_accepts_declined_with_feedback(client, seeded_batch):
    approval_id = uuid4()
    resp = client.post(
        f"/approval-batches/{approval_id}/commands/decide",
        json={"decision": "declined_with_feedback", "feedback": "Narrow the query first."},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["decision"] == "declined_with_feedback"
    sent = seeded_batch.sink.receive.call_args.args[0]
    assert sent.command_type == "DecideApproval"
    # Phase 4 appended DecideApproval v4 (quorum revoked_approvers).
    assert sent.command_schema_version == 4
    assert sent.payload["decision"] == "declined_with_feedback"
    assert sent.payload["feedback"] == "Narrow the query first."
    assert sent.payload["batch_id"] is None
    # Audited in the same unit of work as the command; the feedback text (the
    # reviewer's private content) stays out of the audit entry.
    appended = seeded_batch.audit.append.call_args.kwargs
    assert appended["dedupe_key"] == str(sent.command_id)
    assert appended["run_id"] == seeded_batch.run_id
    audit = appended["log"]
    assert audit.action == "agent_approval_declined_with_feedback"
    assert audit.resource_type == "run"
    assert audit.actor_ip == "testclient"
    assert audit.metadata["feedback_provided"] is True
    assert "Narrow the query first." not in audit.model_dump_json()


def test_p3_inbox_items_carry_batch_invocation_lineage_and_brief(client, seeded_batch):
    resp = client.get("/approvals?status=declined_with_feedback")
    assert resp.status_code == 200, resp.text
    item = resp.json()["data"]["items"][0]
    assert item["batch_id"] == str(seeded_batch.batch_id)
    assert item["invocation_id"]
    assert item["subject_digest"] == "a" * 64
    assert item["lineage"] == {
        "root_run_id": str(seeded_batch.run_id),
        "parent_run_id": None,
        "delegation_id": None,
    }
    assert item["brief"] is None


def test_p4_self_approval_is_refused_with_403_and_its_eligibility_code(client, seeded_batch):
    # A team-scoped T1 approval whose Run the caller requested, under a Run
    # that froze the template tiers (P4-A05); the baseline would allow it.
    seeded_batch.governance["current"] = GovernanceExecutionPolicy(tiers="template")
    seeded_batch.approvers.approver_standing.return_value = SimpleNamespace(
        team_role="member", group_member=False
    )
    seeded_batch.projection.pending_approval.side_effect = None
    seeded_batch.projection.pending_approval.return_value = _entry(
        seeded_batch.run_id,
        None,
        digest="a" * 64,
        team_id="team-a",
        owner_user_id=None,
        tier="T1",
        self_approval_permitted=False,
    )
    resp = client.post(
        f"/approval-batches/{uuid4()}/commands/decide", json={"decision": "approved"}
    )
    assert resp.status_code == 403, resp.text
    body = resp.json()
    assert body["data"] == {"code": "SELF_APPROVAL_FORBIDDEN"}
    assert "SELF_APPROVAL_FORBIDDEN" in body["msg"]
    seeded_batch.sink.receive.assert_not_awaited()
    seeded_batch.audit.append.assert_not_awaited()


@pytest.mark.parametrize("path", ["decide", "decide-batch"])
def test_p4_a08_audit_outbox_failure_leaves_the_decision_uncommitted(client, seeded_batch, path):
    # The audit entry is written after the command in the same unit of work;
    # when it fails, the unit of work is never committed (the real one rolls
    # the command back -- see test_approval_audit_atomicity_postgres).
    seeded_batch.audit.append.side_effect = RuntimeError("audit outbox down")
    first = seeded_batch.entries[0]
    if path == "decide":
        url, body = f"/approval-batches/{uuid4()}/commands/decide", {"decision": "approved"}
    else:
        url = f"/approval-batches/{seeded_batch.batch_id}/commands/decide-batch"
        body = {
            "decisions": [
                {
                    "invocation_id": str(first.invocation_id),
                    "expected_subject_digest": "a" * 64,
                    "decision": "approved",
                }
            ]
        }
    with pytest.raises(RuntimeError, match="audit outbox down"):
        client.post(url, json=body)
    seeded_batch.sink.receive.assert_awaited_once()
    seeded_batch.audit.append.assert_awaited_once()
    seeded_batch.commit.assert_not_awaited()
