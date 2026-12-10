"""IntegrationSecretService (store / rotate) and the narrow resolver port."""

import tomllib
from pathlib import Path

import pytest

from app.application.security.authorization_context import authorization_scope
from app.application.services.integration_secret_resolver import IntegrationSecretResolver
from app.application.services.integration_secret_service import (
    IntegrationSecretDecryptError,
    IntegrationSecretKeyMismatch,
    IntegrationSecretNotFound,
    IntegrationSecretService,
    StoredSecret,
)
from app.application.services.integration_server_service import MCPServerService
from app.domain.errors import ForbiddenError
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.integration_runtime import MCPTransport
from app.domain.models.integration_server import MCPServerRecord
from app.domain.models.scope import OwnerScope
from app.domain.models.secret_ref import MASKED_SECRET_REF, is_secret_ref, secret_id_from_ref
from app.infrastructure.adapters.security_ports import HeuristicCredentialClassifier
from app.infrastructure.security.kek_cipher import KekCipher
from tests.app.integration_secret_support import (
    MemorySecretStore,
    memory_secret_resolver,
    memory_secret_service,
    register,
    store_factory,
)
from tests.conftest import FakeUnitOfWork

NEW_PREVIOUS_DECOY = (
    "Pq3vZ0pNw7Ls9cXk2RtY8bFm4JdGaE1uQiO6hWnS5yVzC-_rPlKoTgUfMxBe7DjAsNq0Iw3vZpLmR9ck"
)
OLD = "iOlx6peqAM_nipeiHyMeIfjaE4B9BdTIrH_ZAbssLvTuz_6F0WEutY1idTXcKHte"
NEW = "RzGUEP-7MXuzOhaUbwMvShNJ1zLLx_qdmDKrndPqXcEjg-eYQnz3RHyy2b2DEc0k"


def _service(store: MemorySecretStore, cipher: KekCipher) -> IntegrationSecretService:
    register(store, cipher)  # API startup registers each configured id's KCV
    return IntegrationSecretService(store_factory=store_factory(store), cipher=cipher)


SYSTEM = AuthorizationContext.system("kek-rotation-test")


def _resolver(store: MemorySecretStore, cipher: KekCipher) -> IntegrationSecretResolver:
    return IntegrationSecretResolver(store_factory=store_factory(store), cipher=cipher)


TEAM = OwnerScope.team("u1", "team-a")
PERSONAL = OwnerScope.personal("u1")


async def test_store_encrypts_and_resolver_returns_plaintext_only_in_scope():
    store = MemorySecretStore()
    cipher = KekCipher(kek=NEW, kek_id="k2", previous={})
    service = _service(store, cipher)

    ref = await service.store(
        scope=TEAM, kind="mcp_header", label="headers.Authorization", plaintext="Bearer abc"
    )
    assert is_secret_ref(ref)
    row = store.rows[secret_id_from_ref(ref)]
    assert (row.owner_user_id, row.team_id, row.kek_id) == ("u1", "team-a", "k2")
    assert b"Bearer abc" not in row.ciphertext
    assert store.commits == 1

    resolver = _resolver(store, cipher)
    assert await resolver.resolve(ref, scope=TEAM) == "Bearer abc"
    # Another member of the same team resolves the team's secret.
    assert await resolver.resolve(ref, scope=OwnerScope.team("u2", "team-a")) == "Bearer abc"
    for other in (PERSONAL, OwnerScope.team("u1", "team-b"), None):
        with pytest.raises(IntegrationSecretNotFound):
            await resolver.resolve(ref, scope=other)


async def test_personal_and_global_scopes_match_exactly():
    store = MemorySecretStore()
    cipher = KekCipher(kek=NEW, kek_id="k2", previous={})
    service = _service(store, cipher)
    resolver = _resolver(store, cipher)
    personal = await service.store(scope=PERSONAL, kind="mcp_env", label="env.TOKEN", plaintext="p")
    global_ref = await service.store(scope=None, kind="mcp_env", label="env.TOKEN", plaintext="g")

    assert await resolver.resolve(personal, scope=PERSONAL) == "p"
    with pytest.raises(IntegrationSecretNotFound):
        await resolver.resolve(personal, scope=OwnerScope.personal("u2"))
    assert await resolver.resolve(global_ref, scope=None) == "g"
    # A private integration cannot borrow a global integration's credential.
    with pytest.raises(IntegrationSecretNotFound):
        await resolver.resolve(global_ref, scope=PERSONAL)
    with pytest.raises(IntegrationSecretNotFound):
        await resolver.resolve("secret://not-a-uuid", scope=PERSONAL)
    with pytest.raises(IntegrationSecretNotFound):
        await resolver.resolve("secret://00000000-0000-0000-0000-000000000000", scope=None)


async def test_decrypt_failure_is_typed_without_ciphertext():
    store = MemorySecretStore()
    ref = await _service(store, KekCipher(kek=OLD, kek_id="k1", previous={})).store(
        scope=None, kind="mcp_url", label="url", plaintext="https://x/?key=1"
    )
    stranger = _resolver(store, KekCipher(kek=NEW, kek_id="k1", previous={}))
    with pytest.raises(IntegrationSecretDecryptError) as caught:
        await stranger.resolve(ref, scope=None)
    ciphertext = store.rows[secret_id_from_ref(ref)].ciphertext.decode()
    assert ciphertext not in f"{caught.value} {caught.value!r}"
    assert caught.value.__cause__ is None


async def test_rotate_kek_reencrypts_and_is_resumable():
    store = MemorySecretStore()
    old_service = _service(store, KekCipher(kek=OLD, kek_id="k1", previous={}))
    refs = [
        await old_service.store(
            scope=PERSONAL, kind="mcp_env", label=f"env.K{i}", plaintext=f"v{i}"
        )
        for i in range(5)
    ]
    rotating = _service(store, KekCipher(kek=NEW, kek_id="k2", previous={"k1": OLD}))

    store.fail_after_updates = 2
    with authorization_scope(SYSTEM), pytest.raises(RuntimeError, match="connection lost"):
        await rotating.rotate_kek(batch_size=2)
    assert sum(row.kek_id == "k2" for row in store.rows.values()) == 2

    store.fail_after_updates = None
    with authorization_scope(SYSTEM):
        report = await rotating.rotate_kek(batch_size=2)
    assert report.rotated == 3
    assert report.unreadable == 0
    assert all(row.kek_id == "k2" for row in store.rows.values())

    # Idempotent: nothing left to do.
    with authorization_scope(SYSTEM):
        again = await rotating.rotate_kek(batch_size=2)
    assert (again.rotated, again.unreadable) == (0, 0)

    # Once rotated, the previous key is no longer needed to read.
    new_only = _resolver(store, KekCipher(kek=NEW, kek_id="k2", previous={}))
    assert [await new_only.resolve(ref, scope=PERSONAL) for ref in refs] == [
        f"v{i}" for i in range(5)
    ]


async def test_rotate_reports_rows_under_an_unknown_kek_instead_of_looping():
    store = MemorySecretStore()
    await _service(store, KekCipher(kek=OLD, kek_id="lost", previous={})).store(
        scope=None, kind="mcp_env", label="env.K", plaintext="v"
    )
    with authorization_scope(SYSTEM):
        report = await _service(store, KekCipher(kek=NEW, kek_id="k2", previous={})).rotate_kek()
    assert (report.rotated, report.unreadable) == (0, 1)
    assert not report.complete


async def test_rotation_requires_a_system_scope():
    service = _service(MemorySecretStore(), KekCipher(kek=NEW, kek_id="k2", previous={}))
    with pytest.raises(ForbiddenError):
        await service.rotate_kek()
    with authorization_scope(AuthorizationContext.anonymous()), pytest.raises(ForbiddenError):
        await service.rotate_kek()


async def test_same_kek_id_with_a_different_key_fails_closed():
    store = MemorySecretStore()
    original = _service(store, KekCipher(kek=OLD, kek_id="primary", previous={}))
    await original.store(scope=PERSONAL, kind="mcp_env", label="env.K", plaintext="v")

    # A new key relabelled with the stored id: startup verification, store and
    # rotation all refuse, naming only the id.
    relabelled = IntegrationSecretService(
        store_factory=store_factory(store), cipher=KekCipher(kek=NEW, kek_id="primary", previous={})
    )
    for attempt in (
        relabelled.verify_keys(),
        relabelled.store(scope=PERSONAL, kind="mcp_env", label="env.X", plaintext="x"),
    ):
        with pytest.raises(IntegrationSecretKeyMismatch, match=r"\[primary\]") as caught:
            await attempt
        assert NEW not in str(caught.value)
        assert OLD not in str(caught.value)
    with authorization_scope(SYSTEM), pytest.raises(IntegrationSecretKeyMismatch):
        await relabelled.rotate_kek()
    # Same for the old key listed under the wrong previous id.
    mislabelled = IntegrationSecretService(
        store_factory=store_factory(store),
        cipher=KekCipher(kek=NEW, kek_id="k2", previous={"primary": NEW_PREVIOUS_DECOY}),
    )
    with pytest.raises(IntegrationSecretKeyMismatch, match=r"\[primary\]"):
        await mislabelled.verify_keys()
    assert len(store.rows) == 1

    # Correct rotation: new id, old key listed under its own id.
    rotating = IntegrationSecretService(
        store_factory=store_factory(store),
        cipher=KekCipher(kek=NEW, kek_id="k2", previous={"primary": OLD}),
    )
    with authorization_scope(SYSTEM):
        report = await rotating.rotate_kek()
    assert (report.rotated, report.complete) == (1, True)
    [row] = store.rows.values()
    assert row.kek_id == "k2"
    assert store.check_values["k2"] == rotating._cipher.check_value("k2")


async def test_rotation_skips_undecryptable_rows_and_reports_them():
    store = MemorySecretStore()
    old = _service(store, KekCipher(kek=OLD, kek_id="k1", previous={}))
    refs = [
        await old.store(scope=PERSONAL, kind="mcp_env", label=f"env.K{i}", plaintext=f"v{i}")
        for i in range(3)
    ]
    broken = store.rows[secret_id_from_ref(refs[0])]
    store.rows[broken.id] = StoredSecret(
        id=broken.id,
        owner_user_id=broken.owner_user_id,
        team_id=broken.team_id,
        kind=broken.kind,
        label=broken.label,
        ciphertext=b"corrupted",
        kek_id="k1",
    )
    rotating = _service(store, KekCipher(kek=NEW, kek_id="k2", previous={"k1": OLD}))
    with authorization_scope(SYSTEM):
        report = await rotating.rotate_kek(batch_size=1)
    assert (report.rotated, report.unreadable, report.complete) == (2, 1, False)
    assert store.rows[broken.id].kek_id == "k1"
    assert sum(row.kek_id == "k2" for row in store.rows.values()) == 2


async def test_read_api_masks_secret_refs():
    ref = "secret://12345678-1234-1234-1234-1234567890ab"
    record = MCPServerRecord(
        id="m1",
        name="m1",
        transport=MCPTransport.STREAMABLE_HTTP,
        url=ref,
        headers={"Authorization": ref, "X-Trace": "on"},
        env={"API_TOKEN": ref},
    )

    class Repo:
        async def list_all(self, scope=None):
            return [record]

    service = MCPServerService(
        lambda: FakeUnitOfWork(mcp_server=Repo()),
        HeuristicCredentialClassifier(),
        outbound_policy=None,
        secret_service=memory_secret_service(MemorySecretStore()),
    )
    [masked] = await service.list_servers(mask=True)
    assert masked.url == MASKED_SECRET_REF
    # Other values keep the existing partial mask.
    assert masked.headers == {"Authorization": MASKED_SECRET_REF, "X-Trace": "****"}
    assert masked.env == {"API_TOKEN": MASKED_SECRET_REF}
    assert ref not in masked.model_dump_json()


def test_mcp_record_accepts_refs_and_rejects_malformed_refs():
    ref = "secret://12345678-1234-1234-1234-1234567890ab"
    MCPServerRecord(id="m", name="m", url=ref, headers={"Authorization": ref})
    MCPServerRecord(id="m", name="m", url="https://h/", headers={"A": MASKED_SECRET_REF})
    with pytest.raises(ValueError, match="secret://"):
        MCPServerRecord(id="m", name="m", url="https://h/", headers={"A": "secret://nope"})
    with pytest.raises(ValueError, match="secret://"):
        MCPServerRecord(id="m", name="m", url="secret://nope")


def test_resolver_module_is_protected_by_an_import_contract():
    pyproject = tomllib.loads((Path(__file__).parents[4] / "pyproject.toml").read_text())
    contracts = pyproject["tool"]["importlinter"]["contracts"]
    [contract] = [
        c
        for c in contracts
        if c["type"] == "protected"
        and "app.application.services.integration_secret_resolver" in c["protected_modules"]
    ]
    # The credential proxy and the MCP runner launcher join when they exist.
    assert set(contract["allowed_importers"]) <= {
        "app.composition",
        "app.application.services.credential_proxy",
        "app.infrastructure.external.tools.mcp_runner_launcher",
    }


class RecordingRepo:
    """MCP repository fake that keeps exactly what reaches the record columns."""

    def __init__(self, record: MCPServerRecord | None = None) -> None:
        self.record = record
        self.columns: dict | None = None

    async def get_by_id(self, server_id, scope=None):
        return self.record.model_copy(deep=True) if self.record else None

    async def get_by_name(self, name, scope=None):
        return None

    async def exists_global_name(self, name):
        return False

    async def save(self, record, url, url_scheme, headers, headers_scheme, env, env_scheme):
        self.record = record.model_copy(deep=True)
        self.columns = {
            "url": url,
            "headers": headers,
            "env": env,
            "schemes": {url_scheme, headers_scheme, env_scheme},
        }


def _mcp(repo: RecordingRepo, store: MemorySecretStore) -> MCPServerService:
    from app.application.ports.crypto import OutboundNetworkPolicy

    return MCPServerService(
        lambda: FakeUnitOfWork(mcp_server=repo, integration_secret=store),
        HeuristicCredentialClassifier(),
        OutboundNetworkPolicy(allowed_ports=frozenset({443})),
        secret_service=memory_secret_service(store),
    )


def _assert_only_refs_persisted(repo: RecordingRepo, *plaintexts: str) -> None:
    dumped = repr(repo.columns)
    for plaintext in plaintexts:
        assert plaintext not in dumped
    assert '"v2.' not in dumped
    assert "v2." not in dumped
    assert repo.columns["schemes"] == {"plaintext"}


async def test_create_and_update_store_credentials_only_as_secret_refs():
    from app.domain.models.inference import ResourceVisibility

    store = MemorySecretStore()
    repo = RecordingRepo()
    service = _mcp(repo, store)
    created = await service.create_server(
        MCPServerRecord(
            id="m1",
            name="m1",
            url="https://mcp.example.test/mcp?api_key=URL-SECRET-1",
            headers={"Authorization": "Bearer HDR-SECRET-1", "X-Trace": "on"},
            env={"API_TOKEN": "ENV-SECRET-1", "MODE": "fast"},
            visibility=ResourceVisibility.PRIVATE,
        ),
        scope=TEAM,
    )
    _assert_only_refs_persisted(repo, "URL-SECRET-1", "HDR-SECRET-1", "ENV-SECRET-1")
    columns = repo.columns
    assert is_secret_ref(columns["url"])
    assert is_secret_ref(columns["headers"]["Authorization"])
    assert columns["headers"]["X-Trace"] == "on"
    assert is_secret_ref(columns["env"]["API_TOKEN"])
    assert columns["env"]["MODE"] == "fast"
    assert len(store.rows) == 3
    # The ciphertext lives in the secret table, in the record's team scope, in
    # the record's own transaction (no separate commit).
    assert store.commits == 0
    for row in store.rows.values():
        assert (row.owner_user_id, row.team_id) == ("u1", "team-a")
        assert b"SECRET-1" not in row.ciphertext
    resolver = memory_secret_resolver(store)
    assert await resolver.resolve(columns["headers"]["Authorization"], scope=TEAM) == (
        "Bearer HDR-SECRET-1"
    )
    assert created.headers["Authorization"] == MASKED_SECRET_REF

    # Update: a new credential becomes a new ref; masked values keep theirs.
    await service.update_server(
        "m1",
        MCPServerRecord(
            id="m1",
            name="m1",
            url=MASKED_SECRET_REF,
            headers={"Authorization": "Bearer HDR-SECRET-2", "X-Trace": "on"},
            env={"API_TOKEN": MASKED_SECRET_REF, "MODE": "fast"},
            visibility=ResourceVisibility.PRIVATE,
        ),
        scope=TEAM,
    )
    _assert_only_refs_persisted(repo, "HDR-SECRET-2")
    assert repo.columns["url"] == columns["url"]
    assert repo.columns["env"]["API_TOKEN"] == columns["env"]["API_TOKEN"]
    new_ref = repo.columns["headers"]["Authorization"]
    assert is_secret_ref(new_ref)
    assert new_ref != columns["headers"]["Authorization"]
    assert await resolver.resolve(new_ref, scope=TEAM) == "Bearer HDR-SECRET-2"

    # Enabling/disabling re-saves without new secrets.
    await service.set_enabled("m1", False, scope=TEAM)
    assert len(store.rows) == 4
    _assert_only_refs_persisted(repo, "HDR-SECRET-2")


async def test_global_record_secrets_are_global_and_missing_kek_is_a_clear_error():
    from app.application.services.integration_secret_service import IntegrationSecretService
    from app.domain.errors import ServerRequestsError
    from app.domain.models.inference import ResourceVisibility
    from app.infrastructure.security.kek_cipher import UnavailableKekCipher

    store = MemorySecretStore()
    repo = RecordingRepo()
    await _mcp(repo, store).create_server(
        MCPServerRecord(
            id="g1",
            name="g1",
            url="https://mcp.example.test/mcp",
            headers={"Authorization": "Bearer G"},
            visibility=ResourceVisibility.GLOBAL,
        ),
        is_admin=True,
    )
    [row] = store.rows.values()
    assert (row.owner_user_id, row.team_id) == (None, None)

    from app.application.ports.crypto import OutboundNetworkPolicy

    no_kek = MCPServerService(
        lambda: FakeUnitOfWork(mcp_server=RecordingRepo(), integration_secret=store),
        HeuristicCredentialClassifier(),
        OutboundNetworkPolicy(allowed_ports=frozenset({443})),
        secret_service=IntegrationSecretService(
            store_factory=store_factory(store), cipher=UnavailableKekCipher()
        ),
    )
    with pytest.raises(ServerRequestsError, match="SECRETS_KEK"):
        await no_kek.create_server(
            MCPServerRecord(
                id="g2",
                name="g2",
                url="https://mcp.example.test/mcp",
                headers={"Authorization": "Bearer G2"},
                visibility=ResourceVisibility.GLOBAL,
            ),
            is_admin=True,
        )
    # A record without credentials needs no KEK.
    await no_kek.create_server(
        MCPServerRecord(
            id="g3",
            name="g3",
            url="https://mcp.example.test/mcp",
            visibility=ResourceVisibility.GLOBAL,
        ),
        is_admin=True,
    )


async def test_migrated_server_with_reference_url_stays_updatable():
    from app.domain.models.inference import ResourceVisibility

    ref = "secret://12345678-1234-1234-1234-1234567890ab"
    repo = RecordingRepo(
        MCPServerRecord(
            id="m1",
            name="m1",
            url=ref,
            headers={"Authorization": ref},
            owner_user_id="u1",
            visibility=ResourceVisibility.PRIVATE,
        )
    )
    store = MemorySecretStore()
    updated = await _mcp(repo, store).update_server(
        "m1",
        MCPServerRecord(
            id="m1",
            name="renamed",
            url=MASKED_SECRET_REF,
            headers={"Authorization": MASKED_SECRET_REF},
            visibility=ResourceVisibility.PRIVATE,
        ),
        scope=PERSONAL,
    )
    assert repo.columns["url"] == ref
    assert repo.columns["headers"] == {"Authorization": ref}
    assert store.rows == {}
    assert updated.url == MASKED_SECRET_REF


async def test_clients_cannot_submit_foreign_secret_refs():
    from app.domain.errors import BadRequestError
    from app.domain.models.inference import ResourceVisibility

    own = "secret://12345678-1234-1234-1234-1234567890ab"
    foreign = "secret://87654321-4321-4321-4321-ba0987654321"
    store = MemorySecretStore()
    repo = RecordingRepo(
        MCPServerRecord(
            id="m1",
            name="m1",
            url="https://mcp.example.test/mcp",
            headers={"Authorization": own},
            owner_user_id="u1",
            visibility=ResourceVisibility.PRIVATE,
        )
    )
    service = _mcp(repo, store)
    for value in (foreign, MASKED_SECRET_REF):
        with pytest.raises(BadRequestError, match="secret://"):
            await service.create_server(
                MCPServerRecord(
                    id="m2",
                    name="m2",
                    url="https://mcp.example.test/mcp",
                    headers={"Authorization": value},
                    visibility=ResourceVisibility.PRIVATE,
                ),
                scope=PERSONAL,
            )
    for field, value in (("headers", {"Authorization": foreign}), ("env", {"T": foreign})):
        with pytest.raises(BadRequestError, match="secret://"):
            await service.update_server(
                "m1",
                MCPServerRecord(
                    id="m1",
                    name="m1",
                    url="https://mcp.example.test/mcp",
                    visibility=ResourceVisibility.PRIVATE,
                    **{field: value},
                ),
                scope=PERSONAL,
            )
    with pytest.raises(BadRequestError, match="secret://"):
        await service.update_server(
            "m1",
            MCPServerRecord(id="m1", name="m1", url=foreign, visibility=ResourceVisibility.PRIVATE),
            scope=PERSONAL,
        )
    # Its own ref (or the mask) is accepted and kept.
    await service.update_server(
        "m1",
        MCPServerRecord(
            id="m1",
            name="m1",
            url="https://mcp.example.test/mcp",
            headers={"Authorization": own},
            env={"T": MASKED_SECRET_REF},
            visibility=ResourceVisibility.PRIVATE,
        ),
        scope=PERSONAL,
    )
    assert repo.columns["headers"] == {"Authorization": own}
