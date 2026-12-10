"""P5-A17 suite bundle export/import across owned PostgreSQL databases, plus hostile archives."""

import asyncio
import io
import json
import os
import stat
import zipfile
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

SECRET_CREDENTIAL = "sk-bundle-SECRET-credential-0123456789"
SECRET_PASSWORD = "SECRETPASS"


class Objects:
    def __init__(self):
        self.data = {}

    async def put_bytes(self, key, data):
        self.data[key] = data

    async def get_bytes(self, key):
        return self.data[key]

    async def delete_bytes(self, key):
        self.data.pop(key, None)


def _admin_url():
    from core.config import load_deployment_settings, sqlalchemy_sync_migration_database_uri

    url = sa.engine.make_url(sqlalchemy_sync_migration_database_uri(load_deployment_settings()))
    return url, url.set(
        database="postgres",
        username=os.getenv("POSTGRES_ADMIN_USER") or url.username,
        password=os.getenv("POSTGRES_ADMIN_PASSWORD") or url.password,
    )


def _create_database():
    """Fresh random database at head, owned by this test (isolated_database pattern)."""
    from alembic.config import Config

    from alembic import command
    from core.config import load_deployment_settings

    settings = load_deployment_settings()
    url, admin_url = _admin_url()
    name = "test_bundle_" + uuid4().hex
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(sa.text(f'CREATE DATABASE "{name}" OWNER "{url.username}"'))
    admin.dispose()
    owner = sa.create_engine(admin_url.set(database=name), poolclass=sa.pool.NullPool)
    with owner.begin() as connection:
        for extension in ("vector", "pgcrypto", "uuid-ossp", "pg_trgm"):
            connection.execute(sa.text(f'CREATE EXTENSION IF NOT EXISTS "{extension}"'))
    owner.dispose()
    config = Config("alembic.ini")
    config.attributes["deployment_settings"] = settings.model_copy(
        update={
            "sqlalchemy_migration_database_uri": url.set(database=name).render_as_string(
                hide_password=False
            )
        }
    )
    command.upgrade(config, "head")
    return name


def _drop_database(name):
    _, admin_url = _admin_url()
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


@asynccontextmanager
async def _admin(name, *, superuser=False):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.domain.models.authorization import AuthorizationContext
    from app.infrastructure.security.db_authorization import configure_session_authorization
    from core.config import load_deployment_settings
    from tests.app.execution_test_support import execution_admin_database_uri

    url = sa.engine.make_url(execution_admin_database_uri()).set(database=name)
    if superuser:
        # Fixture-only rows in kernel-written tables (batches, judge intents).
        url = _admin_url()[1].set(drivername="postgresql+asyncpg", database=name)
    engine = create_async_engine(url)
    sessions = async_sessionmaker(
        engine,
        expire_on_commit=False,
        info={"database_authorization_signing_secret": load_deployment_settings().session_secret},
    )
    try:
        async with sessions() as db:
            await configure_session_authorization(
                db, AuthorizationContext.system("execution-test-admin")
            )
            yield db
    finally:
        await engine.dispose()


async def _seed(name, owner, endpoint):
    from app.domain.runtime_policy import ExecutionPolicy, OperationsPolicy, policy_digest

    async with _admin(name) as db:
        await db.execute(
            sa.text("INSERT INTO users(id,email,username) VALUES (:id,:email,:id)"),
            {"id": owner, "email": owner + "@test.invalid"},
        )
        # Credential-bearing endpoint: neither value nor locator may leave this database.
        await db.execute(
            sa.text(
                "INSERT INTO inference_endpoints(id,display_name,provider,base_url,credential) VALUES (:id,'test','openai',:url,:credential)"
            ),
            {
                "id": endpoint,
                "url": f"https://bundle:{SECRET_PASSWORD}@provider.invalid/v1?key={SECRET_PASSWORD}",
                "credential": SECRET_CREDENTIAL,
            },
        )
        await db.execute(
            sa.text(
                "INSERT INTO inference_models(id,endpoint_id,display_name,model_name,kind,settings) VALUES ('bundle-model',:endpoint,'model','alias','chat',CAST(:settings AS jsonb))"
            ),
            {
                "endpoint": endpoint,
                "settings": '{"kind":"chat","temperature":0.7,"max_output_tokens":8192}',
            },
        )
        execution_id, operations_id = uuid4(), uuid4()
        for table_name, identity, policy in [
            ("execution_policy_revisions", execution_id, ExecutionPolicy()),
            ("operations_policy_revisions", operations_id, OperationsPolicy()),
        ]:
            await db.execute(
                sa.text(
                    f"INSERT INTO {table_name}(id,schema_version,payload,digest,created_by,note) VALUES (:id,1,CAST(:payload AS jsonb),:digest,'test','test')"
                ),
                {
                    "id": identity,
                    "payload": policy.model_dump_json(),
                    "digest": policy_digest(1, policy),
                },
            )
        await db.execute(
            sa.text(
                "INSERT INTO runtime_policy_heads(id,version,execution_revision_id,operations_revision_id,updated_by) VALUES ('global',1,:execution,:operations,'test')"
            ),
            {"execution": execution_id, "operations": operations_id},
        )
        await db.commit()


@asynccontextmanager
async def _world():
    """One owned database with its own user, credential-bearing model and services."""
    from app.application.evaluation.bundle_service import BundleService
    from app.application.evaluation.dataset_service import DatasetService
    from app.application.evaluation.suite_service import SuiteService
    from app.domain.evaluation.configuration import DeploymentLimits
    from app.domain.models.authorization import AuthorizationContext
    from app.domain.models.scope import OwnerScope, Principal
    from app.infrastructure.repositories.db_evaluation_dataset_repository import (
        DatasetObjectLifecycle,
    )
    from app.infrastructure.repositories.db_uow import DBUnitOfWork
    from app.infrastructure.repositories.postgres_runtime_policy_repository import (
        PostgresRuntimePolicyRepository,
    )
    from app.infrastructure.repositories.recording_object_lifecycle import (
        RecordingObjectLifecycle,
    )
    from app.infrastructure.security.api_key_cipher import ApiKeyCipher
    from app.infrastructure.storage.postgres import Postgres
    from core.config import load_deployment_settings

    name = await asyncio.to_thread(_create_database)
    owner, endpoint = "bundle-" + uuid4().hex, "endpoint-" + uuid4().hex
    resource = None
    try:
        await _seed(name, owner, endpoint)
        settings = load_deployment_settings()
        url, _ = _admin_url()
        resource = Postgres(
            settings.model_copy(
                update={
                    "sqlalchemy_database_uri": url.set(
                        drivername="postgresql+asyncpg",
                        database=name,
                        username=os.environ["POSTGRES_USER"],
                        password=os.environ["POSTGRES_PASSWORD"],
                    ).render_as_string(hide_password=False),
                    "postgres_pool_size": 2,
                    "postgres_max_overflow": 0,
                    "env": "test",
                }
            )
        )
        await resource.init()
        secret = settings.database_authorization_signing_secret

        def uow(authorization_context=None):
            return DBUnitOfWork(
                resource.session_factory,
                secret_cipher=ApiKeyCipher("test"),
                audit_signing_key="test",
                audit_signing_key_id="test",
                database_authorization_signing_secret=secret,
                authorization_context=authorization_context,
            )

        objects = Objects()
        datasets = DatasetService(
            uow,
            objects,
            DatasetObjectLifecycle(
                resource.upload_intent_session_factory, objects, signing_secret=secret
            ),
            cursor_secret=b"bundle-owned-test-cursor-secret",
        )
        suites = SuiteService(
            uow,
            datasets,
            limits=lambda: DeploymentLimits(),
            policies=PostgresRuntimePolicyRepository(
                session_factory=resource.session_factory,
                authorization=AuthorizationContext.system("runtime-policy-reader"),
            ),
            cursor_secret=b"bundle-test-cursor-key-only",
        )
        yield SimpleNamespace(
            name=name,
            endpoint=endpoint,
            scope=OwnerScope.personal(owner),
            principal=Principal(user_id=owner),
            uow=uow,
            objects=objects,
            datasets=datasets,
            suites=suites,
            bundles=BundleService(uow, suites, objects, objects),
            recording_objects=RecordingObjectLifecycle(
                resource.upload_intent_session_factory, objects, signing_secret=secret
            ),
        )
    finally:
        if resource is not None:
            await resource.shutdown()
        await asyncio.to_thread(_drop_database, name)


@pytest.fixture
async def two_isolated_databases(_postgres_available):
    """Opens owned databases on demand (source, target, and a third when needed)."""
    async with AsyncExitStack() as stack:

        async def open_world():
            return await stack.enter_async_context(_world())

        yield open_world


async def _publish(world, kind, definition, name=None):
    draft = await world.suites.create(
        world.scope,
        world.principal,
        kind=kind,
        name=name or kind,
        definition=definition.model_dump(mode="json"),
        request_id=str(uuid4()),
    )
    return await world.suites.publish(
        world.scope,
        world.principal,
        kind=kind,
        entity_id=draft.id,
        expected_revision=1,
        request_id=str(uuid4()),
    )


def _cassette(run_id, content="recorded answer"):
    from app.domain.evaluation.cassette import CassetteEntry, CassetteResponse, ModelCassette

    return ModelCassette(
        run_id=run_id,
        entries=(
            CassetteEntry(
                ordinal=0,
                logical_identity="model:0",
                attempt=0,
                fallback_ordinal=0,
                native_payload_digest="a" * 64,
                provider="openai",
                request_model="alias",
                response=CassetteResponse(content=content, finish_reason="stop"),
            ),
        ),
    )


async def _recording(world):
    """A schema-v2 recording with one stored result object and a model cassette."""
    from app.application.evaluation.configuration_metadata import builtin_contracts
    from app.domain.evaluation.recording import (
        MatchRule,
        RecordedContract,
        RecordedPolicyDecision,
        RecordingJob,
        RecordingManifest,
        RecordingSlot,
        recording_key,
    )
    from app.domain.models.authorization import AuthorizationContext
    from app.domain.services.policy.model import RiskTier

    scope, principal = world.scope, world.principal
    auth = AuthorizationContext.for_principal(principal, scope=scope)
    job = RecordingJob(id=uuid4(), source_run_id=uuid4())
    async with world.uow(auth) as work:
        await work.evaluation_recording.create(scope, job, [], principal)
        token = await work.evaluation_recording.claim(scope, job.id)
        await work.commit()
    body = json.dumps({"content": "recorded tool result"}).encode()
    object_id, result_digest, size = await world.recording_objects.put(
        auth, job_id=job.id, claim_token=token, body=body
    )
    descriptor = builtin_contracts(("read_file",), mode="agent", allowed_tools=None)[0]
    contract = RecordedContract(
        name="read_file",
        pack=descriptor["pack"],
        schema_body=descriptor["schema"],
        policy=descriptor["policy"],
        binding_revision="one",
        authority_revision="one",
    )
    async with world.uow(auth) as work:
        cassette_id, cassette_value = await work.evaluation_recording.publish_cassette(
            scope, _cassette(job.source_run_id), job.id
        )
        manifest = RecordingManifest(
            id=uuid4(),
            job_id=job.id,
            source_run_id=job.source_run_id,
            schema_version=2,
            catalog_fingerprint="bundle-catalog",
            contracts=(contract,),
            slots=(
                RecordingSlot(
                    id=uuid4(),
                    tool="read_file",
                    contract_digest=contract.digest,
                    match_key=recording_key(
                        "read_file", contract.digest, {"filepath": "a"}, "main", 0
                    ),
                    rule=MatchRule(),
                    branch="main",
                    ordinal=0,
                    object_id=object_id,
                    result_digest=result_digest,
                    result_bytes=size,
                    simulated_effect=False,
                    policy_decision=RecordedPolicyDecision(
                        tier=RiskTier.T0, policy_revision_digest="policy"
                    ),
                ),
            ),
            pins=(),
            cassette_id=cassette_id,
            cassette_digest=cassette_value,
        )
        await work.evaluation_recording.publish(scope, manifest, token)
        await work.commit()
    return manifest


async def _judge_cassette(world, suite, subject):
    """A Judge cassette of one batch of the suite (batch/result/intent rows as fixtures)."""
    from app.domain.evaluation.cassette import JudgeCassette, judge_subject_digest
    from app.domain.models.authorization import AuthorizationContext

    scope, principal = world.scope, world.principal
    batch, result, intent, run, subject_run = (uuid4() for _ in range(5))
    async with world.uow(AuthorizationContext.for_principal(principal, scope=scope)) as work:
        case_id = (await work.evaluation_dataset.get_version(scope, suite.dataset_version))[
            "members"
        ][0]["id"]
    async with _admin(world.name, superuser=True) as db:
        values = {
            "owner": scope.user_id,
            "batch": batch,
            "result": result,
            "intent": intent,
            "run": run,
            "suite": suite.id,
            "case": case_id,
            "config": subject.id,
            "rubric": suite.rubric_version,
            "principal": principal.model_dump_json(),
            "scope_body": scope.model_dump_json(),
        }
        await db.execute(
            sa.text(
                "INSERT INTO evaluation_batches(id,suite_version,principal,scope_body,owner_user_id,created_by) VALUES (:batch,:suite,CAST(:principal AS jsonb),CAST(:scope_body AS jsonb),:owner,:owner)"
            ),
            values,
        )
        await db.execute(
            sa.text(
                "INSERT INTO evaluation_batch_results(id,batch_id,case_revision_id,config_version_id,repetition,ordinal,owner_user_id,created_by) VALUES (:result,:batch,:case,:config,0,0,:owner,:owner)"
            ),
            values,
        )
        await db.execute(
            sa.text(
                "INSERT INTO evaluation_judge_intents(id,run_id,batch_id,result_id,namespace_id,rubric_id,config_id,protocol,candidate,materials,request_id,fingerprint,owner_user_id,created_by) VALUES (:intent,:run,:batch,:result,:batch,:rubric,:config,1,CAST(:candidate AS jsonb),'{}','judge',:fingerprint,:owner,:owner)"
            ),
            {
                **values,
                "fingerprint": "f" * 64,
                "candidate": json.dumps({"run_id": str(subject_run)}),
            },
        )
        # A scored judgement: the API-readable path from a suite's batches to Judge Runs.
        await db.execute(
            sa.text(
                "INSERT INTO evaluation_score_sets(id,batch_id,result_id,result_revision,run_id,run_revision,evaluation_revision,rubric_revision,source,request_id,fingerprint,status,required_dimensions,applicable_dimensions,owner_user_id,created_by) VALUES (:set,:batch,:result,1,:subject_run,1,1,:rubric,'model',:request,:fingerprint,'complete','[]','[]',:owner,:owner)"
            ),
            {
                **values,
                "set": uuid4(),
                "subject_run": subject_run,
                "request": f"judge:{intent}",
                "fingerprint": "f" * 64,
            },
        )
        await db.commit()
    judge = JudgeCassette.model_validate(
        _cassette(run, "judge verdict").model_dump()
        | {"subject_output_digest": judge_subject_digest({"content": "subject answer"})}
    )
    async with world.uow(AuthorizationContext.for_principal(principal, scope=scope)) as work:
        _, value = await work.evaluation_recording.publish_cassette(scope, judge, intent)
        await work.commit()
    return value


async def _sibling_suite(world, suite, token_budget):
    """Another suite version sharing every dependency (dataset, configs, rubric, recording)."""
    from app.domain.evaluation.configuration import SuiteDefinition

    definition = SuiteDefinition.model_validate(
        suite.model_dump(include=set(SuiteDefinition.model_fields))
    ).model_copy(
        update={"settings": suite.settings.model_copy(update={"token_budget": token_budget})}
    )
    return await _publish(world, "suite", definition, "Sibling")


async def _source_suite(world):
    """replay_full suite: dataset, subject + judge config, rubric, recording, cassettes."""
    from app.domain.evaluation.configuration import (
        ConfigSelection,
        SuiteDefinition,
        SuiteSettings,
    )
    from app.domain.evaluation.dataset import CaseRevision
    from app.domain.evaluation.rubric import RubricDefinition

    scope, principal, ds = world.scope, world.principal, world.datasets
    subject = await _publish(world, "config", ConfigSelection(model_id="bundle-model"), "Subject")
    judge = await _publish(
        world,
        "config",
        ConfigSelection(model_id="bundle-model", purpose="evaluation_judge", mode="ask"),
        "Judge",
    )
    rubric = await _publish(world, "rubric", RubricDefinition(judge_config_version=judge.id))
    draft = await ds.create_draft(
        scope, principal, request_id=str(uuid4()), expected_revision=0, name="Dataset"
    )
    revision = 1
    for key, text in (("one", "First question"), ("two", "Second question")):
        draft = await ds.update_case(
            scope,
            principal,
            dataset_id=draft.id,
            request_id=str(uuid4()),
            expected_revision=revision,
            case=CaseRevision(case_key=key, input=text, tags=("bundle",)),
        )
        revision = draft.revision
    dataset = await ds.publish(
        scope, principal, dataset_id=draft.id, expected_revision=revision, request_id=str(uuid4())
    )
    recording = await _recording(world)
    suite = await _publish(
        world,
        "suite",
        SuiteDefinition(
            dataset_version=dataset.id,
            config_versions=(subject.id,),
            rubric_version=rubric.id,
            mode="replay_full",
            recording_versions=(recording.id,),
            settings=SuiteSettings(token_budget=100000),
        ),
        "Gate suite",
    )
    judge_digest = await _judge_cassette(world, suite, subject)
    return suite, recording, judge_digest


async def count(world, table):
    async with _admin(world.name) as db:
        return await db.scalar(sa.text(f"SELECT count(*) FROM {table}"))


def manifest_judge_subject(path, value):
    return json.loads((Path(path) / "objects" / value).read_bytes())["subject_output_digest"]


def _bundle_bytes(path):
    return b"".join(p.read_bytes() for p in sorted(Path(path).rglob("*")) if p.is_file())


@pytest.mark.asyncio
async def test_export_then_import_into_empty_db_verifies_fingerprint_and_membership(  # P5-A17
    two_isolated_databases, tmp_path
):
    from app.domain.evaluation.configuration import ConfigVersion
    from app.domain.evaluation.errors import DatasetNotFound
    from app.domain.models.authorization import AuthorizationContext
    from app.domain.models.scope import OwnerScope, Principal

    a = await two_isolated_databases()
    b = await two_isolated_databases()
    suite, recording, judge_digest = await _source_suite(a)
    tmp = tmp_path / "bundle"
    manifest = await a.bundles.export(a.scope, a.principal, suite.id, out=tmp)

    # Secret-free: no credential, endpoint locator, URL secret or source owner in any file.
    exported = _bundle_bytes(tmp)
    for value in (SECRET_CREDENTIAL, SECRET_PASSWORD, a.endpoint, "credential_ref", "base_url"):
        assert value.encode() not in exported
    assert sorted(p.name for p in tmp.iterdir()) == ["bundle.json", "objects"]
    assert len(manifest.configs) == 2
    assert len(manifest.cassettes) == 1
    assert [c["digest"] for c in manifest.judge_cassettes] == [judge_digest]

    # Another owner in the source database cannot export this suite.
    async with _admin(a.name) as db:
        await db.execute(
            sa.text("INSERT INTO users(id,email,username) VALUES ('intruder','i@test.invalid','i')")
        )
        await db.commit()
    with pytest.raises((DatasetNotFound, PermissionError)):
        await a.bundles.export(
            OwnerScope.personal("intruder"),
            Principal(user_id="intruder"),
            suite.id,
            out=tmp_path / "intruder",
        )

    imported = await b.bundles.import_(b.scope, b.principal, tmp, request_id="i1")
    assert imported.fingerprint == manifest.suite["fingerprint"]
    assert imported.membership_digest == manifest.dataset["membership_digest"]
    auth = AuthorizationContext.for_principal(b.principal, scope=b.scope)
    async with b.uow(auth) as work:
        repo_b = work.evaluation_recording
        assert (
            await repo_b.cassette_by_digest(b.scope, manifest.cassettes[0]["digest"])
        ) is not None
        # Judge cassettes are bound by digest too (their body only parses as JudgeCassette).
        judge_rows = await work.db_session.execute(
            sa.text("SELECT body FROM evaluation_model_cassettes WHERE digest=:digest"),
            {"digest": judge_digest},
        )
        assert [row.body["subject_output_digest"] for row in judge_rows] == [
            manifest_judge_subject(tmp, judge_digest)
        ]
        # The recording binds the target's cassette row (by digest), not the source id.
        bound = await repo_b.version(b.scope, recording.id)
        target_cassette = await repo_b.cassette(b.scope, bound.cassette_id)
        assert bound.cassette_digest == recording.cassette_digest
        assert target_cassette == await repo_b.cassette_by_digest(b.scope, bound.cassette_digest)
        stored = await repo_b.object(b.scope, recording.slots[0].object_id)
        assert (
            b.objects.data[stored["storage_key"]]
            == a.objects.data[
                next(k for k in a.objects.data if k.startswith("evaluation/recordings/"))
            ]
        )
        dataset = await b.datasets.get_version_in_uow(
            work, b.scope, b.principal, suite.dataset_version
        )
        assert [c.input for c in dataset.cases] == ["First question", "Second question"]
        config = ConfigVersion.model_validate(
            await work.evaluation_configuration.get_version(
                b.scope, "config", suite.config_versions[0]
            )
        )
    # Credentials are re-bound to the target's own endpoint, never carried over.
    assert config.snapshot["credential_ref"]["id"] == b.endpoint
    assert config.snapshot["identity"]["endpoint_id"] == b.endpoint
    target = await b.suites.get_version(b.scope, b.principal, "suite", imported.suite_version_id)
    assert target.fingerprint == suite.fingerprint
    assert target.dataset_proof.membership_digest == suite.dataset_proof.membership_digest
    assert await count(b, "evaluation_suite_versions") == 1
    async with _admin(b.name) as db:
        owners = (
            await db.execute(
                sa.text("SELECT DISTINCT owner_user_id FROM evaluation_suite_versions")
            )
        ).scalars()
        assert set(owners) == {b.scope.user_id}


async def _tampered(source, target, change):
    import shutil

    shutil.copytree(source, target)
    change(target)
    return target


def _identity_shape(value):
    def update(manifest):
        from app.domain.evaluation.configuration import digest

        config = manifest["configs"][0]
        config["snapshot"]["identity"] = value
        config["fingerprint"] = digest(config["snapshot"])

    return update


def _smuggle_locator(manifest):
    from app.domain.evaluation.configuration import digest

    config = manifest["configs"][0]
    config["snapshot"]["credential_ref"] = {"kind": "inference_endpoint", "id": "x"}
    config["fingerprint"] = digest(config["snapshot"])


def _extra_object(path):
    import hashlib

    data = b"unreferenced"
    (path / "objects" / hashlib.sha256(data).hexdigest()).write_bytes(data)


def _rewrite_manifest(path, update):
    manifest = json.loads((path / "bundle.json").read_text())
    update(manifest)
    (path / "bundle.json").write_text(json.dumps(manifest))


@pytest.mark.asyncio
async def test_import_is_idempotent_and_rejects_tampered_cassette(  # Review Focus 5
    two_isolated_databases, tmp_path
):
    from app.domain.evaluation.errors import ImportInvalid

    a = await two_isolated_databases()
    b = await two_isolated_databases()
    suite, _, _ = await _source_suite(a)
    tmp = tmp_path / "bundle"
    manifest = await a.bundles.export(a.scope, a.principal, suite.id, out=tmp)
    svc_b = b.bundles
    imported = await svc_b.import_(b.scope, b.principal, tmp, request_id="i1")
    again = await svc_b.import_(b.scope, b.principal, tmp, request_id="i1")
    assert again.suite_version_id == imported.suite_version_id
    # A different request still reuses the existing fingerprint: no second version.
    other = await svc_b.import_(b.scope, b.principal, tmp, request_id="i2")
    assert other.suite_version_id == imported.suite_version_id
    for table in (
        "evaluation_suite_versions",
        "evaluation_dataset_versions",
        "evaluation_recording_versions",
    ):
        assert await count(b, table) == 1

    c = await two_isolated_databases()
    svc_c = c.bundles
    cassette = manifest.cassettes[0]["digest"]

    tampered = [
        ("object_digest_mismatch", lambda p: (p / "objects" / cassette).write_bytes(b"{}")),
        (
            "suite_fingerprint_mismatch",
            lambda p: _rewrite_manifest(
                p, lambda m: m["suite"]["definition"]["settings"].update(token_budget=7)
            ),
        ),
        (
            "membership_digest_mismatch",
            lambda p: _rewrite_manifest(p, lambda m: m["dataset"]["cases"][0].update(revision=9)),
        ),
        ("config_snapshot_invalid", lambda p: _rewrite_manifest(p, _smuggle_locator)),
        # Hostile shapes inside the snapshot are a fixed reason, never a 500.
        ("config_snapshot_invalid", lambda p: _rewrite_manifest(p, _identity_shape("x"))),
        ("config_snapshot_invalid", lambda p: _rewrite_manifest(p, _identity_shape([1]))),
        ("unexpected_object", _extra_object),
    ]
    for index, (reason, change) in enumerate(tampered):
        path = await _tampered(tmp, tmp_path / f"tampered-{index}", change)
        with pytest.raises(ImportInvalid) as error:
            await svc_c.import_(c.scope, c.principal, path, request_id=f"c{index}")
        assert str(error.value) == reason
    assert (await count(c, "evaluation_model_cassettes")) == 0
    for table in (
        "evaluation_suite_versions",
        "evaluation_dataset_versions",
        "evaluation_datasets",
        "evaluation_object_intents",
        "evaluation_recording_objects",
        "evaluation_config_versions",
        "evaluation_mutations",
    ):
        assert await count(c, table) == 0, table
    assert c.objects.data == {}


@pytest.mark.asyncio
async def test_failure_after_writes_rolls_back_and_deletes_written_objects(
    two_isolated_databases, tmp_path
):
    """A target that cannot resolve the model fails late: no rows, no stored objects."""
    from app.domain.evaluation.errors import ImportInvalid

    a = await two_isolated_databases()
    b = await two_isolated_databases()
    suite, _, _ = await _source_suite(a)
    tmp = tmp_path / "bundle"
    await a.bundles.export(a.scope, a.principal, suite.id, out=tmp)
    async with _admin(b.name) as db:
        await db.execute(sa.text("UPDATE inference_models SET model_name='other'"))
        await db.commit()
    with pytest.raises(ImportInvalid) as error:
        await b.bundles.import_(b.scope, b.principal, tmp, request_id="late")
    assert str(error.value) == "config_changed"
    assert b.objects.data == {}
    for table in ("evaluation_datasets", "evaluation_model_cassettes", "evaluation_recording_jobs"):
        assert await count(b, table) == 0, table


@pytest.mark.asyncio
async def test_concurrent_imports_sharing_dependencies_serialize_and_reuse(
    two_isolated_databases, tmp_path
):
    """Two bundles share preserved dataset/recording/config ids: no 500, one copy each."""
    a = await two_isolated_databases()
    b = await two_isolated_databases()
    suite, _, _ = await _source_suite(a)
    sibling = await _sibling_suite(a, suite, 50000)
    await a.bundles.export(a.scope, a.principal, suite.id, out=tmp_path / "one")
    await a.bundles.export(a.scope, a.principal, sibling.id, out=tmp_path / "two")
    first, second = await asyncio.gather(
        b.bundles.import_(b.scope, b.principal, tmp_path / "one", request_id="one"),
        b.bundles.import_(b.scope, b.principal, tmp_path / "two", request_id="two"),
    )
    assert {first.fingerprint, second.fingerprint} == {suite.fingerprint, sibling.fingerprint}
    assert await count(b, "evaluation_suite_versions") == 2
    for table in (
        "evaluation_dataset_versions",
        "evaluation_recording_versions",
        "evaluation_rubric_versions",
    ):
        assert await count(b, table) == 1, table
    assert await count(b, "evaluation_config_versions") == 2


@pytest.mark.asyncio
async def test_integrity_violation_on_preserved_identity_is_import_invalid(
    two_isolated_databases, tmp_path, monkeypatch
):
    """A row another writer committed under a preserved id: ImportInvalid, not a 500."""
    from app.domain.evaluation.errors import ImportInvalid
    from app.infrastructure.repositories.db_evaluation_dataset_repository import (
        DBEvaluationDatasetRepository,
    )

    a = await two_isolated_databases()
    b = await two_isolated_databases()
    suite, _, _ = await _source_suite(a)
    manifest = await a.bundles.export(a.scope, a.principal, suite.id, out=tmp_path / "one")
    taken = manifest.dataset.cases[0].object_id
    async with _admin(b.name, superuser=True) as db:
        dataset = uuid4()
        await db.execute(
            sa.text(
                "INSERT INTO evaluation_datasets(id,name,revision,owner_user_id,created_by) VALUES (:id,'other',1,:owner,:owner)"
            ),
            {"id": dataset, "owner": b.scope.user_id},
        )
        await db.execute(
            sa.text(
                "INSERT INTO evaluation_object_intents(id,dataset_id,storage_key,digest,owner_user_id,created_by) VALUES (:id,:dataset,'elsewhere',:digest,:owner,:owner)"
            ),
            {"id": taken, "dataset": dataset, "digest": "0" * 64, "owner": b.scope.user_id},
        )
        await db.commit()

    async def unseen(*_args, **_kwargs):
        return False  # the race: committed after the existence check ran

    monkeypatch.setattr(DBEvaluationDatasetRepository, "identities_in_use", unseen)
    with pytest.raises(ImportInvalid) as error:
        await b.bundles.import_(b.scope, b.principal, tmp_path / "one", request_id="race")
    assert str(error.value) == "identity_conflict"
    assert b.objects.data == {}
    assert await count(b, "evaluation_suite_versions") == 0


@pytest.mark.asyncio
async def test_http_bundle_roundtrip_and_body_limit(two_isolated_databases, monkeypatch):
    import httpx
    from fastapi import FastAPI

    from app.domain.models.scope import WorkspaceContext
    from app.interfaces.auth_dependencies import get_workspace_context
    from app.interfaces.endpoints import evaluation_configuration_routes as routes
    from app.interfaces.errors.exception_handlers import register_exception_handlers
    from app.interfaces.service_dependencies import get_suite_service

    a = await two_isolated_databases()
    b = await two_isolated_databases()
    suite, _, _ = await _source_suite(a)

    def client(world, *, auditor=False):
        app = FastAPI()
        register_exception_handlers(app)
        app.include_router(routes.router)
        principal = world.principal.model_copy(update={"global_role": "auditor"} if auditor else {})
        app.dependency_overrides[get_workspace_context] = lambda: WorkspaceContext(
            scope=world.scope, principal=principal
        )
        app.dependency_overrides[get_suite_service] = lambda: world.suites
        return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test")

    async with client(a) as http:
        response = await http.get(f"/evaluation/suite/versions/{suite.id}/bundle")
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "application/zip"
        archive = response.content
    assert SECRET_CREDENTIAL.encode() not in archive
    async with client(b, auditor=True) as http:
        denied = await http.post(
            "/evaluation/suite/bundles/import",
            params={"request_id": "http"},
            content=archive,
            headers={"content-type": "application/zip"},
        )
        assert denied.status_code == 403
    async with client(b) as http:
        imported = await http.post(
            "/evaluation/suite/bundles/import",
            params={"request_id": "http"},
            content=archive,
            headers={"content-type": "application/zip"},
        )
        assert imported.status_code == 200, imported.text
        assert imported.json()["data"]["fingerprint"] == suite.fingerprint
        bad = await http.post(
            "/evaluation/suite/bundles/import",
            params={"request_id": "bad"},
            content=_zip({"../evil": b"x", "bundle.json": b"{}"}),
            headers={"content-type": "application/zip"},
        )
        assert bad.status_code == 400
        assert bad.json()["data"] == {"code": "bundle_invalid", "reason": "archive_path_invalid"}
        # Streamed bodies are cut off at the cap without being buffered whole.
        monkeypatch.setattr(routes, "MAX_ARCHIVE_BYTES", 1024)

        async def chunks():
            for _ in range(64):
                yield b"x" * 512

        large = await http.post(
            "/evaluation/suite/bundles/import",
            params={"request_id": "large"},
            content=chunks(),
            headers={"content-type": "application/zip"},
        )
        assert large.status_code == 413
        declared = await http.post(
            "/evaluation/suite/bundles/import",
            params={"request_id": "declared"},
            content=b"x" * 2048,
            headers={"content-type": "application/zip"},
        )
        assert declared.status_code == 413
    assert await count(b, "evaluation_suite_versions") == 1


# ------------------------------------------------------------ hostile archives (no DB)


def _zip(entries, *, links=(), compression=zipfile.ZIP_DEFLATED):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
        for name, target in links:
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, target)
    return buffer.getvalue()


def _read(data, tmp_path):
    from app.application.evaluation.bundle_service import read_bundle_archive
    from app.domain.evaluation.errors import ImportInvalid

    target = tmp_path / uuid4().hex
    target.mkdir()
    with pytest.raises(ImportInvalid) as error:
        read_bundle_archive(io.BytesIO(data), target)
    return str(error.value), target


HEX = "ab" * 32


@pytest.mark.parametrize(
    ("entries", "reason"),
    [
        ({"../evil": b"x", "bundle.json": b"{}"}, "archive_path_invalid"),
        ({"objects/../../evil": b"x", "bundle.json": b"{}"}, "archive_path_invalid"),
        ({"/etc/passwd": b"x", "bundle.json": b"{}"}, "archive_path_invalid"),
        ({"objects\\..\\evil": b"x", "bundle.json": b"{}"}, "archive_path_invalid"),
        ({"bundle.json": b"{}", "extra.txt": b"x"}, "archive_unexpected_entry"),
        ({"bundle.json": b"{}", "objects/not-a-digest": b"x"}, "archive_unexpected_entry"),
        ({f"objects/{HEX}": b"x"}, "manifest_missing"),
        (b"not a zip", "archive_invalid"),
    ],
)
def test_hostile_archive_paths_are_rejected_before_writing(entries, reason, tmp_path):
    data = entries if isinstance(entries, bytes) else _zip(entries)
    found, target = _read(data, tmp_path)
    assert found == reason
    assert not any(p.is_file() for p in target.rglob("*"))
    assert not (tmp_path / "evil").exists()


def test_symlink_and_duplicate_entries_are_rejected(tmp_path):
    found, _ = _read(_zip({"bundle.json": b"{}"}, links=[(f"objects/{HEX}", "/etc")]), tmp_path)
    assert found == "archive_link_entry"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("bundle.json", b"{}")
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr("bundle.json", b"{}")
    assert _read(buffer.getvalue(), tmp_path)[0] == "archive_duplicate_entry"


def test_zip_bomb_oversize_and_entry_count_are_bounded(tmp_path, monkeypatch):
    from app.application.evaluation import bundle_service

    # 39 MiB of zeros deflates ~1030:1 (past the 1000x ratio): aborted mid-inflation.
    data = bytes(39 * 1024 * 1024)
    bomb = _zip({"bundle.json": b"{}", f"objects/{HEX}": data})
    assert len(bomb) < 100 * 1024
    compressed = zipfile.ZipFile(io.BytesIO(bomb)).getinfo(f"objects/{HEX}").compress_size
    found, target = _read(bomb, tmp_path)
    assert found == "archive_compression_ratio"
    # Exact bound: inflation stops within one 64 KiB chunk of compress_size x 1000.
    kept = (target / "objects" / HEX).stat().st_size
    assert kept <= compressed * bundle_service.MAX_COMPRESSION_RATIO
    assert kept < len(data)
    # Under-declared size in the headers: zipfile stops at the declared size, the
    # CRC no longer matches, and nothing past the declared size is ever written.
    lying = bytearray(_zip({"bundle.json": b"{}", f"objects/{HEX}": bytes(8 * 1024 * 1024)}))
    for signature, offset in ((b"PK\x03\x04", 22), (b"PK\x01\x02", 24)):
        start = lying.rfind(signature)
        lying[start + offset : start + offset + 4] = (1024).to_bytes(4, "little")
    found, target = _read(bytes(lying), tmp_path)
    assert found == "archive_invalid"
    assert (target / "objects" / HEX).stat().st_size <= 1024
    # Declared size above the per-entry cap is refused from the header alone.
    oversize = _zip({"bundle.json": b"{}", f"objects/{HEX}": bytes(41 * 1024 * 1024)})
    assert _read(oversize, tmp_path)[0] == "archive_entry_too_large"
    manifest = _zip({"bundle.json": b" " * (16 * 1024 * 1024 + 1)})
    assert _read(manifest, tmp_path)[0] == "archive_entry_too_large"
    monkeypatch.setattr(bundle_service, "MAX_BUNDLE_BYTES", 1000)
    total = _zip({"bundle.json": b"{}", f"objects/{HEX}": os.urandom(1200)})
    assert _read(total, tmp_path)[0] == "archive_too_large"
    monkeypatch.setattr(bundle_service, "MAX_ARCHIVE_ENTRIES", 2)
    many = _zip({"bundle.json": b"{}", f"objects/{HEX}": b"a", f"objects/{'cd' * 32}": b"b"})
    assert _read(many, tmp_path)[0] == "archive_too_many_entries"


def test_bundle_directory_rejects_links_and_tampered_objects(tmp_path):
    from app.application.evaluation.bundle_service import load_bundle
    from app.domain.evaluation.errors import ImportInvalid

    def bundle(name):
        root = tmp_path / name
        (root / "objects").mkdir(parents=True)
        (root / "bundle.json").write_text("{}")
        return root

    outside = tmp_path / "outside"
    outside.write_bytes(b"secret")
    link = bundle("link")
    (link / "objects" / HEX).symlink_to(outside)
    hard = bundle("hard")
    os.link(outside, hard / "objects" / HEX)
    tampered = bundle("tampered")
    (tampered / "objects" / HEX).write_bytes(b"not the digest")
    linked_manifest = tmp_path / "linked-manifest"
    (linked_manifest / "objects").mkdir(parents=True)
    (linked_manifest / "bundle.json").symlink_to(outside)
    unexpected = bundle("unexpected")
    (unexpected / "notes.txt").write_text("x")
    cases = {
        link: "bundle_link_entry",
        hard: "bundle_link_entry",
        tampered: "object_digest_mismatch",
        linked_manifest: "bundle_link_entry",
        unexpected: "bundle_unexpected_entry",
        bundle("invalid"): "manifest_invalid",
    }
    for path, reason in cases.items():
        with pytest.raises(ImportInvalid) as error:
            load_bundle(path)
        assert str(error.value) == reason, path


def _patch_eocd(data, *, entries=None, cd_size=None):
    position = data.rfind(b"PK\x05\x06")
    record = bytearray(data[position:])
    if entries is not None:
        record[8:10] = entries.to_bytes(2, "little")
        record[10:12] = entries.to_bytes(2, "little")
    if cd_size is not None:
        record[12:16] = cd_size.to_bytes(4, "little")
    return data[:position] + bytes(record)


def test_central_directory_is_bounded_before_zipfile_parses_it(tmp_path, monkeypatch):
    import struct

    from app.application.evaluation import bundle_service

    def explode(*_args, **_kwargs):
        raise AssertionError("ZipFile constructed before the EOCD bound")

    valid = _zip({"bundle.json": b"{}"})
    monkeypatch.setattr(bundle_service.zipfile, "ZipFile", explode)
    # Declared counts/sizes are refused from the tail alone.
    assert _read(_patch_eocd(valid, entries=60000), tmp_path)[0] == "archive_too_many_entries"
    huge = bundle_service.MAX_CENTRAL_DIRECTORY_BYTES + 1
    assert _read(_patch_eocd(valid, cd_size=huge), tmp_path)[0] == "archive_too_many_entries"
    # ZIP64: EOCD sentinels point at a ZIP64 record claiming five million entries.
    position = valid.rfind(b"PK\x05\x06")
    body = valid[:position]
    cd_size, cd_offset = struct.unpack("<2L", valid[position + 12 : position + 20])
    zip64 = struct.pack(
        "<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, 5_000_000, 5_000_000, cd_size, cd_offset
    )
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, len(body), 1)
    eocd = struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0)
    assert _read(body + zip64 + locator + eocd, tmp_path)[0] == "archive_too_many_entries"
    broken = body + b"junk" + locator + eocd
    assert _read(broken, tmp_path)[0] == "archive_invalid"
    assert _read(valid[: valid.rfind(b"PK\x05\x06")], tmp_path)[0] == "archive_invalid"


def test_trailing_newline_object_names_are_not_allowed(tmp_path):
    from app.application.evaluation.bundle_service import load_bundle
    from app.domain.evaluation.errors import ImportInvalid

    found, _ = _read(_zip({"bundle.json": b"{}", f"objects/{HEX}\n": b"x"}), tmp_path)
    assert found == "archive_unexpected_entry"
    root = tmp_path / "newline"
    (root / "objects").mkdir(parents=True)
    (root / "bundle.json").write_text("{}")
    (root / "objects" / (HEX + "\n")).write_bytes(b"x")
    with pytest.raises(ImportInvalid) as error:
        load_bundle(root)
    assert str(error.value) == "bundle_unexpected_entry"


def test_running_counter_rejects_more_bytes_than_declared(tmp_path, monkeypatch):
    """Defense in depth if an inflater ever returns more than the declared size."""
    valid = _zip({"bundle.json": b"{}", f"objects/{HEX}": b"x" * 1024})
    real_open = zipfile.ZipFile.open

    def overlong(self, info, *args, **kwargs):
        if getattr(info, "filename", info) == f"objects/{HEX}":
            return io.BytesIO(b"x" * 4096)
        return real_open(self, info, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", overlong)
    assert _read(valid, tmp_path)[0] == "archive_entry_too_large"


@pytest.mark.asyncio
async def test_third_bundle_request_is_refused_before_its_body_is_read(tmp_path):
    import httpx
    from fastapi import FastAPI

    from app.application.evaluation import bundle_service
    from app.domain.models.scope import OwnerScope, Principal, WorkspaceContext
    from app.interfaces.auth_dependencies import get_workspace_context
    from app.interfaces.endpoints import evaluation_configuration_routes as routes
    from app.interfaces.errors.exception_handlers import register_exception_handlers

    class Untouched:
        async def import_(self, *_args, **_kwargs):
            raise AssertionError("import ran while the gate was full")

        async def export(self, *_args, **_kwargs):
            raise AssertionError("export ran while the gate was full")

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(routes.router)
    app.dependency_overrides[get_workspace_context] = lambda: WorkspaceContext(
        scope=OwnerScope.personal("u"), principal=Principal(user_id="u")
    )
    app.dependency_overrides[routes.get_bundle_service] = Untouched
    consumed = []

    async def body():
        consumed.append(True)
        yield b"PK"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        with bundle_service.ADMISSION.slot(), bundle_service.ADMISSION.slot():
            assert bundle_service.ADMISSION.active == 2
            refused = await client.post(
                "/evaluation/suite/bundles/import",
                params={"request_id": "third"},
                content=body(),
                headers={"content-type": "application/zip"},
            )
            exported = await client.get(f"/evaluation/suite/versions/{uuid4()}/bundle")
    assert refused.status_code == 429
    assert refused.json()["data"] == {"code": "bundle_busy"}
    assert exported.status_code == 429
    assert consumed == []
    assert bundle_service.ADMISSION.active == 0


def test_zipfile_private_end_record_api_is_available():
    """The central-directory guard reads zipfile's own end record; fail loudly if gone."""
    from app.application.evaluation.bundle_service import _zipfile_end_record

    record, size_index, entries_index = _zipfile_end_record(io.BytesIO(_zip({"a": b"x"})))
    assert record is not None
    assert record[entries_index] == 1
    assert record[size_index] > 0


def _many(count, *, comment=None):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for index in range(count - 1):
            archive.writestr(f"{index:x}", b"")
        info = zipfile.ZipInfo("last")
        if comment is not None:
            info.comment = comment
        archive.writestr(info, b"")
    return buffer.getvalue()


def test_decoy_end_record_in_a_comment_does_not_bypass_the_bound(tmp_path):
    """Reviewer PoC 2: a small decoy EOCD hidden in a file comment, real one at EOF."""
    import struct

    count, mark = 25_000, b"B" * 22
    data = _many(count, comment=b"Q" * 10 + mark + b"R" * 10)
    position = data.rfind(b"PK\x05\x06")
    record = struct.unpack("<4s4H2LH", data[position : position + 22])
    body = bytearray(data[:position])
    fake = (
        struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, count, count, record[5], record[6], 0)
        + b"XXXX"  # trailing bytes: comment length no longer reaches EOF
    )
    decoy = body.rfind(mark)
    body[decoy : decoy + 22] = struct.pack(
        "<4s4H2LH", b"PK\x05\x06", 0, 0, 1, 1, 46, 0, 10 + len(fake)
    )
    found, target = _read(bytes(body) + fake, tmp_path)
    assert found == "archive_too_many_entries"
    assert not (target / "objects").exists()


def test_zip64_locator_without_sentinels_does_not_bypass_the_bound(tmp_path):
    """Reviewer PoC 3: zipfile reads a ZIP64 locator even without 0xFFFF sentinels."""
    import struct

    count = 25_000
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for index in range(count):
            archive.writestr(f"{index:x}", b"")
    data = buffer.getvalue()
    position = data.rfind(b"PK\x05\x06")
    _, _, _, _, _, cd_size, cd_offset, _ = struct.unpack("<4s4H2LH", data[position : position + 22])
    body = data[:position]
    zip64 = struct.pack(
        "<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, count, count, cd_size, cd_offset
    )
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, len(body), 1)
    eocd = struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, 1, 1, 46, 0, 0)  # no sentinels
    assert len(zipfile.ZipFile(io.BytesIO(body + zip64 + locator + eocd)).infolist()) == count
    assert _read(body + zip64 + locator + eocd, tmp_path)[0] == "archive_too_many_entries"
