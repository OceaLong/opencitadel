from datetime import datetime

from pydantic import BaseModel, Field

from app.domain.models.service_api_key import ServiceApiKey


class CreateServiceApiKeyRequest(BaseModel):
    name: str
    # Required for every new key: a2a:invoke, runs:read, approvals:decide or
    # kb:read:{id}. Unknown scopes are rejected.
    scopes: list[str] = Field(min_length=1)
    # Bind the key to one team the creator belongs to; omitted = personal only.
    team_id: str | None = None


class ServiceApiKeyResponse(BaseModel):
    id: str
    name: str
    prefix: str
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    created_at: datetime
    scopes: list[str] = []
    team_id: str | None = None
    # Minted before scopes existed: full pre-upgrade behaviour; narrow it.
    legacy_full: bool = False

    @classmethod
    def from_domain(cls, key: ServiceApiKey) -> "ServiceApiKeyResponse":
        return cls(
            id=key.id,
            name=key.name,
            prefix=key.prefix,
            last_used_at=key.last_used_at,
            revoked_at=key.revoked_at,
            created_at=key.created_at,
            scopes=list(key.scopes),
            team_id=key.team_id,
            legacy_full=key.legacy_full,
        )


class CreatedServiceApiKeyResponse(ServiceApiKeyResponse):
    plaintext: str


class ListServiceApiKeysResponse(BaseModel):
    keys: list[ServiceApiKeyResponse]
