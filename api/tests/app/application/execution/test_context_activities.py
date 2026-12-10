from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.application.execution.activities.context_prepare import ContextPrepareActivityHandler
from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.context_compiler import compile_context
from app.application.execution.definition_registry import DefinitionRegistry
from app.application.ports.context_preparation import ContextCompilerInput
from app.domain.execution.context_models import ContextBoundary, ContextPolicy
from app.domain.execution.definition import DefinitionIntegrityError, HandlerImplementation
from app.domain.execution.events import _reject_public_secrets
from app.domain.models.scope import OwnerScope
from tests.app.application.execution.test_context_compiler import (
    PROFILE,
    identity_handles,
    source,
)
from tests.app.application.execution.test_context_objects import Storage
from tests.app.domain.execution.test_definition import manifest

pytestmark = pytest.mark.asyncio


async def setup(sources):
    policy = ContextPolicy()
    value = manifest(
        context_policy=policy,
        handlers=(
            HandlerImplementation(
                activity_type=ContextPrepareActivityHandler.activity_type, handler_version="1"
            ),
        ),
    )
    registry = DefinitionRegistry()
    registry.register(value, planner=lambda *args: None, compiler=compile_context)

    class PreparationStorage(Storage):
        async def get_bytes(self, key):
            return self.objects[key]

    storage = PreparationStorage()
    objects = ActivityObjectStore(storage)
    run_id = uuid4()
    key, digest = await objects.put_input(run_id, {"message": "current task"})
    inputs = ContextCompilerInput(
        pin=value.pin,
        boundary=ContextBoundary(
            scope_key="user:compiler-test",
            collection_id="activity-test",
            through_position=1000,
            current_input_digest=digest,
        ),
        policy=policy,
        candidates=(PROFILE,),
        summary_candidates=(PROFILE,),
        sources=tuple(sources),
        handles=identity_handles(sources),
    )

    class Preparation:
        async def materialize(self, request, context, payload, *, definition):
            assert definition == value
            assert payload["message"] == "current task"
            return inputs

    request = SimpleNamespace(
        input_ref=key,
        input_digest=digest,
        activity_id=uuid4(),
        definition_digest=value.digest,
        handler_version="1",
    )
    context = SimpleNamespace(
        run=SimpleNamespace(
            run_id=run_id,
            definition_pin=value.pin,
            definition_manifest=value,
            owner_scope=OwnerScope.personal("compiler-test"),
        )
    )
    handler = ContextPrepareActivityHandler(
        objects=objects, definitions=registry, preparation=Preparation()
    )
    return handler, request, context, objects, inputs


async def test_prepare_persists_identical_manifest_without_hidden_inference():
    handler, request, context, objects, _inputs = await setup(
        [source(1, "fact"), source(2, "task", protected=True)]
    )
    first = await handler.execute(request, context)
    second = await handler.execute(request, context)
    assert first.status == "succeeded"
    assert first.result_ref == second.result_ref
    assert first.decision_data == second.decision_data
    assert first.public_data["kind"] == "context"
    assert first.public_data["context"]["state"] == "ready"
    assert first.public_data["context"]["original_sources"] == 2
    _reject_public_secrets(first.public_data)
    stored = await objects.load_context_document(first.result_ref)
    assert stored["compilation"]["status"] == "ready"
    assert stored["compilation"]["manifest"][
        "definition_pin"
    ] == context.run.definition_pin.model_dump(mode="json")


async def test_prepare_emits_compaction_request_and_protected_overflow_is_typed():
    handler, request, context, objects, _inputs = await setup(
        [source(i, "x" * 300) for i in range(150)]
    )
    result = await handler.execute(request, context)
    assert result.status == "succeeded"
    assert result.decision_data["context_status"] == "needs_compaction"
    assert (await objects.load_context_document(result.result_ref))["compilation"]["compaction"][
        "chunks"
    ]
    handler, request, context, _objects, _inputs = await setup(
        [source(1, "x" * 40000, protected=True)]
    )
    result = await handler.execute(request, context)
    assert result.status == "failed"
    assert result.failure_code == "CONTEXT_REQUIRED_CONTENT_TOO_LARGE"


async def test_prepare_rejects_materialized_policy_or_boundary_drift():
    handler, request, context, _objects, inputs = await setup([source(1, "task", protected=True)])

    class Drift:
        async def materialize(self, *args, **kwargs):
            return inputs.model_copy(
                update={
                    "boundary": inputs.boundary.model_copy(
                        update={"current_input_digest": "f" * 64}
                    )
                }
            )

    handler.preparation = Drift()
    with pytest.raises(DefinitionIntegrityError, match="admitted Run input"):
        await handler.execute(request, context)


async def test_prepare_io_budget_failure_keeps_its_stable_code_and_public_stage():
    handler, request, context, _objects, _inputs = await setup([source(1, "fact")])

    class Exhausted:
        async def materialize(self, *args, **kwargs):
            raise ValueError("CONTEXT_PREPARE_READ_BUDGET_EXCEEDED")

    handler.preparation = Exhausted()
    result = await handler.execute(request, context)
    assert result.status == "failed"
    assert result.failure_code == "CONTEXT_PREPARE_READ_BUDGET_EXCEEDED"
    assert result.public_data == {"kind": "context", "context": {"stage": "prepare"}}


async def _round_fixture(
    *, completion_order, declined=None, failed=None, unknown=None, replies=None
):
    """Round 0 declared calls a, b, c (by letter); results land in ``completion_order``."""
    from uuid import NAMESPACE_URL, uuid5

    from app.domain.execution.run import RoundBatchRecord, RunState

    storage, run_id, model_id = Storage(), uuid4(), uuid4()
    objects = ActivityObjectStore(storage)
    ids = {letter: uuid4() for letter in "abc"}
    declined, failed, unknown = declined or {}, failed or {}, unknown or {}
    model_ref = await objects.put_result(
        model_id,
        {
            "kind": "model",
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call-{letter}",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": "{}"},
                    }
                    for letter in "abc"
                ],
            },
        },
    )
    results = [(model_id, 0, model_ref, None, None)]
    for letter in completion_order:
        reply = (replies or {}).get(letter, f"call-{letter}")
        ref = await objects.put_result(
            ids[letter],
            {"message": {"role": "tool", "tool_call_id": reply, "content": f"ok {reply}"}},
        )
        results.append((ids[letter], 0, ref, None, None))
    approvals = {letter: uuid5(NAMESPACE_URL, f"approval:{letter}") for letter in declined}
    state = RunState(
        run_id=run_id,
        requested_activities=(
            (model_id, "model.call", 0),
            *((ids[letter], "tool.call", 0) for letter in "abc" if letter not in declined),
        ),
        settled_activities=(
            (model_id, "succeeded", 0),
            *((ids[letter], "succeeded", 0) for letter in completion_order),
            *((ids[letter], "failed", 0) for letter in failed),
            *((ids[letter], "unknown", 0) for letter in unknown),
        ),
        activity_failure_codes=tuple(
            (ids[letter], 0, code) for letter, code in {**failed, **unknown}.items()
        ),
        activity_results=tuple(results),
        approval_subjects=tuple(
            (approval, ids[letter], "f" * 64) for letter, approval in approvals.items()
        ),
        approval_decisions=tuple(
            (approvals[letter], "declined_with_feedback", feedback)
            for letter, feedback in declined.items()
        ),
        rounds=(
            RoundBatchRecord(
                round_index=0,
                originating_activity_id=model_id,
                call_order=tuple(ids[letter] for letter in "abc"),
                batch_digest="b" * 64,
            ),
        ),
    )
    return objects, state, ids


async def _round_sources(objects, state):
    from app.infrastructure.execution.context_round_results import round_result_sources

    return await round_result_sources(
        objects, state, round_index=0, scope_key="user:compiler-test", epoch="1", read_limit=65536
    )


async def test_p3_round_results_follow_call_order_with_typed_placeholders():
    import json

    objects, state, ids = await _round_fixture(
        completion_order="ca", declined={"b": "用邮件别用短信"}
    )
    sources = await _round_sources(objects, state)
    assert [s.message.tool_call_id for s in sources] == ["call-a", "call-b", "call-c"]
    assert [s.ref.kind for s in sources] == ["tool", "tool", "tool"]
    assert json.loads(sources[1].message.content) == {
        "success": False,
        "failure_kind": "TOOL_DECLINED",
        "message": "用邮件别用短信",
    }
    assert sources[0].ref.source_id == f"activity:{ids['a']}:0"
    assert sources[1].ref.source_id == f"round:{ids['b']}:0"
    assert sources[0].message.content == "ok call-a"
    again = await _round_sources(objects, state)
    assert [(s.ref, s.message) for s in again] == [(s.ref, s.message) for s in sources]


async def test_p3_round_results_type_failed_and_unknown_calls():
    import json

    objects, state, _ids = await _round_fixture(
        completion_order="b",
        failed={"a": "TOOL_TIMEOUT"},
        unknown={"c": "EXTERNAL_OUTCOME_UNKNOWN"},
    )
    sources = await _round_sources(objects, state)
    assert [s.message.tool_call_id for s in sources] == ["call-a", "call-b", "call-c"]
    failed, unknown = (json.loads(sources[i].message.content) for i in (0, 2))
    assert (failed["success"], failed["failure_kind"], failed["failure_code"]) == (
        False,
        "TOOL_FAILED",
        "TOOL_TIMEOUT",
    )
    assert (unknown["success"], unknown["failure_kind"]) == (False, "EXTERNAL_OUTCOME_UNKNOWN")


async def test_p3_round_results_feed_one_complete_protocol_unit():
    from app.application.execution.context_evidence import protocol_sources
    from app.infrastructure.execution.context_activity_sources import ContextActivitySources

    objects, state, _ids = await _round_fixture(completion_order="ca", declined={"b": ""})
    model_id = state.rounds[0].originating_activity_id

    async def allow():
        return None

    model = await ContextActivitySources(objects, None).read(
        state,
        model_id,
        0,
        scope_key="user:compiler-test",
        epoch="1",
        limit=65536,
        before_read=allow,
    )
    (unit,) = protocol_sources((model, *await _round_sources(objects, state)))
    assert [m.role for m in unit.messages] == ["assistant", "tool", "tool", "tool"]
    assert [m.tool_call_id for m in unit.messages[1:]] == ["call-a", "call-b", "call-c"]


async def test_p3_round_results_reject_incomplete_or_mismatched_rounds():
    objects, state, _ids = await _round_fixture(completion_order="ca")
    with pytest.raises(ValueError, match="CONTEXT_SOURCE_UNAVAILABLE"):
        await _round_sources(objects, state)
    objects, state, _ids = await _round_fixture(completion_order="abc", replies={"b": "call-x"})
    with pytest.raises(ValueError, match="CONTEXT_SOURCE_PROTOCOL_INVALID"):
        await _round_sources(objects, state)


async def test_p3_round_placeholder_ref_is_recomputed_from_formal_state():
    from app.infrastructure.execution.context_round_results import placeholder_ref

    objects, state, _ids = await _round_fixture(completion_order="ca", declined={"b": "不要发短信"})
    placeholder = (await _round_sources(objects, state))[1].ref

    async def recompute(ref):
        return await placeholder_ref(
            objects,
            state,
            ref,
            scope_key="user:compiler-test",
            epoch="1",
            read_limit=65536,
            storage=None,
            before_read=None,
        )

    assert await recompute(placeholder) == placeholder
    forged = placeholder.model_copy(update={"digest": "0" * 64})
    assert await recompute(forged) is None
    stray = placeholder.model_copy(update={"source_id": f"round:{uuid4()}:0"})
    assert await recompute(stray) is None
