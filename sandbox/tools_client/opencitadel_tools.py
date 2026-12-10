"""OpenCitadel tool callbacks for scripts run by `code.execute`.

Usage inside a `code.execute` script::

    import opencitadel_tools

    hits = opencitadel_tools.call("kb_search", query="refund policy")

`call()` performs no network or filesystem side effects of its own: it writes one request
file into this execution's local callback spool and blocks until the kernel has run the
tool and written the result back. Only read-only tools allowed for this execution can be
called; anything else fails with `CallbackError(code="TOOL_NOT_CALLABLE_FROM_CODE")` and
must be called by the agent directly instead.

Standard library only, so it can be imported by any Python 3.9+ interpreter in the sandbox.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any

__all__ = ["CALLBACK_ROOT", "CallbackError", "call"]

CALLBACK_ROOT = "/home/ubuntu/.opencitadel/callbacks"
POLL_INTERVAL_S = 0.05
DEFAULT_TIMEOUT_S = 110.0
MAX_REQUEST_BYTES = 64 * 1024
MAX_ARGUMENTS = 32

_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_EXECUTION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class CallbackError(RuntimeError):
    """The kernel (or the sandbox queue) refused or failed the callback."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}" if message else code)


def _spool_dir() -> str:
    execution_id = os.environ.get("OPENCITADEL_EXECUTION_ID", "")
    if not _EXECUTION_ID_PATTERN.match(execution_id):
        raise RuntimeError(
            "opencitadel_tools.call() only works inside a code.execute script "
            "(OPENCITADEL_EXECUTION_ID is not set)"
        )
    root = os.environ.get("OPENCITADEL_CALLBACK_ROOT", CALLBACK_ROOT)
    spool = os.path.join(root, execution_id)
    if not os.path.isdir(spool):
        raise RuntimeError(f"callback spool {spool} does not exist; the execution has ended")
    return spool


def _timeout_s() -> float:
    raw = os.environ.get("OPENCITADEL_CALLBACK_TIMEOUT_S", "")
    if not raw:
        return DEFAULT_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"OPENCITADEL_CALLBACK_TIMEOUT_S must be a number, got {raw!r}") from exc
    if value <= 0:
        raise ValueError("OPENCITADEL_CALLBACK_TIMEOUT_S must be positive")
    return value


def _encode_request(callback_id: str, name: str, arguments: dict[str, Any]) -> bytes:
    if not isinstance(name, str) or not _NAME_PATTERN.match(name):
        raise ValueError(f"invalid tool name {name!r}")
    if len(arguments) > MAX_ARGUMENTS:
        raise ValueError(f"at most {MAX_ARGUMENTS} keyword arguments are allowed")
    payload = {
        "id": callback_id,
        "name": name,
        "arguments": arguments,
        # timezone.utc rather than datetime.UTC keeps the library importable on Python < 3.11.
        "created_at": datetime.now(timezone.utc).isoformat(),  # noqa: UP017
    }
    try:
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise TypeError(f"arguments for {name!r} must be JSON-serialisable: {exc}") from exc
    if len(data) > MAX_REQUEST_BYTES:
        raise ValueError(f"arguments for {name!r} exceed {MAX_REQUEST_BYTES} bytes")
    return data


def _write_atomic(path: str, data: bytes) -> None:
    tmp = os.path.join(os.path.dirname(path), "." + os.path.basename(path) + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _remove(path: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)


def call(name: str, /, **arguments: Any) -> dict[str, Any]:
    """Call an allowed read-only tool through the kernel and return its result dict.

    Raises `CallbackError` when the call is refused or the tool fails, `TimeoutError`
    when no result arrives within `OPENCITADEL_CALLBACK_TIMEOUT_S` seconds (default 110),
    and `ValueError`/`TypeError` for invalid names or non-JSON arguments.
    """
    spool = _spool_dir()
    timeout_s = _timeout_s()
    callback_id = uuid.uuid4().hex
    data = _encode_request(callback_id, name, arguments)
    request_path = os.path.join(spool, f"{callback_id}.req.json")
    result_path = os.path.join(spool, f"{callback_id}.res.json")

    _write_atomic(request_path, data)
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            with open(result_path, "rb") as handle:
                raw = handle.read()
        except FileNotFoundError:
            if time.monotonic() >= deadline:
                _remove(request_path)
                raise TimeoutError(
                    f"tool callback {name!r} got no result within {timeout_s:g}s"
                ) from None
            time.sleep(POLL_INTERVAL_S)
            continue
        _remove(result_path)
        break

    try:
        response = json.loads(raw)
    except ValueError as exc:
        raise CallbackError("CALLBACK_RESPONSE_INVALID", "unreadable callback result") from exc
    if not isinstance(response, dict):
        raise CallbackError("CALLBACK_RESPONSE_INVALID", "unreadable callback result")
    if response.get("ok") is True and isinstance(response.get("result"), dict):
        return response["result"]
    error = response.get("error")
    if isinstance(error, dict):
        raise CallbackError(
            str(error.get("code") or "CALLBACK_FAILED"), str(error.get("message") or "")
        )
    raise CallbackError("CALLBACK_RESPONSE_INVALID", "unreadable callback result")
