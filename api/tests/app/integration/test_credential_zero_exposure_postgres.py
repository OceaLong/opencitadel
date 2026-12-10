# ruff: noqa: F401,F811 -- shared isolated PostgreSQL fixture dependencies
"""P4-A13: an MCP credential never appears outside the physical request.

Real PostgreSQL: the credential is stored encrypted in ``integration_secrets``,
the MCP record/runtime hold only its ``secret://`` reference, the kernel
``CredentialProxy`` resolves it (kernel role, verify-only key check) when the
real MCP client connects to an in-process fake MCP server, and a ``tool.call``
Activity runs through the real worker, event store and formal projector. The
marker plaintext must then be absent from every execution table, the object
store, the evidence package, the sandbox file system and the logs, while the
fake MCP server did receive it in its ``Authorization`` header.
"""

import io
import json
import logging
import zipfile
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic_core import to_jsonable_python
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.application.execution.activities.tool_call import ToolCallActivityHandler
from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.activity_registry import create_activity_registry
from app.application.execution.activity_worker import ActivityWorker
from app.application.execution.run_service import RunService
from app.application.services.credential_proxy import CredentialProxy
from app.application.services.evidence_service import EvidenceService
from app.application.services.governance_profile_service import GovernanceProfileService
from app.application.services.integration_secret_resolver import IntegrationSecretResolver
from app.application.services.integration_secret_service import IntegrationSecretService
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.inference import ResourceVisibility
from app.domain.models.integration_runtime import MCPTransport
from app.domain.models.integration_server import MCPServerRecord
from app.domain.models.scope import OwnerScope
from app.domain.models.session import Session, SessionStatus
from app.domain.utils.integration_runtime_builder import mcp_records_to_runtime
from app.infrastructure.execution.postgres_activity_store import PostgresActivityStore
from app.infrastructure.execution.postgres_formal_projector import PostgresFormalProjector
from app.infrastructure.execution.postgres_run_context_source import PostgresRunContextSource
from app.infrastructure.execution.postgres_run_projection import PostgresRunProjection
from app.infrastructure.external.tools.mcp_client import MCPClientManager
from app.infrastructure.repositories.db_integration_secret_repository import (
    DBIntegrationSecretRepository,
)
from app.infrastructure.security.db_authorization import configure_session_authorization
from app.infrastructure.security.kek_cipher import KekCipher
from core.config import load_deployment_settings
from tests.app.alembic.test_execution_view_migration import isolated_database
from tests.app.application.services.test_evidence_service import _Artifacts, _AuditService
from tests.app.application_test_support import (
    EmptyEvidenceSessionQuery,
    FakeReportRenderer,
    FixedEvidenceSigner,
)
from tests.app.execution_database_fixture import isolated_execution_database
from tests.app.execution_test_support import (
    authenticated_session_factory,
    execution_admin_session,
    run_policy_snapshot_json,
)
from tests.app.fake_mcp_server import FakeMCPServer
from tests.app.integration.test_phase1_activity_fencing import AUTH, envelope, runtime

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("isolated_execution_database")]

KEK = KekCipher(
    kek="Hq3vZ0pNw7Ls9cXk2RtY8bFm4JdGaE1uQiO6hWnS5yVzC-_rPlKoTgUfMxBe7DjAsNq0Iw3vZpLmR9ck",
    kek_id="p4a13",
    previous={},
)
SYSTEM = AuthorizationContext.system("p4a13-test")


def _store_factory(sessions, context: AuthorizationContext):
    secret = load_deployment_settings().database_authorization_signing_secret

    @asynccontextmanager
    async def open_store():
        async with sessions() as session:
            await configure_session_authorization(session, context, signing_secret=secret)
            yield DBIntegrationSecretRepository(session)

    return open_store


class _FakeSandboxFS:
    """The session sandbox file system (/home/ubuntu and /tmp)."""

    def __init__(self) -> None:
        self.files = {"/home/ubuntu/README.md": b"workspace", "/tmp/.keep": b""}

    def dump(self) -> str:
        return "\n".join(f"{path}\n{data.decode()}" for path, data in self.files.items())


class _SessionRepo:
    def __init__(self, session):
        self.value = session

    async def get_by_id(self, session_id, *, scope=None):
        return self.value if session_id == self.value.id else None


class _EvidenceUow:
    def __init__(self, session):
        self.session = _SessionRepo(session)
        self.audit = SimpleNamespace(list_chained=_no_entries)
        self.patrol = SimpleNamespace(get_run_by_session_id=_no_patrol)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


async def _no_entries(**_kwargs):
    return []


async def _no_patrol(_session_id):
    return None


async def test_credential_plaintext_absent_from_events_manifest_evidence_and_sandbox_fs(
    runtime, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    kernel_sessions, orchestrator = runtime
    orchestrator._authorization = AuthorizationContext.system("execution-kernel")
    marker = f"P4A13-SECRET-{uuid4()}"
    owner = f"p4a13-{uuid4().hex[:8]}"
    scope = OwnerScope.personal(owner)
    session_id = f"session-{uuid4().hex[:8]}"
    async with execution_admin_session() as db:
        await db.execute(
            text("INSERT INTO users (id, email, username) VALUES (:id, :email, :id)"),
            {"id": owner, "email": f"{owner}@test.invalid"},
        )
        await db.commit()

    # API side: register the KEK check value, store the credential, keep the ref.
    settings = load_deployment_settings()
    api_engine = create_async_engine(settings.sqlalchemy_database_uri)
    api_sessions = authenticated_session_factory(
        api_engine, signing_secret=settings.database_authorization_signing_secret
    )
    try:
        service = IntegrationSecretService(
            store_factory=_store_factory(api_sessions, SYSTEM), cipher=KEK
        )
        await service.verify_keys()
        ref = await service.store(
            scope=scope, kind="mcp", label="headers.Authorization", plaintext=f"Bearer {marker}"
        )
    finally:
        await api_engine.dispose()
    record = MCPServerRecord(
        id="mcp-p4a13",
        name="vault",
        transport=MCPTransport.STREAMABLE_HTTP,
        url="https://93.184.216.34/mcp",
        headers={"Authorization": ref},
        owner_user_id=owner,
        visibility=ResourceVisibility.PRIVATE,
    )
    mcp_runtime = mcp_records_to_runtime([record])

    # Kernel side: the proxy reads integration_secrets with the kernel role.
    proxy = CredentialProxy(
        resolver=IntegrationSecretResolver(
            store_factory=_store_factory(
                kernel_sessions, AuthorizationContext.system("credential-proxy")
            ),
            cipher=KEK,
        )
    )
    server = FakeMCPServer(reply={"rows": 3})
    server.install(monkeypatch)
    sandbox = _FakeSandboxFS()

    class Catalog:
        """Physical send through the real MCP client and credential proxy."""

        async def invoke(self, payload, context, *, name, arguments, **_bound):
            manager = MCPClientManager(
                runtime=mcp_runtime,
                connect_timeout=timedelta(seconds=10),
                tool_timeout=timedelta(seconds=10),
                credential_resolver=proxy.resolve_mcp,
            )
            await manager.initialize()
            try:
                assert manager.connection_errors == {}
                await manager.get_all_tools()
                result = await manager.invoke(name, arguments)
            finally:
                await manager.cleanup()
            return to_jsonable_python(result)

    blobs: dict[str, bytes] = {}

    async def put(key, value):
        blobs[key] = value

    async def get(key):
        return blobs[key]

    objects = ActivityObjectStore(SimpleNamespace(put_bytes=put, get_bytes=get))
    run, activity = uuid4(), uuid4()

    async def send(name, body, *, version=None):
        command = envelope(run, owner, name, body)
        if version is not None:
            command = command.model_copy(update={"command_schema_version": version})
        result = await orchestrator.handle(command)
        assert result.status == "accepted", result

    await send(
        "CreateRun",
        {
            "family": "agent",
            "source_entity_type": "session",
            "source_entity_id": session_id,
            "semantic_payload": {},
            "policy_snapshot": run_policy_snapshot_json("agent"),
        },
    )
    await send("StartRun", {})
    input_ref, input_digest = await objects.put_input(
        run, {"session_id": session_id, "mode": "agent"}
    )
    await send(
        "RequestActivity",
        {
            "activity_id": str(activity),
            "activity_type": "tool.call",
            "timeout_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            "input_ref": input_ref,
            "input_digest": input_digest,
            "input_payload": {
                "tool_call": {
                    "call_id": "call-1",
                    "name": "mcp_vault_read",
                    "arguments": {"key": "quarterly"},
                }
            },
        },
    )
    projector = PostgresFormalProjector(session_factory=kernel_sessions, authorization=AUTH)
    await projector.run_once(scope, limit=1000, notify=False)
    worker = ActivityWorker(
        store=PostgresActivityStore(session_factory=kernel_sessions, authorization=AUTH),
        run_contexts=PostgresRunContextSource(session_factory=kernel_sessions, authorization=AUTH),
        run_service=RunService(orchestrator=orchestrator),
        registry=create_activity_registry(
            ToolCallActivityHandler(objects=objects, tools=Catalog())
        ),
        worker_id="p4a13-worker",
    )
    stats = await worker.run_once(now=datetime.now(UTC), limit=1)
    assert stats.succeeded == 1
    await projector.run_once(scope, limit=1000, notify=False)

    # The fake MCP server received the credential, injected at physical send.
    assert [(call["name"], call["arguments"]) for call in server.calls] == [
        ("read", {"key": "quarterly"})
    ]
    assert server.requests
    assert all(r.headers.get("authorization") == f"Bearer {marker}" for r in server.requests)
    assert record.headers == {"Authorization": ref}

    # Every execution table (events, projections, public feed, inbox, outbox ...).
    async with execution_admin_session() as db:
        tables = (
            await db.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema='public' AND table_name LIKE 'execution_%' "
                    "AND table_type='BASE TABLE'"
                )
            )
        ).scalars()
        dumps = {}
        for table in tables:
            dumps[table] = (
                await db.execute(
                    text(f"SELECT coalesce(string_agg(t::text, chr(10)), '') FROM \"{table}\" t")
                )
            ).scalar_one()
        events = (
            await db.execute(
                text("SELECT count(*) FROM execution_events WHERE stream_id=:run"),
                {"run": str(run)},
            )
        ).scalar_one()
        stored_ciphertext = (
            await db.execute(
                text("SELECT string_agg(ciphertext::text, '') FROM integration_secrets")
            )
        ).scalar_one()
    assert events >= 4
    assert "mcp_vault_read" in dumps["execution_events"]
    for table, dump in dumps.items():
        assert marker not in dump, table
    assert marker not in stored_ciphertext

    # Object store: inputs, results and every manifest the worker wrote.
    assert blobs
    assert all(marker.encode() not in value for value in blobs.values())

    # Evidence package built from the real formal projections.
    session = Session(
        id=session_id,
        title="p4a13",
        owner_user_id=owner,
        status=SessionStatus.COMPLETED,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    evidence = EvidenceService(
        lambda: _EvidenceUow(session),
        _AuditService(),
        _Artifacts(),
        GovernanceProfileService(
            uow_factory=lambda: _EvidenceUow(session),
            run_projection=PostgresRunProjection(
                session_factory=kernel_sessions, authorization=AUTH
            ),
        ),
        FakeReportRenderer(None),
        FixedEvidenceSigner(),
        EmptyEvidenceSessionQuery(),
    )
    package = await evidence.build_session_evidence_package(session_id, scope)
    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        profile = json.loads(archive.read("governance-profile.json"))
        assert [item["activity_type"] for item in profile["activities"]] == ["tool.call"]
        for name in archive.namelist():
            assert marker.encode() not in archive.read(name), name

    # Sandbox file system and logs.
    assert marker not in sandbox.dump()
    assert marker not in caplog.text
