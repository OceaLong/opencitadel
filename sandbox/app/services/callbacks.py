"""code.execute 回调队列：沙箱内脚本 → 本地文件 spool → 内核长轮询取走并回填结果。

回调方向倒置（spec §11）：沙箱不向内核发起连接。脚本里的 `opencitadel_tools.call()` 只在
`CALLBACK_ROOT/<execution_id>/` 下写一个 `<nonce>.req.json` 并阻塞轮询 `<nonce>.res.json`；
本服务在内核长轮询 `GET /api/callbacks/pending` 时扫描 spool，把合法请求按到达顺序编号
（确定性 ordinal，供 Task 26 的 sub_invocations 录制/回放对齐）后交给内核，内核执行后经
`POST /api/callbacks/{id}/result` 回填，本服务再写出 `<nonce>.res.json` 唤醒脚本。

信任边界（不要高估本模块）：
* 脚本是模型写的代码，与本服务同一 uid（ubuntu），镜像里 ubuntu 还有 sudo。脚本能直接读写、
  伪造、删除任何 spool 文件，也能改写其它执行的 spool 目录——执行之间没有文件系统隔离。
* 因此这里的白名单、参数大小/个数/深度、调用次数、队列上限只是纵深防御：内核侧（Task 26）
  必须对每个取到的回调重新做 native_safe/read_only、次数与参数 schema 校验；录制/回放必须
  容忍脚本注入的额外条目（例如按 ordinal 对齐时出现录制里没有的请求）。
* 本服务自身不执行任何回调，除读写本执行的 spool 目录外不做网络或文件副作用。
* 单个 spool 条目无论多畸形（非法 JSON、NaN/Infinity、孤立代理字符、极深嵌套、目录/FIFO/
  符号链接、不可删除）都只影响该条目：能回错误就回 CALLBACK_REQUEST_INVALID，否则隔离且不再
  重试；`/pending` 不会因 spool 内容而 500。

鉴权：除沙箱 Bearer token 外，每个执行会话还要求内核在开会话时提供的回调 token
（`X-OpenCitadel-Callback-Token`，与 execution id 绑定，恒定时间比对，带过期）。该 token
只以 SHA-256 摘要保存在本进程内存中，不写入 spool，也不出现在脚本环境里——即使脚本读到
沙箱 Bearer token，也无法冒充内核取走/回填任何执行的回调。但持有 Bearer token 的脚本可以
抢占会话槽位，开会话因此返回带类型的错误码，供内核按沙箱故障处理。

`created_at` 来自脚本（或在缺失/非法时取服务器时间），不具确定性，录制/回放对齐时必须排除。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import stat
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

CALLBACK_ROOT = "/home/ubuntu/.opencitadel/callbacks"

# 会话与队列上限（纵深防御；权威上限由内核 policy 决定后在开会话时传入并被这里钳制）。
MAX_SESSIONS = 4
MAX_CALLS_PER_EXECUTION = 200
DEFAULT_MAX_CALLS = 50
MAX_IN_FLIGHT = 16
DEFAULT_MAX_IN_FLIGHT = 4
MAX_SPOOLED_FILES = 64
MAX_REQUEST_BYTES = 64 * 1024
MAX_RESULT_BYTES = 1024 * 1024
MAX_ARGUMENTS = 32
MAX_ARGUMENT_DEPTH = 32
MAX_QUARANTINED = 4096
MAX_ALLOWED_CALLBACKS = 256
MAX_SESSION_TTL_S = 900
DEFAULT_SESSION_TTL_S = 300
MAX_WAIT_S = 25
SCAN_INTERVAL_S = 0.05

EXECUTION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
CALLBACK_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
NONCE_REQUEST_PATTERN = re.compile(r"^([0-9a-f]{32})\.req\.json$")
CREATED_AT_PATTERN = re.compile(r"^[0-9T:.+Z -]{1,64}$")

# 在沙箱内直接拒绝时写回给脚本的错误码（不会进入内核队列）。
ERROR_NOT_CALLABLE = "TOOL_NOT_CALLABLE_FROM_CODE"
ERROR_INVALID_REQUEST = "CALLBACK_REQUEST_INVALID"
ERROR_TOO_LARGE = "CALLBACK_ARGUMENTS_TOO_LARGE"
ERROR_LIMIT_EXCEEDED = "CALLBACK_LIMIT_EXCEEDED"
ERROR_QUEUE_FULL = "CALLBACK_QUEUE_FULL"

# 端点返回给内核的错误码（`data.error_code`）。
SESSION_NOT_AUTHORIZED = "CALLBACK_SESSION_NOT_AUTHORIZED"
SESSION_SLOTS_EXHAUSTED = "CALLBACK_SESSION_SLOTS_EXHAUSTED"
SESSION_CONFLICT = "CALLBACK_SESSION_CONFLICT"
SESSION_INVALID = "CALLBACK_SESSION_INVALID"
CALLBACK_NOT_FOUND = "CALLBACK_NOT_FOUND"
RESULT_CONFLICT = "CALLBACK_RESULT_CONFLICT"
RESULT_INVALID = "CALLBACK_RESULT_INVALID"


class CallbackError(Exception):
    """回调队列的业务错误；`status_code` 为 HTTP 状态码，`code` 为稳定的错误码。"""

    def __init__(self, status_code: int, code: str, msg: str) -> None:
        self.status_code = status_code
        self.code = code
        self.msg = msg
        super().__init__(msg)


# 处理单个 spool 条目时可能出现的全部异常（ValueError 涵盖 JSON/Unicode/pydantic 校验错误）。
_ENTRY_ERRORS = (OSError, ValueError, TypeError, KeyError, RecursionError, MemoryError)


class _PoisonedEntry(Exception):
    """spool 条目无法解析，按 CALLBACK_REQUEST_INVALID 处理。"""


class CallbackRequest(BaseModel):
    """交给内核的一条回调请求。`id` 为执行内确定性序号（零填充），不暴露脚本侧 nonce。
    `created_at` 不具确定性，不得参与录制/回放对齐。"""

    id: str
    ordinal: int
    name: str
    arguments: dict[str, Any]
    created_at: str


class CallbackSessionInfo(BaseModel):
    execution_id: str
    allowed_callbacks: list[str]
    max_calls: int
    max_in_flight: int
    expires_at: str
    spool_dir: str


class CallbackErrorPayload(BaseModel):
    code: str = Field(min_length=1, max_length=128)
    message: str = Field(default="", max_length=4096)


@dataclass
class _Entry:
    ordinal: int
    nonce: str
    name: str
    arguments: dict[str, Any]
    created_at: str
    delivered: bool = False
    response: bytes | None = None

    def to_request(self) -> CallbackRequest:
        return CallbackRequest(
            id=format_callback_id(self.ordinal),
            ordinal=self.ordinal,
            name=self.name,
            arguments=self.arguments,
            created_at=self.created_at,
        )


@dataclass
class _Session:
    execution_id: str
    token_digest: bytes
    allowed: frozenset[str]
    max_calls: int
    max_in_flight: int
    expires_at: float
    spool_dir: Path
    entries: dict[int, _Entry] = field(default_factory=dict)
    seen_nonces: set[str] = field(default_factory=set)
    quarantined: set[str] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def in_flight(self) -> int:
        return sum(1 for entry in self.entries.values() if entry.response is None)

    def info(self) -> CallbackSessionInfo:
        return CallbackSessionInfo(
            execution_id=self.execution_id,
            allowed_callbacks=sorted(self.allowed),
            max_calls=self.max_calls,
            max_in_flight=self.max_in_flight,
            expires_at=datetime.fromtimestamp(self.expires_at, UTC).isoformat(),
            spool_dir=str(self.spool_dir),
        )


def format_callback_id(ordinal: int) -> str:
    return f"{ordinal:06d}"


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _reject_constant(value: str) -> Any:
    raise ValueError(f"non-finite JSON constant {value}")


def _canonical_json(value: Any) -> bytes:
    """严格编码：拒绝 NaN/Infinity（含 1e400 这类溢出成 inf 的数）与孤立代理字符。"""
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _depth_exceeds(value: Any, limit: int) -> bool:
    """迭代计算嵌套深度，避免递归在极深输入上爆栈。"""
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > limit:
            return True
        if isinstance(current, dict):
            stack.extend((child, depth + 1) for child in current.values())
        elif isinstance(current, list):
            stack.extend((child, depth + 1) for child in current)
    return False


def _response_bytes(*, result: dict[str, Any] | None, error: dict[str, Any] | None) -> bytes:
    payload: dict[str, Any] = (
        {"ok": True, "result": result} if error is None else {"ok": False, "error": error}
    )
    return _canonical_json(payload)


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    # 脚本可在 spool 里预置同名符号链接，O_NOFOLLOW + O_EXCL 防止本进程顺着链接改写别处文件。
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _is_real_dir(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _remove_spool(path: Path) -> None:
    """删除 spool：符号链接或非目录只删链接本身，绝不跟随到别处。"""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return
    except OSError:
        logger.warning("无法检查回调 spool %s", path)
        return
    if stat.S_ISDIR(mode):
        shutil.rmtree(path, ignore_errors=True)
    else:
        with contextlib.suppress(OSError):
            path.unlink()


def _quarantine(session: _Session, nonce: str) -> None:
    """记住无法移除的条目，后续扫描跳过。集合有上限，防止脚本制造大量不可删条目耗尽内存。"""
    if len(session.quarantined) < MAX_QUARANTINED:
        session.quarantined.add(nonce)
    else:
        logger.warning("回调隔离集合已满 execution=%s", session.execution_id)


def _read_request(path: str) -> bytes:
    """只读打开且不跟随符号链接、不在 FIFO 上阻塞；只接受普通文件。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise _PoisonedEntry("request cannot be opened as a regular file") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _PoisonedEntry("request must be a regular file")
        chunks: list[bytes] = []
        remaining = MAX_REQUEST_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


class CallbackService:
    """按执行会话管理回调 spool。会话状态只在本进程内存中（要求 uvicorn 单 worker）；沙箱
    API 重启会丢失会话，内核再访问得到 403，按执行失败处理（脚本侧回调超时）。"""

    def __init__(self, root: str | os.PathLike[str] | None = None) -> None:
        self._root = Path(root) if root is not None else Path(CALLBACK_ROOT)
        self._sessions: dict[str, _Session] = {}
        self._registry_lock = asyncio.Lock()

    @property
    def root(self) -> Path:
        return self._root

    # ---- 会话生命周期 -------------------------------------------------------------

    async def open_session(
        self,
        *,
        execution_id: str,
        callback_token: str,
        allowed_callbacks: list[str],
        max_calls: int,
        max_in_flight: int,
        ttl_s: int,
    ) -> CallbackSessionInfo:
        if not EXECUTION_ID_PATTERN.fullmatch(execution_id):
            raise CallbackError(400, SESSION_INVALID, "invalid execution_id")
        if len(allowed_callbacks) > MAX_ALLOWED_CALLBACKS:
            raise CallbackError(400, SESSION_INVALID, "too many allowed_callbacks")
        for name in allowed_callbacks:
            if not CALLBACK_NAME_PATTERN.fullmatch(name):
                raise CallbackError(
                    400, SESSION_INVALID, "invalid callback name in allowed_callbacks"
                )
        token_digest = _digest(callback_token)
        async with self._registry_lock:
            expired = self._pop_expired_sessions()
        await self._remove_spools(expired)

        async with self._registry_lock:
            existing = self._sessions.get(execution_id)
            if existing is not None:
                # 内核崩溃恢复：同 token 重开即返回现有会话（不重置序号与队列）。
                if not hmac.compare_digest(existing.token_digest, token_digest):
                    raise CallbackError(
                        409, SESSION_CONFLICT, "callback session already open for execution"
                    )
                if existing.allowed != frozenset(allowed_callbacks):
                    raise CallbackError(
                        409, SESSION_CONFLICT, "callback session allowlist mismatch"
                    )
                return existing.info()
            if len(self._sessions) >= MAX_SESSIONS:
                raise CallbackError(503, SESSION_SLOTS_EXHAUSTED, "too many open callback sessions")
            spool_dir = self._root / execution_id
            await asyncio.to_thread(self._prepare_spool_dir, spool_dir)
            session = _Session(
                execution_id=execution_id,
                token_digest=token_digest,
                allowed=frozenset(allowed_callbacks),
                max_calls=max(1, min(max_calls, MAX_CALLS_PER_EXECUTION)),
                max_in_flight=max(1, min(max_in_flight, MAX_IN_FLIGHT)),
                expires_at=time.time() + max(1, min(ttl_s, MAX_SESSION_TTL_S)),
                spool_dir=spool_dir,
            )
            self._sessions[execution_id] = session
            return session.info()

    async def close_session(self, execution_id: str, callback_token: str | None) -> None:
        """清空该执行的 spool 并关闭会话（code.execute 结束时调用）。"""
        async with self._registry_lock:
            session = self._authorize(execution_id, callback_token, allow_expired=True)
            self._sessions.pop(execution_id, None)
        await self._remove_spools([session.spool_dir])

    def _prepare_spool_dir(self, spool_dir: Path) -> None:
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        # 新会话总是从空的真实目录开始：残留文件、被换成符号链接/普通文件的旧路径一并清掉。
        _remove_spool(spool_dir)
        spool_dir.mkdir(mode=0o700)

    def _pop_expired_sessions(self) -> list[Path]:
        now = time.time()
        expired: list[Path] = []
        for execution_id, session in list(self._sessions.items()):
            if session.expires_at <= now:
                self._sessions.pop(execution_id, None)
                expired.append(session.spool_dir)
        return expired

    async def _remove_spools(self, spools: list[Path]) -> None:
        for spool in spools:
            await asyncio.to_thread(_remove_spool, spool)

    def _authorize(
        self, execution_id: str | None, callback_token: str | None, *, allow_expired: bool = False
    ) -> _Session:
        """恒定时间比对执行级回调 token。未知执行、token 不符、过期统一 403，不区分原因。"""
        session = self._sessions.get(execution_id or "")
        presented = _digest(callback_token or "")
        expected = session.token_digest if session is not None else _digest("\x00unknown")
        matches = hmac.compare_digest(presented, expected)
        if session is None or not matches or not callback_token:
            raise CallbackError(403, SESSION_NOT_AUTHORIZED, "callback session not authorized")
        if not allow_expired and session.expires_at <= time.time():
            raise CallbackError(403, SESSION_NOT_AUTHORIZED, "callback session not authorized")
        return session

    # ---- 内核侧：取请求 / 回填结果 ------------------------------------------------

    async def pending(
        self,
        execution_id: str | None,
        callback_token: str | None,
        *,
        wait_s: float,
        redeliver: bool = False,
    ) -> list[CallbackRequest]:
        """长轮询：返回尚未交付过的请求；`redeliver=True` 时（内核崩溃恢复）立即返回所有
        已编号但尚未回填结果的请求。"""
        session = self._authorize(execution_id, callback_token)
        wait_s = max(0.0, min(wait_s, MAX_WAIT_S))
        deadline = time.monotonic() + wait_s
        while True:
            async with session.lock:
                await asyncio.to_thread(self._ingest, session)
                ready = [
                    entry
                    for entry in sorted(session.entries.values(), key=lambda e: e.ordinal)
                    if entry.response is None and (redeliver or not entry.delivered)
                ]
                # 先构造响应体，成功后才标记已交付，避免构造失败时条目被吞掉。
                requests = [entry.to_request() for entry in ready]
                for entry in ready:
                    entry.delivered = True
            if requests or time.monotonic() >= deadline or session.expires_at <= time.time():
                return requests
            await asyncio.sleep(SCAN_INTERVAL_S)

    async def post_result(
        self,
        execution_id: str | None,
        callback_token: str | None,
        callback_id: str,
        *,
        result: dict[str, Any] | None,
        error: dict[str, Any] | None,
    ) -> None:
        """回填结果并唤醒脚本。幂等：同一内容重复回填成功；不同内容 409。"""
        session = self._authorize(execution_id, callback_token)
        if (result is None) == (error is None):
            raise CallbackError(400, RESULT_INVALID, "exactly one of result or error is required")
        if not re.fullmatch(r"[0-9]{6}", callback_id):
            raise CallbackError(404, CALLBACK_NOT_FOUND, "callback not found")
        try:
            data = _response_bytes(result=result, error=error)
        except (ValueError, UnicodeError) as exc:
            raise CallbackError(400, RESULT_INVALID, "callback result is not strict JSON") from exc
        if len(data) > MAX_RESULT_BYTES:
            raise CallbackError(413, RESULT_INVALID, "callback result too large")
        async with session.lock:
            entry = session.entries.get(int(callback_id))
            if entry is None or not entry.delivered:
                raise CallbackError(404, CALLBACK_NOT_FOUND, "callback not found")
            if entry.response is not None:
                if hmac.compare_digest(entry.response, data):
                    return
                raise CallbackError(409, RESULT_CONFLICT, "callback result already recorded")
            await asyncio.to_thread(self._deliver_response, session, entry.nonce, data)
            entry.response = data

    # ---- spool 扫描 ---------------------------------------------------------------

    def _deliver_response(self, session: _Session, nonce: str, data: bytes) -> None:
        """写出结果并移除请求文件。spool 被换掉或无法写入时只记日志：结果已在内存中记录，
        脚本侧会超时，不影响内核。"""
        if not _is_real_dir(session.spool_dir):
            logger.warning("回调 spool %s 不是目录，结果未写出", session.spool_dir)
            return
        try:
            _atomic_write(session.spool_dir / f"{nonce}.res.json", data)
        except OSError:
            logger.warning("回调结果写出失败 execution=%s", session.execution_id)
        self._dispose_request(session, nonce)

    def _dispose_request(self, session: _Session, nonce: str) -> None:
        """删除请求条目；删不掉（如目录）就改名移出扫描范围；仍不行就记入隔离集合不再重试。"""
        path = session.spool_dir / f"{nonce}.req.json"
        try:
            path.unlink()
            return
        except FileNotFoundError:
            return
        except OSError:
            pass
        try:
            os.rename(path, session.spool_dir / f".{nonce}.req.quarantined")
            return
        except OSError:
            pass
        _quarantine(session, nonce)

    def _reject(self, session: _Session, nonce: str, code: str, message: str) -> None:
        self._deliver_response(
            session, nonce, _response_bytes(result=None, error={"code": code, "message": message})
        )

    def _ingest(self, session: _Session) -> None:
        """把 spool 中新到达的请求按 (mtime, nonce) 顺序编号入队；违规请求就地回错误。

        队列有界：未回填的请求达到 `max_in_flight` 时不再编号（脚本侧继续等待，形成背压）；
        spool 中积压的原始请求文件超过 `MAX_SPOOLED_FILES` 时，超出部分直接以
        CALLBACK_QUEUE_FULL 拒绝。任何单个条目的异常都只隔离该条目。
        """
        if not _is_real_dir(session.spool_dir):
            return
        try:
            listing = list(os.scandir(session.spool_dir))
        except OSError:
            return
        candidates: list[tuple[int, str, str]] = []
        for dirent in listing:
            match = NONCE_REQUEST_PATTERN.fullmatch(dirent.name)
            if match is None:
                continue
            nonce = match.group(1)
            if nonce in session.seen_nonces or nonce in session.quarantined:
                continue
            try:
                mtime = dirent.stat(follow_symlinks=False).st_mtime_ns
            except OSError:
                continue
            candidates.append((mtime, nonce, dirent.path))
        candidates.sort(key=lambda item: (item[0], item[1]))

        for _, nonce, _path in candidates[MAX_SPOOLED_FILES:]:
            self._contain(session, nonce, ERROR_QUEUE_FULL, "too many queued callbacks")
        for _, nonce, path in candidates[:MAX_SPOOLED_FILES]:
            if session.in_flight() >= session.max_in_flight:
                return
            try:
                self._ingest_one(session, nonce, path)
            except _PoisonedEntry as exc:
                self._contain(session, nonce, ERROR_INVALID_REQUEST, str(exc))
            except _ENTRY_ERRORS:
                logger.warning("回调请求无法处理，已隔离 execution=%s", session.execution_id)
                self._contain(session, nonce, ERROR_INVALID_REQUEST, "request could not be read")

    def _contain(self, session: _Session, nonce: str, code: str, message: str) -> None:
        """回错误并移除条目；若连这一步也失败，则隔离 nonce，保证不再重试也不影响其它条目。"""
        try:
            self._reject(session, nonce, code, message)
        except _ENTRY_ERRORS:
            logger.warning("回调请求隔离失败 execution=%s", session.execution_id)
            _quarantine(session, nonce)

    def _ingest_one(self, session: _Session, nonce: str, path: str) -> None:
        raw = _read_request(path)
        if len(raw) > MAX_REQUEST_BYTES:
            self._reject(session, nonce, ERROR_TOO_LARGE, "callback request exceeds 64 KiB")
            return
        try:
            payload = json.loads(raw, parse_constant=_reject_constant)
        except (ValueError, RecursionError) as exc:
            raise _PoisonedEntry("request is not valid JSON") from exc
        if not isinstance(payload, dict) or payload.get("id") != nonce:
            raise _PoisonedEntry("request id mismatch")
        name = payload.get("name")
        arguments = payload.get("arguments")
        if not isinstance(name, str) or not CALLBACK_NAME_PATTERN.fullmatch(name):
            raise _PoisonedEntry("invalid callback name")
        if not isinstance(arguments, dict):
            raise _PoisonedEntry("arguments must be an object")
        if len(arguments) > MAX_ARGUMENTS:
            self._reject(session, nonce, ERROR_TOO_LARGE, f"at most {MAX_ARGUMENTS} arguments")
            return
        if _depth_exceeds(arguments, MAX_ARGUMENT_DEPTH):
            raise _PoisonedEntry(f"arguments nested deeper than {MAX_ARGUMENT_DEPTH}")
        try:
            # 重新严格编码再解析：拒绝 NaN/Infinity/溢出数与孤立代理字符，交给内核的是规范 JSON。
            arguments = json.loads(_canonical_json(arguments))
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise _PoisonedEntry("arguments are not strict JSON") from exc
        if name not in session.allowed:
            self._reject(
                session,
                nonce,
                ERROR_NOT_CALLABLE,
                f"tool {name!r} cannot be called from code; call it directly instead",
            )
            return
        if len(session.entries) >= session.max_calls:
            self._reject(
                session, nonce, ERROR_LIMIT_EXCEEDED, f"at most {session.max_calls} callbacks"
            )
            return
        created_at = payload.get("created_at")
        if not isinstance(created_at, str) or not CREATED_AT_PATTERN.fullmatch(created_at):
            created_at = _now_iso()
        ordinal = len(session.entries)
        session.seen_nonces.add(nonce)
        session.entries[ordinal] = _Entry(
            ordinal=ordinal,
            nonce=nonce,
            name=name,
            arguments=arguments,
            created_at=created_at,
        )
