"""Kernel callback bridge of ``code_execute`` (P3-09).

The sandbox never connects to the kernel. While the script runs, the bridge
long-polls the sandbox callback queue over the data plane and answers every
request itself:

* The sandbox's allowlist is defence in depth only. Scripts run as the
  sandbox API's uid with sudo, so any spool entry may be forged or injected.
  Every dequeued entry is therefore untrusted input and is re-checked here:
  - a well-formed request;
  - a tool resolved from the current catalog whose frozen contract is
    ``effect=read_only`` with ``capability=native_safe``;
  - ``code_tool_callbacks_max``.

  For an accepted call, ``CatalogCallbackTools`` evaluates the Run's frozen
  policy. The send then goes through ``AgentToolCatalog.invoke``, which binds
  the contract and re-checks scope, epoch, grant, kill switch and the
  frozen-verdict drift.
* Each executed callback is a full Invocation:
  - ``invocation_id = uuid5(code_invocation_id, f"callback:{ordinal}")``;
  - it is listed in ``sub_invocations`` as digests only (``created_at``,
    which the script supplies, is never part of a digest);
  - its result goes back to the script, never to the model.
* Determinism: ordinals are the sandbox's per-execution sequence numbers, so a
  sequential script is numbered the same on every run. A multithreaded script
  may number its concurrent calls in a different order on each run.
  Recording/replay aligns on ``(code_invocation_id, ordinal)``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol
from uuid import UUID

from app.application.execution.activities.tool_call import SEND_TIME_DENIALS
from app.domain.evaluation.configuration import digest
from app.domain.evaluation.recording import code_callback_invocation_id, code_callback_slot
from app.domain.execution.tool_contract import (
    RecordedContract,
    ToolApprovalSubject,
    ToolContractChanged,
    ToolPreparationFailed,
)
from app.domain.models.tool_policy import ToolEffect
from app.domain.services.policy.model import POLICY_DENIED, POLICY_UNAVAILABLE
from app.domain.services.tools.capability_policy import CapabilityDeniedError
from app.domain.services.tools.code_execute_tool import (
    MAX_TIMEOUT_S,
    CodeExecuteResult,
    CodeSandboxFault,
    ScriptOutcome,
    code_shell_session,
)
from app.domain.services.tools.errors import ToolInvocationError

logger = logging.getLogger(__name__)

CODE_CALLBACK_SANDBOX_FAULT = "CODE_SANDBOX_UNAVAILABLE"
NOT_CALLABLE = "TOOL_NOT_CALLABLE_FROM_CODE"
NOT_CALLABLE_MESSAGE = "请直接调用该工具"
CALLBACKS_EXCEEDED = "CODE_TOOL_CALLBACKS_EXCEEDED"
SESSION_LOST = "CODE_CALLBACK_SESSION_LOST"
SESSION_NOT_AUTHORIZED = "CALLBACK_SESSION_NOT_AUTHORIZED"
CALLBACK_FAILED = "CALLBACK_FAILED"
RESULT_TOO_LARGE = "CALLBACK_RESULT_TOO_LARGE"
# The sandbox refuses a result over 1 MiB; keep room for the envelope.
MAX_CALLBACK_RESULT_BYTES = 1024 * 1024 - 4096
# The sandbox clamps a session to 200 calls; one extra lets the kernel see the
# overflowing call (and kill the script) instead of the sandbox refusing it.
_SANDBOX_MAX_CALLS = 200
_POLL_WAIT_S = 5
_POLL_FAILURES_MAX = 5
_POLL_RETRY_DELAY_S = 0.5
# Authority / kill switch re-check while the script runs, with or without
# callbacks: checked before a poll once this interval elapsed, so the gap is at
# most the interval plus one poll wait (≤ 5 s + 5 s).
_AUTHORITY_CHECK_INTERVAL_S = 5.0
# After the script ended, accepted callbacks get this long to finish.
_DRAIN_GRACE_S = 10.0
CALLBACK_TIMEOUT = "CALLBACK_TIMEOUT"
# Session TTL: the longest script timeout plus the kill grace and drain margin
# (the sandbox clamps it to 900 s).
_SESSION_TTL_S = MAX_TIMEOUT_S + 180
_CALLBACK_ID = re.compile(r"^[0-9]{6,12}$")
_TOOL_NAME = re.compile(r"^[A-Za-z0-9_\-]{1,128}$")


class CallbackTools(Protocol):
    """The governed tools a script may call back (``CatalogCallbackTools`` in production)."""

    async def prepare(self) -> None: ...

    def allowed(self) -> frozenset[str]: ...

    def contract(self, name: str) -> RecordedContract | None: ...

    async def invoke(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        contract: RecordedContract,
        invocation_id: UUID,
        ordinal: int,
    ) -> dict[str, Any]: ...

    async def check_authority(self) -> tuple[str, str] | None:
        """``(failure_kind, message)`` once the Run's authority ended, else None."""
        ...


CallbackRecorder = Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], Awaitable[None]]


class CallbackAuthorityLost(Exception):
    """The Run's authority ended mid-script (grant revoked, kill switch, policy change).

    The bridge answers this callback with ``result``, refuses every later
    callback and stops the script; the code_execute result is typed
    ``failure_kind``.
    """

    def __init__(self, failure_kind: str, message: str, result: dict[str, Any]) -> None:
        super().__init__(message)
        self.failure_kind = failure_kind
        self.message = message
        self.result = result


def _failed(failure_kind: str, message: str) -> dict[str, Any]:
    return {"success": False, "failure_kind": failure_kind, "message": message}


def callable_from_code(contract: RecordedContract | None) -> bool:
    """Only native_safe read-only tools may run inside a script (this phase)."""
    return (
        contract is not None
        and contract.policy.effect == ToolEffect.READ_ONLY
        and contract.effect_contract is not None
        and contract.effect_contract.capability == "native_safe"
    )


def _script_view(result: Any) -> dict[str, Any]:
    """The callback result the script receives: no kernel-reserved (``_``) fields."""
    if not isinstance(result, dict):
        return _failed(CALLBACK_FAILED, "tool returned a non-object result")
    return {key: value for key, value in result.items() if not str(key).startswith("_")}


def _encoded_size(value: dict[str, Any]) -> int | None:
    try:
        return len(
            json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        )
    except (TypeError, ValueError):
        return None


class CodeCallbackBridge:
    """Drains one script's callback queue until the script ends."""

    def __init__(
        self,
        catalog_built: CallbackTools,
        *,
        sandbox,
        code_invocation_id: UUID,
        parallel_limit: int,
        callbacks_max: int,
        record: CallbackRecorder | None = None,
    ) -> None:
        if parallel_limit < 1 or callbacks_max < 1:
            raise ValueError("parallel_limit and callbacks_max must be positive")
        self._tools = catalog_built
        self._sandbox = sandbox
        self._code_invocation_id = code_invocation_id
        self._parallel_limit = parallel_limit
        self._callbacks_max = callbacks_max
        self._record = record
        # Unpredictable: a script holding the sandbox token cannot pre-open
        # (squat) this execution's session or guess its callback token.
        self._execution_id = secrets.token_hex(16)
        self._token = secrets.token_urlsafe(32)
        self._semaphore = asyncio.Semaphore(parallel_limit)
        self._seen: set[int] = set()
        self._accepted = 0
        self._sub_invocations: list[dict[str, Any]] = []
        self._handlers: set[asyncio.Task] = set()
        self._abort: tuple[str, str] | None = None
        # Set when the Run's authority ended mid-script: no later callback runs.
        self._halted = False
        # Monotonic time after which a callback is cut off (the script's deadline).
        self._deadline: float | None = None

    @property
    def execution_id(self) -> str:
        return self._execution_id

    @property
    def session_id(self) -> str:
        return code_shell_session(self._execution_id)

    def _session(self) -> dict[str, str]:
        return {"execution_id": self._execution_id, "callback_token": self._token}

    async def _open(self) -> None:
        try:
            await self._tools.prepare()
        except (OSError, RuntimeError, ValueError, PermissionError) as error:
            raise CodeSandboxFault("CODE_CALLBACKS_UNAVAILABLE", str(error)) from error
        opened = await self._sandbox.open_callbacks(
            **self._session(),
            allowed_callbacks=sorted(
                name
                for name in self._tools.allowed()
                if callable_from_code(self._tools.contract(name))
            ),
            max_calls=min(self._callbacks_max + 1, _SANDBOX_MAX_CALLS),
            max_in_flight=self._parallel_limit,
            ttl_s=_SESSION_TTL_S,
        )
        if not opened.success:
            # 503 slots exhausted / 409 conflict / transport: a sandbox fault.
            # Nothing has run yet, so the model may simply retry.
            code = opened.data.get("error_code") if isinstance(opened.data, dict) else None
            raise CodeSandboxFault(code or CODE_CALLBACK_SANDBOX_FAULT, opened.message or "")

    async def run(
        self, exec_task: Awaitable[ScriptOutcome], *, deadline_s: float | None = None
    ) -> CodeExecuteResult:
        try:
            await self._open()
        except BaseException:
            if asyncio.iscoroutine(exec_task):
                exec_task.close()
            raise
        if deadline_s is not None:
            self._deadline = time.monotonic() + deadline_s
        script = asyncio.ensure_future(exec_task)
        try:
            await self._drain(script)
            outcome = await script
            if self._handlers:
                # Accepted callbacks (≤ callbacks_max, read-only) may finish and
                # are recorded even when the script already ended, for at most
                # _DRAIN_GRACE_S; the rest are cancelled and recorded failed.
                _, late = await asyncio.wait(self._handlers, timeout=_DRAIN_GRACE_S)
                for handler in late:
                    handler.cancel()
                if late:
                    await asyncio.wait(late)
        finally:
            if not script.done():
                script.cancel()
            for handler in self._handlers:
                handler.cancel()
            cleared = await self._sandbox.clear_callbacks(**self._session())
            if not cleared.success:
                logger.warning("code_execute callback session was not cleared")
        return self._result(outcome)

    async def _check_authority(self) -> None:
        check = getattr(self._tools, "check_authority", None)
        if check is None or self._halted:
            return
        lost = await check()
        if lost is not None:
            await self._stop(*lost)

    async def _drain(self, script: asyncio.Future) -> None:
        failures = 0
        redeliver = False
        next_check = time.monotonic() + _AUTHORITY_CHECK_INTERVAL_S
        while not script.done():
            if time.monotonic() >= next_check:
                # Even a script that makes no callbacks stops when the Run's
                # grant is revoked or a kill switch is turned on.
                next_check = time.monotonic() + _AUTHORITY_CHECK_INTERVAL_S
                await self._check_authority()
            poll = asyncio.ensure_future(
                self._sandbox.poll_callbacks(_POLL_WAIT_S, **self._session(), redeliver=redeliver)
            )
            await asyncio.wait({poll, script}, return_when=asyncio.FIRST_COMPLETED)
            if not poll.done():
                # The script ended: nobody waits for anything still queued.
                poll.cancel()
                return
            polled = poll.result()
            if not polled.success:
                code = polled.data.get("error_code") if isinstance(polled.data, dict) else None
                failures += 1
                if code == SESSION_NOT_AUTHORIZED or failures >= _POLL_FAILURES_MAX:
                    # Session lost (sandbox API restarted / expired): no callback
                    # can be answered any more; stop the script.
                    self._abort = (SESSION_LOST, "callback session lost; the script was stopped")
                    await self._kill()
                    return
                # A lost response may have carried delivered requests: ask for
                # every unanswered one again (duplicates are ignored by ordinal).
                redeliver = True
                await asyncio.sleep(_POLL_RETRY_DELAY_S)
                continue
            failures = 0
            redeliver = False
            requests = polled.data if isinstance(polled.data, list) else []
            for request in requests:
                await self._dispatch(request)

    @staticmethod
    def _sub_invocation(
        ordinal, invocation_id, name, contract, arguments, result, started, *, size=0
    ) -> dict[str, Any]:
        return {
            "ordinal": ordinal,
            "invocation_id": str(invocation_id),
            "tool_name": name,
            "contract_digest": contract.digest,
            "args_digest": digest(arguments),
            "result_digest": digest(result) if size is not None else digest(None),
            "duration_ms": int((time.monotonic() - started) * 1000),
            "status": "succeeded" if result.get("success") is True else "failed",
        }

    def _halt_refusal(self) -> dict[str, Any]:
        kind = self._abort[0] if self._abort is not None else "TOOL_AUTHORIZATION_CHANGED"
        return _failed(kind, "运行授权已变更，脚本内工具回调已停止")

    async def _stop(self, failure_kind: str, message: str) -> None:
        self._halted = True
        if self._abort is None:
            self._abort = (failure_kind, f"{message}; the script was stopped")
            await self._kill()

    async def _kill(self) -> None:
        try:
            killed = await self._sandbox.kill_process(self.session_id)
        except Exception:
            # The script's own timeout still stops it; the bridge keeps going.
            logger.warning("code_execute script could not be killed", exc_info=True)
            return
        if not killed.success:
            logger.warning("code_execute script could not be killed")

    async def _post(self, callback_id: str, result: dict[str, Any]) -> None:
        posted = await self._sandbox.put_callback_result(callback_id, result, **self._session())
        if not posted.success:
            logger.warning("code_execute callback result was not delivered")

    async def _dispatch(self, request: Any) -> None:
        if not isinstance(request, dict):
            return
        callback_id, ordinal = request.get("id"), request.get("ordinal")
        if (
            not isinstance(callback_id, str)
            or not _CALLBACK_ID.fullmatch(callback_id)
            or type(ordinal) is not int
            or int(callback_id) != ordinal
            or ordinal in self._seen
        ):
            # Not a sandbox-numbered request (or a duplicate): never executed.
            return
        self._seen.add(ordinal)
        name, arguments = request.get("name"), request.get("arguments")
        if self._halted:
            await self._post(callback_id, self._halt_refusal())
            return
        self._accepted += 1
        if self._accepted > self._callbacks_max:
            await self._post(
                callback_id,
                _failed(
                    CALLBACKS_EXCEEDED,
                    f"脚本内工具回调超过上限 {self._callbacks_max}，脚本已终止",
                ),
            )
            if self._abort is None:
                self._abort = (
                    CALLBACKS_EXCEEDED,
                    f"tool callbacks exceeded {self._callbacks_max}; the script was stopped",
                )
                await self._kill()
            return
        if (
            not isinstance(name, str)
            or not _TOOL_NAME.fullmatch(name)
            or not isinstance(arguments, dict)
        ):
            await self._post(callback_id, _failed("CALLBACK_REQUEST_INVALID", "invalid request"))
            return
        contract = self._tools.contract(name)
        if not callable_from_code(contract):
            await self._post(callback_id, _failed(NOT_CALLABLE, NOT_CALLABLE_MESSAGE))
            return
        handler = asyncio.ensure_future(
            self._execute(callback_id, ordinal, name, arguments, contract)
        )
        self._handlers.add(handler)

    async def _execute(
        self,
        callback_id: str,
        ordinal: int,
        name: str,
        arguments: dict[str, Any],
        contract: RecordedContract,
    ) -> None:
        invocation_id = code_callback_invocation_id(self._code_invocation_id, ordinal)
        lost: CallbackAuthorityLost | None = None
        async with self._semaphore:
            if self._halted:
                # Queued behind the semaphore when the authority ended: never sent.
                await self._post(callback_id, self._halt_refusal())
                return
            started = time.monotonic()
            remaining = max(0.0, self._deadline - started) if self._deadline is not None else None
            try:
                raw = await asyncio.wait_for(
                    self._tools.invoke(
                        name,
                        arguments,
                        contract=contract,
                        invocation_id=invocation_id,
                        ordinal=ordinal,
                    ),
                    timeout=remaining,
                )
            except TimeoutError:
                raw = _failed(
                    CALLBACK_TIMEOUT, "tool call did not finish before the script deadline"
                )
            except asyncio.CancelledError:
                # Cut off after the script ended: recorded as failed, never answered.
                self._sub_invocations.append(
                    self._sub_invocation(
                        ordinal,
                        invocation_id,
                        name,
                        contract,
                        arguments,
                        _failed(CALLBACK_TIMEOUT, "cancelled after the script ended"),
                        started,
                    )
                )
                raise
            except CallbackAuthorityLost as error:
                lost, raw = error, error.result
                # Refuse everything after this before releasing the semaphore.
                self._halted = True
            except Exception:
                # A failing read reaches the script as a typed result, never aborts the bridge.
                logger.warning("code_execute callback %s failed", name, exc_info=True)
                raw = _failed(CALLBACK_FAILED, "tool call failed")
        result = _script_view(raw)
        size = _encoded_size(result)
        sub_invocation = self._sub_invocation(
            ordinal, invocation_id, name, contract, arguments, result, started, size=size
        )
        self._sub_invocations.append(sub_invocation)
        if self._record is not None:
            await self._record(
                code_callback_slot(self._code_invocation_id, ordinal), sub_invocation, result
            )
        if lost is not None:
            await self._stop(lost.failure_kind, lost.message)
        if size is None:
            result = _failed(CALLBACK_FAILED, "tool result is not JSON")
        elif size > MAX_CALLBACK_RESULT_BYTES:
            result = _failed(RESULT_TOO_LARGE, "tool result exceeds 1 MiB")
        await self._post(callback_id, result)

    def _result(self, outcome: ScriptOutcome) -> CodeExecuteResult:
        result: CodeExecuteResult = {
            "success": outcome.exit_code == 0 and self._abort is None,
            "data": {
                "exit_code": outcome.exit_code,
                "stdout_excerpt": outcome.stdout,
                "stdout_ref": outcome.stdout_ref,
            },
            "sub_invocations": sorted(self._sub_invocations, key=lambda item: item["ordinal"]),
        }
        if self._abort is not None:
            result["failure_kind"], result["message"] = self._abort
        elif outcome.failure_kind is not None:
            result["failure_kind"], result["message"] = outcome.failure_kind, outcome.message
        elif outcome.timed_out:
            result["failure_kind"] = "CODE_EXECUTE_TIMEOUT"
            result["message"] = "script timed out"
        return result


def _callback_subject(
    parent: ToolApprovalSubject,
    name: str,
    contract: RecordedContract,
    arguments: dict[str, Any],
    *,
    invocation_id: UUID,
    ordinal: int,
) -> ToolApprovalSubject:
    """The callback's own exact intent, bound to the parent's frozen authority."""
    return ToolApprovalSubject(
        invocation_id=invocation_id,
        originating_activity_id=parent.originating_activity_id,
        tool_call_id=f"{parent.tool_call_id}:callback:{ordinal}",
        tool_name=name,
        # Never loaded from the object store: the contract is the one just
        # described from the current catalog and re-checked at send.
        contract_ref=f"code_callback:{parent.invocation_id}:{ordinal}",
        contract_object_digest=contract.digest,
        contract_digest=contract.digest,
        arguments_digest=digest(arguments),
        target_digest=digest({"rule": "all_arguments_v1", "arguments": arguments}),
        # The Run's authority frozen with the code_execute call: a scope or
        # epoch change since then refuses every callback.
        scope_digest=parent.scope_digest,
        authorization_epoch=parent.authorization_epoch,
    )


class CatalogCallbackTools:
    """Callback tools backed by the live catalog (``AgentToolCatalog``).

    ``contracts`` describes the current catalog's candidate tools;
    ``evaluate`` is the Run's frozen policy evaluator; ``invoke`` is
    ``AgentToolCatalog.invoke`` bound to the Activity's payload and context.
    """

    def __init__(
        self,
        *,
        parent: ToolApprovalSubject,
        contracts: Callable[[], Awaitable[dict[str, RecordedContract]]],
        evaluate,
        invoke: Callable[..., Awaitable[dict[str, Any]]],
        authority: Callable[[], Awaitable[tuple[str, str] | None]] | None = None,
    ) -> None:
        self._parent = parent
        self._authority = authority
        self._describe = contracts
        self._evaluate = evaluate
        self._invoke = invoke
        self._contracts: dict[str, RecordedContract] = {}

    async def prepare(self) -> None:
        described = await self._describe()
        self._contracts = {
            name: contract for name, contract in described.items() if callable_from_code(contract)
        }

    def allowed(self) -> frozenset[str]:
        return frozenset(self._contracts)

    async def check_authority(self) -> tuple[str, str] | None:
        return await self._authority() if self._authority is not None else None

    def contract(self, name: str) -> RecordedContract | None:
        return self._contracts.get(name)

    async def invoke(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        contract: RecordedContract,
        invocation_id: UUID,
        ordinal: int,
    ) -> dict[str, Any]:
        subject = _callback_subject(
            self._parent, name, contract, arguments, invocation_id=invocation_id, ordinal=ordinal
        )
        try:
            decision = await self._evaluate(subject, contract, arguments)
        except (OSError, RuntimeError, ValueError):
            return _failed("policy_denied", POLICY_UNAVAILABLE)
        if decision.outcome == "deny":
            return _failed("policy_denied", decision.reason or POLICY_DENIED)
        if decision.outcome != "allow":
            # A call that needs approval cannot pause a running script.
            return _failed(NOT_CALLABLE, NOT_CALLABLE_MESSAGE)
        try:
            return await self._invoke(
                name=name,
                arguments=arguments,
                invocation=subject,
                contract=contract,
                policy_decision=decision,
            )
        except ToolContractChanged as error:
            # Authority that ends mid-script stops the whole script; a
            # per-call refusal (credential pattern, contract) does not.
            if error.reason in SEND_TIME_DENIALS:
                denial = SEND_TIME_DENIALS[error.reason]
                raise CallbackAuthorityLost(
                    denial, "kill switch or policy unavailable", _failed("policy_denied", denial)
                ) from error
            if error.reason == "policy_drift":
                raise CallbackAuthorityLost(
                    "POLICY_DRIFT",
                    "policy changed since the call was frozen",
                    _failed("POLICY_DRIFT", "policy changed since the call was frozen"),
                ) from error
            if error.reason.startswith("authorization"):
                raise CallbackAuthorityLost(
                    "TOOL_AUTHORIZATION_CHANGED",
                    "run authorization changed",
                    _failed("TOOL_AUTHORIZATION_CHANGED", "authorization changed"),
                ) from error
            if error.reason == "credential_leak":
                return _failed("CREDENTIAL_LEAK_BLOCKED", "arguments match a credential pattern")
            return _failed("TOOL_CONTRACT_CHANGED", "tool contract changed")
        except ToolPreparationFailed:
            return _failed("TOOL_PREPARATION_FAILED", "tool preparation failed")
        except ToolInvocationError as error:
            return _failed(error.kind, str(error))
        except CapabilityDeniedError as error:
            return _failed("capability_denied", str(error))


__all__ = [
    "CALLBACKS_EXCEEDED",
    "CODE_CALLBACK_SANDBOX_FAULT",
    "NOT_CALLABLE",
    "CallbackAuthorityLost",
    "CallbackTools",
    "CatalogCallbackTools",
    "CodeCallbackBridge",
    "CodeSandboxFault",
    "callable_from_code",
]
