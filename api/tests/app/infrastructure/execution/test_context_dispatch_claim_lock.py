"""Permit validation locks the claim row only after closure validation (HF3).

The worker's lease heartbeat updates the same ``execution_activity_tasks`` row
(``SELECT ... FOR UPDATE``). A ``FOR SHARE`` taken before validating a long
session's whole source closure blocked that heartbeat for the entire
validation; once it outlasted the heartbeat timeout the lease went
unconfirmed and the model call was settled unknown (B01 [150-turns] under
load). The row is still locked, and compared, inside the same transaction.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.application.execution import activity_types
from app.infrastructure.execution import context_model_dispatch, context_summary_dispatch
from app.infrastructure.execution.context_model_dispatch import ContextModelDispatchValidator
from app.infrastructure.execution.context_summary_dispatch import ContextSummaryDispatchValidator

pytestmark = pytest.mark.asyncio


class _Rows:
    def __init__(self, row):
        self.row = row

    def mappings(self):
        return self

    def one_or_none(self):
        return self.row


class _Session:
    def __init__(self, events, row):
        self.events, self.row = events, row

    def _record(self, statement):
        assert "execution_activity_tasks" in str(statement)
        locked = str(statement).rstrip().endswith("FOR SHARE")
        self.events.append("claim_row_lock" if locked else "claim_row_check")

    async def scalar(self, statement, _params=None):
        self._record(statement)
        return self.row["request_payload"]

    async def execute(self, statement, _params=None):
        self._record(statement)
        return _Rows(self.row)


class _Sources:
    def __init__(self, events):
        self.events = events

    async def validate_in_uow(self, *_args):
        self.events.append("closure_validation")


class _Objects:
    async def load_context_document(self, _ref):
        return {"kind": "context_prepare", "compilation": {}}


async def test_model_permit_locks_its_claim_row_after_closure_validation(monkeypatch):
    events = []
    run_id, prepare, activity = uuid4(), uuid4(), uuid4()
    pin, policy, boundary = SimpleNamespace(manifest_digest="m"), object(), SimpleNamespace()
    request = SimpleNamespace(
        activity_id=activity,
        generation=0,
        input_digest="input",
        input_payload={"context_ref": "prepared", "context_digest": "digest"},
    )
    state = SimpleNamespace(
        run_id=run_id,
        team_id=None,
        owner_user_id="u",
        definition_pin=pin,
        definition_manifest=SimpleNamespace(context_policy=policy),
        activity_results=((prepare, 0, "prepared", "ready", None),),
        requested_activities=frozenset({(prepare, activity_types.CONTEXT_PREPARE, 0)}),
    )
    boundary.current_input_digest, boundary.current_run_id = "input", run_id
    boundary.scope_key = "user:u"
    manifest = SimpleNamespace(
        definition_pin=pin,
        policy=policy,
        digest="digest",
        boundary=boundary,
        candidates="profiles",
        output_tokens=1,
        messages=(),
        tools=(),
        original_closure=(),
        messages_digest="m",
    )
    monkeypatch.setattr(
        context_model_dispatch,
        "ContextCompilation",
        SimpleNamespace(model_validate=lambda _value: SimpleNamespace(manifest=manifest)),
    )
    monkeypatch.setattr(context_model_dispatch, "context_profiles", lambda *_a, **_k: "profiles")
    monkeypatch.setattr(context_model_dispatch, "context_payload_matches", lambda *_a, **_k: True)

    class _Contracts:
        async def validate_in_uow(self, *_args):
            events.append("contract_validation")

    validator = ContextModelDispatchValidator(_Objects(), _Sources(events), _Contracts())
    work = SimpleNamespace(db_session=_Session(events, {"request_payload": request.input_payload}))
    model = SimpleNamespace(
        provider=SimpleNamespace(value="openai"),
        capabilities=SimpleNamespace(reasoning_passthrough=False),
    )
    await validator.validate(work, state, request, model, {}, candidates=None)
    # Checked first without a lock (same failure precedence), locked last.
    assert events == [
        "claim_row_check",
        "closure_validation",
        "contract_validation",
        "claim_row_lock",
    ]


async def test_summary_permit_locks_its_claim_row_after_closure_validation(monkeypatch):
    events = []
    run_id = uuid4()
    pin, policy = object(), SimpleNamespace(compactions_per_round=4)
    binding = SimpleNamespace(
        prepare_ref="prepared",
        compaction_digest="plan",
        ordinal=0,
        chunk_digest="chunk",
        round_index=0,
    )
    request = SimpleNamespace(
        activity_id=uuid4(),
        generation=0,
        input_digest="input",
        input_ref="input-ref",
        definition_digest="definition",
        handler_version="1",
        input_payload={"binding": "fixture"},
    )
    state = SimpleNamespace(
        run_id=run_id,
        team_id=None,
        owner_user_id="u",
        definition_pin=pin,
        definition_manifest=SimpleNamespace(
            context_policy=policy, summary_purposes=("production",)
        ),
    )
    chunk = SimpleNamespace(ordinal=0, digest="chunk", messages=(), sources=())
    plan = SimpleNamespace(
        definition_pin=pin,
        policy=policy,
        digest="plan",
        boundary=SimpleNamespace(current_input_digest="input", current_run_id=run_id),
        candidates="profiles",
        output_tokens=1,
        chunks=(chunk,),
    )
    plan.boundary.scope_key = "user:u"
    monkeypatch.setattr(context_summary_dispatch, "require_summary_lineage", lambda *_a: None)
    monkeypatch.setattr(
        context_summary_dispatch, "logical_summary_identity", lambda *_a, **_k: "logical"
    )
    monkeypatch.setattr(
        context_summary_dispatch,
        "ContextCompactBinding",
        SimpleNamespace(model_validate=lambda _value: binding),
    )
    monkeypatch.setattr(
        context_summary_dispatch,
        "ContextCompilation",
        SimpleNamespace(model_validate=lambda _value: SimpleNamespace(compaction=plan)),
    )
    monkeypatch.setattr(context_summary_dispatch, "context_profiles", lambda *_a, **_k: "profiles")
    monkeypatch.setattr(context_summary_dispatch, "context_payload_matches", lambda *_a, **_k: True)
    row = {
        "request_payload": request.input_payload,
        "request_digest": "input",
        "request_ref": "input-ref",
        "definition_digest": "definition",
        "handler_version": "1",
    }
    validator = ContextSummaryDispatchValidator(_Objects(), _Sources(events))
    await validator.validate(
        SimpleNamespace(db_session=_Session(events, row)),
        state,
        request,
        {},
        None,
        purpose="production",
        namespace_id=None,
    )
    assert events == ["claim_row_check", "closure_validation", "claim_row_lock"]
