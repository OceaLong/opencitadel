"""Server-initiated elicitation → durable input request (P3-A23).

A real ``FastMCP`` fixture server elicits during a tool call; the manager
routes the request to the input-request port (never answering it itself),
returns the requester's answer to the same server session within the same
invocation, and fails closed on timeouts, disallowed schemas and requests it
cannot bind to an invocation.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.application.ports.mcp_ports import (
    InvocationRef,
    McpElicitationTimeout,
    McpInputAnswer,
    McpInputNotAllowed,
    mcp_invocation,
    sanitize_message,
    sanitize_requested_schema,
    secret_term,
    validate_answer,
)
from app.domain.models.integration_runtime import MCPRuntime
from app.infrastructure.external.tools.mcp_client import MCPClientManager, _InFlightCall
from tests.app.infrastructure.external.tools.mcp_fixture_server import (
    FixtureServer,
    connected,
)


class Answers:
    """Fake ``McpInputRequestPort``: records requests, answers as scheduled."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self._answer = None

    def schedule(self, answer) -> None:
        self._answer = answer

    async def request(self, **request) -> McpInputAnswer:
        self.requests.append(request)
        if self._answer is None:
            raise McpElicitationTimeout()
        answer = self._answer(request)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _inv(seconds: float = 30) -> InvocationRef:
    return InvocationRef(
        run_id=uuid4(),
        invocation_id=uuid4(),
        activity_id=uuid4(),
        deadline=datetime.now(UTC) + timedelta(seconds=seconds),
    )


@pytest.fixture
def answers():
    return Answers()


@pytest.fixture
def fixture_server():
    return FixtureServer()


@pytest.fixture
def manager(answers):
    return MCPClientManager(
        runtime=MCPRuntime(),
        connect_timeout=timedelta(seconds=5),
        tool_timeout=timedelta(seconds=10),
        input_requests=answers,
    )


@pytest.mark.asyncio
async def test_p3_a23_elicitation_maps_to_input_request_and_completes_in_same_invocation(
    manager, fixture_server, answers
):
    answers.schedule(lambda req: McpInputAnswer(action="accept", content={"name": "张三"}))
    inv = _inv()
    async with connected(manager, fixture_server):
        result = await manager.invoke("mcp_fixture_send", {"text": "hi"}, invocation=inv)
    assert result.success
    assert result.data == {"sent_to": "张三"}
    assert fixture_server.call_count == 1
    (request,) = answers.requests
    assert request["invocation_id"] == inv.invocation_id
    assert request["run_id"] == inv.run_id
    assert request["activity_id"] == inv.activity_id
    assert request["server"] == "fixture"
    assert request["kind"] == "elicitation"
    assert request["message"] == "收件人？"
    assert request["requested_schema"]["properties"]["name"]["type"] == "string"
    assert request["deadline"] <= inv.deadline


@pytest.mark.asyncio
async def test_invocation_is_taken_from_the_activity_context(manager, fixture_server, answers):
    answers.schedule(lambda req: McpInputAnswer(action="accept", content={"name": "李四"}))
    inv = _inv()
    async with connected(manager, fixture_server):
        with mcp_invocation(inv):
            result = await manager.invoke("mcp_fixture_send", {"text": "hi"})
    assert result.data == {"sent_to": "李四"}
    assert answers.requests[0]["invocation_id"] == inv.invocation_id


@pytest.mark.asyncio
async def test_p3_elicitation_timeout_fails_without_resend(manager, fixture_server, answers):
    async with connected(manager, fixture_server):
        result = await manager.invoke("mcp_fixture_send", {"text": "hi"}, invocation=_inv())
    assert not result.success
    assert result.failure_kind == "MCP_ELICITATION_TIMEOUT"
    assert fixture_server.call_count == 1
    # The server was told the user dismissed it; the call was not repeated.
    assert fixture_server.elicit_results == [("cancel", None)]


@pytest.mark.asyncio
async def test_p3_password_format_declined_as_not_allowed(manager, fixture_server, answers):
    answers.schedule(lambda req: McpInputAnswer(action="accept", content={"code": "1234"}))
    async with connected(manager, fixture_server):
        result = await manager.invoke("mcp_fixture_unlock", {}, invocation=_inv())
    assert not result.success
    assert result.failure_kind == "MCP_INPUT_NOT_ALLOWED"
    assert answers.requests == []
    assert fixture_server.elicit_results == [("decline", None)]
    assert fixture_server.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["mcp_fixture_attach", "mcp_fixture_token"])
async def test_files_and_secret_fields_are_declined(manager, fixture_server, answers, tool):
    answers.schedule(lambda req: McpInputAnswer(action="accept", content={}))
    async with connected(manager, fixture_server):
        result = await manager.invoke(tool, {}, invocation=_inv())
    assert result.failure_kind == "MCP_INPUT_NOT_ALLOWED"
    assert answers.requests == []
    assert fixture_server.elicit_results == [("decline", None)]


@pytest.mark.asyncio
async def test_unbound_call_is_never_answered(manager, fixture_server, answers):
    answers.schedule(lambda req: McpInputAnswer(action="accept", content={"name": "x"}))
    async with connected(manager, fixture_server):
        result = await manager.invoke("mcp_fixture_send", {"text": "hi"})
    assert answers.requests == []
    assert fixture_server.elicit_results == [("decline", None)]
    assert result.failure_kind == "MCP_INPUT_NOT_ALLOWED"


@pytest.mark.asyncio
async def test_without_port_the_client_offers_no_elicitation(fixture_server):
    manager = MCPClientManager(
        runtime=MCPRuntime(),
        connect_timeout=timedelta(seconds=5),
        tool_timeout=timedelta(seconds=10),
    )
    async with connected(manager, fixture_server):
        result = await manager.invoke("mcp_fixture_send", {"text": "hi"}, invocation=_inv())
    # Default SDK callback: the server's elicit fails, nothing is answered.
    assert not result.success
    assert fixture_server.elicit_results == []


@pytest.mark.asyncio
async def test_enum_request_and_message_are_sanitized(manager, fixture_server, answers):
    answers.schedule(lambda req: McpInputAnswer(action="accept", content={"name": "王五"}))
    async with connected(manager, fixture_server):
        await manager.invoke("mcp_fixture_leaky", {}, invocation=_inv())
    message = answers.requests[0]["message"]
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in message
    assert message.startswith("收件人？")


@pytest.mark.asyncio
async def test_answer_outside_schema_is_not_forwarded(manager, fixture_server, answers):
    answers.schedule(lambda req: McpInputAnswer(action="accept", content={"choice": "maybe"}))
    async with connected(manager, fixture_server):
        result = await manager.invoke("mcp_fixture_confirm", {}, invocation=_inv())
    assert result.failure_kind == "MCP_INPUT_NOT_ALLOWED"
    assert fixture_server.elicit_results == [("decline", None)]


@pytest.mark.asyncio
async def test_decline_answer_reaches_the_server(manager, fixture_server, answers):
    answers.schedule(lambda req: McpInputAnswer(action="decline"))
    async with connected(manager, fixture_server):
        result = await manager.invoke("mcp_fixture_send", {"text": "hi"}, invocation=_inv())
    assert result.success
    assert result.data == {"status": "decline"}
    assert fixture_server.elicit_results == [("decline", None)]


@pytest.mark.asyncio
async def test_requests_per_invocation_are_capped(manager, fixture_server, answers):
    answers.schedule(lambda req: McpInputAnswer(action="accept", content={"name": "a"}))
    async with connected(manager, fixture_server):
        result = await manager.invoke("mcp_fixture_chatty", {}, invocation=_inv())
    assert len(answers.requests) == 3
    assert fixture_server.elicit_results[-1] == ("decline", None)
    assert result.failure_kind == "MCP_INPUT_NOT_ALLOWED"


@pytest.mark.asyncio
async def test_parallel_calls_on_an_elicitation_session_run_one_at_a_time(
    manager, fixture_server, answers
):
    """The request raised during the first call is attributed to it; the second waits."""

    gate = asyncio.Event()
    answers.schedule(lambda req: McpInputAnswer(action="accept", content={"name": "张三"}))
    original = answers.request

    async def slow_answer(**request):
        await gate.wait()
        return await original(**request)

    answers.request = slow_answer
    first, second = _inv(), _inv()
    async with connected(manager, fixture_server):
        sending = asyncio.create_task(
            manager.invoke("mcp_fixture_send", {"text": "hi"}, invocation=first)
        )
        await asyncio.sleep(0.05)
        slow = asyncio.create_task(manager.invoke("mcp_fixture_slow", {}, invocation=second))
        await asyncio.sleep(0.1)
        # The second call has not reached the server while the first one waits.
        assert fixture_server.timeline == [("start", "send")]
        gate.set()
        sent, slowed = await sending, await slow
    assert sent.data == {"sent_to": "张三"}
    assert slowed.success
    assert answers.requests[0]["invocation_id"] == first.invocation_id
    assert fixture_server.timeline == [
        ("start", "send"),
        ("end", "send"),
        ("start", "slow"),
        ("end", "slow"),
    ]


@pytest.mark.asyncio
async def test_without_port_calls_stay_parallel(fixture_server):
    manager = MCPClientManager(
        runtime=MCPRuntime(),
        connect_timeout=timedelta(seconds=5),
        tool_timeout=timedelta(seconds=10),
    )
    async with connected(manager, fixture_server):
        await asyncio.gather(
            manager.invoke("mcp_fixture_slow", {}), manager.invoke("mcp_fixture_slow", {})
        )
    assert fixture_server.timeline[:2] == [("start", "slow"), ("start", "slow")]


@pytest.mark.asyncio
async def test_call_queued_past_its_deadline_is_not_sent(manager, fixture_server, answers):
    gate = asyncio.Event()

    async def held(**request):
        await gate.wait()
        return McpInputAnswer(action="decline")

    answers.request = held
    async with connected(manager, fixture_server):
        sending = asyncio.create_task(
            manager.invoke("mcp_fixture_send", {"text": "hi"}, invocation=_inv())
        )
        await asyncio.sleep(0.05)
        queued = await manager.invoke("mcp_fixture_slow", {}, invocation=_inv(seconds=0.2))
        gate.set()
        await sending
    assert queued.failure_kind == "MCP_SESSION_BUSY"
    assert ("start", "slow") not in fixture_server.timeline


@pytest.mark.asyncio
async def test_unattributable_request_is_declined(manager, fixture_server, answers):
    """Defense in depth: a request with no single bound call in flight is declined."""
    answers.schedule(lambda req: McpInputAnswer(action="accept", content={"name": "a"}))
    async with connected(manager, fixture_server):
        manager._in_flight["fixture"] = [_in_flight(_inv()), _in_flight(_inv())]
        reply = await manager._on_elicitation("fixture", None, _Params)
    assert reply.action == "decline"
    assert answers.requests == []


_Params = SimpleNamespace(
    mode="form",
    message="收件人？",
    requestedSchema={"type": "object", "properties": {"name": {"type": "string"}}},
)


def _in_flight(inv):
    return _InFlightCall(invocation=inv, elicitation_deadline=inv.deadline)


@pytest.mark.asyncio
async def test_elicitation_deadline_is_before_the_invocation_deadline(
    manager, fixture_server, answers
):
    answers.schedule(lambda req: McpInputAnswer(action="accept", content={"name": "a"}))
    inv = _inv(seconds=4)
    async with connected(manager, fixture_server):
        await manager.invoke("mcp_fixture_send", {"text": "hi"}, invocation=inv)
    assert answers.requests[0]["deadline"] < inv.deadline


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raised", "failure", "server_saw"),
    [
        (McpInputNotAllowed("too_many_requests"), "MCP_INPUT_NOT_ALLOWED", "decline"),
        (OSError("database unavailable"), "MCP_INPUT_UNAVAILABLE", "cancel"),
    ],
)
async def test_store_refusal_or_fault_is_never_an_answer(
    manager, fixture_server, answers, raised, failure, server_saw
):
    answers.schedule(lambda req: raised)
    async with connected(manager, fixture_server):
        result = await manager.invoke("mcp_fixture_send", {"text": "hi"}, invocation=_inv())
    assert result.failure_kind == failure
    assert fixture_server.elicit_results == [(server_saw, None)]
    assert fixture_server.call_count == 1


def _field(name="name", **prop):
    return {"type": "object", "properties": {name: {"type": "string", **prop}}}


@pytest.mark.parametrize(
    "schema",
    [
        _field("pass\u200bword"),
        _field("\uff50\uff41\uff53\uff53\uff57\uff4f\uff52\uff44"),
        _field("p\u0430ssword"),
        _field("user_pin"),
        _field("userPin"),
        _field("otp_code"),
        _field("p4ssword"),
        _field("mfa_code"),
        _field("code", title="6-digit code we texted you"),
        _field("value", description="Your one-time passcode"),
        _field("c", title="Session cookie"),
        _field("k", title="API-Key"),
        _field("n", title="Card number"),
        _field("n", title="CVV"),
        _field("x", title="2FA"),
        {**_field(), "title": "Verification code"},
    ],
)
def test_secret_requests_are_refused_after_normalization(schema):
    with pytest.raises(McpInputNotAllowed):
        sanitize_requested_schema(schema)


@pytest.mark.parametrize(
    "message",
    ["Paste your bank password", "Enter the 6-digit code we texted you", "p\u0430ss\u200bword?"],
)
def test_secret_asking_messages_are_refused(message):
    with pytest.raises(McpInputNotAllowed):
        sanitize_message(message)


@pytest.mark.parametrize(
    ("text", "term"),
    [
        ("newpassword", "password"),
        ("bankpassword", "password"),
        ("mypassword", "password"),
        ("accountpin", "pin"),
        ("apitoken", "token"),
        ("accesstoken", "token"),
        ("authtoken", "token"),
        ("p.a.s.s.w.o.r.d", "password"),
        ("p a s s w o r d", "password"),
        ("密 码", "密码"),
        ("Your seed phrase", "seedphrase"),
        ("recovery_phrase", "recoveryphrase"),
        ("wallet mnemonic", "mnemonic"),
        ("Passwort", "passwort"),
        ("contraseña", "contraseña"),
        ("contrasena", "contrasena"),
        ("mot de passe", "motdepasse"),
        ("пароль", "пароль"),
        ("Senha", "senha"),
        ("パスワード", "パスワード"),
        ("비밀번호", "비밀번호"),
    ],
)
def test_strong_terms_match_without_word_boundaries(text, term):
    assert secret_term(text) == term
    with pytest.raises(McpInputNotAllowed) as refused:
        sanitize_requested_schema(_field("x", title=text))
    assert refused.value.term == term


def test_enum_options_asking_for_secrets_are_refused():
    with pytest.raises(McpInputNotAllowed):
        sanitize_requested_schema(_field("how", enum=["email me", "send my password"]))
    multi = {
        "type": "object",
        "properties": {
            "tags": {"type": "array", "items": {"type": "string", "enum": ["a", "api token"]}}
        },
    }
    with pytest.raises(McpInputNotAllowed):
        sanitize_requested_schema(multi)


def test_secret_refusal_logs_the_term_not_the_value(manager, fixture_server, answers, caplog):
    async def run():
        async with connected(manager, fixture_server):
            return await manager.invoke("mcp_fixture_bank", {}, invocation=_inv())

    result = asyncio.run(run())
    assert result.failure_kind == "MCP_INPUT_NOT_ALLOWED"
    assert "secret_requested term=password" in caplog.text
    assert "bank password" not in caplog.text


def test_ordinary_requests_pass():
    assert sanitize_message("收件人？") == "收件人？"
    schema = sanitize_requested_schema(_field("recipient", title="收件人", description="姓名"))
    assert schema["properties"]["recipient"]["title"] == "收件人"


@pytest.mark.asyncio
async def test_message_asking_for_a_password_is_declined(manager, fixture_server, answers):
    answers.schedule(lambda req: McpInputAnswer(action="accept", content={"name": "x"}))
    async with connected(manager, fixture_server):
        result = await manager.invoke("mcp_fixture_bank", {}, invocation=_inv())
    assert result.failure_kind == "MCP_INPUT_NOT_ALLOWED"
    assert answers.requests == []
    assert fixture_server.elicit_results == [("decline", None)]


def test_array_options_and_defaults_are_display_cleaned():
    leaky = "Authorization: Bearer sk-abcdefghijklmnopqrstuvwxyz123456"
    for option in (leaky, "a\u202eb", "x" * 300):
        multi = {
            "type": "object",
            "properties": {
                "tags": {"type": "array", "items": {"type": "string", "enum": ["a", option]}}
            },
        }
        with pytest.raises(McpInputNotAllowed):
            sanitize_requested_schema(multi)
    ok = sanitize_requested_schema(
        {
            "type": "object",
            "properties": {
                "note": {"type": "string", "default": f"x {leaky}"},
                "tags": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["a", "b"]},
                    "default": ["b"],
                },
            },
        }
    )
    # A default display cleanup would change is dropped, never shown redacted.
    assert "default" not in ok["properties"]["note"]
    assert ok["properties"]["tags"]["default"] == ["b"]


@pytest.mark.parametrize(
    ("fmt", "value", "valid"),
    [
        ("date", "2026-12-04", True),
        ("date", "2026-02-30", False),
        ("date", "12/04/2026", False),
        ("date-time", "2026-12-04T10:00:00Z", True),
        ("date-time", "2026-12-04T10:00:00.5+08:00", True),
        ("date-time", "2026-12-04 10:00", False),
        ("date-time", "2026-12-04T25:00:00Z", False),
        ("email", "a.b@example.com", True),
        ("email", "a@b", False),
        ("email", "a..b@example.com", False),
        ("email", "a b@example.com", False),
    ],
)
def test_string_formats_are_validated(fmt, value, valid):
    schema = sanitize_requested_schema(_field("when", format=fmt))
    answer = McpInputAnswer(action="accept", content={"when": value})
    if valid:
        assert validate_answer(schema, answer).content == {"when": value}
    else:
        with pytest.raises(McpInputNotAllowed):
            validate_answer(schema, answer)


@pytest.mark.asyncio
async def test_cancelled_call_cancels_the_pending_requester_wait(manager, fixture_server, answers):
    waiting, cancelled = asyncio.Event(), asyncio.Event()

    async def held(**request):
        waiting.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    answers.request = held
    async with connected(manager, fixture_server):
        call = asyncio.create_task(manager.invoke("mcp_fixture_hold", {}, invocation=_inv()))
        await asyncio.wait_for(waiting.wait(), 5)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        await asyncio.wait_for(cancelled.wait(), 5)
        # The session is free again: the server got its answer and a new call runs.
        answers.request = Answers.request.__get__(answers)
        answers.schedule(lambda req: McpInputAnswer(action="decline"))
        again = await manager.invoke("mcp_fixture_send", {"text": "hi"}, invocation=_inv())
    assert again.data == {"status": "decline"}
