"""Typed, atomic initial Runtime Policy seed for the migration process."""

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.domain.models.authorization import AuthorizationContext
from app.domain.runtime_policy import (
    OperationsPolicy,
    SandboxOperationsPolicy,
    initial_execution_policy,
)
from app.infrastructure.repositories.postgres_runtime_policy_repository import (
    PostgresRuntimePolicyRepository,
)
from core.config import DeploymentSettings, sqlalchemy_sync_migration_database_uri


def initial_operations_policy(settings: DeploymentSettings) -> OperationsPolicy:
    """Greenfield Operations Policy; deployment values seed the sandbox runtime."""
    return OperationsPolicy(
        sandbox=SandboxOperationsPolicy(
            runtime_class_name=settings.sandbox_runtime_class_name.strip(),
            runtime_class_user_namespaces=settings.sandbox_runtime_class_user_namespaces,
            chromium_sandbox=settings.sandbox_chromium_sandbox,
        )
    )


async def seed_runtime_policy_heads(settings: DeploymentSettings) -> bool:
    sync_url = make_url(sqlalchemy_sync_migration_database_uri(settings))
    async_url = sync_url.set(drivername="postgresql+asyncpg")
    engine = create_async_engine(async_url, pool_pre_ping=True, hide_parameters=True)
    sessions = async_sessionmaker(
        engine,
        expire_on_commit=False,
        info={
            "database_authorization_signing_secret": (
                settings.database_authorization_signing_secret
            ),
        },
    )
    repository = PostgresRuntimePolicyRepository(
        session_factory=sessions,
        authorization=AuthorizationContext.system("migration:runtime-policy-seed"),
    )
    try:
        return await repository.seed_if_missing(
            execution_policy=initial_execution_policy(),
            operations_policy=initial_operations_policy(settings),
            actor="migration:runtime-policy-seed",
            note="greenfield initial Runtime Policy",
        )
    finally:
        await engine.dispose()


__all__ = ["initial_operations_policy", "seed_runtime_policy_heads"]
