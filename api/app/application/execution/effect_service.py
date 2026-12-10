"""Evidence-bound external operation queries and manual recovery acceptance."""

import asyncio
import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as SchemaValidationError

from app.application.ports.execution_effect import EffectInvocationResult
from app.application.ports.mcp_ports import (
    MCP_TASK_RECEIPT,
    McpTaskRef,
    current_mcp_invocation,
    mcp_task_journal,
)
from app.domain.errors import BadRequestError, ConflictError, NotFoundError, ValidationError
from app.domain.execution.commands import ActivityLeaseProof, CommandEnvelope
from app.domain.execution.effect import (
    EffectEvidenceRef,
    EffectObservation,
    EffectOperationSpec,
    EffectState,
)
from app.domain.external.sandbox_fault import SandboxFault

MAX_EVIDENCE_BYTES = 1024 * 1024
# Only an MCP pack's send may journal a started Task (P3-10).
MCP_PROVIDER = "mcp"


def result_object(spec, result):
    locator = spec.provider_locator
    if locator.get("tool_call_id"):
        return {
            "kind": "tool",
            "message": {
                "role": "tool",
                "tool_call_id": locator["tool_call_id"],
                "name": locator["tool_name"],
                "content": json.dumps(result, ensure_ascii=False, sort_keys=True),
            },
        }
    return result


def command_envelope(*, spec, name, payload, context=None, request_id=None):
    scope = context.run.owner_scope if context else None
    return CommandEnvelope(
        command_id=uuid4(),
        command_type=name,
        command_schema_version=1,
        stream_type="run",
        stream_id=str(spec.run_id),
        owner_user_id=(scope.user_id if scope and not scope.team_id else None),
        team_id=scope.team_id if scope else None,
        correlation_id=spec.run_id,
        causation_id=request_id or spec.activity_id,
        issued_at=datetime.now(UTC),
        payload=payload,
        activity_lease_proof=ActivityLeaseProof(
            activity_id=spec.activity_id,
            request_generation=spec.generation,
            claim_generation=context.claim_generation,
            worker_id=context.worker_id,
        )
        if context
        else None,
    )


class EffectService:
    def __init__(self, *, store, objects, files):
        self.store = store
        self.objects = objects
        self.files = files

    @staticmethod
    def _summary(row):
        effect = EffectState.model_validate(row["body"])
        spec = effect.spec
        can_query = spec.capability.value in {"dedupe_resolve", "resolve_only"}
        actions = []
        if not effect.abandoned and not effect.integrity_conflict:
            if effect.state in {"sending", "pending", "unknown"}:
                actions = (["query"] if can_query else []) + ["resolve", "abandon"]
            elif effect.awaiting_result:
                actions = ["supply_result", "abandon"]
        return {
            "operation_id": spec.operation_id,
            "run_id": spec.run_id,
            "invocation_id": spec.invocation_id,
            "activity_id": spec.activity_id,
            "revision": effect.revision,
            "state": effect.state,
            "capability": {"kind": spec.capability.value, "resolve": can_query, "cancel": False},
            "wait_reason": "external_evidence_conflict"
            if effect.integrity_conflict
            else "result_material_missing"
            if effect.awaiting_result
            else "external_outcome_unknown"
            if effect.state in {"sending", "pending", "unknown"}
            else None,
            "contract_digest": spec.contract_digest,
            "arguments_digest": spec.arguments_digest,
            "target_digest": spec.target_digest,
            "provider_identity": spec.provider_identity,
            "allowed_actions": actions,
            "accounting_state": "independent",
            "contract_drift": None,
            "verification_binding": {
                "action": spec.provider_locator.get("action")
                or spec.provider_locator.get("tool_name")
                or spec.provider_identity,
                "target": spec.target_digest,
            },
            "last_confirmed_fact": effect.latest_receipt.model_dump(mode="json")
            if effect.latest_receipt
            else None,
            "receipts": row.get("receipts", []),
            "query_history": row.get("query_history", []),
        }

    @staticmethod
    def _read_actions(summary, principal, scope):
        if principal.is_auditor or (
            scope.team_id
            and not principal.is_admin
            and principal.team_roles.get(scope.team_id) not in {"owner", "admin"}
        ):
            summary["allowed_actions"] = []
        return summary

    async def list_operations(self, **kwargs):
        return [
            self._read_actions(self._summary(row), kwargs["principal"], kwargs["scope"])
            for row in await self.store.list(**kwargs)
        ]

    async def get_operation(self, **kwargs):
        return self._read_actions(
            self._summary(await self.store.get(**kwargs, details=True)),
            kwargs["principal"],
            kwargs["scope"],
        )

    async def get_request(self, **kwargs):
        return await self.store.get_request(**kwargs)

    async def submit_query(self, **kwargs):
        prior = await self.store.existing_request(kind="query", body={}, **kwargs)
        if prior is not None:
            return prior
        row = await self.store.get(
            **{
                key: value
                for key, value in kwargs.items()
                if key not in {"expected_revision", "idempotency_key"}
            }
        )
        if "query" not in self._summary(row)["allowed_actions"]:
            raise ConflictError("Provider has no usable query capability")
        return await self.store.submit_request(kind="query", body={}, **kwargs)

    async def submit_abandon(self, *, reason, **kwargs):
        return await self.store.submit_request(kind="abandon", body={"reason": reason}, **kwargs)

    async def submit_resolution(
        self, *, decision, evidence_refs, reason, attestation, result_evidence_ref=None, **kwargs
    ):
        body = {
            "decision": decision,
            "evidence_refs": evidence_refs,
            "reason": reason,
            "attestation": attestation,
            "result_evidence_ref": result_evidence_ref,
        }
        prior = await self.store.existing_request(kind="resolution", body=body, **kwargs)
        if prior is not None:
            return prior
        row = await self.store.get(
            **{
                key: value
                for key, value in kwargs.items()
                if key not in {"expected_revision", "idempotency_key"}
            }
        )
        effect = EffectState.model_validate(row["body"])
        if effect.integrity_conflict or effect.abandoned:
            raise ConflictError("Effect operation is quarantined or abandoned")
        if decision not in {"applied", "not_applied"}:
            raise BadRequestError("A confirmed operation decision is required")
        if effect.state in {"applied", "not_applied"} and not (
            effect.state == decision == "applied" and effect.awaiting_result and result_evidence_ref
        ):
            raise ConflictError("Confirmed effect facts cannot be overwritten")
        await self.verify_manual(effect.spec, body, kwargs["scope"], kwargs["principal"])
        return await self.store.submit_request(kind="resolution", body=body, **kwargs)

    async def _file_package(self, spec, reference, scope, *, result=False):
        try:
            ref = EffectEvidenceRef.model_validate(reference)
            if not ref.ref.startswith("file://"):
                raise ValueError("evidence must be an uploaded immutable file")
            file_id = str(UUID(ref.ref.removeprefix("file://")))
            file = await self.files.get_file_info(file_id, scope)
            if file.size > MAX_EVIDENCE_BYTES:
                raise ValueError("evidence exceeds 1 MiB")
            raw = await self.files.read_fixed(file_id, ref.sha256, file.object_identity, scope)
            if len(raw) > MAX_EVIDENCE_BYTES:
                raise ValueError("evidence exceeds 1 MiB")
            package = json.loads(raw)
            if not isinstance(package, dict) or package.get("schema_version") != 1:
                raise ValueError("invalid evidence package schema")
            for key in ("operation_id", "contract_digest", "arguments_digest", "target_digest"):
                if package.get(key) != str(getattr(spec, key)):
                    raise ValueError("evidence belongs to a different operation intent")
            material = package.get("result" if result else "evidence")
            if result:
                if not isinstance(material, dict):
                    raise ValueError("result material must be an object")
                Draft202012Validator(spec.output_schema).validate(material)
            elif not material:
                raise ValueError("evidence material is required")
            return package
        except (ValueError, TypeError, NotFoundError, SchemaValidationError) as exc:
            raise ValidationError(
                "Effect evidence is unavailable, invalid, or bound to another intent"
            ) from exc

    async def verify_manual(self, spec, body, scope, principal):
        attestation = body.get("attestation", {})
        required = {"source", "action", "target", "occurred_at", "method", "responsible_actor"}
        if (
            any(not attestation.get(key) for key in required)
            or attestation.get("responsible_actor") != principal.user_id
            or attestation.get("target") != spec.target_digest
            or attestation.get("action")
            != (
                spec.provider_locator.get("action")
                or spec.provider_locator.get("tool_name")
                or spec.provider_identity
            )
        ):
            raise ValidationError(
                "Human attestation does not match responsible actor and frozen action"
            )
        try:
            occurred = datetime.fromisoformat(str(attestation["occurred_at"]))
            if occurred.tzinfo is None:
                raise ValueError("timezone required")
        except ValueError as exc:
            raise ValidationError("Attestation requires an aware occurrence time") from exc
        if not body.get("evidence_refs") or len(body["evidence_refs"]) > 20:
            raise ValidationError("One to twenty evidence references are required")
        packages = [await self._file_package(spec, ref, scope) for ref in body["evidence_refs"]]
        result = None
        if body.get("result_evidence_ref"):
            if body["decision"] != "applied":
                raise ValidationError("Only an applied operation can attach result material")
            result = (
                await self._file_package(spec, body["result_evidence_ref"], scope, result=True)
            )["result"]
        return packages, result

    async def persist_observation(
        self,
        spec,
        *,
        state,
        source,
        evidence,
        result=None,
        reason="",
        receipt_id=None,
        decision_data=None,
    ):
        evidence_ref = await self.objects.put_result(spec.activity_id, evidence, run_id=spec.run_id)
        result_ref = (
            await self.objects.put_result(
                spec.activity_id, result_object(spec, result), run_id=spec.run_id
            )
            if result is not None
            else None
        )
        return EffectObservation(
            receipt_id=receipt_id or uuid4(),
            state=state,
            source=source,
            evidence=EffectEvidenceRef(
                ref=evidence_ref, sha256=evidence_ref.rsplit("/", 1)[-1][:-5]
            ),
            observed_at=datetime.now(UTC),
            result_ref=result_ref,
            result_digest=result_ref.rsplit("/", 1)[-1][:-5] if result_ref else None,
            decision_data=decision_data or {},
            reason=reason[:2000],
        )

    @staticmethod
    def _require_context_binding(spec, context):
        if context.run.run_id != spec.run_id or any(
            getattr(context, field, None) is not None
            and getattr(context, field) != getattr(spec, field)
            for field in ("activity_id", "generation")
        ):
            raise ConflictError("Effect operation does not match the Activity context")

    async def _journal_result(self, spec, effect):
        if effect.spec != spec:
            raise ConflictError("Effect operation is bound to another invocation intent")
        if effect.integrity_conflict or effect.abandoned:
            return EffectInvocationResult("unknown", spec.operation_id)
        if effect.state == "prepared":
            return None
        if effect.state == "pending":
            receipt = effect.latest_receipt.decision_data if effect.latest_receipt else None
            task = McpTaskRef.from_receipt(dict(receipt) if receipt else None)
            return EffectInvocationResult(
                "pending", spec.operation_id, pending_task=task.receipt() if task else None
            )
        result = None
        if effect.state == "applied" and effect.result_ref:
            try:
                if not effect.result_ref.startswith(f"execution/results/{spec.activity_id}/"):
                    raise ValueError("result belongs to another Activity")
                value = await self.objects.load_result(effect.result_ref)
                if spec.provider_locator.get("tool_call_id"):
                    message = value["message"]
                    if (
                        value.get("kind") != "tool"
                        or message.get("role") != "tool"
                        or message.get("tool_call_id") != spec.provider_locator["tool_call_id"]
                        or message.get("name") != spec.provider_locator["tool_name"]
                    ):
                        raise ValueError("result does not match the frozen tool call")
                    result = json.loads(message["content"])
                else:
                    result = value
                if not isinstance(result, dict):
                    raise TypeError("result must be an object")
                Draft202012Validator(spec.output_schema).validate(result)
            except (ValueError, TypeError, KeyError, SchemaValidationError) as exc:
                raise ValidationError(
                    "Persisted effect result does not match its invocation"
                ) from exc
        sandbox_fault = None
        if effect.state == "not_applied" and effect.latest_receipt is not None:
            recorded = effect.latest_receipt.decision_data.get("sandbox_fault")
            if recorded is not None:
                sandbox_fault = {"code": recorded["code"], "diagnostic": recorded["diagnostic"]}
        return EffectInvocationResult(
            effect.state, spec.operation_id, result, effect.result_ref, sandbox_fault=sandbox_fault
        )

    async def recover(self, spec, context):
        """Read an exact invocation's journal without rediscovery or external IO."""
        spec = EffectOperationSpec.model_validate(spec)
        self._require_context_binding(spec, context)
        try:
            row = await self.store.get(
                operation_id=spec.operation_id,
                run_id=spec.run_id,
                scope=context.run.owner_scope,
            )
        except NotFoundError:
            return None
        return await self._journal_result(spec, EffectState.model_validate(row["body"]))

    async def invoke(self, spec, context, send_callable, *, preflight=None, interpret=None):
        spec = EffectOperationSpec.model_validate(spec)
        self._require_context_binding(spec, context)
        if context.require_active_lease:
            context.require_active_lease()
        recovered = await self.recover(spec, context)
        if recovered is not None:
            return recovered
        await self.store.worker_command(
            command_envelope(
                spec=spec,
                name="PrepareEffectOperation",
                payload={"spec": spec.model_dump(mode="json")},
                context=context,
            ),
            preflight=preflight,
        )
        row = await self.store.get(
            operation_id=spec.operation_id, run_id=spec.run_id, scope=context.run.owner_scope
        )
        effect = EffectState.model_validate(row["body"])
        recovered = await self._journal_result(spec, effect)
        if recovered is not None:
            return recovered
        await self.store.worker_command(
            command_envelope(
                spec=spec,
                name="StartEffectDispatch",
                payload={
                    "operation_id": str(spec.operation_id),
                    "expected_revision": effect.revision,
                    "dispatch_proof": {
                        "activity_id": str(spec.activity_id),
                        "request_generation": spec.generation,
                        "claim_generation": context.claim_generation,
                        "worker_id": context.worker_id,
                    },
                },
                context=context,
            ),
            preflight=preflight,
        )
        if context.require_active_lease:
            context.require_active_lease()
        return await self._send_and_observe(
            spec, context, send_callable, interpret=interpret, expected_revision=effect.revision + 1
        )

    async def resume(self, spec, context, send_callable, *, task, interpret=None):
        """Continue a dispatched operation whose receipt names still-running work.

        Only a ``pending`` journal naming exactly ``task`` is resumed (no new
        dispatch, no preflight: the operation was already sent). The send
        follows that work (e.g. polls an MCP Task) and never repeats the
        original request; a still-pending answer records nothing new.
        """
        spec = EffectOperationSpec.model_validate(spec)
        self._require_context_binding(spec, context)
        if context.require_active_lease:
            context.require_active_lease()
        row = await self.store.get(
            operation_id=spec.operation_id, run_id=spec.run_id, scope=context.run.owner_scope
        )
        effect = EffectState.model_validate(row["body"])
        recovered = await self._journal_result(spec, effect)
        if (
            recovered is None
            or recovered.state != "pending"
            or recovered.pending_task != dict(task)
        ):
            return recovered
        return await self._send_and_observe(
            spec, context, send_callable, interpret=interpret, expected_revision=effect.revision
        )

    @staticmethod
    def _pending_receipt(result):
        """The receipt of still-running work a trusted send declared (else None)."""
        if not isinstance(result, dict) or MCP_TASK_RECEIPT not in result:
            return None
        task = McpTaskRef.from_receipt(result.get(MCP_TASK_RECEIPT))
        if task is None:
            raise ValueError("malformed pending receipt")
        return task.receipt()

    async def _send_and_observe(
        self, spec, context, send_callable, *, interpret, expected_revision
    ):
        pending = None
        sandbox_fault: dict | None = None
        revision = {"expected": expected_revision}

        async def journal_task(task):
            """Make a started Task durable before any polling (one pending receipt).

            Only for the invocation this operation journals: a Task started by
            any other bound call is refused (never written to this journal).
            """
            bound = current_mcp_invocation()
            if (
                bound is None
                or bound.invocation_id != spec.invocation_id
                or bound.activity_id != spec.activity_id
                or bound.run_id != spec.run_id
            ):
                raise ValueError("task does not belong to this operation")
            observation = await self.persist_observation(
                spec,
                state="pending",
                source="provider_receipt",
                evidence={"operation_id": str(spec.operation_id), "task": task.receipt()},
                decision_data=task.receipt(),
            )
            await self.store.worker_command(
                command_envelope(
                    spec=spec,
                    name="RecordEffectObservation",
                    payload={
                        "operation_id": str(spec.operation_id),
                        "expected_revision": revision["expected"],
                        "observation": observation.model_dump(mode="json"),
                    },
                    context=context,
                )
            )
            revision["expected"] += 1

        try:
            with mcp_task_journal(journal_task if spec.provider_identity == MCP_PROVIDER else None):
                result = await send_callable()
            pending = self._pending_receipt(result)
            if pending is not None:
                if await self._still_pending(spec, context, pending):
                    return EffectInvocationResult(
                        "pending", spec.operation_id, pending_task=pending
                    )
                state, complete = "pending", None
            elif interpret:
                state, complete = interpret(result)
            else:
                Draft202012Validator(spec.output_schema).validate(result)
                state, complete = (
                    ("applied", result)
                    if isinstance(result, dict) and result.get("success") is True
                    else ("unknown", None)
                )
            observation = await self.persist_observation(
                spec,
                state=state,
                source="provider_receipt",
                evidence={"operation_id": str(spec.operation_id), "response": result},
                result=complete,
                decision_data=pending,
            )
        except asyncio.CancelledError:
            # Sending intent is durable; a new worker may only query/verify it.
            raise
        except SandboxFault as fault:
            # Raised only while provisioning the sandbox the send targets (e.g.
            # its RuntimeClass is missing): the provider was never reached, so
            # the outcome is proven not_applied. The typed fault is journaled
            # with it so every claim (first or recovered) settles the same
            # typed terminal failure: no retry, no unknown-outcome verification.
            sandbox_fault = {"code": fault.code, "diagnostic": fault.diagnostic}
            # source="provider_receipt", not "kernel_not_sent": the operation is
            # already ``sending`` (dispatch authorized), and kernel_not_sent is
            # reserved for trusted recovery of a still-``prepared`` operation.
            # The receipt here is the trusted sandbox driver's own refusal --
            # the same way code_execute's adapter proves a never-started script
            # not_applied -- not a claim from the external provider.
            observation = await self.persist_observation(
                spec,
                state="not_applied",
                source="provider_receipt",
                evidence={"operation_id": str(spec.operation_id), "sandbox_fault": fault.code},
                reason=fault.diagnostic,
                decision_data={"sandbox_fault": sandbox_fault},
            )
            complete = None
            pending = None
        except Exception as exc:  # noqa: BLE001 - a sent write must retain unknown on any transport/decoder failure.
            observation = await self.persist_observation(
                spec,
                state="unknown",
                source="transport_unknown",
                evidence={"operation_id": str(spec.operation_id), "error_type": type(exc).__name__},
                reason="External outcome requires verification",
            )
            complete = None
            pending = None
        try:
            await self.store.worker_command(
                command_envelope(
                    spec=spec,
                    name="RecordEffectObservation",
                    payload={
                        "operation_id": str(spec.operation_id),
                        "expected_revision": revision["expected"],
                        "observation": observation.model_dump(mode="json"),
                    },
                    context=context,
                )
            )
        except ConflictError:
            # An expired claim cannot append facts. Persist evidence for the
            # separate trusted reconciler; it cannot revive a cancelled Run.
            await self.store.defer_observation(spec, context, observation)
            return EffectInvocationResult("unknown", spec.operation_id)
        return EffectInvocationResult(
            observation.state,
            spec.operation_id,
            complete,
            observation.result_ref,
            pending_task=pending,
            sandbox_fault=sandbox_fault,
        )

    async def _still_pending(self, spec, context, pending):
        """The journal already records exactly this pending work (nothing new to add)."""
        recovered = await self.recover(spec, context)
        return (
            recovered is not None
            and recovered.state == "pending"
            and recovered.pending_task == pending
        )
