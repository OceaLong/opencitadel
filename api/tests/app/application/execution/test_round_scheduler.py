from __future__ import annotations

from uuid import uuid4

from app.application.execution.round_scheduler import RoundCall, dispatchable, round_complete

NONE: frozenset = frozenset()


def mk(group: str, effect: str = "read", approval: bool = False) -> RoundCall:
    return RoundCall(uuid4(), uuid4(), f"t_{group}", group, effect, approval)


def ro(_i: int) -> RoundCall:
    return mk("none")


def shell(_i: int) -> RoundCall:
    return mk("shell")


def integ(_i: int) -> RoundCall:
    return mk("integration")


def ext(_i: int) -> RoundCall:
    return mk("integration", "external_write")


def ids(calls) -> list:
    return [c.activity_id for c in calls]


def test_p3_a01_parallel_limit_four_over_six_read_only():
    calls = [ro(i) for i in range(6)]
    got = dispatchable(calls, active=NONE, terminal=NONE, approved=NONE, parallel_limit=4)
    assert ids(got) == ids(calls[:4])


def test_parallel_limit_counts_active():
    calls = [ro(i) for i in range(4)]
    got = dispatchable(
        calls,
        active=frozenset({calls[0].activity_id}),
        terminal=NONE,
        approved=NONE,
        parallel_limit=2,
    )
    assert ids(got) == [calls[1].activity_id]


def test_p3_a02_shell_group_serial_integration_parallel():
    calls = [shell(0), shell(1), integ(2), integ(3)]
    first = dispatchable(calls, active=NONE, terminal=NONE, approved=NONE, parallel_limit=4)
    assert ids(first) == [calls[0].activity_id, calls[2].activity_id, calls[3].activity_id]
    assert (
        dispatchable(
            calls,
            active=frozenset({calls[0].activity_id}),
            terminal=frozenset({calls[2].activity_id, calls[3].activity_id}),
            approved=NONE,
            parallel_limit=4,
        )
        == ()
    )
    after = dispatchable(
        calls,
        active=NONE,
        terminal=frozenset({calls[0].activity_id}),
        approved=NONE,
        parallel_limit=4,
    )
    assert ids(after) == [calls[1].activity_id, calls[2].activity_id, calls[3].activity_id]


def test_p3_a03_external_write_alone_after_read_only():
    calls = [ext(0), ro(1), ro(2), ro(3)]
    got = dispatchable(calls, active=NONE, terminal=NONE, approved=NONE, parallel_limit=4)
    assert ids(got) == [calls[0].activity_id]
    assert (
        dispatchable(
            calls,
            active=frozenset({calls[0].activity_id}),
            terminal=NONE,
            approved=NONE,
            parallel_limit=4,
        )
        == ()
    )


def test_external_write_waits_for_prior_calls_terminal():
    calls = [ro(0), ext(1), ro(2)]
    first = dispatchable(calls, active=NONE, terminal=NONE, approved=NONE, parallel_limit=4)
    assert ids(first) == [calls[0].activity_id]
    done = frozenset({calls[0].activity_id})
    assert ids(
        dispatchable(calls, active=NONE, terminal=done, approved=NONE, parallel_limit=4)
    ) == [calls[1].activity_id]
    assert (
        dispatchable(
            calls,
            active=frozenset({calls[1].activity_id}),
            terminal=done,
            approved=NONE,
            parallel_limit=4,
        )
        == ()
    )


def test_p3_approval_gated_call_waits_for_approved_set():
    gated = mk("none", approval=True)
    free = ro(1)
    calls = [gated, free]
    assert ids(
        dispatchable(calls, active=NONE, terminal=NONE, approved=NONE, parallel_limit=4)
    ) == [free.activity_id]
    got = dispatchable(
        calls, active=NONE, terminal=NONE, approved=frozenset({gated.activity_id}), parallel_limit=4
    )
    assert ids(got) == ids(calls)


def test_gated_serial_group_call_blocks_followers():
    gated = mk("shell", approval=True)
    follower = shell(1)
    assert (
        dispatchable([gated, follower], active=NONE, terminal=NONE, approved=NONE, parallel_limit=4)
        == ()
    )


def test_round_complete():
    calls = [ro(0), ro(1)]
    assert not round_complete(calls, frozenset({calls[0].activity_id}))
    assert round_complete(calls, frozenset(c.activity_id for c in calls))
    assert round_complete([], NONE)
