"""P4-04: ``tool.preview`` Activity, preview-bound approval subjects, send-time recheck.

A preview is a pure dry run: every test drives a spy sandbox that records any
write, and asserts nothing was written by the preview. The preview digest is
bound into the approval subject (v2); the send recomputes it and refuses to
send when it changed (``TOOL_PREVIEW_CHANGED``, then re-approval: decision ⑪).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4, uuid5

import pytest

from app.application.execution import activity_types
from app.application.execution.activities.model_call import _normalize_tool_calls
from app.application.execution.activities.tool_call import ToolCallActivityHandler
from app.application.execution.activities.tool_preview import ToolPreviewActivityHandler
from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.agent_tool_catalog import AgentToolCatalog, _BuiltCatalog
from app.application.execution.decisions.agent_v3 import next_agent_v3_command
from app.application.execution.decisions.base import (
    activity_identity,
    command,
    fail_for_activity,
)
from app.application.execution.decisions.tool_intent import (
    approval_gate,
    parse_tool_call,
    preview_gate,
    tool_call_input_payload,
)
from app.application.execution.invocation_contracts import freeze_calls
from app.application.execution.policy_evaluation import PolicyEvaluationService
from app.application.execution.run_context import run_execution_context
from app.composition.execution_definitions import build_code_definitions
from app.domain.execution.activity import ActivityContext, ActivityRequest
from app.domain.execution.commands import CommandEnvelope
from app.domain.execution.definition import DefinitionManifest
from app.domain.execution.events import StoredEvent
from app.domain.execution.family import RunFamily
from app.domain.execution.preview import PreviewResult, preview_activity_id
from app.domain.execution.run import (
    InvalidRunTransitionError,
    RunAggregate,
    decision_data_digest,
)
from app.domain.execution.tool_contract import ToolApprovalSubject
from app.domain.models.tool_result import ToolResult
from app.domain.runtime_policy import (
    AgentExecutionPolicy,
    ExecutionPolicy,
    GovernanceExecutionPolicy,
    cedar_revision_digest,
)
from app.domain.services.policy.model import RiskTier
from app.domain.services.tools.file import FileTool
from tests.app.application.execution.test_family_decisions import _state as family_state
from tests.app.application.execution.test_policy_evaluation import _Revisions, _Storage
from tests.app.execution_test_support import run_execution_context_for

NOW = datetime(2026, 12, 2, tzinfo=UTC)
PATH = "/workspace/app.py"
BEFORE = "print('old line')\nkeep = 1\n"
AFTER = "print('new line')\nkeep = 1\n"
REGISTRY = build_code_definitions()
MODEL_ID = UUID(int=101)


class _Sandbox:
    """Spy sandbox: reads are served from ``files``; every write is recorded."""

    def __init__(self, files: dict[str, str]) -> None:
        self.files = dict(files)
        self.writes: list[tuple[str, dict]] = []
        self.reads: list[str] = []
        self.fail: Exception | None = None

    async def check_file_exists(self, filepath):
        if self.fail is not None:
            raise self.fail
        return ToolResult(
            success=True, data={"filepath": filepath, "exists": filepath in self.files}
        )

    async def read_file(self, filepath, start_line=None, end_line=None, sudo=False, max_length=0):
        self.reads.append(filepath)
        if filepath not in self.files:
            return ToolResult(success=False, message="missing")
        content = self.files[filepath]
        return ToolResult(
            success=True,
            data={
                "filepath": filepath,
                "content": content[:max_length],
                "truncated": len(content) > max_length,
            },
        )

    async def write_file(self, **arguments):
        self.writes.append(("write_file", arguments))
        self.files[arguments["filepath"]] = arguments["content"]
        return ToolResult(success=True, data={"filepath": arguments["filepath"]})

    async def replace_in_file(self, **arguments):
        self.writes.append(("replace_in_file", arguments))
        return ToolResult(success=True, data={"replaced_count": 1})


class _Effects:
    """Effect journal stand-in: preflight (no-send checks) runs before the send."""

    def __init__(self, factory) -> None:
        self._factory = factory

    async def recover(self, spec, context):
        return None

    async def invoke(self, spec, context, send, *, preflight):
        async with self._factory() as uow:
            await preflight(uow)
        return SimpleNamespace(state="applied", result=await send())


def _context(policy: ExecutionPolicy | None = None) -> ActivityContext:
    return ActivityContext(
        worker_id="worker",
        claim_generation=1,
        idempotency_key="claim",
        owner_user_id="user-1",
        team_id=None,
        run=run_execution_context_for("agent", policy=policy),
    )


async def _frozen(
    sandbox: _Sandbox,
    name: str,
    arguments: dict,
    *,
    workspace_text=None,
    model_id: UUID = MODEL_ID,
):
    """Freeze one FileTool call exactly as model.call does (contract + subject + verdict)."""
    revisions = _Revisions(*((workspace_text,) if workspace_text else ()))
    context = _context(
        ExecutionPolicy(
            governance=GovernanceExecutionPolicy(
                cedar_revision_digest=cedar_revision_digest(workspace_text)
            )
        )
        if workspace_text
        else None
    )
    authority = {
        "scope": context.run.owner_scope.model_dump(mode="json"),
        "authorization_epoch": "a" * 64,
    }
    uow = SimpleNamespace(
        execution_usage=SimpleNamespace(
            invocation_authority=AsyncMock(return_value=authority), authorize_tool=AsyncMock()
        ),
        evaluation_recording=SimpleNamespace(connector_binding=AsyncMock()),
        commit=AsyncMock(),
    )

    @asynccontextmanager
    async def factory():
        yield uow

    catalog = object.__new__(AgentToolCatalog)
    catalog._uow_factory = factory
    catalog._contract_capture = None
    catalog._replay = None
    catalog._isolated = None
    catalog._policy_evaluation = PolicyEvaluationService(cedar_revisions=revisions)
    catalog._build = AsyncMock(
        return_value=_BuiltCatalog(packs=[FileTool(sandbox)], fingerprint="fp")
    )
    snapshot = await catalog.definitions({}, context)
    objects = ActivityObjectStore(_Storage())
    ref, body_digest = await objects.put_input(
        context.run.run_id, {"mode": "agent", "session_id": "session"}
    )
    model = ActivityRequest(
        activity_id=model_id,
        activity_type="model.call",
        aggregate_type="run",
        aggregate_id=str(context.run.run_id),
        generation=0,
        timeout_at=NOW + timedelta(minutes=5),
        input_ref=ref,
        input_digest=body_digest,
    )
    calls = _normalize_tool_calls(
        [{"id": "call-1", "function": {"name": name, "arguments": arguments}}],
        snapshot.definitions,
    )
    await freeze_calls(objects, model, snapshot, calls)
    return SimpleNamespace(
        context=context,
        catalog=catalog,
        objects=objects,
        model=model,
        raw=calls[0],
        call=parse_tool_call(calls[0]),
        factory=factory,
    )


def _preview_manifest() -> DefinitionManifest:
    """The released Agent v4 definition: v3 plus the tool.preview handler."""
    return next(
        value
        for value in REGISTRY.manifests
        if value.family == RunFamily.AGENT and value.definition_version == 4
    )


def _state(run_id: UUID, *, require_preview: bool = False, manifest=True):
    value = _preview_manifest() if manifest else None
    policy = ExecutionPolicy(
        agent=AgentExecutionPolicy(retrieval_mode="always"),
        governance=GovernanceExecutionPolicy(require_preview=require_preview),
    )
    return family_state(
        RunFamily.AGENT,
        policy=policy,
        run_id=run_id,
        **(
            {"definition_pin": value.pin, "definition_manifest": value} if value is not None else {}
        ),
    )


def _apply(state, registered):
    aggregate = RunAggregate()
    envelope = CommandEnvelope(
        command_id=registered.command_id,
        command_type=registered.command_type,
        command_schema_version=registered.command_schema_version,
        stream_type="run",
        stream_id=str(state.run_id),
        expected_stream_version=registered.expected_stream_version,
        owner_user_id=state.owner_user_id,
        team_id=state.team_id,
        correlation_id=state.correlation_id,
        causation_id=None,
        issued_at=NOW,
        payload=registered.payload,
    )
    decision = aggregate.decide(state, envelope)
    for event in decision.events:
        state = aggregate.evolve(
            state,
            StoredEvent(
                **event.model_dump(),
                position=state.stream_version + 1,
                event_id=uuid4(),
                stream_type="run",
                stream_id=str(state.run_id),
                stream_version=state.stream_version + 1,
                owner_user_id=state.owner_user_id,
                team_id=state.team_id,
                correlation_id=state.correlation_id,
                causation_id=registered.command_id,
                occurred_at=NOW,
                prev_hash="0" * 64,
                event_hash="1" * 64,
            ),
        )
    return state, decision


def _gate(state, call, outcomes, *, parent=MODEL_ID):
    return preview_gate(
        state,
        call,
        outcomes=outcomes,
        now=NOW,
        timeout_seconds=60,
        input_ref="object://input",
        input_digest="a" * 64,
        parent_activity_id=parent,
    )


def _activity_request(state, requested) -> ActivityRequest:
    payload = requested.payload
    return ActivityRequest(
        activity_id=UUID(payload["activity_id"]),
        activity_type=payload["activity_type"],
        aggregate_type="run",
        aggregate_id=str(state.run_id),
        generation=state.retry_generation,
        timeout_at=NOW + timedelta(minutes=5),
        input_ref=payload["input_ref"],
        input_digest=payload["input_digest"],
        input_payload=payload["input_payload"],
    )


def _settle(state, activity_id, outcome):
    if outcome.status == "succeeded":
        registered = command(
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
        )
    else:
        registered = command(
            state,
            "FailActivity",
            {
                "activity_id": str(activity_id),
                "generation": state.retry_generation,
                "failure_code": outcome.failure_code,
            },
        )
    return _apply(state, registered)


async def _previewed(setup, state, outcomes):
    """Request the call's tool.preview, run the real handler, settle it on the Run."""
    gate = _gate(state, setup.call, outcomes)
    assert gate.request is not None
    state, _ = _apply(state, gate.request)
    request = _activity_request(state, gate.request).model_copy(
        update={"input_ref": setup.model.input_ref, "input_digest": setup.model.input_digest}
    )
    outcome = await ToolPreviewActivityHandler(objects=setup.objects, tools=setup.catalog).execute(
        request, setup.context
    )
    outcomes[request.activity_id] = dict(outcome.decision_data)
    state, decision = _settle(state, request.activity_id, outcome)
    return state, outcome, decision


async def _send(setup, subject, arguments):
    payload = tool_call_input_payload(
        round_index=0,
        call=setup.call,
        arguments=arguments,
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
    handler = ToolCallActivityHandler(
        objects=setup.objects, tools=setup.catalog, effects=_Effects(setup.factory)
    )
    return await handler.execute(request, setup.context)


def test_preview_activity_id_is_uuid5_of_invocation_preview():
    invocation = uuid4()
    assert preview_activity_id(invocation) == uuid5(invocation, "preview")


@pytest.mark.asyncio
async def test_preview_gate_requests_tool_preview_under_its_identity():
    sandbox = _Sandbox({PATH: BEFORE})
    setup = await _frozen(sandbox, "write_file", {"filepath": PATH, "content": AFTER})
    assert setup.raw["preview_capability"] == "diff"
    assert (setup.call.policy_decision.tier.value, setup.call.requires_approval) == ("T1", True)
    state = _state(setup.context.run.run_id)
    gate = _gate(state, setup.call, {})
    assert gate.request.command_type == "RequestActivity"
    assert gate.request.payload["activity_type"] == activity_types.TOOL_PREVIEW
    assert gate.request.payload["activity_id"] == str(
        uuid5(setup.call.subject.invocation_id, "preview")
    )
    # No subject binding on the preview request: it never authorizes a send.
    assert gate.request.payload["subject_digest"] is None
    # An approval cannot be requested while the preview is outstanding.
    pending = approval_gate(
        state, setup.call, tool_key="tool:0:0:call-1", activity_id=UUID(int=102), preview=gate
    )
    assert pending.request == gate.request


@pytest.mark.asyncio
async def test_write_file_preview_produces_diff_and_digest_enters_subject():
    """P4-A09 (first half): the card shows the diff; the subject binds its digest."""
    sandbox = _Sandbox({PATH: BEFORE})
    setup = await _frozen(sandbox, "write_file", {"filepath": PATH, "content": AFTER})
    outcomes: dict = {}
    state, outcome, decision = await _previewed(setup, _state(setup.context.run.run_id), outcomes)
    assert sandbox.writes == []  # a dry run: nothing written
    assert outcome.status == "succeeded"
    assert outcome.result_ref is None  # never part of the model conversation
    data = outcome.public_data
    assert data["kind"] == "diff"
    assert "-print('old line')" in data["summary"]
    assert "+print('new line')" in data["summary"]
    assert len(data["summary"]) <= 2048
    result = PreviewResult.model_validate(outcome.decision_data["preview"])
    assert result.digest == data["preview_digest"]
    body = await setup.objects.load_result(result.body_ref)
    assert body["preview"]["path"] == PATH
    assert "+print('new line')" in body["preview"]["diff"]

    assert [event.event_type for event in decision.events] == [
        "ActivityCompleted",
        "PreviewProduced",
    ]
    produced = decision.events[1].public_payload
    assert produced["invocation_id"] == str(setup.call.subject.invocation_id)
    assert produced["preview_digest"] == result.digest
    assert produced["kind"] == "diff"
    assert state.previews == ((setup.call.subject.invocation_id, result.digest),)

    gate = _gate(state, setup.call, outcomes)
    assert gate.request is None
    assert not gate.denied
    assert gate.subject.schema_version == 2
    assert gate.subject.preview_digest == result.digest
    approval = approval_gate(
        state, setup.call, tool_key="tool:0:0:call-1", activity_id=UUID(int=102), preview=gate
    )
    payload = approval.request.payload
    assert payload["preview_digest"] == result.digest
    assert payload["preview_status"] == "ready"
    assert "+print('new line')" in payload["preview_summary"]
    assert payload["subject"]["preview_digest"] == result.digest
    assert payload["subject_digest"] == gate.subject.digest
    # The aggregate admits the request: the digest matches the PreviewProduced fact.
    state, accepted = _apply(state, approval.request)
    assert accepted.events[-1].event_type == "ApprovalRequested"
    assert accepted.events[-1].public_payload["preview_status"] == "ready"


@pytest.mark.asyncio
async def test_replace_in_file_preview_is_a_dry_run_diff():
    sandbox = _Sandbox({PATH: BEFORE})
    setup = await _frozen(
        sandbox,
        "replace_in_file",
        {"filepath": PATH, "old_str": "old line", "new_str": "new line"},
    )
    _, outcome, _ = await _previewed(setup, _state(setup.context.run.run_id), {})
    assert sandbox.writes == []
    assert outcome.status == "succeeded"
    assert "+print('new line')" in outcome.public_data["summary"]


@pytest.mark.asyncio
async def test_file_changed_externally_before_send_raises_tool_preview_changed():
    """P4-A09 (second half): the send recomputes the preview and refuses the change."""
    sandbox = _Sandbox({PATH: BEFORE})
    arguments = {"filepath": PATH, "content": AFTER}
    setup = await _frozen(sandbox, "write_file", arguments)
    outcomes: dict = {}
    state, _, _ = await _previewed(setup, _state(setup.context.run.run_id), outcomes)
    subject = _gate(state, setup.call, outcomes).subject
    sandbox.files[PATH] = "print('someone else')\n"

    outcome = await _send(setup, subject, arguments)

    assert outcome.status == "failed"
    assert outcome.failure_code == "TOOL_PREVIEW_CHANGED"
    assert outcome.public_data["status"] == "not_sent"
    assert outcome.public_data["contract_drift"]["reason"] == "preview_changed"
    assert sandbox.writes == []
    # Without a recorded supersession (no approval to supersede, or an effect
    # journal entry binds the invocation) the planner fails closed on it;
    # the re-approval path is test_preview_reapproval.py (decision ⑪).
    failed = state.model_copy(
        update={
            "settled_activities": (*state.settled_activities, (UUID(int=102), "failed", 0)),
            "activity_failure_codes": (
                *state.activity_failure_codes,
                (UUID(int=102), 0, "TOOL_PREVIEW_CHANGED"),
            ),
        }
    )
    stop = fail_for_activity(failed, "failed", activity_id=UUID(int=102), max_retries=3)
    assert stop.command_type == "FailRun"
    assert stop.payload == {"failure_code": "TOOL_PREVIEW_CHANGED", "retryable": False}


@pytest.mark.asyncio
async def test_unchanged_preview_sends_exactly_once():
    sandbox = _Sandbox({PATH: BEFORE})
    arguments = {"filepath": PATH, "content": AFTER}
    setup = await _frozen(sandbox, "write_file", arguments)
    outcomes: dict = {}
    state, _, _ = await _previewed(setup, _state(setup.context.run.run_id), outcomes)
    subject = _gate(state, setup.call, outcomes).subject

    outcome = await _send(setup, subject, arguments)

    assert outcome.status == "succeeded"
    assert [name for name, _ in sandbox.writes] == ["write_file"]


@pytest.mark.asyncio
async def test_changed_arguments_under_a_previewed_subject_are_not_sent():
    sandbox = _Sandbox({PATH: BEFORE})
    arguments = {"filepath": PATH, "content": AFTER}
    setup = await _frozen(sandbox, "write_file", arguments)
    outcomes: dict = {}
    state, _, _ = await _previewed(setup, _state(setup.context.run.run_id), outcomes)
    subject = _gate(state, setup.call, outcomes).subject

    outcome = await _send(setup, subject, {**arguments, "content": "rm -rf /\n"})

    assert outcome.status == "failed"
    assert outcome.public_data["status"] == "not_sent"
    assert sandbox.writes == []


def _t2(call):
    decision = call.policy_decision.model_copy(update={"tier": RiskTier.T2})
    return call.__class__(**{**call.__dict__, "policy_decision": decision})


@pytest.mark.asyncio
async def test_require_preview_true_and_preview_fails_denies_preview_required():
    """P4-A10: a T2 tool whose preview fails under require_preview is denied."""
    sandbox = _Sandbox({})  # replace_in_file on a missing file: the preview fails
    setup = await _frozen(
        sandbox, "replace_in_file", {"filepath": PATH, "old_str": "a", "new_str": "b"}
    )
    setup.call = _t2(setup.call)
    outcomes: dict = {}
    state, outcome, decision = await _previewed(
        setup, _state(setup.context.run.run_id, require_preview=True), outcomes
    )
    assert outcome.status == "failed"
    assert outcome.failure_code == "TOOL_PREVIEW_UNAVAILABLE"
    assert [event.event_type for event in decision.events] == ["ActivityFailed"]

    gate = _gate(state, setup.call, outcomes)
    assert gate.denied
    approval = approval_gate(
        state, setup.call, tool_key="tool:0:0:call-1", activity_id=UUID(int=102), preview=gate
    )
    assert approval.request is None
    assert approval.preview_denied
    payload = tool_call_input_payload(
        round_index=0,
        call=setup.call,
        arguments=approval.arguments,
        catalog_fingerprint="fp",
        approval_feedback="",
        subject=approval.subject,
        preview_denied=approval.preview_denied,
    )
    assert payload["preview_denied"] == {"reason": "PREVIEW_REQUIRED"}
    request = command(
        state,
        "RequestActivity",
        {
            "activity_id": str(UUID(int=102)),
            "activity_type": "tool.call",
            "timeout_at": (NOW + timedelta(minutes=5)).isoformat(),
            "input_ref": setup.model.input_ref,
            "input_digest": setup.model.input_digest,
            "input_payload": payload,
            "public_data": {},
            "parent_activity_id": None,
            "invocation_id": str(approval.subject.invocation_id),
            "subject_digest": approval.subject.digest,
        },
    )
    # The aggregate admits the denial without an approval (it can only not send).
    state, accepted = _apply(state, request)
    assert "ActivityRequested" in [event.event_type for event in accepted.events]
    handler = ToolCallActivityHandler(
        objects=setup.objects, tools=setup.catalog, effects=_Effects(setup.factory)
    )
    result = await handler.execute(_activity_request(state, request), setup.context)
    assert result.status == "succeeded"
    assert "PREVIEW_REQUIRED" in result.public_data["content"]
    assert sandbox.writes == []


@pytest.mark.asyncio
async def test_preview_denied_marker_is_refused_without_require_preview():
    sandbox = _Sandbox({PATH: BEFORE})
    setup = await _frozen(sandbox, "write_file", {"filepath": PATH, "content": AFTER})
    state = _state(setup.context.run.run_id, require_preview=False)
    payload = tool_call_input_payload(
        round_index=0,
        call=_t2(setup.call),
        arguments=setup.call.arguments,
        catalog_fingerprint="fp",
        approval_feedback="",
        subject=setup.call.subject,
        preview_denied=True,
    )
    request = command(
        state,
        "RequestActivity",
        {
            "activity_id": str(UUID(int=102)),
            "activity_type": "tool.call",
            "timeout_at": (NOW + timedelta(minutes=5)).isoformat(),
            "input_ref": None,
            "input_digest": "a" * 64,
            "input_payload": payload,
            "public_data": {},
            "parent_activity_id": None,
            "invocation_id": str(setup.call.subject.invocation_id),
            "subject_digest": setup.call.subject.digest,
        },
    )
    with pytest.raises(InvalidRunTransitionError, match="preview"):
        _apply(state, request)


@pytest.mark.asyncio
async def test_require_preview_t2_without_preview_capability_is_denied():
    sandbox = _Sandbox({PATH: BEFORE})
    setup = await _frozen(sandbox, "write_file", {"filepath": PATH, "content": AFTER})
    call = _t2(setup.call)
    call = call.__class__(**{**call.__dict__, "preview_capability": "none"})
    gate = _gate(_state(setup.context.run.run_id, require_preview=True), call, {})
    assert gate.request is None
    assert gate.denied


@pytest.mark.asyncio
@pytest.mark.parametrize(("tier", "require_preview"), [("T2", False), ("T1", True)])
async def test_preview_failure_without_require_marks_card_preview_unavailable(
    tier, require_preview
):
    """A failed preview never blocks approval silently: T1 always, T2 unless required."""
    sandbox = _Sandbox({})
    setup = await _frozen(
        sandbox, "replace_in_file", {"filepath": PATH, "old_str": "a", "new_str": "b"}
    )
    if tier == "T2":
        setup.call = _t2(setup.call)
    outcomes: dict = {}
    state, outcome, _ = await _previewed(
        setup, _state(setup.context.run.run_id, require_preview=require_preview), outcomes
    )
    assert outcome.status == "failed"
    gate = _gate(state, setup.call, outcomes)
    assert not gate.denied
    assert gate.request is None
    approval = approval_gate(
        state, setup.call, tool_key="tool:0:0:call-1", activity_id=UUID(int=102), preview=gate
    )
    payload = approval.request.payload
    assert payload["preview_status"] == "preview_unavailable"
    assert payload["preview_digest"] is None
    assert payload["preview_summary"] is None
    assert payload["subject"]["schema_version"] == 1
    state, accepted = _apply(state, approval.request)
    assert accepted.events[-1].public_payload["preview_status"] == "preview_unavailable"
    assert sandbox.writes == []


@pytest.mark.asyncio
async def test_definition_without_preview_handler_requests_no_preview():
    sandbox = _Sandbox({PATH: BEFORE})
    setup = await _frozen(sandbox, "write_file", {"filepath": PATH, "content": AFTER})
    state = _state(setup.context.run.run_id, manifest=False)
    gate = _gate(state, setup.call, {})
    assert gate.request is None
    assert not gate.denied
    approval = approval_gate(
        state, setup.call, tool_key="tool:0:0:call-1", activity_id=UUID(int=102), preview=gate
    )
    assert approval.request.payload["preview_status"] == "preview_unavailable"
    assert approval.request.payload["subject"]["schema_version"] == 1


@pytest.mark.asyncio
async def test_preview_body_is_sanitized_before_card():
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    sandbox = _Sandbox({PATH: f'TOKEN = "{secret}"\npassword: "hunter2"\n'})
    setup = await _frozen(sandbox, "write_file", {"filepath": PATH, "content": "VALUE = 1\n"})
    outcomes: dict = {}
    state, outcome, decision = await _previewed(setup, _state(setup.context.run.run_id), outcomes)
    assert outcome.status == "succeeded"
    assert secret not in str(outcome.public_data)
    assert secret not in str(outcome.decision_data)
    assert secret not in str([event.public_payload for event in decision.events])
    assert "hunter2" not in outcome.public_data["summary"]
    body = await setup.objects.load_result(outcome.decision_data["preview"]["body_ref"])
    assert secret not in str(body)
    approval = approval_gate(
        state,
        setup.call,
        tool_key="tool:0:0:call-1",
        activity_id=UUID(int=102),
        preview=_gate(state, setup.call, outcomes),
    )
    assert secret not in approval.request.payload["preview_summary"]
    assert "+VALUE = 1" in approval.request.payload["preview_summary"]
    assert sandbox.writes == []


@pytest.mark.asyncio
async def test_approval_with_a_preview_digest_of_another_call_is_refused():
    sandbox = _Sandbox({PATH: BEFORE})
    setup = await _frozen(sandbox, "write_file", {"filepath": PATH, "content": AFTER})
    outcomes: dict = {}
    state, _, _ = await _previewed(setup, _state(setup.context.run.run_id), outcomes)
    gate = _gate(state, setup.call, outcomes)
    forged = gate.subject.model_copy(update={"preview_digest": "f" * 64})
    approval = approval_gate(
        state,
        setup.call,
        tool_key="tool:0:0:call-1",
        activity_id=UUID(int=102),
        preview=gate.__class__(
            request=None,
            denied=False,
            subject=forged,
            approval_fields={**gate.approval_fields, "preview_digest": "f" * 64},
        ),
    )
    with pytest.raises(InvalidRunTransitionError, match="preview"):
        _apply(state, approval.request)


def _decision(tier="T1"):
    return {
        "outcome": "require_approval",
        "tier": tier,
        "reason": None,
        "matched_policy_ids": ["baseline.single.all"],
        "policy_revision_digest": "sha256:" + "1" * 64,
        "policy_input_digest": "sha256:" + "2" * 64,
        "self_approval_permitted": False,
    }


def _raw_call(call_id: str, model_id: UUID, run_id: UUID) -> dict:
    arguments = {"filepath": f"/workspace/{call_id}.py", "content": call_id}
    from app.application.execution.invocation_contracts import finalize_subject
    from app.domain.evaluation.configuration import digest

    subject = finalize_subject(
        ToolApprovalSubject(
            invocation_id=uuid5(model_id, call_id),
            originating_activity_id=model_id,
            tool_call_id=call_id,
            tool_name="write_file",
            contract_ref=f"execution/inputs/{run_id}/contract",
            contract_object_digest="c" * 64,
            contract_digest="d" * 64,
            arguments_digest=digest(arguments),
            target_digest="e" * 64,
            scope_digest="f" * 64,
            authorization_epoch="a" * 64,
        ),
        arguments,
    )
    return {
        "call_id": call_id,
        "name": "write_file",
        "arguments": arguments,
        "requires_approval": True,
        "risk_summary": "workspace_write: write_file",
        "activity_type": "tool.call",
        "concurrency_group": "filesystem",
        "effect": "workspace_write",
        "subject": subject.model_dump(mode="json"),
        "policy_decision": _decision(),
        "preview_capability": "diff",
    }


def _v3_next(state, outcomes):
    return next_agent_v3_command(state, run_execution_context(state), outcomes=outcomes, now=NOW)


def _v3_after_model(*, tier: str = "T1", require_preview: bool = False):
    """A v3 Run whose round-0 model call settled with two write_file calls."""
    run_id = run_execution_context_for("agent").run_id
    state = _state(run_id, require_preview=require_preview)
    outcomes: dict = {}
    # Settle retrieval / context steps until the round-0 model call.
    while True:
        requested = _v3_next(state, outcomes)
        assert requested.command_type == "RequestActivity"
        kind = requested.payload["activity_type"]
        identity = UUID(requested.payload["activity_id"])
        state, _ = _apply(state, requested)
        if kind == "model.call":
            break
        data = (
            {"context_status": "ready", "context_digest": "e" * 64}
            if kind == "context.prepare"
            else {}
        )
        outcomes[identity] = data
        state, _ = _apply(
            state,
            command(
                state,
                "CompleteActivity",
                {
                    "activity_id": str(identity),
                    "generation": 0,
                    "result_ref": f"result://{identity}",
                    "decision_data": data,
                },
            ),
        )
    model_id = identity
    calls = [_raw_call("a", model_id, run_id), _raw_call("b", model_id, run_id)]
    for call in calls:
        call["policy_decision"] = _decision(tier)
    outcomes[model_id] = {"tool_calls": calls}
    state, _ = _apply(
        state,
        command(
            state,
            "CompleteActivity",
            {
                "activity_id": str(model_id),
                "generation": 0,
                "result_ref": "result://model",
                "decision_data": outcomes[model_id],
            },
        ),
    )
    assert decision_data_digest(outcomes[model_id])
    return state, outcomes, calls


def test_round_batch_items_each_carry_their_own_preview_digest():
    state, outcomes, calls = _v3_after_model()

    # Each approval-gated call is previewed (one at a time) before the round is declared.
    digests = {}
    for call_id, digest in (("a", "1" * 64), ("b", "2" * 64)):
        requested = _v3_next(state, outcomes)
        assert requested.payload["activity_type"] == activity_types.TOOL_PREVIEW
        invocation = UUID(
            next(c for c in calls if c["call_id"] == call_id)["subject"]["invocation_id"]
        )
        assert requested.payload["activity_id"] == str(preview_activity_id(invocation))
        state, _ = _apply(state, requested)
        assert _v3_next(state, outcomes) is None  # in flight: idle, never a duplicate
        data = {"preview_digest": digest, "kind": "diff", "summary": f"diff {call_id}"}
        public = {**data, "invocation_id": str(invocation), "name": "write_file"}
        outcomes[preview_activity_id(invocation)] = {"preview": {**data, "body_ref": "x"}, **data}
        state, _ = _apply(
            state,
            command(
                state,
                "CompleteActivity",
                {
                    "activity_id": str(preview_activity_id(invocation)),
                    "generation": 0,
                    "decision_data": outcomes[preview_activity_id(invocation)],
                    "public_data": public,
                },
            ),
        )
        digests[call_id] = digest

    declaration = _v3_next(state, outcomes)
    assert declaration.command_type == "DeclareRoundBatch"
    approvals = declaration.payload["approvals"]
    assert [item["preview_digest"] for item in approvals] == [digests["a"], digests["b"]]
    assert [item["subject"]["preview_digest"] for item in approvals] == [
        digests["a"],
        digests["b"],
    ]
    assert [item["preview_summary"] for item in approvals] == ["diff a", "diff b"]
    state, decided = _apply(state, declaration)
    batch = next(e for e in decided.events if e.event_type == "ApprovalBatchRequested")
    assert [s["preview_digest"] for s in batch.public_payload["subjects"]] == [
        digests["a"],
        digests["b"],
    ]
    # Approving item "a" lets exactly its preview-bound subject execute.
    approval_a = UUID(approvals[0]["approval_id"])
    state, _ = _apply(
        state,
        command(
            state,
            "DecideApproval",
            {
                "approval_id": str(approval_a),
                "decision": "approved",
                "actor_user_id": "user-2",
                "feedback": "",
                "expected_subject_digest": approvals[0]["subject_digest"],
            },
        ),
    )
    ready = _v3_next(state, outcomes)
    assert ready.payload["activity_id"] == str(activity_identity(state, "tool:0:0:a"))
    assert ready.payload["subject_digest"] == approvals[0]["subject_digest"]
    assert ready.payload["input_payload"]["subject"]["preview_digest"] == digests["a"]


def test_round_batch_preview_required_failure_dispatches_a_no_send_denial():
    state, outcomes, calls = _v3_after_model(tier="T2", require_preview=True)
    for _call in calls:
        requested = _v3_next(state, outcomes)
        assert requested.payload["activity_type"] == activity_types.TOOL_PREVIEW
        state, _ = _apply(state, requested)
        state, _ = _apply(
            state,
            command(
                state,
                "FailActivity",
                {
                    "activity_id": requested.payload["activity_id"],
                    "generation": 0,
                    "failure_code": "TOOL_PREVIEW_UNAVAILABLE",
                },
            ),
        )
    declaration = _v3_next(state, outcomes)
    assert declaration.command_type == "DeclareRoundBatch"
    assert declaration.payload["approvals"] == []
    declared = declaration.payload["calls"]
    assert [item["requires_approval"] for item in declared] == [False, False]
    assert all(
        item["input_payload"]["preview_denied"] == {"reason": "PREVIEW_REQUIRED"}
        for item in declared
    )
    state, decided = _apply(state, declaration)
    types = [event.event_type for event in decided.events]
    assert "ApprovalBatchRequested" not in types
    assert "ActivityRequested" in types


# --- Fix round 1 -------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [OSError("sandbox down"), TimeoutError("slow")])
async def test_failed_send_time_recompute_is_a_retryable_no_send_preparation_fault(fault):
    sandbox = _Sandbox({PATH: BEFORE})
    arguments = {"filepath": PATH, "content": AFTER}
    setup = await _frozen(sandbox, "write_file", arguments)
    outcomes: dict = {}
    state, _, _ = await _previewed(setup, _state(setup.context.run.run_id), outcomes)
    subject = _gate(state, setup.call, outcomes).subject
    sandbox.fail = fault

    outcome = await _send(setup, subject, arguments)

    assert outcome.status == "failed"
    assert outcome.failure_code == "TOOL_PREPARATION_FAILED"
    assert sandbox.writes == []


@pytest.mark.asyncio
async def test_send_time_preview_unavailable_is_a_preparation_fault_not_a_change():
    sandbox = _Sandbox({PATH: "x" * 10})
    arguments = {"filepath": PATH, "content": AFTER}
    setup = await _frozen(sandbox, "write_file", arguments)
    outcomes: dict = {}
    state, _, _ = await _previewed(setup, _state(setup.context.run.run_id), outcomes)
    subject = _gate(state, setup.call, outcomes).subject
    # Grown past the preview read limit: the dry run cannot be recomputed.
    from app.domain.services.tools.file import PREVIEW_READ_LIMIT

    sandbox.files[PATH] = "x" * (PREVIEW_READ_LIMIT + 1)
    outcome = await _send(setup, subject, arguments)
    assert outcome.failure_code == "TOOL_PREPARATION_FAILED"
    assert sandbox.writes == []


@pytest.mark.asyncio
async def test_require_preview_denies_t2_clarification_calls():
    sandbox = _Sandbox({PATH: BEFORE})
    setup = await _frozen(sandbox, "write_file", {"filepath": PATH, "content": AFTER})
    t2 = _t2(setup.call)
    for update in ({"approval_choices": ["yes", "no"]}, {"approval_feedback_param": "content"}):
        call = t2.__class__(**{**t2.__dict__, **update})
        required = _gate(_state(setup.context.run.run_id, require_preview=True), call, {})
        assert required.denied
        assert required.request is None
        optional = _gate(_state(setup.context.run.run_id), call, {})
        assert not optional.denied
        assert optional.request is None


@pytest.mark.asyncio
async def test_isolated_evaluation_case_never_reaches_a_real_preview():
    sandbox = _Sandbox({PATH: BEFORE})
    setup = await _frozen(sandbox, "write_file", {"filepath": PATH, "content": AFTER})
    run = setup.context.run.model_copy(update={"source_entity_type": "evaluation_isolated_case"})
    context = setup.context.model_copy(update={"run": run})
    with pytest.raises(ValueError, match="environment_binding_missing"):
        await setup.catalog.preview(
            {},
            context,
            name="write_file",
            arguments=setup.call.arguments,
            invocation=setup.call.subject,
            contract=None,
        )
    assert sandbox.reads == []


READ_FORBIDDEN = """
@id("ws.read_file.forbid")
forbid(principal, action, resource)
when { context.tool.name == "read_file" };
"""


@pytest.mark.asyncio
async def test_preview_never_reveals_content_the_read_policy_denies():
    sandbox = _Sandbox({PATH: "SECRET_PLAN = 42\n"})
    setup = await _frozen(
        sandbox, "write_file", {"filepath": PATH, "content": AFTER}, workspace_text=READ_FORBIDDEN
    )
    assert setup.call.policy_decision.outcome == "require_approval"
    outcomes: dict = {}
    state, outcome, decision = await _previewed(setup, _state(setup.context.run.run_id), outcomes)
    assert outcome.status == "failed"
    assert outcome.failure_code == "TOOL_PREVIEW_UNAVAILABLE"
    assert sandbox.reads == []
    assert "SECRET_PLAN" not in str(outcome.public_data)
    assert "SECRET_PLAN" not in str([event.public_payload for event in decision.events])
    approval = approval_gate(
        state,
        setup.call,
        tool_key="tool:0:0:call-1",
        activity_id=UUID(int=102),
        preview=_gate(state, setup.call, outcomes),
    )
    assert approval.request.payload["preview_status"] == "preview_unavailable"
    assert approval.request.payload["preview_summary"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("old_str", ["", "not present"])
async def test_replace_in_file_preview_without_a_target_is_unavailable(old_str):
    sandbox = _Sandbox({PATH: BEFORE})
    setup = await _frozen(
        sandbox, "replace_in_file", {"filepath": PATH, "old_str": old_str, "new_str": "b"}
    )
    _, outcome, _ = await _previewed(setup, _state(setup.context.run.run_id), {})
    assert outcome.status == "failed"
    assert outcome.failure_code == "TOOL_PREVIEW_UNAVAILABLE"
    assert sandbox.writes == []


@pytest.mark.asyncio
async def test_unexpected_preview_failure_is_logged_at_warning_with_traceback(caplog):
    sandbox = _Sandbox({PATH: BEFORE})
    setup = await _frozen(sandbox, "write_file", {"filepath": PATH, "content": AFTER})
    sandbox.fail = OSError("sandbox down")
    with caplog.at_level("INFO", logger="app.application.execution.activities.tool_preview"):
        _, outcome, _ = await _previewed(setup, _state(setup.context.run.run_id), {})
    assert outcome.failure_code == "TOOL_PREVIEW_UNAVAILABLE"
    [record] = [r for r in caplog.records if r.name.endswith("tool_preview")]
    assert record.levelname == "WARNING"
    assert record.exc_info is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["RUNTIME_CLASS_MISSING", "RUNTIME_CLASS_UNVERIFIABLE"])
async def test_send_time_recompute_keeps_the_typed_sandbox_fault(code):
    from app.infrastructure.external.sandbox.admission import SandboxAdmissionError

    sandbox = _Sandbox({PATH: BEFORE})
    arguments = {"filepath": PATH, "content": AFTER}
    setup = await _frozen(sandbox, "write_file", arguments)
    outcomes: dict = {}
    state, _, _ = await _previewed(setup, _state(setup.context.run.run_id), outcomes)
    subject = _gate(state, setup.call, outcomes).subject
    sandbox.fail = SandboxAdmissionError(code, "gvisor", diagnostic=f"{code}: gvisor")

    outcome = await _send(setup, subject, arguments)

    # Not wrapped as TOOL_PREPARATION_FAILED: the Run sees the sandbox fault's code.
    assert outcome.status == "failed"
    assert outcome.failure_code == code
    assert outcome.public_data["sandbox_fault"] == {"code": code, "diagnostic": f"{code}: gvisor"}
    assert sandbox.writes == []
