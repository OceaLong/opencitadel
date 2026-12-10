"""``code_execute`` (spec ``code.execute``, P3-09): restricted programmatic tool calls.

The model submits a Python script; the sandbox runs it. The script may call
native_safe read-only tools through the pre-installed ``opencitadel_tools``
client (``opencitadel_tools.call("kb_search", query=...)``). The sandbox never
connects to the kernel: the callback bridge (application layer, injected as
``bridge_factory``) drains the sandbox callback queue, re-checks every
callback against the Run's governance and answers it.

Only the script's output reaches the model (a bounded, fenced excerpt plus a
read-back path) together with ``sub_invocations`` (one digest record per
executed callback); callback results themselves never enter the model context.

The script text is part of the arguments, so it is what an approval binds
(``CODE_EXECUTE_INTERACTIVE``: approval per policy, like ``shell``).
"""

from __future__ import annotations

import shlex
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol, TypedDict

from pydantic import Field

from app.domain.models.tool_result import ToolResult
from app.domain.services.tools.base import BaseTool, tool
from app.domain.services.tools.capability_policy import CODE_EXECUTE_INTERACTIVE
from app.domain.services.tools.errors import ToolInvocationError
from app.domain.services.tools.untrusted import fence_untrusted_tool_result

CODE_EXECUTE_TOOL_NAME = "code_execute"
CODE_EXECUTE_PACK = "code_execute"
MAX_TIMEOUT_S = 120
DEFAULT_TIMEOUT_S = 60
# The tool.call Activity times out after ``tool_timeout_seconds``; the script
# must end this much earlier (kill grace, session open, output read, clear).
ACTIVITY_OVERHEAD_S = 30
MAX_SOURCE_BYTES = 262_144
STDOUT_EXCERPT_BYTES = 16 * 1024
CODE_LANGUAGES = ("python",)
# Interpreter of the sandbox image (``opencitadel_tools`` lives in its site-packages).
SANDBOX_PYTHON = "/venv/bin/python"
CODE_WORKDIR = "/home/ubuntu"
# The kernel gives up on a script this long after its own ``timeout`` should
# have stopped it (and kills the shell session).
_KILL_GRACE_S = 10
_WAIT_STEP_S = 5
_TIMEOUT_EXIT_CODES = frozenset({124, 137})
# Sandbox exec-command refusal proven to precede any process spawn
# (sandbox/app/services/shell.py); every other exec failure may follow it.
SHELL_COMMAND_NOT_STARTED = "SHELL_COMMAND_NOT_STARTED"


class CodeExecuteResult(TypedDict, total=False):
    """What the callback bridge returns for one script run."""

    success: bool
    data: dict[str, Any]
    sub_invocations: list[dict[str, Any]]
    failure_kind: str
    message: str


@dataclass(frozen=True)
class ScriptOutcome:
    """How the script ended (``exit_code`` None: it never finished or never started)."""

    exit_code: int | None
    stdout: str = ""
    stdout_ref: str | None = None
    timed_out: bool = False
    failure_kind: str | None = None
    message: str = ""
    # False: the script never started (nothing ran; safe to retry).
    started: bool = True


class CodeCallbackBridgePort(Protocol):
    """The application-side callback bridge of one code_execute invocation."""

    @property
    def execution_id(self) -> str: ...

    @property
    def session_id(self) -> str: ...

    async def run(
        self, exec_task: Awaitable[ScriptOutcome], *, deadline_s: float | None = None
    ) -> CodeExecuteResult: ...


class CodeScriptStateUnknown(RuntimeError):
    """The script may be running and could not be confirmed stopped (outcome unknown)."""


class CodeSandboxFault(RuntimeError):
    """The sandbox could not host the script (nothing ran; safe to retry)."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


# invocation subject (frozen at model.call) -> the bridge for that invocation
CodeBridgeFactory = Callable[[Any], CodeCallbackBridgePort]


def code_shell_session(execution_id: str) -> str:
    """Shell session the script runs in (the bridge kills it on overflow)."""
    return f"code-{execution_id}"


def script_timeout_cap(activity_timeout_s: int) -> int:
    """Longest script timeout that still ends inside the tool.call Activity (may be < 1)."""
    return min(MAX_TIMEOUT_S, activity_timeout_s - ACTIVITY_OVERHEAD_S)


def check_code_arguments(
    name: str, arguments: dict[str, Any], *, max_timeout_s: int = MAX_TIMEOUT_S
) -> None:
    """Reject bad ``code_execute`` arguments before anything is prepared or sent."""
    if name != CODE_EXECUTE_TOOL_NAME:
        return
    source = arguments.get("source")
    language = arguments.get("language", "python")
    timeout_s = arguments.get("timeout_s")
    if timeout_s is None:
        timeout_s = min(DEFAULT_TIMEOUT_S, max_timeout_s)
    if not isinstance(source, str) or not source.strip():
        raise ToolInvocationError("code_execute 需要非空的 source", kind="invalid_arguments")
    if len(source.encode("utf-8", errors="surrogatepass")) > MAX_SOURCE_BYTES:
        raise ToolInvocationError(
            f"code_execute 的 source 超过 {MAX_SOURCE_BYTES} 字节", kind="invalid_arguments"
        )
    if language not in CODE_LANGUAGES:
        raise ToolInvocationError("code_execute 只支持 language=python", kind="invalid_arguments")
    if (
        not isinstance(timeout_s, int)
        or isinstance(timeout_s, bool)
        or not 1 <= timeout_s <= max_timeout_s
    ):
        raise ToolInvocationError(
            f"code_execute 的 timeout_s 必须在 1..{max_timeout_s} 秒之间",
            kind="invalid_arguments",
        )


class CodeExecuteToolResult(ToolResult[dict]):
    """``code_execute`` result: the ToolResult plus the callback digest records."""

    sub_invocations: list[dict[str, Any]] = Field(default_factory=list)


def _returncode(result: ToolResult) -> int | None:
    if not result.success or not isinstance(result.data, dict):
        return None
    code = result.data.get("returncode")
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def _excerpt(text: str) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= STDOUT_EXCERPT_BYTES:
        return text
    return encoded[:STDOUT_EXCERPT_BYTES].decode("utf-8", errors="ignore")


class CodeExecuteTool(BaseTool):
    name: str = CODE_EXECUTE_PACK

    def __init__(
        self,
        sandbox,
        bridge_factory: CodeBridgeFactory,
        *,
        python: str = SANDBOX_PYTHON,
        max_timeout_s: int = MAX_TIMEOUT_S,
    ) -> None:
        super().__init__()
        if not 1 <= max_timeout_s <= MAX_TIMEOUT_S:
            raise ValueError("max_timeout_s must be within 1..120")
        # Bounded by the tool.call Activity timeout (``script_timeout_cap``).
        self._max_timeout_s = max_timeout_s
        # Releases the send's Run-grant hold once the script started (P3-09):
        # each callback takes its own hold, so a revocation never waits for
        # the whole script.
        self._release_grant: Callable[[], Awaitable[None]] | None = None
        self.sandbox = sandbox
        self._bridge_factory = bridge_factory
        self._python = python
        self._invocation = None
        # Shell session of the script in flight (killed on activity cancellation).
        self._inflight_session: str | None = None
        # Effect outcome of the last send (``effect_outcome``): "applied" once
        # the script started (its exit, timeout or abort is a known result),
        # "not_applied" when it never started.
        self._outcome: str | None = None

    def effect_outcome(self, tool_name: str, result) -> str | None:
        """Outcome the trusted adapter journals for this send (tool.call ``interpret``)."""
        return self._outcome if tool_name == CODE_EXECUTE_TOOL_NAME else None

    async def on_cancel(self) -> None:
        """Activity cancelled: stop the script so it does not outlive its Activity."""
        session_id, self._inflight_session = self._inflight_session, None
        if session_id is not None:
            try:
                await self.sandbox.kill_process(session_id)
            except (OSError, RuntimeError, ValueError):
                return

    def bind_invocation(self, invocation) -> None:
        """The frozen invocation subject this send executes (set by the catalog adapter)."""
        self._invocation = invocation

    def bind_grant_release(self, release: Callable[[], Awaitable[None]]) -> None:
        """Release of the send's Run-grant hold (set by the catalog adapter)."""
        self._release_grant = release

    def check_arguments(self, name: str, arguments: dict[str, Any]) -> None:
        """Pre-send argument check (the catalog adapter calls it before the preflight)."""
        check_code_arguments(name, arguments, max_timeout_s=self._max_timeout_s)

    @tool(
        name=CODE_EXECUTE_TOOL_NAME,
        description=(
            "在沙箱中运行一段 Python 脚本，适合批量检索、循环与数据整理。脚本内可用 "
            '`import opencitadel_tools; opencitadel_tools.call("kb_search", query="...")` '
            "调用只读工具（返回 dict）；写入类或需审批的工具在脚本内不可用"
            "（返回 TOOL_NOT_CALLABLE_FROM_CODE，请直接调用）。只有脚本的标准输出/错误"
            "（截断摘录与完整输出文件路径）返回给你，请把需要的结论 print 出来。"
        ),
        parameters={
            "source": {
                "type": "string",
                "maxLength": MAX_SOURCE_BYTES,
                "description": "要执行的 Python 源码（≤ 256 KiB）",
            },
            "language": {
                "type": "string",
                "enum": list(CODE_LANGUAGES),
                "description": "脚本语言，目前只支持 python",
            },
            "timeout_s": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_TIMEOUT_S,
                "description": f"脚本超时秒数（1-{MAX_TIMEOUT_S}，默认 {DEFAULT_TIMEOUT_S}）",
            },
        },
        required=["source"],
        policy=CODE_EXECUTE_INTERACTIVE,
    )
    async def code_execute(
        self,
        source: str,
        language: str = "python",
        timeout_s: int | None = None,
    ) -> ToolResult:
        if timeout_s is None:
            timeout_s = min(DEFAULT_TIMEOUT_S, self._max_timeout_s)
        check_code_arguments(
            CODE_EXECUTE_TOOL_NAME,
            {"source": source, "language": language, "timeout_s": timeout_s},
            max_timeout_s=self._max_timeout_s,
        )
        # Nothing has run until the script starts.
        self._outcome = "not_applied"
        if self._invocation is None:
            # Only a frozen, governed invocation may run a script (its id keys
            # every callback invocation).
            return ToolResult(
                success=False,
                message="code_execute requires a frozen invocation",
                failure_kind="CODE_EXECUTE_UNAVAILABLE",
            )
        bridge = self._bridge_factory(self._invocation)
        self._inflight_session = bridge.session_id
        try:
            outcome = await bridge.run(
                self._run_script(bridge, source, timeout_s),
                deadline_s=timeout_s + _KILL_GRACE_S,
            )
        except CodeSandboxFault as fault:
            self._inflight_session = None
            return ToolResult(
                success=False,
                message=f"沙箱暂时无法运行脚本（{fault.code}），脚本未执行，可稍后重试",
                failure_kind=fault.code,
            )
        self._inflight_session = None
        result = CodeExecuteToolResult(
            success=bool(outcome.get("success")),
            message=outcome.get("message") or "",
            failure_kind=outcome.get("failure_kind"),
            data=outcome.get("data") or {},
            sub_invocations=list(outcome.get("sub_invocations") or ()),
        )
        # stdout/stderr come from model-written code: untrusted content.
        return fence_untrusted_tool_result(result, fields=True)

    async def _confirm_killed(self, session_id: str) -> bool:
        try:
            killed = await self.sandbox.kill_process(session_id)
        except Exception:  # noqa: BLE001 - an unconfirmed stop is reported as unknown state
            return False
        return killed.success

    async def _run_script(
        self, bridge: CodeCallbackBridgePort, source: str, timeout_s: int
    ) -> ScriptOutcome:
        execution_id = bridge.execution_id
        session_id = bridge.session_id
        script_path = f"/tmp/opencitadel-code-{execution_id}.py"
        output_path = f"/tmp/opencitadel-code-{execution_id}.out"
        written = await self.sandbox.write_file(script_path, source)
        if not written.success:
            return ScriptOutcome(
                exit_code=None,
                failure_kind="CODE_SANDBOX_UNAVAILABLE",
                message="script was not executed: it could not be written to the sandbox",
                started=False,
            )
        # The script never sees the sandbox API token (defence in depth only: it
        # runs as the API's uid and could read it from /proc) nor the callback
        # token (kernel-only); it only learns its execution id.
        command = (
            "exec env -u SANDBOX_ACCESS_TOKEN"
            f" OPENCITADEL_EXECUTION_ID={shlex.quote(execution_id)}"
            f" OPENCITADEL_CALLBACK_TIMEOUT_S={timeout_s}"
            f" timeout -k 2 {timeout_s} {shlex.quote(self._python)} {shlex.quote(script_path)}"
            f" > {shlex.quote(output_path)} 2>&1"
        )
        started = await self.sandbox.exec_command(session_id, CODE_WORKDIR, command)
        if not started.success:
            code = started.data.get("error_code") if isinstance(started.data, dict) else None
            if code == SHELL_COMMAND_NOT_STARTED:
                # Refused before any process was spawned: provably not run.
                return ScriptOutcome(
                    exit_code=None,
                    failure_kind="CODE_SANDBOX_UNAVAILABLE",
                    message="script was not executed: the sandbox refused to start it",
                    started=False,
                )
            # Any other failure may come after the spawn: the script may be
            # running. Stop it; only a confirmed stop makes the outcome known.
            if not await self._confirm_killed(session_id):
                raise CodeScriptStateUnknown("code_execute start failed; script state unknown")
            self._outcome = "applied"
            return ScriptOutcome(
                exit_code=None,
                failure_kind="CODE_EXECUTE_START_FAILED",
                message="the sandbox reported a start failure; the script was stopped",
            )
        self._outcome = "applied"
        if self._release_grant is not None:
            # Authority and grant were checked at send; the script has started.
            release, self._release_grant = self._release_grant, None
            await release()
        exit_code = _returncode(started)
        deadline = time.monotonic() + timeout_s + _KILL_GRACE_S
        killed = False
        while exit_code is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                await self.sandbox.kill_process(session_id)
                killed = True
                break
            waited = await self.sandbox.wait_process(
                session_id, seconds=max(1, min(_WAIT_STEP_S, int(remaining)))
            )
            exit_code = _returncode(waited)
        output = await self.sandbox.read_file(output_path, max_length=STDOUT_EXCERPT_BYTES)
        content = output.data.get("content") if isinstance(output.data, dict) else None
        return ScriptOutcome(
            exit_code=exit_code,
            stdout=_excerpt(content if isinstance(content, str) else ""),
            stdout_ref=output_path,
            timed_out=killed or exit_code in _TIMEOUT_EXIT_CODES,
        )


__all__ = [
    "CODE_EXECUTE_PACK",
    "CODE_EXECUTE_TOOL_NAME",
    "MAX_SOURCE_BYTES",
    "MAX_TIMEOUT_S",
    "STDOUT_EXCERPT_BYTES",
    "CodeBridgeFactory",
    "CodeCallbackBridgePort",
    "CodeExecuteResult",
    "CodeExecuteTool",
    "CodeExecuteToolResult",
    "CodeSandboxFault",
    "CodeScriptStateUnknown",
    "ScriptOutcome",
    "check_code_arguments",
    "code_shell_session",
    "script_timeout_cap",
]
