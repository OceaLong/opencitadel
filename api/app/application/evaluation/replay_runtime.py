"""Trusted replay dispatch before real catalog construction, memory recall or invocation."""

import hashlib
import json
from uuid import NAMESPACE_URL, UUID, uuid5

from app.application.evaluation.replay_adapter import ReplayAdapter
from app.application.execution.tool_catalog import (
    CatalogSnapshot,
    ToolDefinition,
    policy_definition_fields,
)
from app.domain.evaluation.errors import ReplayMismatch
from app.domain.evaluation.recording import align_code_sub_invocations
from app.domain.execution.tool_contract import execution_contract
from app.domain.services.tools.code_execute_tool import CODE_EXECUTE_TOOL_NAME

# Activity retry policy allows at most 10 retries; the bound only limits the search.
_MAX_ACTIVITY_ATTEMPTS = 32
# Planner bound on tool calls per round batch (decisions: tool:{round}:{n}:{call_id}).
_MAX_CALLS_PER_ROUND = 16


def _activity_attempt(run_id, request, key):
    """The attempt whose planner identity (decisions.base.activity_identity) is this Activity."""
    name = f"opencitadel:{run_id}:activity:{request.generation}:{key}"
    for attempt in range(_MAX_ACTIVITY_ATTEMPTS):
        identity = uuid5(NAMESPACE_URL, name if attempt == 0 else f"{name}:attempt:{attempt}")
        if identity == request.activity_id:
            return attempt
    raise ReplayMismatch("call_identity_unverified")


async def _replay_case(access):
    """(case key, repetition) of the batch result this replay Run was admitted for."""
    from uuid import UUID

    source = str(access.admission.get("source_entity_id") or "")
    result_id, _, _attempt = source.partition(":")
    try:
        result = UUID(result_id)
    except ValueError as error:
        raise ReplayMismatch("cassette_case_unknown") from error
    case = await access.repo.replay_case(access.scope, result)
    if case is None:
        raise ReplayMismatch("cassette_case_unknown")
    return case


# PolicyEvaluated tier -> verdict outcome (the planner routes a frozen call by it).
_TIER_OUTCOMES = {"T0": "allow", "T1": "require_approval", "T2": "require_approval"}


def _replay_authority(access):
    """Invocation authority of a replay Run: its recording binding, never a live grant.

    Replayed tool calls are served by ``ReplayRuntime.tool`` and never reach the
    live send-time authority check; the epoch only binds frozen subjects to this
    recording version and admitted configuration.
    """
    from app.domain.evaluation.configuration import digest

    return {
        "scope": access.scope.model_dump(mode="json"),
        "authorization_epoch": digest(
            {
                "kind": "evaluation_replay",
                "recording_version": str(access.manifest.id),
                "config_fingerprint": access.admission.get("config_fingerprint"),
            }
        ),
    }


def recorded_decisions(manifest) -> dict:
    """tool name -> the policy tiers recorded on its slots (manifest v2; empty for v1)."""
    decisions: dict[str, set] = {}
    for slot in manifest.slots:
        if slot.policy_decision is not None:
            decisions.setdefault(slot.tool, set()).add(slot.policy_decision.tier)
    return decisions


def _drift_checked_policy(manifest, current):
    """The CURRENT policy verdict, checked against the decision recorded for the tool.

    Replay never substitutes the recorded verdict: the current Run policy decides,
    exactly as in a live Run, and any difference in outcome or tier from the recorded
    decision is ``ReplayMismatch("policy_drift")`` (a policy regression the gate must
    catch). A tool without a recorded decision (v1 manifest, or never called while
    recording) keeps the current verdict; its call then has no recorded slot to
    replay and fails closed there.
    """
    recorded = recorded_decisions(manifest)

    async def evaluate(subject, contract, arguments):
        decision = await current(subject, contract, arguments)
        tiers = recorded.get(contract.name)
        if tiers and (
            tiers != {decision.tier}
            or decision.outcome != _TIER_OUTCOMES.get(decision.tier.value, "deny")
        ):
            raise ReplayMismatch(
                "policy_drift",
                detail={
                    "tool": contract.name,
                    "recorded": sorted(tier.value for tier in tiers),
                    "current": decision.tier.value,
                    "outcome": decision.outcome,
                },
            )
        return decision

    return evaluate


def _code_invocation_id(request):
    """The replaying code_execute call's invocation id (its frozen subject, else the Activity)."""
    subject = request.input_payload.get("subject")
    if isinstance(subject, dict) and subject.get("invocation_id"):
        try:
            return UUID(str(subject["invocation_id"]))
        except ValueError as error:
            raise ReplayMismatch("call_identity_unverified") from error
    return request.activity_id


def _replayed_code_execute(value, request):
    """A recorded code_execute result, its callbacks re-keyed onto this call (P3-09).

    The script never runs again and no callback reaches a tool: the recorded
    ``sub_invocations`` are served as recorded, aligned on
    ``(code_invocation_id, ordinal)`` of the replaying invocation.
    """
    if not isinstance(value, dict) or "sub_invocations" not in value:
        # The recording selection kept only the ToolResult fields.
        return value
    code_invocation_id = _code_invocation_id(request)
    try:
        aligned = align_code_sub_invocations(value["sub_invocations"], code_invocation_id)
    except (TypeError, ValueError) as error:
        raise ReplayMismatch("code_sub_invocations_invalid") from error
    return {**value, "sub_invocations": aligned}


class ReplaySourceNotProjected(TimeoutError):
    """The replayed call's parent model step is not projected yet (transient).

    The kernel runs projectors and activity lanes concurrently: a tool Activity may
    be claimed before the projector has written its parent step. As a TimeoutError
    the activity worker defers the claim with backoff (no attempt consumed) instead
    of settling a spurious REPLAY_MISMATCH.
    """


def _definition(c):
    return ToolDefinition(
        name=c.name,
        tool_schema=c.schema_body,
        requires_approval=c.policy.requires_approval(),
        risk_summary=f"{c.policy.effect.value}: {c.name}",
        approval_kind=c.policy.approval_kind,
        approval_prompt_param=c.policy.approval_prompt_param,
        approval_choices_param=c.policy.approval_choices_param,
        # Round routing metadata comes from the recorded policy. A recording
        # made before phase 3 has no exposure_tier / activity_type on its
        # policy; they load as core / tool.call, which is exactly how those
        # tools executed when recorded (effect / concurrency_group were always
        # recorded).
        **policy_definition_fields(c.policy),
        approval_feedback_param=c.policy.approval_feedback_param,
        # The recorded contract (execution semantics v2) freezes into the context
        # manifest exactly like a live catalog's contract, in every replay mode.
        contract=execution_contract(c),
    )


class ReplayRuntime:
    def __init__(self, authority, objects, source_factory, *, policy_evaluation=None):
        self.authority, self.objects, self.source_factory = authority, objects, source_factory
        # Current Run policy for replay_full drift checks (the live catalog's service).
        self.policy_evaluation = policy_evaluation
        self.adapter = ReplayAdapter(authority, objects)

    async def active(self, context):
        binding = await self.authority.binding(context.run)
        if (
            binding is None
            and getattr(context.run, "source_entity_type", None) == "evaluation_recorded_case"
        ):
            raise ReplayMismatch("replay_binding_missing")
        return binding is not None

    async def recovery_safe(self, request, run):
        # A revoked binding must fail replay, never become an unknown real write.
        binding = await self.authority.binding(run)
        if (
            binding is None
            and getattr(run, "source_entity_type", None) == "evaluation_recorded_case"
        ):
            raise ReplayMismatch("replay_binding_missing")
        return binding is not None

    async def transport(self, context, *, request):
        """Cassette transport for a replay_full Run's model call; None for every other Run."""
        from app.application.evaluation.replay_transport import ReplayTransport
        from app.domain.evaluation.cassette import cassette_digest

        binding = await self.authority.binding(context.run)
        if (
            binding is None
            and getattr(context.run, "source_entity_type", None) == "evaluation_recorded_case"
        ):
            # A revoked binding must fail replay, never become a real provider send.
            raise ReplayMismatch("replay_binding_missing")
        admission = (binding or {}).get("admission") or {}
        if admission.get("replay_full") is not True:
            return None
        if request.generation != 0:
            # The cassette keeps only a per-identity attempt rank, not the Run retry
            # generation, so a RetryRun attempt cannot be matched exactly.
            raise ReplayMismatch("replay_generation_unsupported")
        round_index = request.input_payload.get("round")
        if type(round_index) is not int:
            raise ReplayMismatch("call_order_unavailable")
        logical = f"model:{round_index}"
        attempt = _activity_attempt(context.run.run_id, request, logical)
        async with self.authority.open(context) as access:
            manifest = access.manifest
            if manifest.cassette_id is None:
                raise ReplayMismatch("cassette_missing")
            cassette = await access.repo.cassette(access.scope, manifest.cassette_id)
            value = cassette_digest(cassette)
            if value != manifest.cassette_digest or admission.get("cassette_digest") not in (
                None,
                value,
            ):
                raise ReplayMismatch("cassette_changed")
            case_key = repetition = None
            if cassette.chained:
                # Multi-case cassette: the Run's dataset case (and repetition) selects
                # its chain, read from the admitted batch result, never the run id.
                case_key, repetition = await _replay_case(access)
            # Redacted source requests only explain a mismatch; matching is by digest.
            rows = await access.repo.dispatches_for_run(access.scope, manifest.source_run_id)
        requests = {
            row["native_payload_digest"]: row["request"]
            for row in rows
            if isinstance(row.get("native_payload_digest"), str)
            and isinstance(row.get("request"), dict)
        }
        return ReplayTransport(
            cassette,
            logical_identity=logical,
            attempt=attempt,
            requests=requests,
            case_key=case_key,
            repetition=repetition,
        )

    async def definitions(self, context):
        async with self.authority.open(context) as access:
            exposed = [
                c for c in access.manifest.contracts if c.name in access.admission["tool_names"]
            ]
            if access.admission.get("replay_full") is not True:
                # recorded mode (live model, recorded tools): the pre-replay_full
                # catalog; authority, drift-checked policy and capture are replay_full's.
                return CatalogSnapshot(
                    definitions=tuple(_definition(c) for c in exposed),
                    fingerprint=access.manifest.catalog_fingerprint,
                )
            snapshot = CatalogSnapshot(
                definitions=tuple(_definition(c) for c in exposed),
                fingerprint=access.manifest.catalog_fingerprint,
                authority=_replay_authority(access),
                policy=_drift_checked_policy(access.manifest, self._current_policy(context)),
            )
        await self._capture(
            context, snapshot.fingerprint, [d.contract for d in snapshot.definitions]
        )
        return snapshot

    def _current_policy(self, context):
        from app.application.execution.policy_evaluation import BUILTIN_ONLY_POLICY_EVALUATION

        service = self.policy_evaluation or BUILTIN_ONLY_POLICY_EVALUATION

        async def evaluate(subject, contract, arguments):
            return await service.evaluate_tool(
                subject=subject, contract=contract, arguments=arguments, context=context
            )

        return evaluate

    async def _capture(self, context, fingerprint, contracts):
        """The replay Run's own catalog capture, as a live catalog records it.

        Trajectories derive each tool step's effect from this capture; without it a
        replayed read-only call would read as an ``unknown`` effect.
        """
        if getattr(context, "activity_id", None) is None:
            return
        async with self.authority.uow_factory() as uow:
            await uow.evaluation_recording.capture(
                context.run.owner_scope,
                context.run.run_id,
                context.activity_id,
                {
                    "fingerprint": fingerprint,
                    "contracts": [c.model_dump(mode="json") for c in contracts],
                },
            )
            await uow.commit()

    async def tool(self, request, context):
        call = request.input_payload["tool_call"]
        async with self.authority.open(context) as access:
            if call["name"] not in access.admission["tool_names"]:
                raise ReplayMismatch("tool_not_selected")
            candidates = [c for c in access.manifest.contracts if c.name == call["name"]]
            if len(candidates) != 1:
                raise ReplayMismatch("tool_unmatched")
            contract = candidates[0]
            # Gate before locating the current parent model and before all recording bodies.
            await self.authority.approve(access, context, contract.policy, tool=contract.name)
            scope, authorization = access.scope, access.authorization
        round_index = request.input_payload.get("round")
        if type(round_index) is not int or not any(
            request.activity_id
            == uuid5(
                NAMESPACE_URL,
                f"opencitadel:{context.run.run_id}:activity:{request.generation}:tool:{round_index}:{n}:{call['call_id']}",
            )
            for n in range(_MAX_CALLS_PER_ROUND)
        ):
            # Verified before any projection read: only a genuine planner Activity
            # may wait for its parent step to be projected.
            raise ReplayMismatch("call_identity_unverified")
        source = self.source_factory(authorization)
        page = await source.views.list_steps(
            scope, context.run.run_id, filters={"activity_id": str(request.activity_id)}, limit=2
        )
        if len(page.items) > 1:
            raise ReplayMismatch("call_parent_unavailable")
        if not page.items or not page.items[0].parent_step_id:
            # The projector has not caught up with this Activity yet: defer, never fail.
            raise ReplaySourceNotProjected("replay_call_parent_not_projected")
        cut = await source.views.get_step_cut(
            scope, context.run.run_id, page.items[0].parent_step_id
        )
        output, redacted, _ = await source.complete(
            scope, context.run.run_id, cut.step.step_id, cut.at, "output"
        )
        if redacted:
            raise ReplayMismatch("call_parent_redacted")
        calls = output.get("message", {}).get("tool_calls", [])
        positions = [
            i
            for i, item in enumerate(calls)
            if item.get("id") == call["call_id"]
            and item.get("function", {}).get("name") == call["name"]
        ]
        if len(positions) != 1:
            raise ReplayMismatch("call_order_unavailable")
        expected = uuid5(
            NAMESPACE_URL,
            f"opencitadel:{context.run.run_id}:activity:{request.generation}:tool:{round_index}:{positions[0]}:{call['call_id']}",
        )
        parent_expected = uuid5(
            NAMESPACE_URL,
            f"opencitadel:{context.run.run_id}:activity:{request.generation}:model:{round_index}",
        )
        if request.activity_id != expected or cut.step.activity_id != parent_expected:
            raise ReplayMismatch("call_identity_unverified")
        arguments = dict(call["arguments"])
        feedback = request.input_payload.get("approval_feedback")
        if feedback and contract.policy.approval_feedback_param:
            arguments[contract.policy.approval_feedback_param] = feedback
        result = await self.adapter.match(
            context,
            contract.name,
            contract.digest,
            arguments,
            "root",
            positions[0],
            parallel_group="round:" + str(round_index),
        )
        value = await self._read(context, contract, result)
        if contract.name == CODE_EXECUTE_TOOL_NAME:
            value = _replayed_code_execute(value, request)
        return value

    async def retrieval(self, request, context, query):
        from app.application.evaluation.recording_worker import retrieval_contract

        contract = retrieval_contract()
        result = await self.adapter.match(
            context,
            contract.name,
            contract.digest,
            {"query": query},
            "root",
            0,
            parallel_group="retrieval",
        )
        return await self._read(context, contract, result)

    async def summary(self, request, context, plan, chunk, *, round_index):
        from app.application.evaluation.context_recording import (
            restore_summary,
            summary_recording_contract,
            summary_replay_request,
        )
        from app.domain.execution.context_models import context_digest

        body, aliases = summary_replay_request(plan, chunk, round_index=round_index)
        contract = summary_recording_contract()
        result = await self.adapter.match(
            context,
            contract.name,
            contract.digest,
            {"request_digest": context_digest(body)},
            "root",
            chunk.ordinal,
            parallel_group=f"context:round:{round_index}",
        )
        recorded = await self._read(context, contract, result)
        if recorded.get("request") != body:
            raise ReplayMismatch("context_recording_request_changed")
        return restore_summary(recorded.get("summary", {}), aliases, chunk)

    async def safety(self, request, context, *, texts_digest):
        """The recorded ``safety.classify`` result for this text digest (P4-07).

        ``None`` when the recording holds no classification results at all
        (recorded before Agent v5 or without the external detector): the
        handler then takes the heuristic fallback. A recording with results
        but none for this digest is a ``ReplayMismatch``. Never a live call.
        """
        from app.application.evaluation.context_recording import (
            safety_recording_contract,
            safety_replay_group,
        )

        contract = safety_recording_contract()
        async with self.authority.open(context) as access:
            if not any(item.name == contract.name for item in access.manifest.contracts):
                return None
        result = await self.adapter.match(
            context,
            contract.name,
            contract.digest,
            {"texts_digest": texts_digest},
            "root",
            0,
            parallel_group=safety_replay_group(texts_digest),
        )
        return await self._read(context, contract, result)

    async def _read(self, context, contract, result):
        async with self.authority.open(context) as access:
            await self.authority.approve(access, context, contract.policy, tool=contract.name)
            previous = await access.repo.consumed(
                access.scope, context.run.run_id, context.activity_id
            )
            if previous is None:
                raise ReplayMismatch("replay_claim_missing")
            slot = next(s for s in access.manifest.slots if s.id == previous["slot_id"])
            obj = await access.repo.object(access.scope, slot.object_id)
            if obj["storage_key"] != result.result_ref:
                raise ReplayMismatch("replay_result_changed")
            try:
                data = await self.objects.get_bytes(result.result_ref)
            except (KeyError, FileNotFoundError) as error:
                raise ReplayMismatch("recorded_object_missing") from error
            if (
                len(data) != slot.result_bytes
                or hashlib.sha256(data).hexdigest() != slot.result_digest
            ):
                raise ReplayMismatch("recorded_object_changed")
            metadata = slot.citation_evidence
            if contract.name == "__retrieval__" and metadata is not None:
                if not slot.source_step_id or not any(
                    pin.resource_kind == "execution_content"
                    and pin.resource_id == str(metadata.output_content_id)
                    and pin.resource_version == metadata.output_digest
                    for pin in access.manifest.pins
                ):
                    raise ReplayMismatch("recorded_citations_unbound")
                if context.record_citations is not None:
                    # These references originate from the fixed authorized source
                    # cut, not the replaceable recorded result or answer text.
                    await context.record_citations(list(metadata.citations))
            value = json.loads(data)
            if slot.resource_evidence is not None:
                value["_context_resource_evidence"] = slot.resource_evidence.model_dump(mode="json")
            return value

    async def coverage(self, context):
        from app.domain.evaluation.recording import ReplayCoverage

        async with self.authority.open(context) as access:
            row = await access.repo.coverage(access.scope, context.run.run_id)
            return ReplayCoverage(
                total=row["total"],
                consumed=row["consumed"],
                unused=row["total"] - row["consumed"],
                mismatches=row["mismatches"],
                quality_eligible=row["mismatches"] == 0,
            )
