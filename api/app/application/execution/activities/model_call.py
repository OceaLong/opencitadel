"""Durable LLM Activity that emits either a final answer or governed tool intent."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

from opentelemetry import metrics

from app.application.evaluation.budget_candidates import BudgetPayloadGuard
from app.application.execution import activity_types
from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.context_safety import (
    context_assessment,
    guard_history,
    manifest_suspicion,
    run_safety_policy,
)
from app.application.execution.loaded_skills import with_loaded_skills
from app.application.execution.policy_evaluation import safety_assessment_context
from app.application.execution.tool_catalog import ExecutionToolCatalog, ToolDefinition
from app.application.execution.tool_exposure import round_snapshot
from app.application.ports.inference_dispatch import (
    candidate_authority_context,
    dispatch_context,
    owned_inference_adapter,
    replay_transport_context,
)
from app.application.services.credential_proxy import record_credential_leak_blocked
from app.application.services.execution_usage_service import (
    ExecutionUsageService,
    settlement_total_tokens,
)
from app.application.services.file_service import FileService
from app.application.services.inference_model_service import InferenceModelService
from app.application.services.llm_token_usage_service import LLMTokenUsageService
from app.application.services.skill_service import SkillService
from app.domain.errors import AppException, TooManyRequestsError
from app.domain.execution.activity import (
    ActivityContext,
    ActivityOutcome,
    ActivityRequest,
)
from app.domain.execution.commands import JsonValue
from app.domain.execution.context_models import ContextCompilation, validate_reasoning_block
from app.domain.external.llm import LLM
from app.domain.models.error_codes import MODEL_TIMEOUT, MODEL_UNAVAILABLE
from app.domain.models.scope import OwnerScope

if TYPE_CHECKING:
    from app.application.services.quota_service import QuotaService
from app.domain.services.skills.skill_loader import render_active
from app.domain.services.tools.credential_patterns import (
    credential_kinds,
    scan_for_credentials,
)
from app.domain.services.vision_service import (
    build_user_message,
    prepare_media_attachments_from_files,
)

logger = logging.getLogger(__name__)

_MAX_TOOL_CALLS = 16
_MAX_ARGUMENT_BYTES = 64 * 1024
_MAX_STREAM_BYTES = 1024 * 1024
_MAX_DELTA_CHARS = 4096
# Delivered public deltas diverged from the formal result (the formal result wins).
_STREAM_RESULT_MISMATCH = metrics.get_meter(__name__).create_counter(
    "opencitadel.model_call.stream_result_mismatch"
)
# A settled call without provider usage was charged a conservative estimate (P3-07).
_USAGE_ESTIMATED = metrics.get_meter(__name__).create_counter(
    "opencitadel.model_call.usage_estimated"
)


class _StreamInvalid(ValueError):
    """The provider stream broke the bounded text contract; nothing more is sent."""


class ModelCallActivityHandler:
    activity_type = activity_types.MODEL_CALL
    # Provider calls are not assumed idempotent or queryable after a crash.
    idempotent = False

    def __init__(
        self,
        *,
        objects: ActivityObjectStore,
        models: InferenceModelService,
        tools: ExecutionToolCatalog,
        skills: SkillService | None = None,
        token_usage: LLMTokenUsageService | None = None,
        execution_usage: ExecutionUsageService | None = None,
        files: FileService | None = None,
        quota: QuotaService | None = None,
        client_factory: Callable[..., LLM],
        judge=None,
        text_stream: bool = False,
        context_validation=None,
        replay_runtime=None,
    ) -> None:
        self._replay_runtime = replay_runtime
        self._text_stream = text_stream
        self._judge = judge
        self._objects = objects
        self._models = models
        self._tools = tools
        self._skills = skills
        self._token_usage = token_usage
        self._execution_usage = execution_usage
        self._files = files
        # 运行中 Token 预算拦截依赖；未注入时退化为无操作。
        self._quota = quota
        self._client_factory = client_factory
        self._context_validation = context_validation

    async def execute(
        self,
        request: ActivityRequest,
        context: ActivityContext,
    ) -> ActivityOutcome:
        if request.input_ref is None:
            return ActivityOutcome.failed(failure_code="ACTIVITY_INPUT_MISSING")
        prepared = None
        manifest = context.run.definition_manifest
        expects_prepared = manifest is not None and any(
            item.activity_type == activity_types.CONTEXT_PREPARE for item in manifest.handlers
        )
        if expects_prepared:
            if self._context_validation is None or self._execution_usage is None:
                return ActivityOutcome.failed(failure_code="CONTEXT_VALIDATION_UNAVAILABLE")
            ref = request.input_payload.get("context_ref")
            if not isinstance(ref, str):
                return ActivityOutcome.failed(failure_code="CONTEXT_MANIFEST_UNAVAILABLE")
            body = await self._objects.load_context_document(ref)
            prepared = ContextCompilation.model_validate(body.get("compilation")).manifest
            if (
                body.get("kind") != "context_prepare"
                or prepared is None
                or prepared.definition_pin != context.run.definition_pin
                or prepared.policy != manifest.context_policy
                or prepared.boundary.current_input_digest != request.input_digest
                or prepared.digest != request.input_payload.get("context_digest")
            ):
                return ActivityOutcome.failed(failure_code="CONTEXT_MANIFEST_MISMATCH")
            payload = await self._objects.load_input_bounded(
                key=request.input_ref,
                expected_digest=request.input_digest,
                limit=prepared.policy.read_bytes,
            )
        else:
            payload = await self._objects.load_input(
                key=request.input_ref, expected_digest=request.input_digest
            )
        prompt = payload.get("message")
        if not isinstance(prompt, str) or not prompt.strip():
            return ActivityOutcome.failed(failure_code="MODEL_PROMPT_INVALID")
        restricted = context.run.source_entity_type == "evaluation_judge"
        judge = None
        if restricted:
            if self._judge is None:
                return ActivityOutcome.failed(failure_code="JUDGE_AUTHORITY_UNAVAILABLE")
            judge = await self._judge.authorize(_owner_scope(context), request, context)
            # Durable typed authority supplies all provider inputs. Ignore ambient
            # payload settings, attachments, sessions, skills, and history.
            payload = {
                "message": prompt,
                "model_id": judge["model_id"],
                "temperature_override": judge["temperature"],
                "_execution_usage": {"purpose": "evaluation_judge"},
            }
        history = [] if restricted or prepared is not None else await self._load_history(request)
        if history is None:
            return ActivityOutcome.failed(failure_code="MODEL_HISTORY_INVALID")
        # P4-07: tool results enter an unprepared context redacted; a prepared
        # context was redacted and annotated by context.prepare (manifest).
        safety = run_safety_policy(context)
        history, history_suspicion = guard_history(
            history, safety, keys=request.input_payload.get("history_refs") or ()
        )
        scope = _owner_scope(context)
        model_id = payload.get("model_id")
        if model_id is not None and not isinstance(model_id, str):
            return ActivityOutcome.failed(failure_code="MODEL_ID_INVALID")
        candidates = (
            await self._execution_usage.candidates(scope, context)
            if self._execution_usage
            else None
        )
        if candidates is not None:
            primary_id = candidates.proof["candidates"][0]["identity"]["model_id"]
            if model_id is not None and model_id != primary_id:
                raise ValueError("budget_candidate_changed")
            model_id = primary_id
        model = await self._models.resolve_chat(model_id, scope=scope)
        if candidates is not None:
            model = candidates.primary(model)
        temperature_override = payload.get("temperature_override")
        if temperature_override is not None:
            if (
                not isinstance(temperature_override, (int, float))
                or isinstance(temperature_override, bool)
                or not 0 <= float(temperature_override) <= 2
            ):
                return ActivityOutcome.failed(failure_code="MODEL_TEMPERATURE_INVALID")
            settings = model.model.settings.model_copy(
                update={"temperature": float(temperature_override)}
            )
            model = model.model_copy(
                update={"model": model.model.model_copy(update={"settings": settings})}
            )
        if candidates is not None:
            candidates.validate(model, candidates.proof["candidates"][0], effective=True)
        client = self._client_factory(
            model,
            policy=context.run.policy_snapshot.common.model_resilience,
            thinking_enabled=payload.get("thinking_enabled") is True,
            inference_model_service=self._models,
            scope=scope,
            # The typed thinking budget applies to prepared-context calls only.
            **({"typed_thinking": True} if prepared is not None else {}),
        )
        # The factory returns a fresh adapter owned by this activity.
        async with owned_inference_adapter(client):
            # 运行中月度 Token 预算复查：会话创建时只查一次，长会话可能建成后持续超额，
            # 故在每次模型调用准入处按已用量对用户 / 团队配额再校验一次。
            if self._quota is not None:
                try:
                    await self._quota.check_model_call_budget(
                        user_id=context.owner_user_id,
                        team_id=context.team_id,
                    )
                except TooManyRequestsError:
                    return ActivityOutcome.failed(failure_code="MODEL_CALL_BUDGET_EXCEEDED")
            allow_tools = not restricted and request.input_payload.get("allow_tools") is True
            snapshot = (
                await self._tools.definitions(
                    with_loaded_skills(payload, request.input_payload), context
                )
                if allow_tools
                else None
            )
            if snapshot is not None:
                # P3-08 round-0 plan_required override; context.prepare applies the same.
                snapshot = round_snapshot(snapshot, request.input_payload)
            if not allow_tools and not restricted:
                capture_disabled = getattr(self._tools, "capture_disabled", None)
                if capture_disabled is not None:
                    await capture_disabled(context)
            definitions = snapshot.definitions if snapshot is not None else ()
            schemas = [definition.tool_schema for definition in definitions]
            if prepared is not None and (
                tuple(schemas) != prepared.tools
                or tuple(
                    definition.contract.digest if definition.contract else ""
                    for definition in definitions
                )
                != prepared.tool_contract_digests
            ):
                return ActivityOutcome.failed(failure_code="CONTEXT_TOOL_CONTRACT_CHANGED")
            resolved_skill = {}
            if prepared is not None:
                messages = [message.wire() for message in prepared.messages]
                skill_disabled = False
            elif restricted:
                from app.domain.evaluation.judge_protocol import SYSTEM_PROMPT

                messages = [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": json.dumps(judge["materials"], ensure_ascii=False)},
                ]
                skill_disabled = False
            else:
                messages, skill_disabled = await self._messages(
                    payload=payload,
                    prompt=prompt,
                    history=history,
                    scope=scope,
                    client=client,
                    snapshot_sink=resolved_skill if self._execution_usage is not None else None,
                )
            marker = payload.get("_execution_usage")
            purpose = marker.get("purpose", "unknown") if isinstance(marker, dict) else "unknown"
            if purpose not in {"production", "evaluation_subject", "evaluation_judge", "unknown"}:
                raise ValueError("invalid admitted usage purpose")
            guard = (
                self._execution_usage.guard(
                    scope=scope,
                    request=request,
                    context=context,
                    purpose=purpose,
                    resolved={
                        "admission_configuration_id": marker.get("configuration_id")
                        if isinstance(marker, dict)
                        else None,
                        "messages": messages,
                        "tools": schemas,
                        "skill": resolved_skill,
                        "knowledge_bindings": payload.get("resource_bindings", []),
                        "thinking_enabled": payload.get("thinking_enabled") is True,
                        "tool_fingerprint": snapshot.fingerprint
                        if snapshot is not None
                        else "tools-disabled",
                        "policy_revision": str(context.run.policy_snapshot.execution_revision_id),
                    },
                )
                if self._execution_usage is not None
                else None
            )
            if candidates is not None:
                guard = BudgetPayloadGuard(candidates, guard)
            if prepared is not None:
                from app.domain.evaluation.context_profile import context_profiles

                if (
                    candidates is None
                    or context_profiles(candidates, output_tokens=prepared.output_tokens)
                    != prepared.candidates
                ):
                    return ActivityOutcome.failed(failure_code="CONTEXT_CANDIDATES_CHANGED")
                guard = _PreparedContextGuard(
                    guard, self._context_validation, prepared, request, context, snapshot
                )
            # replay_full only: the cassette replaces the network send (after before_send).
            replay = (
                await self._replay_runtime.transport(context, request=request)
                if self._replay_runtime is not None
                else None
            )
            with (
                candidate_authority_context(candidates)
                if candidates is not None
                else nullcontext(),
                dispatch_context(guard, model),
                replay_transport_context(replay) if replay is not None else nullcontext(),
            ):
                try:
                    if (
                        self._text_stream
                        and replay is None
                        and callable(getattr(client, "stream_invoke", None))
                        and not restricted
                        and not (context.run.source_entity_type or "").startswith("evaluation")
                        and purpose in {"production", "unknown"}
                    ):
                        response = await self._stream_response(
                            client,
                            messages,
                            tools=schemas or None,
                            context=context,
                            allow_tools=allow_tools,
                        )
                    else:
                        response = await client.invoke(messages, tools=schemas or None)
                except Exception as error:
                    if replay is not None and replay.mismatch not in (None, error):
                        # Adapters wrap errors; a cassette divergence stays fatal.
                        raise replay.mismatch from error
                    if isinstance(error, _StreamInvalid):
                        return ActivityOutcome.failed(failure_code="MODEL_STREAM_INVALID")
                    shape = request_shape_failure(error)
                    if shape is not None:
                        return ActivityOutcome.failed(failure_code=shape)
                    if (
                        isinstance(guard, _PreparedContextGuard)
                        and guard.rejection_code is not None
                        and guard.accepted == 0
                    ):
                        return ActivityOutcome.failed(failure_code=guard.rejection_code)
                    retryable = _retryable_model_failure(error)
                    if retryable is not None:
                        return ActivityOutcome.failed(failure_code=retryable)
                    raise
            await self._record_usage(
                request=request,
                context=context,
                payload=payload,
                response=response,
                client=client,
                fallback_model=model,
            )
            await self._report_usage_progress(context=context, response=response)
            content = response.get("content")
            if not isinstance(content, str):
                content = "" if content is None else str(content)
            if restricted and (
                response.get("tool_calls") not in (None, []) or response.get("_raw_tool_calls")
            ):
                return ActivityOutcome.failed(failure_code="JUDGE_TOOL_CALL_FORBIDDEN")
            if (
                prepared is not None
                and not allow_tools
                and (
                    response.get("tool_calls") not in (None, []) or response.get("_raw_tool_calls")
                )
            ):
                return ActivityOutcome.failed(failure_code="MODEL_TOOL_CALL_FORBIDDEN")
            agent_policy = getattr(context.run.policy_snapshot.family_policy, "agent", None)
            normalized = _normalize_tool_calls(
                response.get("tool_calls"),
                definitions,
                max_calls=agent_policy.max_tool_calls_per_round
                if agent_policy is not None
                else _MAX_TOOL_CALLS,
                withheld=_withheld_names(snapshot),
            )
            if normalized is None:
                return ActivityOutcome.failed(failure_code="MODEL_TOOL_CALL_INVALID")
            leaks = credential_kinds(
                tuple(
                    match
                    for item in normalized
                    for match in scan_for_credentials(item["arguments"])
                )
            )
            if leaks:
                # P4-06: a credential or ``secret://`` reference in model tool
                # arguments is rejected before the call is frozen or persisted.
                record_credential_leak_blocked("model_tool_call", leaks)
                return ActivityOutcome.failed(failure_code="TOOL_CALL_REJECTED")
            # Prepared thinking turns keep provider reasoning (opaque, signed) for
            # the next round's context; it never reaches public data or progress.
            reasoning = (
                _reasoning_result(response.get("reasoning_blocks"))
                if prepared is not None and payload.get("thinking_enabled") is True
                else []
            )
            if reasoning is None:
                return ActivityOutcome.failed(failure_code="MODEL_REASONING_INVALID")
            if snapshot is not None:
                from app.application.execution.invocation_contracts import freeze_calls

                # A withheld deferred tool has no exposed definition: it is
                # never frozen (no contract, no verdict) and never sent.
                exposed = set(snapshot.tool_names)
                # The round's context suspicion (and an external detector's
                # one-tier raise) reaches each call's policy evaluation.
                assessment = context_assessment(
                    safety,
                    heuristic=manifest_suspicion(prepared)
                    if prepared is not None
                    else history_suspicion,
                    classification=request.input_payload.get("safety"),
                )
                with safety_assessment_context(assessment):
                    await freeze_calls(
                        self._objects,
                        request,
                        snapshot,
                        [item for item in normalized if item["name"] in exposed],
                    )
            provider_calls = [
                {
                    "id": item["call_id"],
                    "type": "function",
                    "function": {
                        "name": item["name"],
                        "arguments": json.dumps(
                            item["arguments"],
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                    },
                }
                for item in normalized
            ]
            message: dict[str, JsonValue] = {
                "role": "assistant",
                "content": content,
            }
            if provider_calls:
                message["tool_calls"] = provider_calls
            result_body = {"kind": "model", "message": message}
            if reasoning:
                result_body["reasoning"] = reasoning
            result_ref = (
                await self._objects.put_context_result(
                    request.activity_id, result_body, run=context.run
                )
                if prepared is not None
                else await self._objects.put_result(
                    request.activity_id, result_body, run_id=context.run.run_id
                )
            )
            decision_data: dict[str, JsonValue] = {"tool_calls": normalized}
            if restricted:
                from app.domain.evaluation.judge_protocol import validate_output

                try:
                    validate_output(content, judge["materials"])
                    judge_status = "valid"
                except ValueError:
                    judge_status = "invalid"
                decision_data = {
                    "judge_protocol": 1,
                    "judge_round": request.input_payload["round"],
                    "judge_status": judge_status,
                }
            if not restricted:
                decision_data.update(
                    _charged_usage(
                        response,
                        messages=messages,
                        prepared=prepared,
                        content=content,
                        max_output=getattr(client, "max_tokens", None),
                    )
                )
            if snapshot is not None:
                # 目录快照摘要（D9）：只落工具名单与指纹，避免撑大 decision payload。
                decision_data["catalog"] = {
                    "tool_names": list(snapshot.tool_names),
                    "fingerprint": snapshot.fingerprint,
                }
            public_data: dict[str, JsonValue] = {
                "kind": "message",
                "role": "assistant",
                "message": content[:65_536],
                "resource_bindings": _public_bindings(payload),
            }
            if skill_disabled:
                # Skill 被禁用时降级为"无 skill 继续"（P2-10）；通过 public_data
                # 提示而非通知链，保持实现最小。
                public_data["skill_disabled"] = True
            return ActivityOutcome.succeeded(
                result_ref=result_ref,
                result_summary=content[:4096],
                decision_data=decision_data,
                public_data=public_data,
            )

    async def _record_usage(
        self,
        *,
        request: ActivityRequest,
        context: ActivityContext,
        payload: dict[str, JsonValue],
        response: dict[str, Any],
        client: LLM,
        fallback_model,
    ) -> None:
        if self._token_usage is None:
            return
        usage = response.get("_usage")
        session_id = payload.get("session_id")
        if not isinstance(usage, dict) or not isinstance(session_id, str):
            return
        values = {
            key: _usage_integer(usage.get(key))
            for key in (
                "prompt_tokens",
                "completion_tokens",
                "cached_tokens",
                "cache_write_tokens",
            )
        }
        if not values["prompt_tokens"] and not values["completion_tokens"]:
            return
        active_model = getattr(client, "active_model", fallback_model)
        round_index = request.input_payload.get("round", 0)
        await self._token_usage.record(
            session_id=session_id,
            agent=str(payload.get("mode") or "agent"),
            step=f"model:{round_index}",
            model_id=getattr(active_model, "id", None),
            model_name=str(getattr(active_model, "model_name", "")),
            prompt_tokens=values["prompt_tokens"],
            completion_tokens=values["completion_tokens"],
            cached_tokens=values["cached_tokens"],
            cache_write_tokens=values["cache_write_tokens"],
            cache_metric_source=str(usage.get("cache_metric_source") or "provider"),
            owner_user_id=context.owner_user_id,
            team_id=context.team_id,
            call_type="invoke",
        )

    async def _load_history(
        self,
        request: ActivityRequest,
    ) -> list[dict[str, Any]] | None:
        refs = request.input_payload.get("history_refs", [])
        if not isinstance(refs, list) or len(refs) > 64:
            return None
        messages: list[dict[str, Any]] = []
        for ref in refs:
            if not isinstance(ref, str) or not ref:
                return None
            item = await self._objects.load_result(ref)
            message = item.get("message")
            if not isinstance(message, dict):
                return None
            role = message.get("role")
            if role not in {"system", "assistant", "tool"}:
                return None
            messages.append(dict(message))
        return messages

    async def _messages(
        self,
        *,
        payload: dict[str, JsonValue],
        prompt: str,
        history: list[dict[str, Any]],
        scope: OwnerScope,
        client: LLM,
        snapshot_sink: dict | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        mode = str(payload.get("mode") or "agent")
        from app.application.execution.system_prompt import platform_system_prompt

        system = platform_system_prompt(mode)
        skill_disabled = False
        skill_id = payload.get("skill_id")
        if self._skills is not None and isinstance(skill_id, str) and skill_id:
            skill = await self._skills.get_skill(skill_id, scope=scope)
            if snapshot_sink is not None:
                snapshot_sink.update(
                    {
                        "id": skill.id,
                        "revision": skill.updated_at.isoformat(),
                        "enabled": skill.enabled,
                        "rendered": render_active(skill) if skill.enabled else None,
                    }
                )
            if skill.enabled:
                system = f"{system}\n\n{render_active(skill)}"
            else:
                # 与 agent_tool_catalog 的降级语义一致（P2-10）：无 skill 继续。
                skill_disabled = True
                logger.warning(
                    "skill %s is disabled; model call continues without it",
                    skill_id,
                )
        conversation = payload.get("conversation", [])
        if not isinstance(conversation, list):
            raise TypeError("conversation must be a list")
        if len(conversation) > 100:
            raise ValueError("conversation must be a bounded list")
        prior: list[dict[str, str]] = []
        for item in conversation:
            if not isinstance(item, dict):
                raise TypeError("conversation message must be an object")
            role = item.get("role")
            content = item.get("content")
            if role not in {"user", "assistant"} or not isinstance(content, str):
                raise ValueError("conversation message is invalid")
            prior.append({"role": role, "content": content})
        attachment_manifest, media = await self._attachment_context(
            payload,
            scope=scope,
            client=client,
        )
        user_prompt = prompt
        if attachment_manifest:
            user_prompt = f"{prompt}\n\n{attachment_manifest}"
        return [
            {"role": "system", "content": system},
            *prior,
            build_user_message(user_prompt, media, client),
            *history,
        ], skill_disabled

    async def _report_usage_progress(
        self,
        *,
        context: ActivityContext,
        response: dict[str, Any],
    ) -> None:
        """Actual response-phase completion; never an aggregate terminal fact."""
        if context.report_progress is not None:
            await context.report_progress(
                {
                    "kind": "step",
                    "phase": "model_response",
                    "status": "completed",
                    "progress": 100,
                    "message": "Model response complete",
                }
            )

    async def _stream_response(self, client, messages, *, tools, context, allow_tools):
        """Receive any provider's stream; publish text only, never tool-call deltas.

        Adapter chunks: ``content`` / ``reasoning_content`` text, ``tool_calls``
        (complete, once, at the end), ``finish_reason`` and ``usage``.
        """
        agent_policy = getattr(context.run.policy_snapshot.family_policy, "agent", None)
        reasoning_public = bool(getattr(agent_policy, "stream_reasoning_summary", False))
        report = context.report_progress
        fragments, delivered, tool_calls = [], [], None
        size = reasoning_size = seq = 0
        finish = usage = blocks = None

        async def emit(text, phase):
            nonlocal seq
            for start in range(0, len(text), _MAX_DELTA_CHARS):
                piece = text[start : start + _MAX_DELTA_CHARS]
                acknowledged = await report(
                    {
                        "kind": "text_delta",
                        "phase": phase,
                        "status": None,
                        "progress": 0,
                        "seq": seq,
                        "text": piece,
                    }
                )
                seq += 1
                if acknowledged and phase == "model_response":
                    delivered.append(piece)

        # Close the adapter generator synchronously on consumer rejection/cancel.
        # The transport owns physical evidence; never synthesize settlement here.
        async with owned_inference_adapter(client.stream_invoke(messages, tools=tools)) as stream:
            async for chunk in stream:
                if not isinstance(chunk, dict):
                    raise TypeError("model stream chunk is invalid")
                if chunk.get("stream_reset") is True:
                    # Same-candidate transport retry after the first chunk: drop the
                    # partial answer and restart numbering, so the client clears its
                    # buffer and accepts ``seq == 0`` as the first delta of the retry.
                    fragments, delivered, tool_calls = [], [], None
                    size = reasoning_size = seq = 0
                    finish = usage = blocks = None
                    if report is not None:
                        await report(
                            {
                                "kind": "stream_reset",
                                "phase": "model_response",
                                "status": None,
                                "progress": 0,
                            }
                        )
                    continue
                content = chunk.get("content")
                if content is not None and not isinstance(content, str):
                    raise _StreamInvalid("model stream content is not text")
                if content:
                    if finish is not None or tool_calls is not None:
                        raise ValueError("model stream content follows terminal")
                    size += len(content.encode("utf-8"))
                    if size > _MAX_STREAM_BYTES:
                        raise _StreamInvalid("model stream exceeds bounded output")
                    fragments.append(content)
                    if report is not None:
                        await emit(content, "model_response")
                reasoning = chunk.get("reasoning_content")
                if reasoning_public and isinstance(reasoning, str) and reasoning:
                    # Display-only summary: bounded publication, never part of the result.
                    reasoning_size += len(reasoning.encode("utf-8"))
                    if report is not None and reasoning_size <= _MAX_STREAM_BYTES:
                        await emit(reasoning, "reasoning_summary")
                if chunk.get("tool_calls") is not None:
                    if tool_calls is not None or not isinstance(chunk["tool_calls"], list):
                        raise ValueError("model stream tool calls are invalid")
                    tool_calls = chunk["tool_calls"]
                    if report is not None and tool_calls and allow_tools:
                        # Arguments stay private; only the tool names are announced.
                        # Calls without granted tools are rejected below, never started.
                        names = [
                            call["function"]["name"]
                            for call in tool_calls
                            if isinstance(call, dict)
                            and isinstance(call.get("function"), dict)
                            and isinstance(call["function"].get("name"), str)
                        ]
                        await report(
                            {
                                "kind": "tool_calls_started",
                                "phase": "model_response",
                                "status": None,
                                "progress": 0,
                                "message": ", ".join(names)[:1024],
                            }
                        )
                if chunk.get("finish_reason") is not None:
                    # Any provider terminal (incl. length / content_filter) is accepted,
                    # exactly as the non-streaming path accepts a truncated answer.
                    if finish is not None or not isinstance(chunk["finish_reason"], str):
                        raise ValueError("model stream terminal is invalid")
                    finish = chunk["finish_reason"]
                if "usage" in chunk:
                    if not isinstance(chunk["usage"], dict) or usage is not None:
                        raise ValueError("model stream usage is invalid")
                    usage = chunk["usage"]
                if chunk.get("reasoning_blocks") is not None:
                    # Complete provider reasoning, once, on the terminal: kept
                    # private for the formal result, never sent to progress.
                    if blocks is not None or not isinstance(chunk["reasoning_blocks"], list):
                        raise ValueError("model stream reasoning is invalid")
                    blocks = chunk["reasoning_blocks"]
        if finish is None:
            raise ValueError("model stream has no terminal evidence")
        content = "".join(fragments)
        if report is not None and (
            hashlib.sha256("".join(delivered).encode()).digest()
            != hashlib.sha256(content.encode()).digest()
        ):
            _STREAM_RESULT_MISMATCH.add(1)
        response = {"content": content, "tool_calls": tool_calls or []}
        if usage is not None:
            response["_usage"] = usage
        if blocks:
            response["reasoning_blocks"] = blocks
        return response

    async def _attachment_context(
        self,
        payload: dict[str, JsonValue],
        *,
        scope: OwnerScope,
        client: LLM,
    ) -> tuple[str, list]:
        raw = payload.get("attachments", [])
        if not isinstance(raw, list):
            raise TypeError("attachments must be a list")
        if len(raw) > 10:
            raise ValueError("attachments must be a bounded list")
        if not raw:
            return "", []
        if self._files is None:
            raise ValueError("attachment service is unavailable")
        files = []
        manifest = [
            "Attached files are mounted in the session sandbox. Read them with file tools when needed:"
        ]
        for item in raw:
            if not isinstance(item, dict):
                raise TypeError("attachment must be an object")
            file_id = item.get("file_id")
            filename = item.get("filename")
            sandbox_path = item.get("sandbox_path")
            if not all(
                isinstance(value, str) and value for value in (file_id, filename, sandbox_path)
            ):
                raise ValueError("attachment metadata is incomplete")
            file = await self._files.get_file_info(str(file_id), scope=scope)
            files.append(file)
            manifest.append(f"- {filename}: {sandbox_path}")
        media = await prepare_media_attachments_from_files(
            files,
            client,
            self._files.file_storage,
        )
        return "\n".join(manifest), media


def _error_chain(error: BaseException):
    """``__cause__``, or ``__context__`` unless explicitly suppressed; cycle-safe."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = (
            current.__cause__
            if current.__cause__ is not None
            else (None if current.__suppress_context__ else current.__context__)
        )


def _provider_status(error: BaseException) -> int | None:
    # ``AppException.status_code`` is our own API mapping (ServerRequestsError is
    # always 500), never a provider answer.
    if isinstance(error, AppException):
        return None
    status = getattr(getattr(error, "response", None), "status_code", None)
    if status is None:
        status = getattr(error, "status_code", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def _provider_server_error(error: BaseException) -> bool:
    """True when the nearest provider HTTP answer in the error's chain is a 5xx.

    The first provider status found decides, so a 4xx raised while handling an
    earlier 5xx stays non-retryable.
    """
    for current in _error_chain(error):
        status = _provider_status(current)
        if status is not None:
            return 500 <= status < 600
    return False


# Model-transport timeouts by exact class name (httpx and provider SDKs), so the
# application layer imports neither; DB-pool or config "timeouts" never match.
_TRANSPORT_TIMEOUT_NAMES = frozenset(
    {
        "TimeoutException",
        "ReadTimeout",
        "ConnectTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "APITimeoutError",
    }
)


def _is_timeout(error: BaseException) -> bool:
    if isinstance(error, AppException):
        return False
    return isinstance(error, TimeoutError) or any(
        cls.__name__ in _TRANSPORT_TIMEOUT_NAMES for cls in type(error).__mro__
    )


_REQUEST_SHAPE_FAILURES = frozenset({"MODEL_MESSAGE_ORDER_INVALID"})


def request_shape_failure(error: BaseException) -> str | None:
    """A request the adapter refused to build (never sent): its stable code."""
    for current in _error_chain(error):
        code = getattr(current, "failure_code", None)
        if code in _REQUEST_SHAPE_FAILURES:
            return code
    return None


def _retryable_model_failure(error: BaseException) -> str | None:
    """Activity failure code for a transient model fault, else None (re-raise).

    The nearest provider status or SDK/transport timeout in the chain decides:
    5xx -> ``MODEL_PROVIDER_UNAVAILABLE``, timeout -> ``MODEL_CALL_TIMEOUT``,
    any 4xx (auth, content policy, rate limit) stays non-retryable. Without
    either, the resilience layer's own code decides: an open circuit (or an
    exhausted transient error) is ``MODEL_UNAVAILABLE`` -> provider unavailable.
    """
    codes: set[object] = set()
    for current in _error_chain(error):
        status = _provider_status(current)
        if status is not None:
            return "MODEL_PROVIDER_UNAVAILABLE" if 500 <= status < 600 else None
        if _is_timeout(current):
            return "MODEL_CALL_TIMEOUT"
        codes.add(getattr(current, "error_code", None))
    if MODEL_TIMEOUT in codes:
        return "MODEL_CALL_TIMEOUT"
    if MODEL_UNAVAILABLE in codes:
        return "MODEL_PROVIDER_UNAVAILABLE"
    return None


_MAX_REASONING_BLOCKS = 64


def _reasoning_result(raw: object) -> list[dict[str, JsonValue]] | None:
    """Provider reasoning blocks for the formal result, verbatim; None if malformed.

    Blocks are copied field for field (signatures / encrypted content are never
    rewritten) and come from exactly one provider turn.
    """
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > _MAX_REASONING_BLOCKS:
        return None
    try:
        blocks = [dict(validate_reasoning_block(block)) for block in raw]
    except ValueError:
        return None
    if len({block["provider"] for block in blocks}) > 1:
        return None
    return blocks


def _owner_scope(context: ActivityContext) -> OwnerScope:
    if context.owner_user_id is not None:
        return OwnerScope.personal(context.owner_user_id)
    return OwnerScope.team("execution-kernel", context.team_id or "")


def _charged_usage(
    response, *, messages, prepared, content: str, max_output: int | None = None
) -> dict[str, JsonValue]:
    """The tokens this settled call charges the Run's cap (P3-07).

    The provider-reported total (prompt incl. cache reads/writes plus
    completion incl. reasoning; the larger of normalized and native), never
    below the visible output's estimate (a 0/1 report cannot slip under the
    cap). Without a report (provider without usage, a stream that ended
    without its usage chunk) a conservative estimate: the estimated input plus
    the larger of the maximum output (the manifest's, else the requested
    ``max_tokens`` when known, so hidden reasoning is covered) and the visible
    output, counted by a metric.
    """
    calls = response.get("tool_calls") or ()
    output = (len(content) + len(json.dumps(calls, default=str))) // 4 + 1
    total = settlement_total_tokens(response.get("_usage"))
    if total is not None:
        if total >= output:
            return {"usage_tokens": total}
        return {"usage_tokens": output, "usage_estimated": True}
    if prepared is not None:
        estimate = prepared.estimated_tokens + max(prepared.output_tokens, output)
    else:
        from app.domain.utils.vision_tokens import estimate_messages_tokens

        requested = max_output if type(max_output) is int and max_output > 0 else 0
        estimate = estimate_messages_tokens(messages) + max(requested, output)
    _USAGE_ESTIMATED.add(1)
    logger.warning("model usage unreported; charged estimate tokens=%s", estimate)
    return {"usage_tokens": estimate, "usage_estimated": True}


def _usage_integer(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _public_bindings(payload: dict[str, JsonValue]) -> list[JsonValue]:
    raw = payload.get("resource_bindings", [])
    if not isinstance(raw, list):
        raise TypeError("resource_bindings must be a list")
    if len(raw) > 8:
        raise ValueError("resource_bindings must be a bounded list")
    bindings: list[JsonValue] = []
    for item in raw:
        if not isinstance(item, dict):
            raise TypeError("resource binding must be an object")
        required = ("binding_id", "resource_kind", "resource_id", "version_id")
        if any(not isinstance(item.get(key), str) for key in required):
            raise ValueError("resource binding is incomplete")
        bindings.append(
            {
                key: item[key]
                for key in (
                    "binding_id",
                    "resource_kind",
                    "resource_id",
                    "version_id",
                    "is_current",
                    "supersedes_binding_id",
                )
                if key in item
            }
        )
    return bindings


def _normalize_tool_calls(
    raw_calls: object,
    definitions: tuple[ToolDefinition, ...],
    *,
    max_calls: int = _MAX_TOOL_CALLS,
    withheld: frozenset[str] = frozenset(),
) -> list[dict[str, JsonValue]] | None:
    """Validate and normalize the model's tool calls; None rejects the whole turn.

    ``withheld`` are deferred catalog tools this round does not expose (P3-06):
    a call to one is kept as a read-only, approval-free entry that is never
    frozen, so tool.call answers it with a "not exposed" failed result and the
    Run goes on. A name in neither set still rejects the turn.
    """
    if raw_calls in (None, []):
        return []
    if not isinstance(raw_calls, list) or len(raw_calls) > max_calls:
        return None
    by_name = {definition.name: definition for definition in definitions}
    normalized: list[dict[str, JsonValue]] = []
    seen_call_ids: set[str] = set()
    for index, raw_call in enumerate(raw_calls):
        if not isinstance(raw_call, dict):
            return None
        function = raw_call.get("function")
        if not isinstance(function, dict):
            return None
        name = function.get("name")
        if not isinstance(name, str) or (name not in by_name and name not in withheld):
            return None
        arguments = _arguments(function.get("arguments"))
        if arguments is None:
            return None
        definition = by_name.get(name)
        if definition is None:
            definition = _withheld_definition(name)
        if definition.approval_feedback_param:
            # The model may propose options, but cannot impersonate the user's
            # eventual choice through a server-owned feedback parameter.
            arguments.pop(definition.approval_feedback_param, None)
        encoded = json.dumps(
            arguments,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        if len(encoded) > _MAX_ARGUMENT_BYTES:
            return None
        call_id = raw_call.get("id")
        if not isinstance(call_id, str) or not call_id.strip():
            call_id = hashlib.sha256(f"{index}:{name}:".encode() + encoded).hexdigest()[:32]
        if call_id in seen_call_ids:
            return None
        seen_call_ids.add(call_id)
        entry: dict[str, JsonValue] = {
            "call_id": call_id,
            "name": name,
            "arguments": arguments,
            "requires_approval": definition.requires_approval,
            "risk_summary": definition.risk_summary,
            "approval_kind": definition.approval_kind,
            # Round routing/scheduling metadata from the tool's declared policy:
            # the planner routes on activity_type and serialises by group and
            # effect — never by tool name.
            "activity_type": definition.activity_type,
            "concurrency_group": definition.concurrency_group,
            "effect": definition.effect,
        }
        # Declarative approval-card metadata (clarification tools): the card's
        # prompt text and selectable options come from the tool's own
        # arguments, per the parameters the tool declared — never keyed on
        # tool names.
        if definition.approval_prompt_param:
            prompt = arguments.get(definition.approval_prompt_param)
            if isinstance(prompt, str) and prompt.strip():
                entry["risk_summary"] = prompt.strip()[:1024]
        if definition.approval_choices_param:
            raw_choices = arguments.get(definition.approval_choices_param)
            choices = [
                choice.strip()[:200]
                for choice in (raw_choices if isinstance(raw_choices, list) else [])
                if isinstance(choice, str) and choice.strip()
            ]
            if choices:
                entry["approval_choices"] = choices[:6]
        normalized.append(entry)
    return normalized


def _withheld_names(snapshot) -> frozenset[str]:
    exposure = getattr(snapshot, "exposure", None) if snapshot is not None else None
    if exposure is None:
        return frozenset()
    return frozenset(name for name, _ in exposure.deferred_catalog)


def _withheld_definition(name: str) -> ToolDefinition:
    """Scheduling shape of a call to a withheld deferred tool: read-only, ungated."""
    return ToolDefinition(
        name=name,
        tool_schema={"type": "function", "function": {"name": name}},
        requires_approval=False,
        risk_summary=f"not exposed: {name}",
        exposure_tier="deferred",
    )


def _arguments(raw: object) -> dict[str, JsonValue] | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if not isinstance(raw, dict):
        return None
    try:
        # Round-trip rejects arbitrary Python objects and normalizes JSON values.
        value = json.loads(json.dumps(raw, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


__all__ = ["ModelCallActivityHandler"]


class _PreparedContextGuard:
    """Every fallback uses the same manifest and rechecks its live authority."""

    def __init__(self, downstream, validation, manifest, request, context, catalog):
        self.downstream, self.validation, self.manifest = downstream, validation, manifest
        self.request, self.context, self.catalog = request, context, catalog
        self.accepted = 0
        self.rejection_code = None

    async def before_send(self, model, payload):
        try:
            await self.validation.validate(
                self.manifest, self.request, self.context, catalog=self.catalog
            )
            permit = await self.downstream.before_send(model, payload)
        except PermissionError:
            self.rejection_code = "CONTEXT_SOURCE_AUTHORIZATION_REVOKED"
            raise
        except ValueError as error:
            if re.fullmatch(r"CONTEXT_[A-Z_]{1,80}", str(error)):
                self.rejection_code = str(error)
            raise
        self.accepted += 1
        return permit

    async def after_send(self, identity, usage, revision, *, response=None):
        return await self.downstream.after_send(identity, usage, revision, response=response)

    async def after_completion(self, identity, revision, **evidence):
        return await self.downstream.after_completion(identity, revision, **evidence)
