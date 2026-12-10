"""Immutable workspace Cedar policy revisions and their publish-time validation."""

from __future__ import annotations

import hashlib
import json
import re

from cedarpy import policies_to_json_str
from pydantic import Field

from app.domain.runtime_policy.canonical import policy_digest
from app.domain.runtime_policy.revision import _RevisionModel
from app.domain.services.policy.baseline import BUILTIN_POLICY_IDS, effective_policy_text
from app.domain.services.policy.engine import PolicyCompileError, validate_policy_text
from app.domain.services.policy.schema import CEDAR_SCHEMA_TEXT

CEDAR_TEXT_MAX_BYTES = 256 * 1024
CEDAR_SCHEMA_DIGEST = "sha256:" + hashlib.sha256(CEDAR_SCHEMA_TEXT.encode("utf-8")).hexdigest()

_DIGEST_PATTERN = r"^sha256:[0-9a-f]{64}$"
# Cedar names policies ``policyN`` by position; messages are relabelled to ``@id``.
_INTERNAL_ID = re.compile(r"`(policy\d+)`")


class CedarPolicyRevision(_RevisionModel):
    text: str = Field(min_length=1)
    schema_digest: str = Field(pattern=_DIGEST_PATTERN)


def cedar_revision_digest(text: str, *, schema_digest: str = CEDAR_SCHEMA_DIGEST) -> str:
    """Content address of a revision: the same text against a new schema is a new revision."""
    return policy_digest(1, {"schema_digest": schema_digest, "text": text})


def _position(internal_id: str) -> int:
    return int(internal_id.removeprefix("policy"))


def validate_cedar_text(text: str) -> tuple[str, ...]:
    """Return every publish-blocking problem; an empty tuple means publishable.

    Besides parsing and schema validation, each policy must carry a unique
    non-blank ``@id``: decisions report matched policies by ``@id`` and those
    reasons must stay stable across revisions (Cedar's positional ``policyN``
    ids shift whenever a policy is inserted).
    """
    size = len(text.encode("utf-8"))
    if size > CEDAR_TEXT_MAX_BYTES:
        return (f"policy text is {size} bytes; the limit is {CEDAR_TEXT_MAX_BYTES} bytes",)
    try:
        parsed = json.loads(policies_to_json_str(text))
    except ValueError as exc:  # cedarpy reports parse failures as ValueError
        return (f"policy parse error: {exc}",)
    errors: list[str] = []
    if parsed.get("templates") or parsed.get("templateLinks"):
        errors.append("policy templates are not supported; write static policies")
    static: dict = parsed.get("staticPolicies") or {}
    if not static and not parsed.get("templates"):
        errors.append("policy text must contain at least one policy")
    labels: dict[str, str] = {}
    for internal_id in sorted(static, key=_position):
        label = ((static[internal_id].get("annotations") or {}).get("id") or "").strip()
        if not label:
            errors.append(f"policy #{_position(internal_id) + 1} has no @id annotation")
            continue
        if label in labels.values():
            errors.append(f"duplicate policy @id `{label}`")
        if label in BUILTIN_POLICY_IDS:
            # The workspace text is appended to the built-in text at runtime.
            errors.append(f"policy @id `{label}` collides with a built-in policy @id")
        labels[internal_id] = label
    try:
        messages = validate_policy_text(text, schema_text=CEDAR_SCHEMA_TEXT)
    except PolicyCompileError as exc:
        messages = (str(exc),)
    errors.extend(
        sorted(
            _INTERNAL_ID.sub(lambda m: f"`{labels.get(m.group(1), m.group(1))}`", message)
            for message in messages
        )
    )
    if not errors:
        errors.extend(_composite_errors(text))
    return tuple(errors)


def _composite_errors(text: str) -> list[str]:
    """The workspace text must also compile appended to every built-in text."""
    found: list[str] = []
    for tiers in ("baseline", "template"):
        for family in ("tool", "remediation"):
            composite = effective_policy_text(tiers=tiers, family=family, workspace_text=text)
            try:
                messages = validate_policy_text(composite, schema_text=CEDAR_SCHEMA_TEXT)
            except PolicyCompileError as exc:
                messages = (str(exc),)
            found.extend(
                f"policy does not compile with the built-in {tiers}/{family} policies: {message}"
                for message in messages
            )
    return sorted(set(found))


__all__ = [
    "CEDAR_SCHEMA_DIGEST",
    "CEDAR_TEXT_MAX_BYTES",
    "CedarPolicyRevision",
    "cedar_revision_digest",
    "validate_cedar_text",
]
