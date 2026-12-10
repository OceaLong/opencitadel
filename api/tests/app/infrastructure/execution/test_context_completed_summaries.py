"""A prepare reads only the summaries the compiler can still select (HF3).

Compaction is sequential in a generation and each plan compacts every summary
it was given, so the newest fully completed plan's summaries supersede every
earlier one. Reading every earlier plan on every prepare grew the prepare's
reads with compactions x plan size.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.application.execution import activity_types
from app.domain.execution.context_models import ContextSourceRef
from app.infrastructure.execution import context_preparation
from app.infrastructure.execution.context_preparation import PostgresContextPreparation

pytestmark = pytest.mark.asyncio

BOUNDARY = SimpleNamespace(scope_key="user:summary-test")
PIN = object()


class _Objects:
    def __init__(self):
        self.loaded = []

    async def load_context_document(self, ref):
        self.loaded.append(ref)
        return {"compilation": ref}

    async def load_result_bounded(self, ref):
        self.loaded.append(ref)
        return {"kind": "context_compact", "summary": ref}


def _ref(position):
    return ContextSourceRef(
        source_id=f"source:{position}",
        scope_key=BOUNDARY.scope_key,
        run_id=uuid4(),
        kind="tool",
        digest=f"{position:064x}",
        formal_position=0,
        local_sequence=position + 1,
        authorization_epoch="1",
    )


def _run(plans, *, missing=()):
    """Plans in order; each is its chunk count. ``missing`` names unfinished chunks."""
    results, requested, settled, bindings, documents = [], set(), set(), {}, {}
    position = 0
    for number, chunks in enumerate(plans):
        prepare = uuid4()
        prepare_ref = f"plan-{number}"
        requested.add((prepare, activity_types.CONTEXT_PREPARE, 0))
        settled.add((prepare, "succeeded", 0))
        results.append((prepare, 0, prepare_ref, "needs_compaction", None))
        chunk_values = []
        for ordinal in range(chunks):
            digest = f"{number:032x}{ordinal:032x}"
            chunk_values.append(
                SimpleNamespace(ordinal=ordinal, digest=digest, sources=(_ref(position),))
            )
            position += 1
            if (number, ordinal) in missing:
                continue
            compact = uuid4()
            requested.add((compact, activity_types.CONTEXT_COMPACT, 0))
            settled.add((compact, "succeeded", 0))
            result_ref = f"execution/results/{compact}/{number:032x}{ordinal + 1:032x}.json"
            results.append((compact, 0, result_ref, "compacted", None))
            bindings[compact] = SimpleNamespace(
                prepare_activity_id=prepare,
                prepare_ref=prepare_ref,
                compaction_digest=f"digest-{number}",
                ordinal=ordinal,
                chunk_digest=digest,
            )
        documents[prepare_ref] = SimpleNamespace(
            compaction=SimpleNamespace(
                digest=f"digest-{number}",
                boundary=BOUNDARY,
                definition_pin=PIN,
                chunks=tuple(chunk_values),
            )
        )
    state = SimpleNamespace(
        run_id=uuid4(),
        retry_generation=0,
        definition_pin=PIN,
        activity_results=tuple(results),
        requested_activities=frozenset(requested),
        settled_activities=frozenset(settled),
    )
    return state, bindings, documents


@pytest.fixture
def summaries(monkeypatch):
    def install(state, bindings, documents):
        async def request(_session, _state, identity, _generation, _kind):
            return identity

        monkeypatch.setattr(context_preparation, "context_activity_request", request)
        monkeypatch.setattr(
            context_preparation,
            "ContextCompactBinding",
            SimpleNamespace(model_validate=lambda identity: bindings[identity]),
        )
        monkeypatch.setattr(
            context_preparation,
            "ContextCompilation",
            SimpleNamespace(model_validate=lambda ref: documents[ref]),
        )
        monkeypatch.setattr(
            context_preparation,
            "ContextSummary",
            SimpleNamespace(
                model_validate=lambda ref: SimpleNamespace(
                    require_chunk=lambda chunk: None, model_dump_json=lambda: ref
                )
            ),
        )
        preparation = object.__new__(PostgresContextPreparation)
        preparation.objects = _Objects()
        return preparation

    return install


async def test_only_the_newest_complete_plan_is_read(summaries):
    state, bindings, documents = _run([1, 1, 1, 2])
    preparation = summaries(state, bindings, documents)
    values = await preparation.completed_summaries(
        SimpleNamespace(db_session=None), state, BOUNDARY, "1"
    )
    newest = [item[0] for item in state.activity_results[-2:]]
    assert [value.ref.source_id for value in values] == [f"summary:{item}:0" for item in newest]
    # (A prepare memoizes repeated reads of one object; distinct reads count.)
    assert set(preparation.objects.loaded) == {
        "plan-3",
        state.activity_results[-1][2],
        state.activity_results[-2][2],
    }


async def test_an_unfinished_plan_does_not_hide_earlier_summaries(summaries):
    # The newest plan's second chunk has no summary: the previous plan's
    # summary is still needed (its own predecessors are not).
    state, bindings, documents = _run([1, 1, 2], missing={(2, 1)})
    preparation = summaries(state, bindings, documents)
    values = await preparation.completed_summaries(
        SimpleNamespace(db_session=None), state, BOUNDARY, "1"
    )
    compacts = [item[0] for item in state.activity_results if item[3] == "compacted"]
    assert [value.ref.source_id for value in values] == [
        f"summary:{compacts[1]}:0",
        f"summary:{compacts[2]}:0",
    ]
    assert set(preparation.objects.loaded) == {
        "plan-2",
        "plan-1",
        *(ref for _, _, ref, label, _ in state.activity_results[2:] if label == "compacted"),
    }
