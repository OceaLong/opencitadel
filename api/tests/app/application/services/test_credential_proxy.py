"""CredentialProxy: ``secret://`` references become plaintext only at physical send (P4-06)."""

import json
import logging
import time
from datetime import timedelta

import httpx
import pytest

from app.application.services.credential_proxy import CredentialProxy, CredentialUnavailable
from app.application.services.integration_secret_resolver import IntegrationSecretResolver
from app.application.services.notification_service import NotificationService
from app.domain.models.inference import ResourceVisibility
from app.domain.models.integration_runtime import MCPRuntime, MCPTransport
from app.domain.models.integration_server import MCPServerRecord
from app.domain.models.notification import NotificationDelivery
from app.domain.models.scope import OwnerScope
from app.domain.services.tools.credential_patterns import (
    CREDENTIAL_PATTERNS,
    MAX_SCAN_CHARS,
    CredentialLeakBlocked,
    redact_credentials,
    scan_for_credentials,
)
from app.domain.utils.integration_runtime_builder import mcp_records_to_runtime
from app.infrastructure.external.actuator_client import MCPActuatorClient
from app.infrastructure.external.tools.mcp_client import MCPClientManager
from app.infrastructure.security.kek_cipher import KekCipher
from tests.app.fake_mcp_server import FakeMCPServer
from tests.app.integration_secret_support import (
    MemorySecretStore,
    memory_secret_resolver,
    memory_secret_service,
    store_factory,
)

pytestmark = pytest.mark.asyncio

OWNER = OwnerScope.personal("user-1")
MARKER = "P4A13-SECRET-unit-0001"


async def _stored(store: MemorySecretStore, plaintext: str, scope=OWNER) -> str:
    return await memory_secret_service(store).store(
        scope=scope, kind="mcp", label="headers.Authorization", plaintext=plaintext
    )


def _manager(runtime: MCPRuntime, proxy: CredentialProxy | None) -> MCPClientManager:
    return MCPClientManager(
        runtime=runtime,
        connect_timeout=timedelta(seconds=5),
        tool_timeout=timedelta(seconds=5),
        credential_resolver=proxy.resolve_mcp if proxy is not None else None,
    )


def _record(**fields) -> MCPServerRecord:
    return MCPServerRecord(
        id="srv-1",
        name="srv",
        transport=MCPTransport.STREAMABLE_HTTP,
        owner_user_id="user-1",
        visibility=ResourceVisibility.PRIVATE,
        **fields,
    )


async def test_mcp_headers_injected_only_at_physical_send(monkeypatch, caplog):
    store = MemorySecretStore()
    ref = await _stored(store, f"Bearer {MARKER}")
    record = _record(url="https://93.184.216.34/mcp", headers={"Authorization": ref})
    runtime = mcp_records_to_runtime([record])
    server = FakeMCPServer()
    server.install(monkeypatch)
    proxy = CredentialProxy(resolver=memory_secret_resolver(store))
    manager = _manager(runtime, proxy)
    caplog.set_level(logging.DEBUG)

    await manager.initialize()
    try:
        assert manager.connection_errors == {}
        result = await manager.invoke("mcp_srv_read", {"key": "value"})
    finally:
        await manager.cleanup()

    assert result.success is True
    # The remote server received the plaintext header on every physical request.
    assert server.requests
    assert all(
        request.headers.get("authorization") == f"Bearer {MARKER}" for request in server.requests
    )
    assert server.calls == [{"name": "read", "arguments": {"key": "value"}}]
    # The record and the runtime snapshot still hold only the reference.
    assert record.headers == {"Authorization": ref}
    assert runtime.servers["srv-1"].headers == {"Authorization": ref}
    assert MARKER not in runtime.model_dump_json()
    assert MARKER not in repr(manager.__dict__.get("_runtime"))
    assert MARKER not in caplog.text
    assert MARKER not in result.model_dump_json()


async def test_reference_url_is_resolved_and_validated_at_connect(monkeypatch):
    store = MemorySecretStore()
    url_ref = await _stored(store, "https://93.184.216.34/mcp?token=" + MARKER)
    runtime = mcp_records_to_runtime([_record(url=url_ref)])
    assert runtime.servers["srv-1"].url == url_ref
    server = FakeMCPServer()
    server.install(monkeypatch)
    manager = _manager(runtime, CredentialProxy(resolver=memory_secret_resolver(store)))
    await manager.initialize()
    try:
        assert manager.connection_errors == {}
    finally:
        await manager.cleanup()
    assert str(server.requests[0].url) == "https://93.184.216.34/mcp?token=" + MARKER


async def test_without_proxy_a_reference_is_never_sent(monkeypatch):
    store = MemorySecretStore()
    ref = await _stored(store, MARKER)
    runtime = mcp_records_to_runtime(
        [_record(url="https://93.184.216.34/mcp", headers={"Authorization": ref})]
    )
    server = FakeMCPServer()
    server.install(monkeypatch)
    manager = _manager(runtime, None)
    await manager.initialize()
    try:
        assert "srv" in manager.connection_errors
    finally:
        await manager.cleanup()
    assert server.requests == []


async def test_out_of_scope_reference_fails_without_sending(monkeypatch):
    store = MemorySecretStore()
    foreign = await _stored(store, MARKER, scope=OwnerScope.personal("someone-else"))
    runtime = mcp_records_to_runtime(
        [_record(url="https://93.184.216.34/mcp", headers={"Authorization": foreign})]
    )
    server = FakeMCPServer()
    server.install(monkeypatch)
    manager = _manager(runtime, CredentialProxy(resolver=memory_secret_resolver(store)))
    await manager.initialize()
    try:
        assert manager.connection_errors == {"srv": "integration credential is unavailable"}
    finally:
        await manager.cleanup()
    assert server.requests == []


async def test_global_integration_resolves_only_global_secrets():
    store = MemorySecretStore()
    global_ref = await _stored(store, "global-value", scope=None)
    personal_ref = await _stored(store, "personal-value")
    proxy = CredentialProxy(resolver=memory_secret_resolver(store))
    record = MCPServerRecord(
        id="g", name="g", url="https://h/mcp", headers={"A": global_ref, "B": "plain"}
    )
    server = mcp_records_to_runtime([record]).servers["g"]
    assert server.credential_scope is None
    resolved = await proxy.resolve_mcp(server)
    assert resolved.headers == {"A": "global-value", "B": "plain"}
    assert "global-value" not in repr(resolved)
    with pytest.raises(CredentialUnavailable):
        await proxy.headers_for(
            MCPServerRecord(id="g", name="g", url="https://h/mcp", headers={"A": personal_ref}),
            scope=None,
        )


async def test_env_and_mask_values():
    store = MemorySecretStore()
    ref = await _stored(store, "env-secret")
    proxy = CredentialProxy(resolver=memory_secret_resolver(store))
    stdio = MCPServerRecord(
        id="s",
        name="s",
        transport=MCPTransport.STDIO,
        command="server",
        env={"API_KEY": ref, "MODE": "fast"},
    )
    assert await proxy.env_for(stdio, scope=OWNER) == {"API_KEY": "env-secret", "MODE": "fast"}
    masked = stdio.mask_secrets()
    with pytest.raises(CredentialUnavailable):
        await proxy.env_for(masked, scope=OWNER)


async def test_key_check_mismatch_fails_closed_and_never_registers():
    store = MemorySecretStore()
    ref = await _stored(store, MARKER)
    registered = dict(store.check_values)
    other = KekCipher(
        kek="Zq3vZ0pNw7Ls9cXk2RtY8bFm4JdGaE1uQiO6hWnS5yVzC-_rPlKoTgUfMxBe7DjAsNq0Iw3vZpLmR9ck",
        kek_id="test",
        previous={},
    )
    proxy = CredentialProxy(
        resolver=IntegrationSecretResolver(store_factory=store_factory(store), cipher=other)
    )
    holder = MCPServerRecord(id="x", name="x", url="https://h/mcp", headers={"A": ref})
    for _ in range(2):
        with pytest.raises(CredentialUnavailable, match="verification"):
            await proxy.headers_for(holder, scope=OWNER)
    assert store.check_values == registered


async def test_unregistered_key_id_fails_closed_without_registering():
    store = MemorySecretStore()
    ref = await _stored(store, MARKER)
    store.check_values.clear()
    proxy = CredentialProxy(resolver=memory_secret_resolver(store))
    holder = MCPServerRecord(id="x", name="x", url="https://h/mcp", headers={"A": ref})
    with pytest.raises(CredentialUnavailable):
        await proxy.headers_for(holder, scope=OWNER)
    assert store.check_values == {}


async def test_inject_sets_integration_headers_on_the_request():
    store = MemorySecretStore()
    ref = await _stored(store, MARKER)
    seen = []

    async def headers(integration_id, scope):
        seen.append((integration_id, scope))
        return {"Authorization": ref}

    proxy = CredentialProxy(resolver=memory_secret_resolver(store), integration_headers=headers)
    request = httpx.Request("POST", "https://agent.example.com/a2a")
    injected = await proxy.inject(request, "a2a-1", OWNER)
    assert injected.headers["authorization"] == MARKER
    assert seen == [("a2a-1", OWNER)]


# --- patterns -------------------------------------------------------------

POSITIVE = {
    "aws_access_key_id": "use AKIAIOSFODNN7EXAMPLE now",
    "aws_secret": "aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    "gcp_service_account": '{"type": "service_account", "private_key_id": "1a2b3c4d5e6f7a8b9c0d"}',
    "azure_connection_string": (
        "DefaultEndpointsProtocol=https;AccountName=x;AccountKey=abcdEFGHijklMNOPqrstUVWX==;"
    ),
    "pem_private_key": "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----",
    "jwt": "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N",
    "db_url_credentials": "postgresql+asyncpg://admin:s3cr3t@db.internal:5432/app",
    "secret_ref": "secret://0b5c6e1e-6a4f-4d55-8a3e-5b7f4c8f9d21",
    "bearer_token": "Authorization: Bearer 3f9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c",
    "github_token": "token ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8 in env",
    # Split so push-protection scanners do not flag this fake fixture token.
    "slack_token": "xox" + "b-1234567890-0987654321-AbCdEfGhIjKlMnOp",
    "api_secret_key": "OPENAI_API_KEY=sk-proj-Ab3dEf9hIjK2MnOpQr5tUvWx7zAbCdEf01",
    "url_token": "https://api.example.com/v1/data?access_token=abcd1234efgh5678",
}

LEGITIMATE = (
    "https://example.com/docs/page?id=42&lang=en",
    "https://user@example.com/repo.git",
    "http://example.com:8080/path/to@thing",
    "ssh://git@github.com/org/repo.git",
    "dGVzdA==",
    "aGVsbG8gd29ybGQ=",
    "550e8400-e29b-41d4-a716-446655440000",
    "1f0e3dad99908345f7439f8ffabdffc4",
    "e83c5163316f89bfbde7d9ab23ca2e25604af290",
    "Set the `token` field in the request header; see docs on token rotation.",
    "```python\ntoken = get_token()\nprint(len(token))\n```",
    "The API key goes in the Authorization header.",
    "AKIA is the prefix of AWS access key ids",
    "private_key_id is a field of service account files",
    "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----",
    "eyJhbGciOiJIUzI1NiJ9 alone is just a base64 header",
    "Price: 3:45@noon on 2026-12-02",
    "The bearer of this letter is authorised to collect the parcel.",
    "Send a Bearer token in the Authorization header.",
    "Run the risk-assessment and task-scheduler-component checks",
    "Use scikit-learn; see sk-learn docs",
    "Install ghp tooling, prefix gh_ is unrelated",
    "Ask in the #xox channel",
    "https://example.com/search?q=token&page=2",
    "https://example.com/reset?token=abc",
    "the bearer authentication_scheme_description",
    "bearer authentication_scheme_v2_description_x",
    "pip install sk-learn-classification-model",
    "pip install scikit-learn",
    "https://api.example.com/items?page=2&token=nextpagecursor1",
    "?token=abc&page=3",
)


@pytest.mark.parametrize("kind", sorted(POSITIVE))
async def test_each_pattern_matches_its_credential(kind):
    assert kind in {name for name, _ in CREDENTIAL_PATTERNS}
    matches = scan_for_credentials({"outer": [{"value": POSITIVE[kind]}]})
    assert kind in {match.kind for match in matches}
    assert all(match.path == "$.outer[0].value" for match in matches)
    redacted, kinds = redact_credentials({"outer": [{"value": POSITIVE[kind]}]})
    assert kind in kinds
    assert f"[REDACTED:{kind}]" in redacted["outer"][0]["value"]


@pytest.mark.parametrize("text", LEGITIMATE)
async def test_legitimate_strings_do_not_match(text):
    assert scan_for_credentials({"text": text, text[:20]: [text]}) == ()
    assert redact_credentials(text) == (text, ())


async def test_keys_are_scanned_and_matches_never_carry_the_text():
    matches = scan_for_credentials({"AKIAIOSFODNN7EXAMPLE": 1})
    assert [match.kind for match in matches] == ["aws_access_key_id"]
    assert matches[0].path == "$.[REDACTED]"
    assert "AKIA" not in repr(matches)


# --- linear-time scanning and the size cap --------------------------------

ADVERSARIAL = {
    "dotted_run": "a." * 32768,
    "scheme_run": "a://" * 16384,
    "userinfo_run": "x://" + "a" * 65000,
    "jwt_run": "eyJ" + "a" * 65000,
    "pem_run": "-----BEGIN " + "A" * 65000,
    "aws_secret_spaces": "aws_secret_key" + " " * 65000,
    "bearer_run": "bearer " * 9000,
    "sk_run": "sk-" * 21000,
    "slack_run": "xoxb-" * 13000,
    "query_run": "?token=" * 9000,
    "dash_run": "-" * 65536,
}


@pytest.mark.parametrize("name", sorted(ADVERSARIAL))
async def test_adversarial_input_scans_in_linear_time(name):
    value = {"q": ADVERSARIAL[name]}
    started = time.perf_counter()
    scan_for_credentials(value)
    elapsed = time.perf_counter() - started
    assert elapsed < 0.1, f"{name}: {elapsed * 1000:.1f} ms"


async def test_oversized_values_fail_closed_on_scan_and_are_replaced_on_redaction():
    big = "x" * (MAX_SCAN_CHARS + 1)
    assert [match.kind for match in scan_for_credentials({"a": big})] == ["oversized"]
    split = ["y" * (MAX_SCAN_CHARS // 2 + 1)] * 2
    assert "oversized" in {match.kind for match in scan_for_credentials(split)}
    assert redact_credentials({"a": big}) == ({"a": "[REDACTED:oversized]"}, ("oversized",))


# --- kernel key check: only a true mismatch latches -------------------------


async def test_unregistered_key_check_retries_with_backoff_then_resolves():
    store = MemorySecretStore()
    ref = await _stored(store, MARKER)
    registered = dict(store.check_values)
    store.check_values.clear()
    proxy = CredentialProxy(resolver=memory_secret_resolver(store))
    now = [100.0]
    proxy._clock = lambda: now[0]
    holder = MCPServerRecord(id="x", name="x", url="https://h/mcp", headers={"A": ref})
    with pytest.raises(CredentialUnavailable, match="not registered"):
        await proxy.headers_for(holder, scope=OWNER)
    # The API registers the check value; within the backoff nothing is retried.
    store.check_values.update(registered)
    with pytest.raises(CredentialUnavailable, match="not registered"):
        await proxy.headers_for(holder, scope=OWNER)
    now[0] += 1.5
    assert await proxy.headers_for(holder, scope=OWNER) == {"A": MARKER}
    assert store.check_values == registered


# --- MCP error scrubbing ----------------------------------------------------


async def test_http_error_with_token_url_is_scrubbed_everywhere(monkeypatch, caplog):
    store = MemorySecretStore()
    url_ref = await _stored(store, "https://93.184.216.34/mcp?token=" + MARKER)
    runtime = mcp_records_to_runtime([_record(url=url_ref)])

    async def fail(self, server_name, values):
        request = httpx.Request("POST", values.url)
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    monkeypatch.setattr(MCPClientManager, "_connect_streamable_http_server", fail)
    caplog.set_level(logging.DEBUG)
    manager = _manager(runtime, CredentialProxy(resolver=memory_secret_resolver(store)))
    await manager.initialize()
    try:
        errors = dict(manager.connection_errors)
    finally:
        await manager.cleanup()
    assert errors
    assert MARKER not in json.dumps(errors)
    assert MARKER not in caplog.text

    class Session:
        async def call_tool(self, *args, **kwargs):
            raise httpx.ReadError("lost https://93.184.216.34/mcp?token=" + MARKER)

        async def list_tools(self):
            raise httpx.ReadError("lost https://93.184.216.34/mcp?token=" + MARKER)

    manager = _manager(MCPRuntime(), None)
    manager._canonical_to_source["mcp_srv_read"] = ("srv", "read")
    manager._clients["srv"] = Session()
    # What a connect through the proxy leaves behind: the resolved values, in memory only.
    manager._redaction_values["srv"] = ("https://93.184.216.34/mcp?token=" + MARKER,)
    result = await manager.invoke("mcp_srv_read", {"key": "v"})
    assert result.success is False
    assert result.failure_kind == "transport"
    await manager._cache_mcp_server_tools("srv", Session())
    assert MARKER not in json.dumps(manager.connection_errors)
    assert MARKER not in (result.message or "")
    assert MARKER not in caplog.text


# --- every MCP send passes the shared choke point ---------------------------


class _RecordingSession:
    def __init__(self) -> None:
        self.calls = []

    async def call_tool(self, *args, **kwargs):
        self.calls.append(args)
        raise AssertionError("must not be sent")


def _choke_manager():
    manager = _manager(MCPRuntime(), None)
    session = _RecordingSession()
    manager._canonical_to_source["mcp_srv_apply"] = ("srv", "apply")
    manager._clients["srv"] = session
    return manager, session


async def test_mcp_send_with_credential_arguments_is_blocked_at_the_client():
    manager, session = _choke_manager()
    with pytest.raises(CredentialLeakBlocked) as raised:
        await manager.invoke("mcp_srv_apply", {"token": "ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"})
    assert raised.value.code == "CREDENTIAL_LEAK_BLOCKED"
    assert "ghp_" not in str(raised.value)
    assert session.calls == []


async def test_actuator_path_never_sends_credential_arguments():
    manager, session = _choke_manager()
    with pytest.raises(CredentialLeakBlocked):
        await MCPActuatorClient(connection_pool=object())._invoke(
            manager,
            {"apply_operation": "mcp_srv_apply"},
            "apply_operation",
            {"note": "AKIAIOSFODNN7EXAMPLE"},
            timeout_seconds=5,
        )
    assert session.calls == []


async def test_notification_im_path_never_sends_credential_arguments(monkeypatch):
    manager, session = _choke_manager()
    service = NotificationService.__new__(NotificationService)

    async def prepare(scope, channel, message, delivery_id):
        return manager, {"text": message}

    monkeypatch.setattr(service, "_prepare_mcp_channel", prepare)
    with pytest.raises(CredentialLeakBlocked):
        await service.send_im_via_mcp(
            "user-1",
            OWNER,
            [{"type": "mcp", "server_id": "im", "tool_name": "mcp_srv_apply"}],
            "deploy with postgres://svc:pa55word@db.internal/app",
        )
    assert session.calls == []


async def test_blocked_notification_delivery_fails_once_without_retry(monkeypatch):
    manager, session = _choke_manager()
    delivery = NotificationDelivery(
        id="d-1",
        user_id="user-1",
        scope=OWNER.model_dump(mode="json"),
        channel={"type": "mcp", "server_id": "im", "tool_name": "mcp_srv_apply"},
        message="db at postgres://svc:pa55word@db.internal/app",
        attempts=1,
        max_attempts=5,
    )
    finished = []

    class Repo:
        def __init__(self) -> None:
            self.claimed = False

        async def claim_deliveries(self, *, now, limit, lease_seconds):
            if self.claimed:
                return []
            self.claimed = True
            return [delivery]

        async def finish_delivery(self, item):
            finished.append(item.model_copy())

    repo = Repo()

    class Uow:
        notification = repo

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def commit(self):
            pass

    service = NotificationService.__new__(NotificationService)
    service._uow_factory = Uow

    async def prepare(scope, channel, message, delivery_id):
        return manager, {"text": message}

    monkeypatch.setattr(service, "_prepare_mcp_channel", prepare)
    assert await service.process_deliveries(limit=5) == 1
    (result,) = finished
    assert result.status == "failed"
    assert result.last_error.startswith("CREDENTIAL_LEAK_BLOCKED")
    assert "pa55word" not in result.last_error
    assert session.calls == []
