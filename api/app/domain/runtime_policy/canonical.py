"""Canonical serialization for immutable Runtime Policy revisions."""

import hashlib
import json

from pydantic import BaseModel, JsonValue

from app.domain.json_values import validate_json

# Policy models list fields added after the committed v1 baseline (b1e268a1) in
# ``POST_BASELINE_FIELDS``. While such a field holds its default it is left out
# of the canonical bytes, so revisions and Run snapshots hashed before the field
# existed keep verifying; a non-default value always participates. Fields of the
# baseline itself are never omitted, so no pre-existing digest changes.
POST_BASELINE_FIELDS_ATTR = "POST_BASELINE_FIELDS"


def canonical_policy_payload(model: BaseModel) -> dict[str, JsonValue]:
    dump = model.model_dump(mode="json")
    omitted = getattr(type(model), POST_BASELINE_FIELDS_ATTR, frozenset())
    body: dict[str, JsonValue] = {}
    for name, field in type(model).model_fields.items():
        value = getattr(model, name)
        if name in omitted and value == field.get_default(call_default_factory=True):
            continue
        body[name] = canonical_policy_payload(value) if isinstance(value, BaseModel) else dump[name]
    return body


def canonical_policy_bytes(
    schema_version: int,
    payload: BaseModel | dict[str, JsonValue],
) -> bytes:
    if isinstance(schema_version, bool) or schema_version < 1:
        raise ValueError("schema_version must be a positive integer")
    body = canonical_policy_payload(payload) if isinstance(payload, BaseModel) else payload
    validate_json(body, path="policy")
    try:
        serialized = json.dumps(
            {"schema_version": schema_version, "payload": body},
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except ValueError as exc:
        raise ValueError("policy values must be finite JSON") from exc
    return serialized.encode("utf-8")


def policy_digest(
    schema_version: int,
    payload: BaseModel | dict[str, JsonValue],
) -> str:
    digest = hashlib.sha256(canonical_policy_bytes(schema_version, payload)).hexdigest()
    return f"sha256:{digest}"


__all__ = ["canonical_policy_bytes", "canonical_policy_payload", "policy_digest"]
