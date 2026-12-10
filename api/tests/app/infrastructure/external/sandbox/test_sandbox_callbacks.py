"""Both drivers speak the sandbox ``/api/callbacks`` protocol (code_execute, P3-09)."""

from __future__ import annotations

import json

import httpx
import pytest

from app.infrastructure.external.sandbox.callbacks import CALLBACK_HTTP_TIMEOUT_S
from tests.app.infrastructure.external.sandbox.test_sandbox_dataplane_urls import (  # noqa: F401
    sandbox,
)

SESSION = {"execution_id": "e" * 32, "callback_token": "t" * 43}


def _transport(seen: list, responses: dict):
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        status, body = responses[(request.method, request.url.path)]
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handle)


def _use(driver, seen, responses):
    driver.client = httpx.AsyncClient(
        transport=_transport(seen, responses), headers={"Authorization": "Bearer tok-123"}
    )


@pytest.mark.asyncio
async def test_p3_callback_session_round_trip(sandbox) -> None:  # noqa: F811
    seen: list[httpx.Request] = []
    request = {"id": "000000", "ordinal": 0, "name": "kb_search", "arguments": {}, "created_at": ""}
    _use(
        sandbox,
        seen,
        {
            ("POST", "/api/callbacks/sessions"): (200, {"code": 200, "msg": "ok", "data": {}}),
            ("GET", "/api/callbacks/pending"): (200, {"code": 200, "msg": "", "data": [request]}),
            ("POST", "/api/callbacks/000000/result"): (200, {"code": 200, "msg": "", "data": {}}),
            ("DELETE", "/api/callbacks"): (200, {"code": 200, "msg": "", "data": {}}),
        },
    )

    opened = await sandbox.open_callbacks(
        **SESSION, allowed_callbacks=["kb_search"], max_calls=51, max_in_flight=4, ttl_s=300
    )
    polled = await sandbox.poll_callbacks(5, **SESSION)
    posted = await sandbox.put_callback_result("000000", {"success": True}, **SESSION)
    cleared = await sandbox.clear_callbacks(**SESSION)

    assert opened.success
    assert posted.success
    assert cleared.success
    assert polled.data == [request]
    assert all(str(r.url).startswith("http://172.18.0.5:8080/api/callbacks") for r in seen)
    assert json.loads(seen[0].content) == {
        **SESSION,
        "allowed_callbacks": ["kb_search"],
        "max_calls": 51,
        "max_in_flight": 4,
        "ttl_s": 300,
    }
    # The callback token travels in headers only, never in the session-open URL.
    for sent in seen[1:]:
        assert sent.headers["X-OpenCitadel-Execution-Id"] == SESSION["execution_id"]
        assert sent.headers["X-OpenCitadel-Callback-Token"] == SESSION["callback_token"]
        assert sent.headers["Authorization"] == "Bearer tok-123"
    assert seen[1].url.params["wait_s"] == "5"
    assert seen[1].url.params["redeliver"] == "false"
    assert json.loads(seen[2].content) == {"result": {"success": True}}
    # Long-poll requests outlive the sandbox's 25 s wait.
    assert CALLBACK_HTTP_TIMEOUT_S > 25
    assert seen[1].extensions["timeout"]["read"] == CALLBACK_HTTP_TIMEOUT_S


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "error_code"),
    [
        (503, "CALLBACK_SESSION_SLOTS_EXHAUSTED"),
        (409, "CALLBACK_SESSION_CONFLICT"),
        (403, "CALLBACK_SESSION_NOT_AUTHORIZED"),
    ],
)
async def test_p3_typed_session_errors_become_failed_results(
    sandbox,  # noqa: F811
    status,
    error_code,
) -> None:
    seen: list[httpx.Request] = []
    body = {"code": status, "msg": "refused", "data": {"error_code": error_code}}
    _use(sandbox, seen, {("POST", "/api/callbacks/sessions"): (status, body)})

    opened = await sandbox.open_callbacks(
        **SESSION, allowed_callbacks=[], max_calls=1, max_in_flight=1, ttl_s=60
    )

    assert opened.success is False
    assert opened.data == {"error_code": error_code}


@pytest.mark.asyncio
async def test_p3_transport_failure_is_a_typed_result(sandbox) -> None:  # noqa: F811
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    sandbox.client = httpx.AsyncClient(transport=httpx.MockTransport(broken))
    polled = await sandbox.poll_callbacks(5, **SESSION)
    assert polled.success is False
    assert polled.data == {"error_code": "CALLBACK_TRANSPORT_FAILED"}


@pytest.mark.asyncio
async def test_p3_callback_id_cannot_escape_the_result_path(sandbox) -> None:  # noqa: F811
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(404, json={"code": 404, "msg": "", "data": None})

    sandbox.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    await sandbox.put_callback_result("../sessions", {}, **SESSION)
    assert seen[0].url.raw_path == b"/api/callbacks/..%2Fsessions/result"
