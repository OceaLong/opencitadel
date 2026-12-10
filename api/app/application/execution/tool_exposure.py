"""Per-round tool exposure plan and the deterministic lexical ``tool_search``.

Core tools are exposed every round; deferred tools (MCP/A2A and the platform
tools the tier map marks deferred) are exposed only after a ``tool_search``
hit recorded on the Run (``RunState.exposed_deferred_tools``). Tiering is
enabled only when the deferred tools reach ``tool_search_threshold`` or the
whole catalog's schema estimate exceeds ``tool_schema_budget_tokens``; a small
catalog is exposed whole, without the search tool itself (zero cost).
"""

from __future__ import annotations

import hashlib
import logging
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from app.application.execution.context_lookup import terms
from app.application.execution.system_prompt import DEFERRED_CATALOG_LIMIT
from app.domain.execution.context import RunExecutionContext
from app.domain.execution.context_models import ExposureSet
from app.domain.execution.family import RunFamily
from app.domain.execution.serialization import canonical_json_bytes
from app.domain.models.tool_policy import ExposureTier, ToolDescriptor, ToolEffect
from app.domain.services.tools.capability_policy import effective_exposure_tier
from app.domain.services.tools.plan_tool import PLAN_PACK, PLAN_WRITE
from app.domain.services.tools.tool_search_tool import TOOL_SEARCH_LIMIT, TOOL_SEARCH_PACK

logger = logging.getLogger(__name__)

if TYPE_CHECKING:  # tool_catalog imports ExposurePlan from here
    from app.application.execution.tool_catalog import CatalogSnapshot, ToolDefinition

ExposureReason = Literal["full", "budget", "threshold", "plan_required"]

# ``model.call`` / ``context.prepare`` input override of round 0 when the frozen
# policy requires a plan first (P3-08); set only by the v3 planner.
PLAN_REQUIRED = "plan_required"

# Planners (pinned ``planner_version``) that turn tool_search hits into
# ``RecordToolExposure``; only their Runs tier the catalog.
EXPOSURE_RECORDING_PLANNERS = frozenset({"agent.v3", "agent.v4", "agent.v5"})
_QUERY_MAX_CHARS = 512
_DESCRIPTION_MAX_CHARS = 200


@dataclass(frozen=True)
class ExposurePlan:
    """Which tools one model round sees, and why.

    ``core``: exposed every round (under ``full``: every exposed tool);
    ``deferred_hit``: deferred tools exposed by earlier search hits;
    ``deferred_catalog``: ``(name, one-line description)`` of the deferred
    tools not exposed yet, by name; ``deferred_packs``: ``(name, tool pack)``
    of the same entries (the system prompt counts a long catalog by pack).
    """

    core: tuple[str, ...]
    deferred_hit: tuple[str, ...]
    deferred_catalog: tuple[tuple[str, str], ...]
    reason: ExposureReason
    deferred_packs: tuple[tuple[str, str], ...] = ()
    # Names of ``deferred_catalog`` entries whose effect is read-only: the
    # plan_required round lists only these (a derived index, not plan identity).
    deferred_read_only: frozenset[str] = field(default=frozenset(), compare=False)
    # The Run must plan first but ``plan_write`` is not in its roster: the gate
    # is off for the round (public note only, never plan identity).
    plan_gate_unavailable: bool = field(default=False, compare=False)

    @property
    def exposed(self) -> frozenset[str]:
        return frozenset(self.core) | frozenset(self.deferred_hit)


@dataclass(frozen=True)
class _Entry:
    name: str
    schema: dict[str, Any]
    pack: str
    tier: ExposureTier
    read_only: bool = False


def estimate_schema_tokens(schemas: Sequence[dict]) -> int:
    """Token estimate of tool schemas, method ``utf8-bytes-div4-v1``.

    ``ceil(len(canonical_json_bytes(schemas)) / 4)``. The context compiler's
    ``utf8-byte-upper-v1`` (one token per byte) is a hard upper bound for
    input budgets; ``tool_schema_budget_tokens`` is a token budget, and one
    token per byte would tier even a platform-only catalog (~16 KB).
    """
    return -(-len(canonical_json_bytes(list(schemas))) // 4)


def plan_exposure(
    descriptors: Sequence[ToolDescriptor],
    *,
    exposed_hits: Collection[str],
    budget_tokens: int,
    threshold: int,
) -> ExposurePlan:
    return _plan(
        [_descriptor_entry(item) for item in descriptors],
        exposed_hits=exposed_hits,
        budget_tokens=budget_tokens,
        threshold=threshold,
    )


def search_tools(
    descriptors: Sequence[ToolDescriptor], query: str, *, limit: int
) -> tuple[str, ...]:
    """Deferred tools matching ``query``, best first: ``(-matched terms, name)``.

    Same tokenizer as context lookup (NFKC casefold words + CJK bigrams) over
    the tool name, description and parameter names. No model, no embedding.
    """
    query_terms = terms(query.strip()[:_QUERY_MAX_CHARS])
    if not query_terms:
        return ()
    limit = max(1, min(limit, TOOL_SEARCH_LIMIT))
    scored = []
    for entry in (_descriptor_entry(item) for item in descriptors):
        if entry.tier != ExposureTier.DEFERRED:
            continue
        function = _function(entry.schema)
        parameters = function.get("parameters")
        properties = parameters.get("properties") if isinstance(parameters, dict) else None
        text = " ".join(
            (
                entry.name,
                str(function.get("description") or ""),
                " ".join(properties) if isinstance(properties, dict) else "",
            )
        )
        score = len(query_terms & terms(text))
        if score:
            scored.append((-score, entry.name))
    return tuple(name for _, name in sorted(set(scored))[:limit])


def expose_snapshot(
    snapshot: CatalogSnapshot,
    *,
    exposed_hits: Collection[str],
    budget_tokens: int,
    threshold: int,
    tiered: bool = True,
) -> CatalogSnapshot:
    """The snapshot's definitions this round exposes, in catalog order, with its plan.

    Each definition's ``exposure_tier`` is set to the effective tier (derived
    from the recorded contract, so live, isolated and replayed catalogs agree).
    ``tiered=False`` (a Run whose planner never records exposure) always
    exposes the whole catalog without ``tool_search``.
    """
    entries = [_definition_entry(item) for item in snapshot.definitions]
    plan = _plan(
        entries,
        exposed_hits=exposed_hits,
        budget_tokens=budget_tokens,
        threshold=threshold,
        tiered=tiered,
    )
    exposed = plan.exposed
    definitions = tuple(
        definition.model_copy(update={"exposure_tier": entry.tier.value})
        if definition.exposure_tier != entry.tier.value
        else definition
        for definition, entry in zip(snapshot.definitions, entries, strict=True)
        if definition.name in exposed
    )
    return snapshot.model_copy(update={"definitions": definitions, "exposure": plan})


def plan_write_available(snapshot: CatalogSnapshot) -> bool:
    """``plan_write`` is one of the round's exposed definitions (the only way a
    gated round can meet the requirement: the gate keeps read-only deferred
    tools only, and ``plan_write`` is ``kernel_state``)."""
    return any(
        definition.contract is not None
        and definition.contract.pack == PLAN_PACK
        and definition.contract.name == PLAN_WRITE
        for definition in snapshot.definitions
    )


def plan_required_snapshot(snapshot: CatalogSnapshot) -> CatalogSnapshot:
    """Round 0 of a Run that must plan first: ``plan_write`` and read-only tools only.

    Applied on top of the round's exposure (a tiered catalog stays tiered:
    hits and ``tool_search`` survive when read-only; the deferred listing keeps
    read-only entries only). The effect and identity
    come from each definition's recorded contract; a definition without one is
    never exposed here. The fingerprint is the unfiltered roster's, as for
    every exposure plan, so tool calls bind to the same catalog.

    Safety net: when ``plan_write`` is not in the round's roster (e.g. a
    replayed or isolated catalog), the requirement cannot be met and restricting the round
    would leave the Run read-only for good. The gate is then off: the round
    sees its whole exposure, logged and noted in the public exposure block
    (the planner already never counts such a round as a skipped plan).
    """
    if not plan_write_available(snapshot):
        logger.warning("plan_required gate off: plan_write is not in the Run's tool roster")
        base = snapshot.exposure
        if base is None:
            return snapshot
        return snapshot.model_copy(update={"exposure": replace(base, plan_gate_unavailable=True)})
    kept = tuple(
        definition
        for definition in snapshot.definitions
        if definition.contract is not None
        and (
            definition.contract.policy.effect == ToolEffect.READ_ONLY
            or (definition.contract.pack == PLAN_PACK and definition.contract.name == PLAN_WRITE)
        )
    )
    base = snapshot.exposure
    if base is None:
        return snapshot.model_copy(update={"definitions": kept})
    names = {definition.name for definition in kept}
    searchable = any(definition.contract.pack == TOOL_SEARCH_PACK for definition in kept)
    # Only read-only deferred tools may be found and exposed this round.
    listed = base.deferred_read_only if searchable else frozenset()
    plan = ExposurePlan(
        core=tuple(name for name in base.core if name in names),
        deferred_hit=tuple(name for name in base.deferred_hit if name in names),
        deferred_catalog=tuple(item for item in base.deferred_catalog if item[0] in listed),
        reason="plan_required",
        deferred_packs=tuple(item for item in base.deferred_packs if item[0] in listed),
        deferred_read_only=listed,
    )
    return snapshot.model_copy(update={"definitions": kept, "exposure": plan})


def plan_required_applies(agent, *, max_rounds: int, plan_head) -> bool:
    """``policy.agent.plan_required`` restricts tool rounds while no plan is recorded.

    ``max_rounds`` is the Run's effective round limit (a delegated child's
    ``max_rounds`` narrows ``max_iterations``); the gate applies above
    ``plan_threshold_rounds``. One predicate for the v3 planner (which sets the
    round's ``exposure_override``) and the tool_search assembly.
    """
    return agent.plan_required and max_rounds > agent.plan_threshold_rounds and plan_head is None


def plan_gate_active(run: RunExecutionContext, payload) -> bool:
    """Whether the Run's current tool round is plan-gated, from the Activity's own view.

    Plan versions are recorded only between rounds, so ``run.plan_head`` during a
    round is the head its model call was gated by. ``payload`` is the Run input
    (a delegated child's ``_delegation.max_rounds``); only plan-recording pins.
    """
    if not records_exposure(run) or run.policy_snapshot.family_policy.kind != "agent":
        return False
    agent = run.policy_snapshot.family_policy.agent
    delegation = payload.get("_delegation") if isinstance(payload, dict) else None
    narrowed = delegation.get("max_rounds") if isinstance(delegation, dict) else None
    max_rounds = (
        min(narrowed, agent.max_iterations)
        if type(narrowed) is int and narrowed >= 1
        else agent.max_iterations
    )
    return plan_required_applies(agent, max_rounds=max_rounds, plan_head=run.plan_head)


def round_snapshot(snapshot: CatalogSnapshot, input_payload) -> CatalogSnapshot:
    """The catalog one round's ``context.prepare`` and ``model.call`` both see."""
    if isinstance(input_payload, dict) and input_payload.get("exposure_override") == PLAN_REQUIRED:
        return plan_required_snapshot(snapshot)
    return snapshot


def _plan(
    entries: Sequence[_Entry],
    *,
    exposed_hits: Collection[str],
    budget_tokens: int,
    threshold: int,
    tiered: bool = True,
) -> ExposurePlan:
    searchable = tiered and any(entry.pack == TOOL_SEARCH_PACK for entry in entries)
    deferred = [entry for entry in entries if entry.tier == ExposureTier.DEFERRED]
    reason: ExposureReason | None = None
    if searchable and deferred:
        if len(deferred) >= threshold:
            reason = "threshold"
        elif estimate_schema_tokens([entry.schema for entry in entries]) > budget_tokens:
            reason = "budget"
    if reason is None:
        return ExposurePlan(
            core=tuple(entry.name for entry in entries if entry.pack != TOOL_SEARCH_PACK),
            deferred_hit=(),
            deferred_catalog=(),
            reason="full",
        )
    deferred_names = {entry.name for entry in deferred}
    hits = tuple(dict.fromkeys(name for name in exposed_hits if name in deferred_names))
    hit_set = set(hits)
    unexposed = [entry for entry in deferred if entry.name not in hit_set]
    return ExposurePlan(
        core=tuple(entry.name for entry in entries if entry.tier == ExposureTier.CORE),
        deferred_hit=hits,
        deferred_catalog=tuple(
            sorted(
                (entry.name, _one_line(_function(entry.schema).get("description")))
                for entry in unexposed
            )
        ),
        reason=reason,
        deferred_packs=tuple(sorted((entry.name, entry.pack) for entry in unexposed)),
        deferred_read_only=frozenset(entry.name for entry in unexposed if entry.read_only),
    )


def exposure_set(plan: ExposurePlan) -> ExposureSet:
    """The manifest/public view of one plan (tiers already effective, see ``_plan``)."""
    return ExposureSet(core=plan.core, deferred_hit=plan.deferred_hit, reason=plan.reason)


# Hard cap of the public ``exposure`` block (canonical JSON bytes): it rides on
# the context preparation's ActivityCompleted event (64 KiB payload cap).
PUBLIC_EXPOSURE_MAX_BYTES = 16 * 1024


def public_exposure(plan: ExposurePlan, *, round_index: int | None) -> dict[str, Any]:
    """The bounded, public view of one round's plan (Activity data, never model-visible).

    Exposed names, ``tool_search`` hits, unexposed deferred tools counted by
    pack, a digest of the whole unexposed catalog, and the unexposed entries
    themselves -- with descriptions only when the catalog is short enough to
    be listed in the prompt (≤ ``DEFERRED_CATALOG_LIMIT``), names otherwise.
    Over ``PUBLIC_EXPOSURE_MAX_BYTES`` the name lists are cut from the end
    (catalog first, then core, then hits); ``truncated`` counts what was cut.
    """
    packs = dict(plan.deferred_packs)
    listed = len(plan.deferred_catalog) <= DEFERRED_CATALOG_LIMIT
    lists = {
        "core": list(plan.core),
        "deferred_hit": list(plan.deferred_hit),
        "deferred_catalog": [
            {"name": name, "description": description} if listed else {"name": name}
            for name, description in plan.deferred_catalog
        ],
    }
    block = {
        "round": round_index,
        "reason": plan.reason,
        "deferred_total": len(plan.deferred_catalog),
        "deferred_by_pack": [
            {"pack": pack, "count": count}
            for pack, count in sorted(
                Counter(packs.get(name, "other") for name, _ in plan.deferred_catalog).items()
            )
        ],
        "catalog_digest": hashlib.sha256(
            canonical_json_bytes([list(entry) for entry in plan.deferred_catalog])
        ).hexdigest(),
        **lists,
        "truncated": 0,
    }
    if plan.plan_gate_unavailable:
        block["plan_gate"] = "unavailable"

    def size(candidate):
        return len(canonical_json_bytes(candidate))

    dropped = 0
    for key in ("deferred_catalog", "core", "deferred_hit"):
        if size({**block, "truncated": dropped}) <= PUBLIC_EXPOSURE_MAX_BYTES:
            break
        values = block[key]
        low, high = 0, len(values)
        # Largest prefix that fits (the count digits are bounded by the total).
        while low < high:
            keep = (low + high + 1) // 2
            trial = {**block, key: values[:keep], "truncated": dropped + len(values) - keep}
            if size(trial) <= PUBLIC_EXPOSURE_MAX_BYTES:
                low = keep
            else:
                high = keep - 1
        dropped += len(values) - low
        block[key] = values[:low]
    block["truncated"] = dropped
    return block


def system_prompt_catalog(plan: ExposurePlan | None) -> dict[str, Any]:
    """Platform prompt arguments for one round's plan (``context_system_prompt``).

    Only a tiered plan lists its unexposed deferred tools; an untiered (full)
    round, a replayed/isolated catalog (no plan) or a Run without tools keeps
    the released prompt bytes.
    """
    if plan is None or plan.reason == "full":
        return {}
    return {"deferred_catalog": plan.deferred_catalog, "deferred_packs": dict(plan.deferred_packs)}


def records_exposure(run: RunExecutionContext) -> bool:
    """Whether the Run's pinned planner records ``tool_search`` hits (Agent v3-v5).

    Only those Runs tier their catalog; v1/v2-pinned and unpinned Runs keep
    their released behaviour (the whole catalog, no ``tool_search``).
    """
    pin = run.definition_pin
    return (
        pin is not None
        and pin.family == RunFamily.AGENT
        and pin.planner_version in EXPOSURE_RECORDING_PLANNERS
    )


def not_exposed_message(name: str) -> str:
    """Model-visible text for a call to a deferred tool this round does not expose."""
    return f"tool {name} is not exposed in this round; call tool_search first"


def _descriptor_entry(descriptor: ToolDescriptor) -> _Entry:
    return _Entry(
        name=descriptor.name,
        schema=descriptor.schema,
        pack=descriptor.tool_pack,
        tier=effective_exposure_tier(
            descriptor.name, tool_pack=descriptor.tool_pack, policy=descriptor.policy
        ),
        read_only=descriptor.policy.effect == ToolEffect.READ_ONLY,
    )


def _definition_entry(definition: ToolDefinition) -> _Entry:
    contract = definition.contract
    if contract is None:
        return _Entry(
            name=definition.name,
            schema=definition.tool_schema,
            pack="",
            tier=ExposureTier(definition.exposure_tier),
        )
    return _Entry(
        name=definition.name,
        schema=definition.tool_schema,
        pack=contract.pack,
        tier=effective_exposure_tier(
            contract.name, tool_pack=contract.pack, policy=contract.policy
        ),
        read_only=contract.policy.effect == ToolEffect.READ_ONLY,
    )


def _function(schema: dict[str, Any]) -> dict[str, Any]:
    function = schema.get("function")
    return function if isinstance(function, dict) else {}


def _one_line(description: object) -> str:
    text = " ".join(str(description or "").split())
    return text[:_DESCRIPTION_MAX_CHARS]


__all__ = [
    "EXPOSURE_RECORDING_PLANNERS",
    "PLAN_REQUIRED",
    "ExposurePlan",
    "ExposureReason",
    "estimate_schema_tokens",
    "expose_snapshot",
    "exposure_set",
    "not_exposed_message",
    "plan_exposure",
    "plan_gate_active",
    "plan_required_applies",
    "plan_required_snapshot",
    "plan_write_available",
    "public_exposure",
    "records_exposure",
    "round_snapshot",
    "search_tools",
    "system_prompt_catalog",
]
