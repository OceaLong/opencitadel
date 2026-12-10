"""Integration-secret wiring (KEK cipher + UoW-backed store, credential proxy)."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from app.application.services.credential_proxy import CredentialProxy
from app.application.services.integration_secret_resolver import IntegrationSecretResolver
from app.application.services.integration_secret_service import (
    IntegrationSecretService,
    IntegrationSecretStore,
)
from app.domain.models.authorization import AuthorizationContext
from app.domain.repositories.uow import IUnitOfWork
from app.infrastructure.security.kek_cipher import kek_cipher_from_settings
from core.config import DeploymentSettings


def build_integration_secret_service(
    uow_factory: Callable[[], IUnitOfWork],
    settings: DeploymentSettings,
) -> IntegrationSecretService:
    """Empty ``SECRETS_KEK`` (development/test) fails at first use, not here."""

    @asynccontextmanager
    async def open_store() -> AsyncIterator[IntegrationSecretStore]:
        async with uow_factory() as uow:
            yield uow.integration_secret  # type: ignore[misc]

    return IntegrationSecretService(
        store_factory=open_store,
        cipher=kek_cipher_from_settings(
            kek=settings.secrets_kek,
            kek_id=settings.secrets_kek_id,
            previous=settings.secrets_previous_keks,
        ),
    )


def build_credential_proxy(
    uow_factory: Callable[..., IUnitOfWork],
    settings: DeploymentSettings,
) -> CredentialProxy:
    """Kernel-side resolution of ``secret://`` references at physical send.

    Reads run under a system authorization context: global integrations' secrets
    have no tenant owner, and the resolver itself enforces the exact owner
    scope of the integration holding each reference.
    """
    authorization = AuthorizationContext.system("credential-proxy")

    @asynccontextmanager
    async def open_store() -> AsyncIterator[IntegrationSecretStore]:
        async with uow_factory(authorization) as uow:
            yield uow.integration_secret  # type: ignore[misc]

    return CredentialProxy(
        resolver=IntegrationSecretResolver(
            store_factory=open_store,
            cipher=kek_cipher_from_settings(
                kek=settings.secrets_kek,
                kek_id=settings.secrets_kek_id,
                previous=settings.secrets_previous_keks,
            ),
        )
    )
