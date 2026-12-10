"""P4-A07: ``approval.escalation`` outbox rows reach the OWNER and the webhook.

The dispatcher rebuilds the escalation from the persisted row. ``team_owner``
and ``approver_group`` go to the in-app notifier; ``webhook`` POSTs a payload
of ids, tier, level and a link (nothing else) to the frozen URL with the row's
dedupe key (approval id + level) as idempotency key. Any failure leaves the row
for the outbox's own retry and never echoes the URL. The webhook adapter is the
SSRF-safe client: private/loopback/link-local/metadata targets are refused and
redirects are not followed.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx
import pytest

from app.application.execution.outbox_dispatcher import (
    APPROVAL_ESCALATION_DESTINATION,
    OutboxDispatcher,
)
from app.application.ports.execution import ApprovalEscalationNotice, OutboxClaim
from app.infrastructure.adapters.approval_escalation_webhook import (
    ESCALATION_WEBHOOK_OPERATION_SECONDS,
    SsrfSafeEscalationWebhook,
)
from tests.app.application.execution.test_outbox_dispatcher_notices import _Publisher, _Store

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
WEBHOOK = "https://hooks.example.com/approvals?token=s3cret-token"


def _claim(level: str, approval_id, run_id, **overrides) -> OutboxClaim:
    payload = {
        "approval_id": str(approval_id),
        "run_id": str(run_id),
        "level": level,
        "tier": "T2",
        "batch_id": None,
        "team_id": "team-1",
        "owner_user_id": None,
        "session_id": "session-1",
        "subject_label": "rollback_release",
        "webhook_url": WEBHOOK if level == "webhook" else None,
        **overrides,
    }
    key = uuid5(NAMESPACE_URL, f"opencitadel:{approval_id}:escalation:{level}")
    return OutboxClaim(
        outbox_id=uuid4(),
        event_position=9,
        destination=APPROVAL_ESCALATION_DESTINATION,
        dedupe_key=f"{APPROVAL_ESCALATION_DESTINATION}:{key}",
        generation=1,
        attempt=1,
        payload=payload,
    )


class _Notifier:
    def __init__(self, *, pending: bool = True) -> None:
        self.escalations: list[ApprovalEscalationNotice] = []
        self.pending = pending

    async def approval_pending(self, notice: ApprovalEscalationNotice) -> bool:
        return self.pending

    async def approval_waiting(self, notice) -> None:  # pragma: no cover - unused
        raise AssertionError("not an approval.notice row")

    async def approval_escalated(self, notice: ApprovalEscalationNotice) -> None:
        self.escalations.append(notice)


class _Webhook:
    def __init__(self, *, fail: bool = False) -> None:
        self.posts: list[tuple[str, dict, str]] = []
        self.fail = fail

    async def post(self, url: str, payload: dict, *, idempotency_key: str) -> None:
        if self.fail:
            raise RuntimeError("approval escalation webhook answered HTTP 503")
        self.posts.append((url, payload, idempotency_key))


def _dispatcher(store, notifier, webhook) -> OutboxDispatcher:
    return OutboxDispatcher(
        store=store,
        publisher=_Publisher(),
        escalation_notifier=notifier,
        escalation_webhook=webhook,
        approval_link_base="https://citadel.example.com/",
    )


@pytest.mark.asyncio
async def test_dispatcher_notifies_owner_and_posts_webhook() -> None:
    approval_id, run_id = uuid4(), uuid4()
    owner_row = _claim("team_owner", approval_id, run_id)
    webhook_row = _claim("webhook", approval_id, run_id)
    store = _Store((owner_row, webhook_row))
    notifier, webhook = _Notifier(), _Webhook()

    stats = await _dispatcher(store, notifier, webhook).dispatch_batch(limit=10, now=NOW)

    assert (stats.claimed, stats.published, stats.failed) == (2, 2, 0)
    assert store.delivered == [owner_row, webhook_row]
    (escalation,) = notifier.escalations
    assert (escalation.level, escalation.team_id, escalation.approval_id) == (
        "team_owner",
        "team-1",
        approval_id,
    )
    assert escalation.webhook_url is None
    ((url, payload, idempotency_key),) = webhook.posts
    assert url == WEBHOOK
    assert idempotency_key == webhook_row.dedupe_key
    # Identities, tier, level and a link only: no subject, arguments or prompts.
    assert payload == {
        "event": "approval.escalated",
        "delivery_id": webhook_row.dedupe_key,
        "approval_id": str(approval_id),
        "batch_id": None,
        "run_id": str(run_id),
        "team_id": "team-1",
        "tier": "T2",
        "level": "webhook",
        "link": "https://citadel.example.com/approvals",
    }
    assert "rollback_release" not in str(payload)


@pytest.mark.asyncio
async def test_webhook_failure_is_retried_by_the_outbox_without_echoing_the_url(caplog) -> None:
    row = _claim("webhook", uuid4(), uuid4())
    store = _Store((row,))

    stats = await _dispatcher(store, _Notifier(), _Webhook(fail=True)).dispatch_batch(
        limit=10, now=NOW
    )

    assert (stats.published, stats.failed) == (0, 1)
    assert store.delivered == []
    assert store.failed == [(row, "RuntimeError")]
    assert "s3cret" not in caplog.text


@pytest.mark.asyncio
async def test_malformed_row_fails_without_echoing_the_url(caplog) -> None:
    row = _claim("webhook", WEBHOOK, uuid4())
    store = _Store((row,))
    await _dispatcher(store, _Notifier(), _Webhook()).dispatch_batch(limit=10, now=NOW)
    assert store.failed == [(row, "ValueError")]
    assert "s3cret" not in caplog.text


@pytest.mark.asyncio
async def test_webhook_level_without_url_is_logged_and_settled() -> None:
    row = _claim("webhook", uuid4(), uuid4(), webhook_url=None)
    store = _Store((row,))
    webhook = _Webhook()
    await _dispatcher(store, _Notifier(), webhook).dispatch_batch(limit=10, now=NOW)
    assert store.delivered == [row]
    assert webhook.posts == []


@pytest.mark.asyncio
async def test_escalation_row_without_a_notifier_is_retried() -> None:
    row = _claim("team_owner", uuid4(), uuid4())
    store = _Store((row,))
    await _dispatcher(store, None, None).dispatch_batch(limit=10, now=NOW)
    assert store.failed == [(row, "RuntimeError")]


# ---------------------------------------------------------------------------
# SSRF-safe webhook adapter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/hook?token=s3cret",
        "http://169.254.169.254/latest/meta-data?token=s3cret",
        "http://10.0.0.5/hook?token=s3cret",
        "http://[::1]:8080/hook?token=s3cret",
        "http://localhost:8080/hook?token=s3cret",
    ],
)
async def test_webhook_refuses_private_loopback_link_local_and_metadata_targets(url) -> None:
    with pytest.raises(RuntimeError) as raised:
        await SsrfSafeEscalationWebhook().post(url, {"x": 1}, idempotency_key="k")
    assert "s3cret" not in str(raised.value)
    assert raised.value.__cause__ is None


def _mock_factory(handler, seen: dict):
    def factory(*, timeout, outbound_policy, follow_redirects):
        seen.update(
            timeout=timeout, outbound_policy=outbound_policy, follow_redirects=follow_redirects
        )
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            timeout=timeout,
            follow_redirects=follow_redirects,
        )

    return factory


@pytest.mark.asyncio
async def test_webhook_never_follows_a_redirect_into_a_refused_target() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})

    seen: dict = {}
    webhook = SsrfSafeEscalationWebhook(client_factory=_mock_factory(handler, seen))
    with pytest.raises(RuntimeError, match="HTTP 302"):
        await webhook.post(WEBHOOK, {"x": 1}, idempotency_key="key-1")
    assert len(requests) == 1
    assert seen["follow_redirects"] is False
    assert seen["timeout"] == httpx.Timeout(ESCALATION_WEBHOOK_OPERATION_SECONDS)


@pytest.mark.asyncio
async def test_webhook_posts_json_with_the_idempotency_key() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(204)

    webhook = SsrfSafeEscalationWebhook(client_factory=_mock_factory(handler, {}))
    await webhook.post(WEBHOOK, {"approval_id": "a"}, idempotency_key="key-1")
    (request,) = requests
    assert request.method == "POST"
    assert request.headers["Idempotency-Key"] == "key-1"
    assert request.headers["Content-Type"] == "application/json"
    assert request.content == b'{"approval_id": "a"}'


@pytest.mark.asyncio
async def test_webhook_transport_errors_never_echo_the_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout(f"timed out connecting to {request.url}")

    webhook = SsrfSafeEscalationWebhook(client_factory=_mock_factory(handler, {}))
    with pytest.raises(RuntimeError) as raised:
        await webhook.post(WEBHOOK, {}, idempotency_key="k")
    assert str(raised.value) == "approval escalation webhook failed: ConnectTimeout"


# ---------------------------------------------------------------------------
# Bounded delivery: a slow receiver never stalls the pass or outlives the claim
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_whose_receiver_stalls_fails_within_the_total_budget() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)  # never answers in time (slow-drip headers)
        return httpx.Response(200)  # pragma: no cover

    webhook = SsrfSafeEscalationWebhook(
        client_factory=_mock_factory(handler, {}), total_seconds=0.2, operation_seconds=0.2
    )
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="TimeoutError"):
        await webhook.post(WEBHOOK, {}, idempotency_key="k")
    assert time.monotonic() - started < 1.0


@pytest.mark.asyncio
async def test_webhook_never_reads_an_endless_response_body() -> None:
    read = {"chunks": 0}

    async def endless():
        while True:
            read["chunks"] += 1
            yield b"x" * 65536
            await asyncio.sleep(0)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=endless())

    webhook = SsrfSafeEscalationWebhook(
        client_factory=_mock_factory(handler, {}), total_seconds=0.5, operation_seconds=0.5
    )
    started = time.monotonic()
    await webhook.post(WEBHOOK, {}, idempotency_key="k")
    # Status only: the stream is closed without draining it.
    assert time.monotonic() - started < 0.5
    assert read["chunks"] <= 1


class _StallingWebhook:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def post(self, url: str, payload: dict, *, idempotency_key: str) -> None:
        self.calls.append(payload["approval_id"])
        if len(self.calls) == 1:
            await asyncio.sleep(30)


@pytest.mark.asyncio
async def test_a_stalled_webhook_fails_in_budget_and_later_rows_still_go_out() -> None:
    first, second = (_claim("webhook", uuid4(), uuid4()) for _ in range(2))
    store = _Store((first, second))
    webhook = _StallingWebhook()
    dispatcher = OutboxDispatcher(
        store=store,
        publisher=_Publisher(),
        escalation_notifier=_Notifier(),
        escalation_webhook=webhook,
        escalation_webhook_timeout=timedelta(seconds=0.2),
    )

    started = time.monotonic()
    stats = await dispatcher.dispatch_batch(limit=10, now=NOW)

    # The stalled row is failed for the outbox retry after ~0.2 s; the next row
    # was not delayed beyond that budget and was delivered.
    assert time.monotonic() - started < 1.0
    assert store.failed == [(first, "RuntimeError")]
    assert store.delivered == [second]
    assert (stats.published, stats.failed) == (1, 1)


def test_webhook_timeout_must_fit_inside_the_claim_ttl() -> None:
    with pytest.raises(ValueError, match="claim TTL"):
        OutboxDispatcher(
            store=_Store(()),
            publisher=_Publisher(),
            escalation_webhook_timeout=timedelta(seconds=26),
            claim_ttl=timedelta(seconds=30),
        )


@pytest.mark.asyncio
async def test_webhook_of_an_approval_no_longer_pending_is_settled_without_a_post() -> None:
    row = _claim("webhook", uuid4(), uuid4())
    store = _Store((row,))
    webhook = _Webhook()
    await _dispatcher(store, _Notifier(pending=False), webhook).dispatch_batch(limit=10, now=NOW)
    assert webhook.posts == []
    assert store.delivered == [row]
