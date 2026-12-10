"""PostgreSQL proofs for Cedar publication and pre-governance revision digests."""

import asyncio
import json
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.domain.models.authorization import AuthorizationContext
from app.domain.runtime_policy import (
    CEDAR_SCHEMA_DIGEST,
    ExecutionPolicy,
    GovernanceExecutionPolicy,
    RuntimePolicyHeadConflictError,
    RuntimePolicyUnavailableError,
    cedar_revision_digest,
    policy_digest,
)
from app.infrastructure.repositories.postgres_runtime_policy_repository import (
    PostgresRuntimePolicyRepository,
)
from app.infrastructure.security.db_authorization import configure_sync_system_authorization
from core.config import load_deployment_settings, sqlalchemy_sync_migration_database_uri
from tests.app.domain.runtime_policy.test_post_baseline_digest import (
    BASELINE_EXECUTION,
    BASELINE_EXECUTION_DIGEST,
)
from tests.app.execution_test_support import authenticated_session_factory
from tests.app.infrastructure.repositories.test_postgres_runtime_policy_repository import (
    _seed_policy_head,
)

pytestmark = pytest.mark.usefixtures("postgres_integration")


@pytest.fixture
async def repository():
    _seed_policy_head()
    settings = load_deployment_settings()
    engine = create_async_engine(settings.sqlalchemy_database_uri)
    try:
        yield PostgresRuntimePolicyRepository(
            session_factory=authenticated_session_factory(
                engine, signing_secret=settings.session_secret
            ),
            authorization=AuthorizationContext.system("runtime-policy-cedar-test"),
        )
    finally:
        await engine.dispose()


def _cedar_text() -> str:
    return (
        f'@id("publication.{uuid4().hex}")\n'
        'permit(principal, action, resource) when { context.stage == "invoke" };\n'
    )


def _referencing(policy: ExecutionPolicy, digest: str) -> ExecutionPolicy:
    return policy.model_copy(
        update={"governance": GovernanceExecutionPolicy(cedar_revision_digest=digest)}
    )


async def _publish(repository, policy_text: str, *, head_version: int, revision_id):
    digest = cedar_revision_digest(policy_text)
    return await repository.publish_cedar_and_activate_execution(
        text=policy_text,
        schema_digest=CEDAR_SCHEMA_DIGEST,
        cedar_digest=digest,
        policy=_referencing(ExecutionPolicy(), digest),
        expected_head_version=head_version,
        expected_active_revision_id=revision_id,
        actor="cedar-admin",
        note="publication test",
    )


async def test_revision_stored_at_b1e268a1_still_loads(repository) -> None:
    stored = BASELINE_EXECUTION  # exactly the committed-baseline revision shape
    legacy_digest = policy_digest(1, stored)  # the baseline's canonical bytes
    assert legacy_digest == BASELINE_EXECUTION_DIGEST
    legacy_id = uuid4()
    settings = load_deployment_settings()
    engine = create_engine(sqlalchemy_sync_migration_database_uri(settings))
    try:
        with engine.begin() as connection:
            configure_sync_system_authorization(
                connection, actor="legacy-revision-seed", signing_secret=settings.session_secret
            )
            connection.execute(
                text(
                    "INSERT INTO execution_policy_revisions "
                    "(id, schema_version, payload, digest, created_by, note) "
                    "VALUES (:id, 1, CAST(:payload AS jsonb), :digest, 'seed', 'legacy')"
                ),
                {"id": legacy_id, "payload": json.dumps(stored), "digest": legacy_digest},
            )
            connection.execute(
                text(
                    "UPDATE runtime_policy_heads SET execution_revision_id = :id "
                    "WHERE id = 'global'"
                ),
                {"id": legacy_id},
            )
    finally:
        engine.dispose()

    active = (await repository.load_active_pair()).execution
    assert active.revision.id == legacy_id
    assert active.revision.digest == legacy_digest
    assert active.revision.policy.governance == GovernanceExecutionPolicy()


async def test_concurrent_identical_publish_has_one_winner_and_one_row(repository) -> None:
    active = (await repository.load_active_pair()).execution
    policy_text = _cedar_text()

    results = await asyncio.gather(
        *(
            _publish(
                repository,
                policy_text,
                head_version=active.head.version,
                revision_id=active.revision.id,
            )
            for _ in range(2)
        ),
        return_exceptions=True,
    )

    winners = [r for r in results if not isinstance(r, BaseException)]
    losers = [r for r in results if isinstance(r, BaseException)]
    assert len(winners) == 1
    assert [type(error) for error in losers] == [RuntimePolicyHeadConflictError]
    stored = await repository.load_cedar_revision(cedar_revision_digest(policy_text))
    assert stored.id == winners[0][0].id


async def test_republishing_identical_text_reuses_the_row(repository) -> None:
    active = (await repository.load_active_pair()).execution
    policy_text = _cedar_text()
    first, after_first = await _publish(
        repository, policy_text, head_version=active.head.version, revision_id=active.revision.id
    )
    second, _ = await _publish(
        repository,
        policy_text,
        head_version=after_first.head.version,
        revision_id=after_first.revision.id,
    )
    assert second.id == first.id


async def test_head_cas_failure_leaves_no_cedar_row(repository) -> None:
    active = (await repository.load_active_pair()).execution
    policy_text = _cedar_text()

    with pytest.raises(RuntimePolicyHeadConflictError):
        await _publish(
            repository,
            policy_text,
            head_version=active.head.version + 1,
            revision_id=active.revision.id,
        )

    with pytest.raises(RuntimePolicyUnavailableError):
        await repository.load_cedar_revision(cedar_revision_digest(policy_text))
    assert (await repository.load_active_pair()).execution.head == active.head
