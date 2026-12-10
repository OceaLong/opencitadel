"""Lease heartbeats never queue behind handler transactions (HF3).

In production the kernel's handlers and its activity store shared one pool.
A handler transaction may hold its connection for as long as its work runs
(closure validation of a long session takes seconds, more under load); a
heartbeat waiting behind such handlers timed out (claim_ttl / 6), the lease
went unconfirmed and the Activity was settled stale/unknown.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest

from app.application.execution.activity_registry import ActivityRegistry
from app.application.execution.activity_worker import ActivityWorker
from app.domain.execution.activity import ActivityOutcome
from tests.app.application.execution.test_activity_worker import (
    NOW,
    FakeRunContexts,
    FakeRunService,
    FakeStore,
    Handler,
    claim,
)


class Pool:
    """A connection pool of fixed size: checkout waits while it is exhausted."""

    def __init__(self, size):
        self._free = asyncio.Semaphore(size)

    @asynccontextmanager
    async def connection(self):
        async with self._free:
            yield


class PooledStore(FakeStore):
    def __init__(self, claims, pool):
        super().__init__(claims)
        self.pool = pool

    async def heartbeat(self, candidate, **kwargs):
        async with self.pool.connection():
            return await super().heartbeat(candidate, **kwargs)


class LongTransactionHandler(Handler):
    """Holds a handler pool connection across its whole (long) transaction."""

    def __init__(self, pool):
        super().__init__(idempotent=True)
        self.pool = pool

    async def execute(self, request, context):
        self.calls.append((request, context))
        async with self.pool.connection():
            await asyncio.sleep(0.3)  # ~3 claim TTLs of 90 ms
            context.require_active_lease()
        return ActivityOutcome.succeeded(result_ref="object://result", result_summary="ok")


async def run(store, handler):
    registry = ActivityRegistry()
    registry.register(handler)
    events = []
    worker = ActivityWorker(
        store=store,
        registry=registry,
        run_contexts=FakeRunContexts(),
        run_service=FakeRunService(),
        worker_id="worker-1",
        claim_ttl=timedelta(milliseconds=90),
        lease_observer=events.append,
    )
    stats = await asyncio.wait_for(worker.run_once(now=NOW, limit=1), timeout=2)
    return stats, events


@pytest.mark.asyncio
async def test_shared_pool_starves_the_heartbeat_and_a_dedicated_pool_does_not():
    handlers = Pool(1)
    shared_stats, shared_events = await run(
        PooledStore((claim(),), handlers), LongTransactionHandler(handlers)
    )
    assert shared_stats.stale == 1
    assert "heartbeat_error" in shared_events

    handlers, leases = Pool(1), Pool(2)
    dedicated_stats, dedicated_events = await run(
        PooledStore((claim(),), leases), LongTransactionHandler(handlers)
    )
    assert dedicated_stats.succeeded == 1
    assert "heartbeat_error" not in dedicated_events
    assert "lease_lost" not in dedicated_events


def test_kernel_activity_store_uses_a_dedicated_lease_pool():
    from app.composition.kernel_runtime import (
        build_execution_kernel_runtime,
        open_activity_lease_sessions,
    )
    from app.domain.models.authorization import AuthorizationContext

    engine, lease_sessions = open_activity_lease_sessions(
        "postgresql+asyncpg://kernel:secret@127.0.0.1:5432/lease-test",
        signing_secret="lease-test",
        activity_max_concurrency=8,
        pool_recycle_seconds=1800,
    )
    try:
        handler_sessions = object()
        runtime = build_execution_kernel_runtime(
            session_factory=handler_sessions,
            lease_session_factory=lease_sessions,
            redis=object(),
            authorization=AuthorizationContext.system("execution-kernel"),
            activity_registry=ActivityRegistry(),
        )
        store = runtime._activities._store
        assert store._session_factory is lease_sessions
        assert runtime._activities._run_contexts._session_factory is handler_sessions
        # One connection per concurrent claim plus one for claiming; no overflow.
        assert engine.pool.size() == 9
        assert engine.pool._max_overflow == 0
        assert engine.pool._recycle == 1800
        assert lease_sessions.kw["info"]["database_authorization_signing_secret"] == "lease-test"
    finally:
        asyncio.run(engine.dispose())
