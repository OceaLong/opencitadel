"""References to integration secrets stored encrypted in ``integration_secrets``.

An integration record (MCP ``url``/``headers``/``env`` values, ...) never holds
the credential itself once it has been externalized: it holds
``secret://<uuid>`` and the ciphertext lives in ``integration_secrets`` under the
deployment KEK. Only the credential proxy and the MCP runner startup path
resolve a reference into plaintext.
"""

from typing import Annotated
from uuid import UUID

from pydantic import Field

SECRET_REF_PREFIX = "secret://"
SECRET_REF_PATTERN = r"^secret://[0-9a-f-]{36}$"
# What read APIs show instead of a reference (the id is not disclosed). An
# update that sends this value back keeps the stored reference.
MASKED_SECRET_REF = "secret://****"

SecretRef = Annotated[str, Field(pattern=SECRET_REF_PATTERN)]


def secret_ref_for(secret_id: UUID) -> str:
    return f"{SECRET_REF_PREFIX}{secret_id}"


def looks_like_secret_ref(value: object) -> bool:
    """Any value in the reference namespace (well-formed or not)."""
    return isinstance(value, str) and value.startswith(SECRET_REF_PREFIX)


def is_secret_ref(value: object) -> bool:
    if not looks_like_secret_ref(value):
        return False
    try:
        secret_id_from_ref(value)  # type: ignore[arg-type]
    except ValueError:
        return False
    return True


def secret_id_from_ref(ref: str) -> UUID:
    if not ref.startswith(SECRET_REF_PREFIX):
        raise ValueError("not a secret reference")
    raw = ref[len(SECRET_REF_PREFIX) :]
    try:
        secret_id = UUID(raw)
    except ValueError:
        raise ValueError("malformed secret reference") from None
    if str(secret_id) != raw:
        raise ValueError("malformed secret reference")
    return secret_id


def validate_secret_ref_value(value: str) -> None:
    """A value in the ``secret://`` namespace must be a reference or its mask."""
    if looks_like_secret_ref(value) and value != MASKED_SECRET_REF and not is_secret_ref(value):
        raise ValueError("secret:// 引用格式无效")
