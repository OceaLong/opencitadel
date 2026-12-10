"""Effect notes: earlier notes verified by digest, only new ones recomputed."""

import asyncio
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.application.execution.context_compiler import compile_context
from app.application.execution.context_obligations import effect_note
from app.domain.execution.context_models import ContextMessage, ContextPolicy
from app.domain.execution.effect import EffectOperationSpec, EffectState
from app.infrastructure.execution import context_effect_notes as notes_module
from tests.app.application.execution.test_context_compiler import identity_handles
from tests.app.infrastructure.external.llm.test_anthropic_wire_order import (
    BOUNDARY,
    PIN,
    PROFILE,
    RUN,
    fixed_sources,
    round_unit,
)

COUNT = 50
SCOPE = SimpleNamespace(team_id=None, user_id="user")
CURRENT = BOUNDARY.model_copy(update={"current_run_id": RUN})


def spec(index):
    return EffectOperationSpec(
        operation_id=UUID(int=index + 1),
        invocation_id=UUID(int=1000 + index),
        run_id=RUN,
        activity_id=UUID(int=2000 + index),
        generation=0,
        provider_identity="fixture",
        contract_digest="a" * 64,
        arguments_digest="b" * 64,
        target_digest="c" * 64,
        idempotency_key=f"key-{index}",
        capability="manual_only",
    )


def state_at(step):
    """Version 10*step: one more operation every step (step 0 has none)."""
    return SimpleNamespace(
        run_id=RUN,
        stream_version=10 * step + 5,
        retry_generation=0,
        activity_results=tuple((UUID(int=5000 + n), 0, None, None, None) for n in range(3 * step)),
        requested_activities=tuple(
            (UUID(int=2000 + index), "tool.call", 0) for index in range(step)
        ),
        effect_operations=tuple(
            EffectState(spec=spec(index), state="pending", revision=1) for index in range(step)
        ),
    )


STATES = {state_at(step).stream_version: state_at(step) for step in range(COUNT + 2)}


def chain(count):
    sources, previous = [], None
    for step in range(1, count + 1):
        current = STATES[10 * step + 5]
        sources.append(effect_note(current, previous, scope_key=BOUNDARY.scope_key, epoch="1"))
        previous = current
    return sources


def manifest(sources):
    return SimpleNamespace(
        sources=tuple(source.ref for source in sources),
        messages=(
            ContextMessage(role="system", content="rules"),
            *(source.messages[0] for source in sources),
        ),
    )


@pytest.fixture
def loads(monkeypatch):
    seen = []

    async def load_state_at(_work, _scope, run_id, version):
        assert run_id == RUN
        seen.append(version)
        return STATES[version]

    monkeypatch.setattr(notes_module, "load_state_at", load_state_at)
    return seen


def serve(monkeypatch, *manifests):
    async def ready_manifests(_objects, _state, _generation):
        for item in manifests:
            yield item

    monkeypatch.setattr(notes_module, "ready_manifests", ready_manifests)


def resolve(refs):
    return asyncio.run(
        notes_module.resolve_notes(None, None, SCOPE, CURRENT, STATES[5], refs, epoch="1")
    )


def test_validating_a_manifest_recomputes_only_its_new_note(monkeypatch, loads):
    notes = chain(COUNT)
    # Newest first: the manifest being validated, then the previous settled one.
    serve(monkeypatch, manifest(notes), manifest(notes[:-1]))
    resolved = resolve([note.ref for note in notes])
    assert set(resolved) == {note.ref.source_id for note in notes}
    assert resolved[notes[-1].ref.source_id] == notes[-1]
    # One new note: its two versions, not 2 * COUNT verified loads.
    assert sorted(loads) == [10 * (COUNT - 1) + 5, 10 * COUNT + 5]


def test_without_a_trusted_manifest_the_chain_loads_each_version_once(monkeypatch, loads):
    notes = chain(COUNT)
    serve(monkeypatch, manifest(notes))
    resolve([note.ref for note in notes])
    # Adjacent notes share versions: N + 1 loads at most (the first has no "since").
    assert len(loads) == len(set(loads)) == COUNT


def test_preparing_reuses_sent_notes_and_loads_only_the_last_version(monkeypatch, loads):
    notes = chain(COUNT)
    serve(monkeypatch, manifest(notes))
    current = STATES[10 * (COUNT + 1) + 5]
    prepared = asyncio.run(
        notes_module.current_effect_notes(
            None, None, SCOPE, CURRENT, current, generation=0, epoch="1"
        )
    )
    assert [n.ref for n in prepared[:-1]] == [n.ref for n in notes]
    assert prepared[-1] == effect_note(
        current, STATES[10 * COUNT + 5], scope_key=BOUNDARY.scope_key, epoch="1"
    )
    assert loads == [10 * COUNT + 5]


def test_an_old_note_with_a_tampered_digest_is_rejected(monkeypatch, loads):
    notes = chain(COUNT)
    serve(monkeypatch, manifest(notes), manifest(notes[:-1]))
    refs = [note.ref for note in notes]
    refs[10] = refs[10].model_copy(update={"digest": "f" * 64})
    with pytest.raises(ValueError, match="CONTEXT_SOURCE_IDENTITY_CONFLICT"):
        resolve(refs)


def test_a_settled_manifest_with_altered_note_text_is_not_trusted(monkeypatch, loads):
    notes = chain(3)
    forged = notes[0].messages[0].model_copy(update={"content": "forged ledger"})
    earlier = manifest(notes[:2])
    earlier.messages = (earlier.messages[0], forged, earlier.messages[2])
    serve(monkeypatch, manifest(notes), earlier)
    resolved = resolve([note.ref for note in notes])
    # The forged text never matches the content-addressed ref: it is recomputed.
    assert resolved[notes[0].ref.source_id] == notes[0]
    assert 15 in loads


def test_an_activity_settling_during_a_prepare_never_precedes_its_note():
    note = chain(1)[0]
    unit = round_unit(0)
    raced = unit.model_copy(
        update={"ref": unit.ref.model_copy(update={"local_sequence": note.ref.local_sequence})}
    )
    out = compile_context(
        pin=PIN,
        boundary=BOUNDARY,
        policy=ContextPolicy(),
        candidates=(PROFILE,),
        sources=[*fixed_sources(), raced, note],
        handles=identity_handles([*fixed_sources(), raced, note]),
    )
    assert out.status == "ready", out.failure_code
    contents = [m.content for m in out.manifest.messages]
    assert contents.index(note.messages[0].content) < contents.index("fact r0-a")


class _Positions:
    """A db session whose formal versions all sit past the accepted cut."""

    def __init__(self, position):
        self.position, self.queries = position, 0

    async def scalar(self, _statement):
        self.queries += 1
        return self.position


def test_another_runs_notes_are_never_trusted_and_respect_the_cut(monkeypatch, loads):
    notes = chain(3)
    # Every note is carried by a settled manifest; that trust covers only the
    # consuming Run. Read as history, each note is checked against the cut.
    serve(monkeypatch, manifest(notes), manifest(notes))
    history = BOUNDARY.model_copy(update={"current_run_id": UUID(int=99)})
    session = _Positions(BOUNDARY.through_position + 1)
    with pytest.raises(ValueError, match="CONTEXT_SOURCE_BOUNDARY_MISMATCH"):
        asyncio.run(
            notes_module.resolve_notes(
                SimpleNamespace(db_session=session),
                None,
                SCOPE,
                history,
                STATES[5],
                [note.ref for note in notes],
                epoch="1",
            )
        )
    assert session.queries == 1
    within = _Positions(BOUNDARY.through_position)
    resolved = asyncio.run(
        notes_module.resolve_notes(
            SimpleNamespace(db_session=within),
            None,
            SCOPE,
            history,
            STATES[5],
            [note.ref for note in notes],
            epoch="1",
        )
    )
    assert [resolved[note.ref.source_id] for note in notes] == notes
    assert within.queries == len(notes)


def test_ready_manifests_yield_only_settled_prepares_of_the_generation_newest_first():
    from app.application.execution import activity_types
    from app.domain.execution.context_models import ContextSource
    from tests.app.infrastructure.external.llm.test_anthropic_wire_order import (
        compile_context as wire_compile,
    )
    from tests.app.infrastructure.external.llm.test_anthropic_wire_order import ref as wire_ref

    ready = wire_compile(
        pin=PIN,
        boundary=BOUNDARY,
        policy=ContextPolicy(),
        candidates=(PROFILE,),
        sources=fixed_sources(),
    )
    history = []
    for index in range(60):
        body = (ContextMessage(role="user", content=f"turn {index} " + "x" * 600),)
        history.append(
            ContextSource(
                ref=wire_ref(
                    f"formal:{index}",
                    "assistant" if index % 2 else "user",
                    body,
                    position=index + 1,
                ),
                messages=body,
            )
        )
    compaction = wire_compile(
        pin=PIN,
        boundary=BOUNDARY,
        policy=ContextPolicy(recent_units=1),
        candidates=(PROFILE,),
        sources=[*fixed_sources(), *history],
    )
    assert ready.status == "ready"
    assert compaction.status == "needs_compaction", compaction.failure_code
    documents = {
        "older": ready,
        "newer": ready,
        "compaction": compaction,
        "failed": ready,
        "other-generation": ready,
        "model": ready,
    }
    ids = {name: UUID(int=3000 + index) for index, name in enumerate(documents)}
    prepare, model = activity_types.CONTEXT_PREPARE, activity_types.MODEL_CALL
    state = SimpleNamespace(
        requested_activities=(
            (ids["older"], prepare, 1),
            (ids["model"], model, 1),
            (ids["failed"], prepare, 1),
            (ids["other-generation"], prepare, 0),
            (ids["compaction"], prepare, 1),
            (ids["newer"], prepare, 1),
        ),
        settled_activities=(
            (ids["older"], "succeeded", 1),
            (ids["model"], "succeeded", 1),
            (ids["failed"], "failed", 1),
            (ids["other-generation"], "succeeded", 0),
            (ids["compaction"], "succeeded", 1),
            (ids["newer"], "succeeded", 1),
        ),
        activity_results=(
            (ids["older"], 1, "older", None, None),
            (ids["model"], 1, "model", None, None),
            (ids["failed"], 1, "failed", None, None),
            (ids["other-generation"], 0, "other-generation", None, None),
            (ids["compaction"], 1, "compaction", None, None),
            (ids["newer"], 1, "newer", None, None),
        ),
    )
    loaded = []

    class Objects:
        async def load_context_document(self, ref):
            loaded.append(ref)
            return {"compilation": documents[ref].model_dump(mode="json")}

    async def collect():
        return [item async for item in notes_module.ready_manifests(Objects(), state, 1)]

    manifests = asyncio.run(collect())
    # Newest first; a compaction plan never reached a model and is skipped;
    # failed prepares, other kinds and other generations are never loaded.
    assert manifests == [ready.manifest, ready.manifest]
    assert loaded == ["newer", "compaction", "older"]
