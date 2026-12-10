"""Cedar policy engine adapter (pure domain side, fail closed).

Wraps ``cedarpy`` so the rest of the code never touches the extension
directly. Any engine failure surfaces as ``PolicyEngineUnavailable`` and
callers must treat it as a deny; no code path returns ``allowed=True``
unless Cedar itself returned an Allow decision.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from cedarpy import (
    PolicySet,
    Schema,
    is_authorized_batch,
    policies_to_json_str,
    validate_policies,
)


class PolicyCompileError(ValueError):
    """Policy or schema text cannot be parsed or fails schema validation."""


class PolicyEngineUnavailable(RuntimeError):
    """The Cedar engine failed; the caller must treat this as deny."""


@dataclass(frozen=True)
class CompiledPolicySet:
    revision_digest: str
    policy_ids: tuple[str, ...]
    _handle: PolicySet = field(repr=False, compare=False)
    _schema: Schema = field(repr=False, compare=False)
    # Cedar internal id (``policyN``) -> ``@id`` annotation (or itself).
    _labels: Mapping[str, str] = field(repr=False, compare=False)


@dataclass(frozen=True)
class StageResult:
    stage: str
    allowed: bool
    reasons: tuple[str, ...]
    errors: tuple[str, ...]


def validate_policy_text(text: str, *, schema_text: str) -> tuple[str, ...]:
    """Return validation error messages (empty tuple means the text is valid)."""
    try:
        schema = Schema.from_str(schema_text)
        result = validate_policies(text, schema)
    except Exception as exc:
        raise PolicyCompileError(str(exc)) from exc
    if result.validation_passed:
        return ()
    messages = tuple(str(e.error) for e in result.errors)
    return messages or ("policy validation failed",)


def compile_policies(text: str, *, revision_digest: str, schema_text: str) -> CompiledPolicySet:
    errors = validate_policy_text(text, schema_text=schema_text)
    if errors:
        raise PolicyCompileError("\n".join(errors))
    try:
        schema = Schema.from_str(schema_text)
        handle = PolicySet.from_str(text)
        parsed = json.loads(policies_to_json_str(text))
    except Exception as exc:
        raise PolicyCompileError(str(exc)) from exc
    labels: dict[str, str] = {}
    seen: set[str] = set()
    for internal_id, body in parsed.get("staticPolicies", {}).items():
        label = (body.get("annotations") or {}).get("id") or internal_id
        if label in seen:
            raise PolicyCompileError(f"duplicate policy id: {label}")
        seen.add(label)
        labels[internal_id] = label
    return CompiledPolicySet(
        revision_digest=revision_digest,
        policy_ids=tuple(labels.values()),
        _handle=handle,
        _schema=schema,
        _labels=MappingProxyType(labels),
    )


# Cedar's policy-id position in error text: "error while evaluating policy `policyN`: ...".
# Anchored at the start so caller-controlled entity ids later in the message cannot match.
_POLICY_ERROR_PREFIX = re.compile(r"^(error while evaluating policy `)(policy\d+)(`)")


def _relabel(message: str, labels: Mapping[str, str]) -> str:
    return _POLICY_ERROR_PREFIX.sub(
        lambda m: m.group(1) + labels.get(m.group(2), m.group(2)) + m.group(3), message, count=1
    )


class CedarPolicyEngine:
    def authorize_stages(
        self,
        *,
        requests: tuple[dict[str, Any], ...],
        compiled: CompiledPolicySet,
        entities: list[dict[str, Any]],
    ) -> tuple[StageResult, ...]:
        """Evaluate all stage requests in one batch; results keep request order."""
        if not requests:
            return ()
        try:
            raw = is_authorized_batch(list(requests), compiled._handle, entities, compiled._schema)
            if len(raw) != len(requests):
                raise PolicyEngineUnavailable("cedar returned a mismatched result count")
            results = []
            for request, item in zip(requests, raw, strict=True):
                diagnostics = item.diagnostics
                errors = tuple(_relabel(str(e), compiled._labels) for e in diagnostics.errors)
                results.append(
                    StageResult(
                        stage=str((request.get("context") or {}).get("stage", "")),
                        # Cedar skips policies that error during evaluation, which
                        # would silently drop an erroring forbid. Any error => deny.
                        allowed=bool(item.allowed) and not errors,
                        reasons=tuple(compiled._labels.get(r, r) for r in diagnostics.reasons),
                        errors=errors,
                    )
                )
            return tuple(results)
        except PolicyEngineUnavailable:
            raise
        except Exception as exc:
            raise PolicyEngineUnavailable(str(exc)) from exc
