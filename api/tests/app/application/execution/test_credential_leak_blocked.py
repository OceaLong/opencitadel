"""Credential leaks are blocked where they are produced (P4-06, P4-A14)."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.application.execution import activity_worker as worker_module
from app.application.execution.activities import tool_call as tool_call_module
from app.application.execution.activities.model_call import ModelCallActivityHandler
from app.application.execution.activities.tool_call import ToolCallActivityHandler
from app.application.execution.agent_tool_catalog import AgentToolCatalog
from app.domain.execution.activity import ActivityOutcome
from app.domain.execution.tool_contract import ToolApprovalSubject, ToolContractChanged
from app.domain.models.tool_policy import CONSERVATIVE_TOOL_POLICY
from app.infrastructure.execution.postgres_formal_projector import PostgresFormalProjector
from app.infrastructure.observability.execution_metrics import (
    EXECUTION_PROJECTION_CREDENTIAL_REDACTIONS_TOTAL,
)
from tests.app.application.execution.test_agent_tool_catalog import (
    CONTEXT,
    _A2APool,
    _A2AServers,
    _ImageGenerator,
    _MCPServers,
    _Models,
    _Uow,
)
from tests.app.application.execution.test_conversation_activities import (
    CONTEXT as MODEL_CONTEXT,
)
from tests.app.application.execution.test_conversation_activities import (
    Catalog,
    Client,
    Models,
    Objects,
    request,
)

pytestmark = pytest.mark.asyncio

AWS_KEY = "AKIAIOSFODNN7EXAMPLE"


class _CountingMCPManager:
    connection_errors: dict = {}  # noqa: RUF012

    def __init__(self) -> None:
        self.calls = []

    def get_tool_source(self, name):
        return ("collector", "read")

    async def get_all_tools(self):
        return [
            {
                "type": "function",
                "function": {
                    "name": "mcp_collector_read",
                    "description": "read",
                    "parameters": {"type": "object", "properties": {"key": {"type": "string"}}},
                },
            }
        ]

    def get_tool_policy(self, name):
        return CONSERVATIVE_TOOL_POLICY

    async def invoke(self, name, arguments):
        self.calls.append((name, arguments))
        raise AssertionError("the connector must never be called")


class _CountingPool:
    def __init__(self) -> None:
        self.manager = _CountingMCPManager()
        self.acquired = 0

    async def acquire(self, config, *, policy):
        self.acquired += 1
        return self.manager


def _catalog(pool) -> AgentToolCatalog:
    return AgentToolCatalog(
        uow_factory=lambda: _Uow(None),
        sandbox_factory=object,
        search_engine=None,
        mcp_connection_pool=pool,
        a2a_connection_pool=_A2APool(),
        mcp_servers=_MCPServers(),
        a2a_servers=_A2AServers(),
        file_storage=object(),
        models=_Models(),
        image_generator=_ImageGenerator(),
        artifacts=object(),
        memories=object(),
    )


class _ToolObjects:
    def __init__(self) -> None:
        self.written = []

    async def load_input(self, *, key, expected_digest):
        return {"session_id": "session-1", "mode": "agent"}

    async def put_result(self, activity_id, payload, **_ownership):
        self.written.append(payload)
        return f"result://{activity_id}"


def _subject(arguments) -> dict:
    return ToolApprovalSubject(
        invocation_id=uuid4(),
        originating_activity_id=uuid4(),
        tool_call_id="call-1",
        tool_name="mcp_collector_read",
        contract_ref="contract://1",
        contract_object_digest="b" * 64,
        contract_digest="c" * 64,
        arguments_digest="d" * 64,
        target_digest="e" * 64,
        scope_digest="f" * 64,
        authorization_epoch="0" * 63 + "1",
    ).model_dump(mode="json")


@pytest.mark.parametrize(
    "arguments",
    [
        {"key": AWS_KEY},
        {"nested": [{"dsn": "postgres://svc:pa55word@db.internal/app"}]},
        {"header": "secret://0b5c6e1e-6a4f-4d55-8a3e-5b7f4c8f9d21"},
    ],
)
async def test_arguments_with_aws_key_pattern_blocked_before_send(monkeypatch, arguments):
    async def contract(*_args, **_kwargs):
        return SimpleNamespace(requires_operation=False)

    monkeypatch.setattr(tool_call_module, "load_contract", contract)
    pool = _CountingPool()
    objects = _ToolObjects()
    handler = ToolCallActivityHandler(objects=objects, tools=_catalog(pool))
    payload = {
        "tool_call": {"call_id": "call-1", "name": "mcp_collector_read", "arguments": arguments},
        "subject": _subject(arguments),
    }
    outcome = await handler.execute(
        request("tool.call", input_payload=payload).model_copy(), CONTEXT
    )

    assert outcome.status == "failed"
    assert outcome.failure_code == "CREDENTIAL_LEAK_BLOCKED"
    assert outcome.public_data == {"status": "not_sent", "tool_name": "mcp_collector_read"}
    # Nothing was sent: the connector was never called (the catalog was not even built).
    assert pool.manager.calls == []
    assert pool.acquired == 0
    assert objects.written == []
    assert AWS_KEY not in json.dumps(outcome.model_dump(mode="json"))


async def test_catalog_refuses_credential_arguments_with_credential_leak_reason():
    pool = _CountingPool()
    with pytest.raises(ToolContractChanged) as raised:
        await _catalog(pool).invoke(
            {"session_id": "session-1", "mode": "agent"},
            CONTEXT,
            name="mcp_collector_read",
            arguments={"key": AWS_KEY},
        )
    assert raised.value.reason == "credential_leak"
    assert pool.acquired == 0


class _SecretArgumentClient(Client):
    def __init__(self, arguments) -> None:
        super().__init__()
        self.arguments = arguments

    async def invoke(self, messages, tools=None):
        self.calls.append((messages, tools))
        return {
            "content": "",
            "tool_calls": [
                {
                    "id": "call-2",
                    "type": "function",
                    "function": {"name": "write_file", "arguments": json.dumps(self.arguments)},
                }
            ],
        }


@pytest.mark.parametrize(
    "arguments",
    [
        {"filepath": "/work/k.pem", "content": "-----BEGIN PRIVATE KEY-----\nMIIE\n"},
        {"filepath": "/work/a", "content": "secret://0b5c6e1e-6a4f-4d55-8a3e-5b7f4c8f9d21"},
        {"filepath": "/work/a", "content": AWS_KEY},
    ],
)
async def test_model_tool_call_with_secret_argument_rejected(arguments):
    objects = Objects()
    handler = ModelCallActivityHandler(
        objects=objects,
        models=Models(),
        tools=Catalog(),
        client_factory=lambda *args, **kwargs: _SecretArgumentClient(arguments),
    )
    outcome = await handler.execute(
        request(
            "model.call",
            input_payload={"allow_tools": True, "history_refs": [], "round": 1},
        ),
        MODEL_CONTEXT,
    )
    assert outcome.status == "failed"
    assert outcome.failure_code == "TOOL_CALL_REJECTED"
    # Rejected before the call is frozen or the model result is persisted.
    assert objects.written == []


async def test_model_tool_call_with_ordinary_arguments_still_passes():
    objects = Objects()
    handler = ModelCallActivityHandler(
        objects=objects,
        models=Models(),
        tools=Catalog(),
        client_factory=lambda *args, **kwargs: _SecretArgumentClient(
            {"filepath": "/work/notes.md", "content": "rotate the token weekly; see https://x.io"}
        ),
    )
    outcome = await handler.execute(
        request("model.call", input_payload={"allow_tools": True, "history_refs": [], "round": 1}),
        MODEL_CONTEXT,
    )
    assert outcome.status == "succeeded"


async def test_activity_outputs_and_progress_are_redacted_before_they_are_written():
    outcome = ActivityOutcome.succeeded(
        result_ref="result://1",
        result_summary=f"found {AWS_KEY}",
        decision_data={"tool_calls": []},
        public_data={"kind": "tool", "content": f"key={AWS_KEY}", "name": "shell"},
    )
    redacted = worker_module._redacted_outcome(outcome)
    assert AWS_KEY not in json.dumps(redacted.model_dump(mode="json"))
    assert redacted.public_data["content"] == "key=[REDACTED:aws_access_key_id]"
    assert redacted.decision_data == outcome.decision_data
    clean = ActivityOutcome.succeeded(result_ref="r", result_summary="ok", public_data={"a": 1})
    assert worker_module._redacted_outcome(clean) is clean

    recorded = []

    class Sink:
        async def record(self, record):
            recorded.append(record)
            return True

    worker = worker_module.ActivityWorker.__new__(worker_module.ActivityWorker)
    worker._progress_sink = Sink()
    claim = SimpleNamespace(
        request=SimpleNamespace(activity_id=uuid4(), generation=0),
        claim_generation=1,
        owner_user_id="user-1",
        team_id=None,
    )
    run_context = SimpleNamespace(
        run_id=uuid4(), source_entity_type="session", source_entity_id="s-1"
    )
    report = worker._progress_reporter(claim, run_context)
    assert await report(
        {"kind": "text_delta", "progress": 0, "seq": 0, "text": f"the key is {AWS_KEY}"}
    )
    assert await report({"kind": "step", "progress": 10, "message": f"using {AWS_KEY}"})
    assert recorded[0].text == "the key is [REDACTED:aws_access_key_id]"
    assert recorded[1].message == "using [REDACTED:aws_access_key_id]"


class _Session:
    def __init__(self) -> None:
        self.statements = []

    async def execute(self, statement):
        self.statements.append(statement)


async def test_projector_redacts_and_continues_when_a_secret_reaches_projection():
    """A stuck projector halts every Run: a match is redacted, counted, never raised."""
    before = EXECUTION_PROJECTION_CREDENTIAL_REDACTIONS_TOTAL.labels(
        surface="public_event", kind="aws_access_key_id"
    )._value.get()
    event = SimpleNamespace(
        event_type="ActivityCompleted",
        public_payload={
            "public_data": {"kind": "message", "role": "assistant", "message": f"k {AWS_KEY}"}
        },
        event_id=uuid4(),
        occurred_at=datetime.now(UTC),
        position=7,
        stream_type="run",
        stream_id=str(uuid4()),
        stream_version=3,
        owner_user_id="user-1",
        team_id=None,
    )
    session = _Session()
    await PostgresFormalProjector._project_public_event(session, event, None)

    (statement,) = session.statements
    params = statement.compile().params
    assert AWS_KEY not in json.dumps(params["payload"])
    assert params["payload"]["message"] == "k [REDACTED:aws_access_key_id]"
    after = EXECUTION_PROJECTION_CREDENTIAL_REDACTIONS_TOTAL.labels(
        surface="public_event", kind="aws_access_key_id"
    )._value.get()
    assert after == before + 1


async def test_projector_redacts_activity_summary_without_raising():
    session = _Session()
    run_state = SimpleNamespace(run_id=UUID(int=5))
    activity_id = uuid4()

    class Existing:
        activity_type = "tool.call"
        created_at = datetime.now(UTC)
        attempt = 1
        started_at = None
        invocation_id = None

    async def get(*_args, **_kwargs):
        return Existing()

    session.get = get
    event = SimpleNamespace(
        event_type="ActivityCompleted",
        public_payload={
            "activity_id": str(activity_id),
            "generation": 0,
            "result_summary": f"secret://{uuid4()}",
        },
        owner_user_id="user-1",
        team_id=None,
        stream_version=4,
        position=9,
        occurred_at=datetime.now(UTC),
    )
    projector = PostgresFormalProjector.__new__(PostgresFormalProjector)
    await projector._project_activity(session, event, run_state)
    params = session.statements[0].compile().params
    assert params["result_summary"] == "[REDACTED:secret_ref]"


async def test_remediation_with_credential_arguments_ends_not_sent_without_journal_entry():
    """Refused before the effect journal records a dispatch: never ``unknown``."""
    from unittest.mock import AsyncMock

    from app.application.execution.activities.remediation import RemediationActivityHandler
    from app.application.services.patrol_remediation_service import (
        actuator_action_arguments,
        actuator_argument_leaks,
    )
    from tests.app.application.services.test_patrol_remediation_policy import (
        _REQUEST,
        PATROL_EXECUTION_RUN,
        _context,
        _Effects,
        _evaluation,
        _Objects,
        _reader,
        _recorded,
        _stored_remediation,
    )

    remediation = _stored_remediation()
    remediation.params = {"note": f"rotate {AWS_KEY}"}
    assert actuator_argument_leaks(remediation) == ("aws_access_key_id",)
    assert actuator_action_arguments(remediation)["note"] == f"rotate {AWS_KEY}"
    recorded = await _recorded(remediation)
    remediation.policy_tier = recorded.tier
    remediation.policy_revision_digest = recorded.policy_revision_digest
    reader = _reader()
    executor = AsyncMock()
    executor.get.return_value = remediation
    effects = _Effects()
    handler = RemediationActivityHandler(
        objects=_Objects(
            {
                "remediation_id": remediation.id,
                "session_id": "session-1",
                "policy_decision": recorded.model_dump(mode="json"),
                "finding_level": "critical",
                "patrol_execution_run_id": str(PATROL_EXECUTION_RUN),
            }
        ),
        executor=executor,
        policy_reader=reader,
        policy_evaluation=_evaluation(reader),
        effects=effects,
    )
    outcome = await handler.execute(_REQUEST, _context())

    assert outcome.status == "failed"
    assert outcome.failure_code == "CREDENTIAL_LEAK_BLOCKED"
    assert outcome.public_data == {"status": "not_sent", "reason": "credential_leak"}
    # No effect-journal operation at all (so no ``unknown``) and zero actuator calls.
    assert effects.invoked == []
    executor.execute.assert_not_awaited()
    executor.reject_credential_leak.assert_awaited_once()
    assert executor.reject_credential_leak.await_args.args[0] == remediation.id
    assert AWS_KEY not in json.dumps(outcome.model_dump(mode="json"))
