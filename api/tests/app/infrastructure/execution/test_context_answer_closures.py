"""Covered-closure walk over formal answers during source validation (HF3).

Each formal answer's dependencies used to be proved by loading that answer's
prepare manifest, and each manifest repeats the whole transitive closure, so
validating a long session's closure read O(turns^2) bytes. An answer inside the
closure of a newer answer verified in the same walk needs no load.
"""

from uuid import uuid4

import pytest

from app.domain.execution.context_models import ContextSourceRef
from app.infrastructure.execution.context_source_validation import require_answer_closures

pytestmark = pytest.mark.asyncio


def ref(name, position, *, kind="assistant", digest=None):
    return ContextSourceRef(
        source_id=f"formal:{name}",
        scope_key="user:closure-test",
        run_id=uuid4(),
        kind=kind,
        digest=digest or f"{position:064x}",
        formal_position=position,
        authorization_epoch="epoch",
    )


class Manifests:
    def __init__(self, closures):
        self.closures, self.loaded = closures, []

    async def __call__(self, _owner, object_ref):
        self.loaded.append(object_ref)
        return self.closures[object_ref]


def conversation(turns):
    """Questions q_i and answers a_i; a_i's closure is everything before it."""
    refs, closures, answers = [], {}, []
    for turn in range(turns):
        question = ref(f"q{turn}", 2 * turn + 1, kind="user")
        answer = ref(f"a{turn}", 2 * turn + 2)
        closures[f"object-{turn}"] = (*refs, question)
        refs.extend((question, answer))
        answers.append((answer, None, f"object-{turn}"))
    return refs, closures, answers


async def test_only_the_newest_answer_loads_its_manifest():
    refs, closures, answers = conversation(50)
    manifests = Manifests(closures)
    await require_answer_closures(answers, {item.source_id: item for item in refs}, manifests)
    assert manifests.loaded == ["object-49"]


async def test_a_dependency_missing_for_the_covering_answer_is_rejected():
    refs, closures, answers = conversation(5)
    by_id = {item.source_id: item for item in refs}
    del by_id["formal:a1"]  # in the newest answer's closure
    with pytest.raises(ValueError, match="CONTEXT_DERIVED_SOURCE_UNAVAILABLE"):
        await require_answer_closures(
            [item for item in answers if item[0].source_id != "formal:a1"],
            by_id,
            Manifests(closures),
        )


async def test_a_dependency_with_another_digest_is_rejected():
    refs, closures, answers = conversation(5)
    by_id = {item.source_id: item for item in refs}
    by_id["formal:q0"] = by_id["formal:q0"].model_copy(update={"digest": "f" * 64})
    with pytest.raises(ValueError, match="CONTEXT_DERIVED_SOURCE_UNAVAILABLE"):
        await require_answer_closures(answers, by_id, Manifests(closures))


async def test_an_answer_outside_every_verified_closure_is_loaded():
    refs, closures, answers = conversation(3)
    # The newest answer's closure does not name a0 (it covers a1 only).
    closures["object-2"] = tuple(
        item for item in closures["object-2"] if item.source_id != "formal:a0"
    )
    manifests = Manifests(closures)
    await require_answer_closures(answers, {item.source_id: item for item in refs}, manifests)
    assert manifests.loaded == ["object-2", "object-0"]


async def test_a_covered_answer_with_another_digest_than_the_covering_entry_is_rejected():
    refs, closures, answers = conversation(3)
    by_id = {item.source_id: item for item in refs}
    # The validated a0 differs from the a0 the newest answer's closure names:
    # it is not covered, and the newest closure's a0 no longer matches by_id.
    changed = by_id["formal:a0"].model_copy(update={"digest": "e" * 64})
    by_id["formal:a0"] = changed
    answers = [
        (changed, None, "object-0") if item[0].source_id == "formal:a0" else item
        for item in answers
    ]
    manifests = Manifests(closures)
    with pytest.raises(ValueError, match="CONTEXT_DERIVED_SOURCE_UNAVAILABLE"):
        await require_answer_closures(answers, by_id, manifests)
    assert manifests.loaded == ["object-2"]


async def test_disjoint_answers_each_load():
    first = ref("a0", 2)
    second = ref("b0", 4)
    question = ref("q0", 1, kind="user")
    manifests = Manifests({"object-a": (question,), "object-b": (question,)})
    await require_answer_closures(
        [(first, None, "object-a"), (second, None, "object-b")],
        {item.source_id: item for item in (first, second, question)},
        manifests,
    )
    assert manifests.loaded == ["object-b", "object-a"]
