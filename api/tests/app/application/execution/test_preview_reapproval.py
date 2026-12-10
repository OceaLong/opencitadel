"""P4 decision ⑪: a send-time preview change goes back to approval.

The send recomputes the preview its approval bound. When it changed, nothing
is sent: ``ActivityFailed(TOOL_PREVIEW_CHANGED)`` is followed by
``ApprovalSuperseded`` (the old approval never authorizes again), the call is
re-previewed, and a new approval for the same invocation -- bound to the new
preview digest, card ``changed`` -- is requested. Only once it is approved does
the send run (and recompute again). After ``PREVIEW_CHANGE_LIMIT`` consecutive
changes the Run fails ``TOOL_PREVIEW_UNSTABLE``.

The Agent cases drive the real v3 planner, aggregate and the real
``tool.preview`` / ``tool.call`` handlers (spy sandbox, fake MCP server); every
test asserts what was sent.
"""

from __future__ import annotations

from uuid import UUID

import pytest

from app.application.execution import activity_types
from app.application.execution.activities.tool_call import ToolCallActivityHandler
from app.application.execution.activities.tool_preview import ToolPreviewActivityHandler
from app.application.execution.decisions import next_command
from app.application.execution.decisions.base import activity_identity, command
from app.application.execution.run_context import run_execution_context
from app.domain.execution.preview import (
    PREVIEW_CHANGE_LIMIT,
    TOOL_PREVIEW_CHANGED,
    TOOL_PREVIEW_UNSTABLE,
    preview_activity_id,
)
from app.domain.execution.run import (
    InvalidRunTransitionError,
    RunStatus,
    preview_reapproval_chain,
)
from tests.app.application.execution.test_tool_preview import (
    AFTER,
    BEFORE,
    PATH,
    _activity_request,
    _apply,
    _Effects,
    _frozen,
    _Sandbox,
    _state,
    _v3_next,
)
from tests.app.execution_test_support import run_execution_context_for

ARGUMENTS = {"filepath": PATH, "content": AFTER}


def _fail(state, activity_id, outcome):
    """FailActivity v3: the not-sent evidence rides along as public data."""
    registered = command(
        state,
        "FailActivity",
        {
            "activity_id": str(activity_id),
            "generation": state.retry_generation,
            "failure_code": outcome.failure_code,
            "public_data": dict(outcome.public_data),
        },
    ).model_copy(update={"command_schema_version": 3})
    return _apply(state, registered)


def _complete(state, activity_id, outcome):
    return _apply(
        state,
        command(
            state,
            "CompleteActivity",
            {
                "activity_id": str(activity_id),
                "generation": state.retry_generation,
                "result_ref": outcome.result_ref,
                "result_summary": outcome.result_summary,
                "decision_data": dict(outcome.decision_data),
                "public_data": dict(outcome.public_data),
            },
        ),
    )


def _approve(state, approval_id, digest):
    return _apply(
        state,
        command(
            state,
            "DecideApproval",
            {
                "approval_id": str(approval_id),
                "decision": "approved",
                "actor_user_id": "reviewer-1",
                "feedback": "",
                "expected_subject_digest": digest,
            },
        ),
    )


class _Run:
    """A v3 Agent Run whose round-0 model turn made the frozen call ``setup.raw``."""

    def __init__(self, setup) -> None:
        self.setup = setup
        self.outcomes: dict = {}
        self.events: list = []
        self.approval_requests: list[dict] = []
        self.sends = 0
        self.state = _state(setup.context.run.run_id)

    @classmethod
    async def file(cls, sandbox):
        run_id = run_execution_context_for("agent").run_id
        model_id = activity_identity(_state(run_id), "model:0")
        return cls(await _frozen(sandbox, "write_file", ARGUMENTS, model_id=model_id))

    def apply(self, registered):
        self.state, decision = _apply(self.state, registered)
        self.events.extend(event.event_type for event in decision.events)
        return decision

    def to_round(self) -> None:
        """Settle retrieval / context.prepare, then the model turn with the call."""
        while True:
            requested = _v3_next(self.state, self.outcomes)
            assert requested.command_type == "RequestActivity"
            identity = UUID(requested.payload["activity_id"])
            self.apply(requested)
            kind = requested.payload["activity_type"]
            data = {"tool_calls": [self.setup.raw]} if kind == activity_types.MODEL_CALL else {}
            if kind == activity_types.CONTEXT_PREPARE:
                data = {"context_status": "ready", "context_digest": "e" * 64}
            self.outcomes[identity] = data
            self.apply(
                command(
                    self.state,
                    "CompleteActivity",
                    {
                        "activity_id": str(identity),
                        "generation": 0,
                        "result_ref": f"result://{identity}",
                        "decision_data": data,
                    },
                )
            )
            if kind == activity_types.MODEL_CALL:
                return

    def _request(self, requested):
        return _activity_request(self.state, requested).model_copy(
            update={
                "input_ref": self.setup.model.input_ref,
                "input_digest": self.setup.model.input_digest,
            }
        )

    async def step(self, *, before_send=None):
        """Run the planner's next command (and any Activity it requests) once."""
        requested = _v3_next(self.state, self.outcomes)
        if requested is None:
            return None
        kind = requested.command_type
        if kind == "RequestApproval":
            self.approval_requests.append(dict(requested.payload))
        if kind != "RequestActivity":
            self.apply(requested)
            return requested
        self.apply(requested)
        request = self._request(requested)
        setup = self.setup
        if request.activity_type == activity_types.TOOL_PREVIEW:
            outcome = await ToolPreviewActivityHandler(
                objects=setup.objects, tools=setup.catalog
            ).execute(request, setup.context)
        elif request.activity_type == activity_types.TOOL_CALL:
            if before_send is not None:
                before_send(self)
            self.sends += 1
            handler = ToolCallActivityHandler(
                objects=setup.objects, tools=setup.catalog, effects=_Effects(setup.factory)
            )
            outcome = await handler.execute(request, setup.context)
        else:
            # The next round's context.prepare: the round is over.
            return requested
        self.outcomes[request.activity_id] = dict(outcome.decision_data)
        if outcome.status == "succeeded":
            self.state, decision = _complete(self.state, request.activity_id, outcome)
        else:
            self.state, decision = _fail(self.state, request.activity_id, outcome)
        self.events.extend(event.event_type for event in decision.events)
        return requested

    def approve_pending(self) -> None:
        for pending in self.state.pending_approvals:
            self.apply(
                command(
                    self.state,
                    "DecideApproval",
                    {
                        "approval_id": str(pending.approval_id),
                        "decision": "approved",
                        "actor_user_id": "reviewer-1",
                        "feedback": "",
                        "expected_subject_digest": pending.subject_digest,
                    },
                )
            )

    async def until(self, done, *, before_send=None, limit: int = 40) -> None:
        """Step (approving requests) until ``done(self)``; bounded, never hangs."""
        for _ in range(limit):
            if done(self):
                return
            requested = await self.step(before_send=before_send)
            if requested is None or requested.command_type in {"DeclareRoundBatch", "WaitRun"}:
                self.approve_pending()
        raise AssertionError("condition not reached")

    async def drive(self, *, before_send=None, limit: int = 40):
        """Step until the round ends or the Run stops, approving every request."""
        for _ in range(limit):
            requested = await self.step(before_send=before_send)
            if self.state.status in {RunStatus.FAILED, RunStatus.COMPLETED}:
                return requested
            if requested is None or requested.command_type == "WaitRun":
                assert self.state.pending_approvals, "idle without a pending approval"
                self.approve_pending()
                continue
            if requested.command_type in {"RequestApproval", "DeclareRoundBatch"}:
                self.approve_pending()
                continue
            if (
                requested.command_type == "RequestActivity"
                and requested.payload["activity_type"] == activity_types.CONTEXT_PREPARE
            ):
                return requested
        raise AssertionError("the Run did not settle")


def _change_file_on_sends(sandbox: _Sandbox, *sends: int):
    """``before_send`` hook: someone edits the file before the given send numbers."""

    def hook(run: _Run) -> None:
        if run.sends + 1 in sends:
            sandbox.files[PATH] = f"print('edited before send {run.sends + 1}')\n"

    return hook


@pytest.mark.asyncio
async def test_file_write_preview_changed_goes_back_to_approval_and_sends_once():
    sandbox = _Sandbox({PATH: BEFORE})
    run = await _Run.file(sandbox)
    run.to_round()

    final = await run.drive(before_send=_change_file_on_sends(sandbox, 1))

    # The round finished: the next model turn's context is being prepared.
    assert final.payload["activity_type"] == activity_types.CONTEXT_PREPARE
    assert run.sends == 2
    assert [name for name, _ in sandbox.writes] == ["write_file"]
    assert sandbox.files[PATH] == AFTER
    assert run.state.failure_code is None
    # Fact order: the changed send, its supersession, the re-preview, the re-approval.
    first_failure = run.events.index("ActivityFailed")
    assert run.events[first_failure + 1] == "ApprovalSuperseded"
    assert run.events.count("PreviewProduced") == 2
    record = run.state.approval_supersessions[0]
    assert record.changes == 1
    assert record.superseded_by is not None
    # The re-approval: same invocation, new preview digest, card "changed".
    again = run.approval_requests[-1]
    assert again["preview_status"] == "changed"
    assert again["supersedes_approval_id"] == str(record.approval_id)
    assert again["subject"]["invocation_id"] == str(run.setup.call.subject.invocation_id)
    assert again["subject_digest"] != record.subject_digest
    assert "edited before send 1" in again["preview_summary"]
    invocation = run.setup.call.subject.invocation_id
    assert [digest for item, digest in run.state.previews if item == invocation][1] == again[
        "preview_digest"
    ]
    # The model sees one result for the call: the re-approved send's.
    chain = preview_reapproval_chain(run.state, record.subject_activity_id)
    assert len(chain) == 2
    assert chain[-1] != record.subject_activity_id


@pytest.mark.asyncio
async def test_nothing_is_sent_before_the_re_approval_is_decided():
    sandbox = _Sandbox({PATH: BEFORE})
    run = await _Run.file(sandbox)
    run.to_round()
    hook = _change_file_on_sends(sandbox, 1)

    # Up to the changed send and the re-approval request, approving the first.
    await run.until(
        lambda r: any(item.superseded_by for item in r.state.approval_supersessions),
        before_send=hook,
    )
    assert sandbox.writes == []
    pending = run.state.pending_approvals
    assert len(pending) == 1
    record = run.state.approval_supersessions[0]
    # The Run parks on the re-approval; the planner never requests the send.
    assert (run.state.status, run.state.wait_reason) == (RunStatus.WAITING, "approval")
    assert _v3_next(run.state, run.outcomes) is None
    # The aggregate refuses a send under the new subject before approval (even
    # while the Run runs other calls, waiting model A) ...
    running = run.state.model_copy(update={"status": RunStatus.RUNNING, "wait_reason": None})
    request = run.approval_requests[-1]
    cycle_id = UUID(request["subject_activity_id"])
    send = command(
        run.state,
        "RequestActivity",
        {
            "activity_id": str(cycle_id),
            "activity_type": activity_types.TOOL_CALL,
            "timeout_at": "2026-12-02T00:05:00+00:00",
            "input_ref": None,
            "input_digest": "a" * 64,
            "input_payload": {
                "subject": request["subject"],
                "policy_decision": run.setup.raw["policy_decision"],
            },
            "public_data": {},
            "parent_activity_id": None,
            "invocation_id": request["subject"]["invocation_id"],
            "subject_digest": request["subject_digest"],
        },
    ).model_copy(update={"command_schema_version": 5})
    with pytest.raises(InvalidRunTransitionError, match="approved subject"):
        _apply(running, send)
    # ... and under the superseded subject at any identity.
    old = send.model_copy(
        update={
            "payload": {
                **send.payload,
                "activity_id": str(UUID(int=777)),
                "subject_digest": record.subject_digest,
                "input_payload": {
                    **send.payload["input_payload"],
                    "subject": run.setup.call.subject.model_copy(
                        update={
                            "schema_version": 2,
                            "preview_digest": run.state.previews[0][1],
                        }
                    ).model_dump(mode="json"),
                },
            }
        }
    )
    assert old.payload["input_payload"]["subject"]["preview_digest"] == run.state.previews[0][1]
    with pytest.raises(InvalidRunTransitionError, match="approved subject"):
        _apply(running, old)

    # Approving the re-approval lets the send run once (recomputed, unchanged).
    run.approve_pending()
    final = await run.drive()
    assert final.payload["activity_type"] == activity_types.CONTEXT_PREPARE
    assert [name for name, _ in sandbox.writes] == ["write_file"]


@pytest.mark.asyncio
async def test_preview_changing_at_every_send_fails_tool_preview_unstable():
    sandbox = _Sandbox({PATH: BEFORE})
    run = await _Run.file(sandbox)
    run.to_round()

    await run.drive(before_send=_change_file_on_sends(sandbox, *range(1, PREVIEW_CHANGE_LIMIT + 1)))

    assert run.state.status == RunStatus.FAILED
    assert run.state.failure_code == TOOL_PREVIEW_UNSTABLE
    assert run.sends == PREVIEW_CHANGE_LIMIT
    assert sandbox.writes == []
    records = run.state.approval_supersessions
    assert [item.changes for item in records] == list(range(1, PREVIEW_CHANGE_LIMIT + 1))
    # Every re-approval was requested before the limit, none after it.
    assert [item.superseded_by is not None for item in records] == [True, True, False]
    invocation = run.setup.call.subject.invocation_id
    previews = [preview_activity_id(invocation, cycle) for cycle in range(PREVIEW_CHANGE_LIMIT)]
    assert all((identity, "succeeded", 0) in run.state.settled_activities for identity in previews)


@pytest.mark.asyncio
async def test_re_approval_needs_its_own_quorum_and_reuses_no_vote():
    sandbox = _Sandbox({PATH: BEFORE})
    run = await _Run.file(sandbox)
    run.to_round()
    hook = _change_file_on_sends(sandbox, 1)
    await run.until(
        lambda r: any(item.superseded_by for item in r.state.approval_supersessions),
        before_send=hook,
    )
    record = run.state.approval_supersessions[0]
    (pending,) = run.state.pending_approvals
    assert pending.approval_id == record.superseded_by
    assert pending.approval_id != record.approval_id
    assert pending.required_approvals == 1  # T1: one approval, evaluated anew
    assert not run.state.approval_quorum


@pytest.mark.asyncio
async def test_re_approval_request_must_be_the_superseded_intent():
    sandbox = _Sandbox({PATH: BEFORE})
    run = await _Run.file(sandbox)
    run.to_round()
    hook = _change_file_on_sends(sandbox, 1)

    # Stop right before the re-approval request.
    def before_reapproval(current: _Run) -> bool:
        upcoming = _v3_next(current.state, current.outcomes)
        return upcoming is not None and upcoming.command_type == "RequestApproval"

    await run.until(before_reapproval, before_send=hook)
    requested = _v3_next(run.state, run.outcomes)
    payload = requested.payload
    assert payload["preview_status"] == "changed"
    # Another invocation's subject (different arguments) cannot re-approve.
    forged_subject = {**payload["subject"], "arguments_digest": "9" * 64}
    from app.domain.execution.tool_contract import ToolApprovalSubject

    forged_digest = ToolApprovalSubject.model_validate(forged_subject).digest
    forged = requested.model_copy(
        update={"payload": {**payload, "subject": forged_subject, "subject_digest": forged_digest}}
    )
    with pytest.raises(InvalidRunTransitionError, match="superseded intent"):
        _apply(run.state, forged)
    # A re-approval without the changed card, or superseding nothing, is refused.
    for broken in (
        {"supersedes_approval_id": str(UUID(int=5))},
        {"subject_activity_id": str(run.state.approval_supersessions[0].subject_activity_id)},
    ):
        with pytest.raises(InvalidRunTransitionError):
            _apply(run.state, requested.model_copy(update={"payload": {**payload, **broken}}))
    # The real one is accepted once; asking again for the same supersession is not.
    state, _ = _apply(run.state, requested)
    state = state.model_copy(update={"status": RunStatus.RUNNING, "wait_reason": None})
    again = requested.model_copy(
        update={"payload": {**payload, "approval_id": str(UUID(int=6))}}
    ).model_copy(update={"expected_stream_version": state.stream_version})
    with pytest.raises(InvalidRunTransitionError, match="already re-requested"):
        _apply(state, again)


@pytest.mark.asyncio
async def test_mcp_dry_run_changed_is_re_approved_and_sent_once():
    from tests.app.application.execution.test_mcp_tool_preview import (
        COMPANION,
        TOOL,
        _Server,
    )
    from tests.app.application.execution.test_mcp_tool_preview import _frozen as _mcp_frozen

    server = _Server()
    run_id = run_execution_context_for("agent").run_id
    run = _Run(await _mcp_frozen(server, model_id=activity_identity(_state(run_id), "model:0")))
    run.to_round()

    def change(current: _Run) -> None:
        if current.sends == 0:
            server.dry_run = {"would_close": "T-1", "watchers": 3}

    final = await run.drive(before_send=change)

    assert final.payload["activity_type"] == activity_types.CONTEXT_PREPARE
    assert server.calls.count(TOOL) == 1
    # Companion: preview, recompute (changed), re-preview, recompute (same).
    assert server.calls.count(COMPANION) == 4
    again = run.approval_requests[-1]
    assert again["preview_status"] == "changed"
    assert "watchers" in again["preview_summary"]
    assert "3" in again["preview_summary"]
    assert run.state.approval_supersessions[0].changes == 1


@pytest.mark.asyncio
async def test_failed_re_preview_never_approves_blind():
    sandbox = _Sandbox({PATH: BEFORE})
    run = await _Run.file(sandbox)
    run.to_round()

    def break_preview(current: _Run) -> None:
        if current.sends == 0:
            sandbox.files[PATH] = "print('edited')\n"

    await run.until(lambda r: bool(r.state.approval_supersessions), before_send=break_preview)
    sandbox.fail = OSError("sandbox down")  # the re-preview cannot run
    requested = await run.step()
    assert requested.payload["activity_type"] == activity_types.TOOL_PREVIEW
    assert requested.payload["input_payload"]["preview_cycle"] == 1
    stop = _v3_next(run.state, run.outcomes)
    assert stop.command_type == "FailRun"
    assert stop.payload == {"failure_code": TOOL_PREVIEW_CHANGED, "retryable": False}
    assert sandbox.writes == []


# --------------------------------------------------------------------------- remediation


def _remediation_run():
    from tests.app.application.services.test_patrol_remediation_policy import (
        _remediation_state,
    )

    workflow = {
        "policy_decision": {
            "outcome": "require_approval",
            "tier": "T1",
            "reason": None,
            "matched_policy_ids": ["baseline.single.all"],
            "policy_revision_digest": "sha256:" + "1" * 64,
            "policy_input_digest": "sha256:" + "2" * 64,
            "self_approval_permitted": False,
        },
        "plan_preview": {"status": "ready", "plan_digest": "0" * 64, "summary": "plan 0"},
    }
    return _remediation_state(workflow)


def _next(state):
    from tests.app.application.services.test_patrol_remediation_policy import NOW

    return next_command(state, run_execution_context(state), outcomes=None, now=NOW)


def _plan_changed(state, activity_id, digest):
    outcome = type(
        "Outcome",
        (),
        {
            "failure_code": TOOL_PREVIEW_CHANGED,
            "public_data": {
                "status": "not_sent",
                "reason": "preview_changed",
                "drift": "plan_digest",
                "plan_preview": {
                    "status": "ready",
                    "plan_digest": digest,
                    "summary": f"plan {digest[:12]}",
                },
            },
        },
    )()
    return _fail(state, activity_id, outcome)


def test_remediation_plan_drift_is_re_approved_with_the_recomputed_plan():
    state = _remediation_run()
    requested = _next(state)
    assert requested.command_type == "RequestApproval"
    assert requested.payload["preview_digest"] == "0" * 64
    state, _ = _apply(state, requested)
    state, _ = _approve(state, UUID(requested.payload["approval_id"]), None)
    send = _next(state)
    assert send.command_type == "RequestActivity"
    assert "approved_plan" not in send.payload["input_payload"]
    state, _ = _apply(state, send)

    state, failed = _plan_changed(state, UUID(send.payload["activity_id"]), "1" * 64)

    assert [event.event_type for event in failed.events] == [
        "ActivityFailed",
        "ApprovalSuperseded",
    ]
    superseded = failed.events[1].public_payload
    assert superseded["approval_id"] == requested.payload["approval_id"]
    assert superseded["preview_digest"] == "1" * 64
    assert superseded["changes"] == 1
    assert state.status == RunStatus.RUNNING

    again = _next(state)
    assert again.command_type == "RequestApproval"
    assert again.payload["preview_status"] == "changed"
    assert again.payload["preview_digest"] == "1" * 64
    assert again.payload["preview_summary"] == "plan 111111111111"
    assert again.payload["supersedes_approval_id"] == requested.payload["approval_id"]
    assert again.payload["subject_activity_id"] != send.payload["activity_id"]
    assert again.payload["tier"] == "T1"
    state, _ = _apply(state, again)
    # Nothing runs before the re-approval is decided.
    assert _next(state) is None
    state, _ = _approve(state, UUID(again.payload["approval_id"]), None)
    resend = _next(state)
    assert resend.command_type == "RequestActivity"
    assert resend.payload["activity_id"] == again.payload["subject_activity_id"]
    assert resend.payload["input_payload"]["approved_plan"] == {
        "status": "ready",
        "plan_digest": "1" * 64,
        "preview_changes": 1,
    }
    _apply(state, resend)
    # A step input naming a plan no live re-approval bound is refused.
    forged = resend.model_copy(
        update={
            "payload": {
                **resend.payload,
                "input_payload": {
                    **resend.payload["input_payload"],
                    "approved_plan": {"status": "ready", "plan_digest": "2" * 64},
                },
            }
        }
    )
    with pytest.raises(InvalidRunTransitionError, match="re-approved plan"):
        _apply(state, forged)


def test_remediation_plan_drift_at_the_limit_fails_tool_preview_unstable():
    state = _remediation_run()
    for change in range(1, PREVIEW_CHANGE_LIMIT + 1):
        requested = _next(state)
        assert requested.command_type == "RequestApproval"
        state, _ = _apply(state, requested)
        state, _ = _approve(state, UUID(requested.payload["approval_id"]), None)
        send = _next(state)
        state, _ = _apply(state, send)
        state, _ = _plan_changed(state, UUID(send.payload["activity_id"]), str(change) * 64)
        assert state.approval_supersessions[-1].changes == change
    stop = _next(state)
    assert stop.command_type == "FailRun"
    assert stop.payload == {"failure_code": TOOL_PREVIEW_UNSTABLE, "retryable": False}


def test_remediation_drift_without_a_recomputed_plan_fails_as_before():
    state = _remediation_run()
    requested = _next(state)
    state, _ = _apply(state, requested)
    state, _ = _approve(state, UUID(requested.payload["approval_id"]), None)
    send = _next(state)
    state, _ = _apply(state, send)
    refused = type(
        "Outcome",
        (),
        {
            "failure_code": TOOL_PREVIEW_CHANGED,
            "public_data": {"status": "not_sent", "reason": "preview_changed"},
        },
    )()
    state, failed = _fail(state, UUID(send.payload["activity_id"]), refused)
    assert failed.events[-1].public_payload["preview_digest"] is None
    stop = _next(state)
    assert stop.payload == {"failure_code": TOOL_PREVIEW_CHANGED, "retryable": False}


@pytest.mark.asyncio
async def test_re_preview_back_to_the_approved_digest_is_re_approved_not_stuck():
    """Review I1 repro: P0 -> P1 (send stopped) -> P0 again at the re-preview.

    The re-approval binds the very subject the superseded approval bound, under
    a new approval id; the superseded approval itself never authorizes.
    """
    sandbox = _Sandbox({PATH: BEFORE})
    run = await _Run.file(sandbox)
    run.to_round()

    def transient(current: _Run) -> None:
        if current.sends == 0:
            sandbox.files[PATH] = "print('transient')\n"

    await run.until(lambda r: bool(r.state.approval_supersessions), before_send=transient)
    sandbox.files[PATH] = BEFORE  # reverted before the re-preview
    record = run.state.approval_supersessions[0]

    final = await run.drive()

    assert final.payload["activity_type"] == activity_types.CONTEXT_PREPARE
    assert [name for name, _ in sandbox.writes] == ["write_file"]
    again = run.approval_requests[-1]
    assert again["preview_status"] == "changed"
    assert again["subject_digest"] == record.subject_digest  # flapped back to P0
    assert again["approval_id"] != str(record.approval_id)
    assert again["supersedes_approval_id"] == str(record.approval_id)
    # The superseded approval stays out of every authorization.
    from app.domain.execution.run import live_approved_approvals

    assert record.approval_id not in live_approved_approvals(run.state)


class _TwoPreflights:
    """Effect journal stand-in running the prepare and the dispatch preflight."""

    def __init__(self, factory, between) -> None:
        self._factory, self._between = factory, between

    async def recover(self, spec, context):
        return None

    async def invoke(self, spec, context, send, *, preflight):
        async with self._factory() as uow:
            await preflight(uow)  # PrepareEffectOperation
        self._between()
        async with self._factory() as uow:
            await preflight(uow)  # StartEffectDispatch
        from types import SimpleNamespace

        return SimpleNamespace(state="applied", result=await send())


@pytest.mark.asyncio
async def test_preview_changed_between_prepare_and_dispatch_is_not_sent():
    """Review M2: the dispatch preflight recomputes too and refuses a change."""
    from app.application.execution.decisions.tool_intent import tool_call_input_payload
    from tests.app.application.execution.test_tool_preview import _gate, _previewed

    sandbox = _Sandbox({PATH: BEFORE})
    setup = await _frozen(sandbox, "write_file", ARGUMENTS)
    outcomes: dict = {}
    state, _, _ = await _previewed(setup, _state(setup.context.run.run_id), outcomes)
    subject = _gate(state, setup.call, outcomes).subject
    payload = tool_call_input_payload(
        round_index=0,
        call=setup.call,
        arguments=ARGUMENTS,
        catalog_fingerprint="fp",
        approval_feedback="",
        subject=subject,
    )
    request = setup.model.model_copy(
        update={
            "activity_id": UUID(int=102),
            "activity_type": "tool.call",
            "input_payload": payload,
        }
    )

    def edit() -> None:
        sandbox.files[PATH] = "print('edited between prepare and dispatch')\n"

    handler = ToolCallActivityHandler(
        objects=setup.objects,
        tools=setup.catalog,
        effects=_TwoPreflights(setup.factory, edit),
    )
    outcome = await handler.execute(request, setup.context)

    assert outcome.failure_code == TOOL_PREVIEW_CHANGED
    assert outcome.public_data["status"] == "not_sent"
    assert sandbox.writes == []


@pytest.mark.asyncio
async def test_changed_send_with_a_prepared_journal_entry_fails_the_run():
    """A prepared (never dispatched) entry binds the invocation: no re-approval."""
    from types import SimpleNamespace

    sandbox = _Sandbox({PATH: BEFORE})
    run = await _Run.file(sandbox)
    run.to_round()

    def send_requested(current: _Run) -> bool:
        upcoming = _v3_next(current.state, current.outcomes)
        return (
            upcoming is not None
            and upcoming.command_type == "RequestActivity"
            and upcoming.payload["activity_type"] == activity_types.TOOL_CALL
        )

    await run.until(send_requested)
    send = _v3_next(run.state, run.outcomes)
    run.apply(send)
    activity_id = UUID(send.payload["activity_id"])
    prepared = SimpleNamespace(
        spec=SimpleNamespace(activity_id=activity_id, generation=0, invocation_id=None),
        state="prepared",
        integrity_conflict=False,
    )
    run.state = run.state.model_copy(update={"effect_operations": (prepared,)})
    changed = type(
        "Outcome",
        (),
        {"failure_code": TOOL_PREVIEW_CHANGED, "public_data": {"status": "not_sent"}},
    )()

    run.state, failed = _fail(run.state, activity_id, changed)

    assert [event.event_type for event in failed.events] == ["ActivityFailed"]
    assert not run.state.approval_supersessions
    stop = _v3_next(run.state, run.outcomes)
    assert stop.payload == {"failure_code": TOOL_PREVIEW_CHANGED, "retryable": False}
    assert sandbox.writes == []


def test_safety_bumped_tier_survives_the_re_approval(monkeypatch):
    """Review M5 (⑪ × ⑭): a T2 raised by the injection detector stays T2.

    The re-approval carries the call's frozen verdict (tier, revision, input
    digest, ``tier_bumped_by_safety``), needs the T2 quorum again from fresh
    votes, and the re-approved send carries the same bumped verdict.
    """
    from tests.app.application.execution import test_tool_preview as preview_tests

    original = preview_tests._decision

    def bumped(tier="T1"):
        return {**original("T2"), "tier_bumped_by_safety": True, "suspicion_score": 0.92}

    monkeypatch.setattr(preview_tests, "_decision", bumped)
    state, outcomes, calls = preview_tests._v3_after_model(tier="T2")
    invocation = UUID(calls[0]["subject"]["invocation_id"])

    def preview(state, activity_id, invocation_id, digest):
        data = {"preview_digest": digest, "kind": "diff", "summary": f"diff {digest[:4]}"}
        outcomes[activity_id] = {"preview": {**data, "body_ref": "x"}, **data}
        public = {**data, "invocation_id": str(invocation_id), "name": "write_file"}
        state, _ = _apply(
            state,
            command(
                state,
                "CompleteActivity",
                {
                    "activity_id": str(activity_id),
                    "generation": 0,
                    "decision_data": outcomes[activity_id],
                    "public_data": public,
                },
            ),
        )
        return state

    def vote(state, approval_id, digest, user):
        return _apply(
            state,
            command(
                state,
                "DecideApproval",
                {
                    "approval_id": str(approval_id),
                    "decision": "approved",
                    "actor_user_id": user,
                    "feedback": "",
                    "expected_subject_digest": digest,
                },
            ),
        )[0]

    def approve_all(state):
        for pending in state.pending_approvals:
            assert pending.required_approvals == 2
            for user in ("reviewer-1", "reviewer-2"):
                state = vote(state, pending.approval_id, pending.subject_digest, user)
        return state

    for index, call in enumerate(calls):
        requested = _v3_next(state, outcomes)
        state, _ = _apply(state, requested)
        state = preview(
            state,
            UUID(requested.payload["activity_id"]),
            UUID(call["subject"]["invocation_id"]),
            str(index + 1) * 64,
        )
    state, _ = _apply(state, _v3_next(state, outcomes))  # DeclareRoundBatch
    state = approve_all(state)

    first_send = None
    reapproval = None
    resend = None
    for _ in range(20):
        requested = _v3_next(state, outcomes)
        if requested is None or requested.command_type == "WaitRun":
            if requested is not None:
                state, _ = _apply(state, requested)
            state = approve_all(state)
            continue
        if requested.command_type == "RequestApproval":
            reapproval = requested.payload
            state, _ = _apply(state, requested)
            assert state.pending_approval(UUID(reapproval["approval_id"])).required_approvals == 2
            assert not state.approval_quorum  # no vote carried over
            state = approve_all(state)
            continue
        assert requested.command_type == "RequestActivity"
        state, _ = _apply(state, requested)
        payload = requested.payload
        activity_id = UUID(payload["activity_id"])
        if payload["activity_type"] == activity_types.TOOL_PREVIEW:
            state = preview(state, activity_id, invocation, "3" * 64)
            continue
        if payload["activity_type"] != activity_types.TOOL_CALL:
            break  # the next round's context: done
        is_a = payload["invocation_id"] == str(invocation)
        if is_a and first_send is None:
            first_send = payload
            state, _ = _apply(
                state,
                command(
                    state,
                    "FailActivity",
                    {
                        "activity_id": str(activity_id),
                        "generation": 0,
                        "failure_code": TOOL_PREVIEW_CHANGED,
                    },
                ),
            )
            continue
        if is_a:
            resend = payload
        outcomes[activity_id] = {}
        state, _ = _apply(
            state,
            command(
                state,
                "CompleteActivity",
                {
                    "activity_id": str(activity_id),
                    "generation": 0,
                    "result_ref": f"result://{activity_id}",
                    "decision_data": {},
                },
            ),
        )

    assert reapproval is not None
    assert resend is not None
    assert reapproval["tier"] == "T2"
    assert reapproval["preview_status"] == "changed"
    assert reapproval["preview_digest"] == "3" * 64
    decision = first_send["input_payload"]["policy_decision"]
    assert decision["tier"] == "T2"
    assert decision["tier_bumped_by_safety"] is True
    assert (reapproval["policy_revision_digest"], reapproval["policy_input_digest"]) == (
        decision["policy_revision_digest"],
        decision["policy_input_digest"],
    )
    assert resend["input_payload"]["policy_decision"] == decision
    assert resend["input_payload"]["subject"]["preview_digest"] == "3" * 64
    # One PolicyEvaluated per invocation: the re-approval re-used the frozen verdict.
    assert [item[1] for item in state.policy_evaluations if item[0] == invocation] == ["T2"]
