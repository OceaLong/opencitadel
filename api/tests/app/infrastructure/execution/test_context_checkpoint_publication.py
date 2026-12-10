"""Prepare-time checkpoint publication reads only compaction plans (HF3).

A ready prepare's document is a model manifest; it can never become a
checkpoint. Loading it on every later prepare made each prepare read every
earlier manifest of the Run (quadratic in rounds; A01 [200-rounds] exceeded
the 8 MiB prepare read budget at round ~192).
"""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.application.execution import activity_types
from app.infrastructure.execution import context_checkpoints
from app.infrastructure.execution.context_checkpoints import publish_completed_checkpoints

pytestmark = pytest.mark.asyncio


class _Rows:
    def all(self):
        return []


class _Session:
    async def execute(self, *_args, **_kwargs):
        return _Rows()

    @asynccontextmanager
    async def begin_nested(self):
        yield


class _Objects:
    def __init__(self, documents):
        self.documents, self.loaded = documents, []

    async def load_context_document(self, ref):
        self.loaded.append(ref)
        return self.documents[ref]


def _state(results):
    return SimpleNamespace(
        run_id=uuid4(),
        retry_generation=0,
        activity_results=tuple(results),
        requested_activities=frozenset(
            (identity, activity_types.CONTEXT_PREPARE, generation)
            for identity, generation, *_ in results
        ),
    )


async def test_ready_prepares_are_never_loaded_for_publication(monkeypatch):
    ready = [(uuid4(), 0, f"ready-{index}", "ready", None) for index in range(50)]
    ready.append((uuid4(), 0, "failed-0", "failed", None))
    plan = (uuid4(), 0, "plan-0", "needs_compaction", None)
    unlabeled = (uuid4(), 0, "unlabeled-0", None, None)
    objects = _Objects(
        {
            "plan-0": {"compilation": {"status": "needs_compaction"}},
            "unlabeled-0": {"compilation": {"status": "needs_compaction"}},
        }
    )
    published = []

    async def publish_completed(self, work, scope, *, prepare_activity_id, **_kwargs):
        published.append(prepare_activity_id)
        return None, len(published)

    def compilation(value):
        return SimpleNamespace(compaction=object())

    monkeypatch.setattr(
        context_checkpoints.PostgresContextCheckpointStore,
        "publish_completed",
        publish_completed,
    )
    monkeypatch.setattr(
        context_checkpoints.ContextCompilation, "model_validate", staticmethod(compilation)
    )
    state = _state([*ready[:25], plan, *ready[25:], unlabeled])
    await publish_completed_checkpoints(
        SimpleNamespace(db_session=_Session()),
        state,
        SimpleNamespace(scope_key="user:x", collection_id="c", checkpoint_revision=None),
        scope=SimpleNamespace(),
        objects=objects,
        sources=None,
    )
    # Only plans (and a result without the formal status label) are read.
    assert objects.loaded == ["plan-0", "unlabeled-0"]
    assert published == [plan[0], unlabeled[0]]
