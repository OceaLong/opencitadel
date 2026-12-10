"""JSON-RPC multiplexer between HTTP client sessions and one stdio MCP child.

The runner holds exactly one child process (one stdio MCP session). Every
streamable HTTP session the kernel opens is attached here and shares that
child session. Messages are relayed verbatim (``_meta``, experimental Tasks,
capabilities, notifications) with only the JSON-RPC ids rewritten so that
requests from different HTTP sessions never collide on the child:

* client -> child requests get a fresh runner-local integer id; the response
  goes back to the session (and SSE stream) that sent the request with its
  original id;
* the first ``initialize`` is forwarded to the child and its result is cached;
  later sessions get the cached result and their ``notifications/initialized``
  is not repeated (a stdio server is initialized exactly once);
* child -> client requests (``elicitation/create``, ``roots/list``, ``ping``,
  ...) go to the single request currently in flight, on that request's SSE
  stream (``related_request_id``). If no single request can be named, the
  child gets a JSON-RPC error instead of a guess. ``elicitation/create`` is
  refused for a session whose ``initialize`` did not offer elicitation;
* ``notifications/progress`` follows its ``progressToken`` to the requesting
  session; other child notifications (``tools/list_changed``, logging, task
  status) go to every attached session;
* ``notifications/cancelled`` from a client is rewritten to the child id, and
  a client session that goes away cancels its requests still in flight.
"""

from __future__ import annotations

import itertools
import logging
from dataclasses import dataclass, field
from typing import Any

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp.shared.message import ServerMessageMetadata, SessionMessage
from mcp.types import (
    INTERNAL_ERROR,
    METHOD_NOT_FOUND,
    ErrorData,
    JSONRPCError,
    JSONRPCMessage,
    JSONRPCNotification,
    JSONRPCRequest,
    JSONRPCResponse,
    RequestId,
)

logger = logging.getLogger(__name__)

_INITIALIZE = "initialize"
_INITIALIZED = "notifications/initialized"
_CANCELLED = "notifications/cancelled"
_PROGRESS = "notifications/progress"
_ELICIT = "elicitation/create"


@dataclass(eq=False)
class _Upstream:
    """One attached HTTP client session."""

    session_id: str
    write: MemoryObjectSendStream[SessionMessage]
    elicitation: bool = False
    # original request id (as sent by this client) -> child id
    in_flight: dict[str, tuple[RequestId, int]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Pending:
    upstream: _Upstream
    original_id: RequestId
    method: str
    progress_token: Any = None


def _meta_progress_token(params: dict[str, Any] | None) -> Any:
    meta = (params or {}).get("_meta")
    return meta.get("progressToken") if isinstance(meta, dict) else None


def _offers_elicitation(params: dict[str, Any] | None) -> bool:
    capabilities = (params or {}).get("capabilities")
    return isinstance(capabilities, dict) and capabilities.get("elicitation") is not None


class ChildBridge:
    """Shares one child MCP session among the attached HTTP client sessions."""

    def __init__(self, child_write: MemoryObjectSendStream[SessionMessage]) -> None:
        self._child_write = child_write
        self._ids = itertools.count(1)
        self._sessions: dict[str, _Upstream] = {}
        self._to_child: dict[int, _Pending] = {}
        # (session id, id the runner gave the child's request) -> child's own id
        self._to_client: dict[tuple[str, str], RequestId] = {}
        self._progress: dict[str, tuple[_Upstream, RequestId]] = {}
        self._init_result: dict[str, Any] | None = None
        self._init_in_progress: anyio.Event | None = None
        self._initialized_sent = False

    @property
    def session_count(self) -> int:
        return len(self._sessions)

    @property
    def in_flight(self) -> int:
        return len(self._to_child)

    # ---- client side -------------------------------------------------------

    async def serve_session(
        self,
        session_id: str,
        read: MemoryObjectReceiveStream[SessionMessage | Exception],
        write: MemoryObjectSendStream[SessionMessage],
    ) -> None:
        """Relay one HTTP session until its transport closes."""
        upstream = _Upstream(session_id=session_id, write=write)
        self._sessions[session_id] = upstream
        try:
            async for item in read:
                if isinstance(item, Exception):
                    logger.warning("client message rejected: %s", type(item).__name__)
                    continue
                await self._from_client(upstream, item.message.root)
        except anyio.ClosedResourceError:
            # The transport was terminated (DELETE or runner shutdown).
            pass
        finally:
            await self._detach(upstream)

    async def _detach(self, upstream: _Upstream) -> None:
        self._sessions.pop(upstream.session_id, None)
        with anyio.CancelScope(shield=True):
            for _original, child_id in list(upstream.in_flight.values()):
                pending = self._to_child.get(child_id)
                if pending is None or pending.method == _INITIALIZE:
                    # The child's initialize result is still cached for later sessions.
                    continue
                del self._to_child[child_id]
                self._forget_progress(pending)
                await self._send_child(
                    JSONRPCNotification(
                        jsonrpc="2.0",
                        method=_CANCELLED,
                        params={"requestId": child_id, "reason": "client session closed"},
                    )
                )
            upstream.in_flight.clear()
            for key in [key for key in self._to_client if key[0] == upstream.session_id]:
                child_request_id = self._to_client.pop(key)
                await self._error_to_child(child_request_id, INTERNAL_ERROR, "client went away")

    async def _from_client(self, upstream: _Upstream, root: Any) -> None:
        if isinstance(root, JSONRPCRequest):
            await self._client_request(upstream, root)
        elif isinstance(root, JSONRPCNotification):
            await self._client_notification(upstream, root)
        elif isinstance(root, JSONRPCResponse | JSONRPCError):
            child_id = self._to_client.pop((upstream.session_id, str(root.id)), None)
            if child_id is not None:
                await self._send_child(root.model_copy(update={"id": child_id}))

    async def _client_request(self, upstream: _Upstream, root: JSONRPCRequest) -> None:
        if root.method == _INITIALIZE:
            upstream.elicitation = _offers_elicitation(root.params)
            while self._init_in_progress is not None:
                await self._init_in_progress.wait()
            if self._init_result is not None:
                await self._send_client(
                    upstream,
                    JSONRPCResponse(jsonrpc="2.0", id=root.id, result=self._init_result),
                )
                return
            self._init_in_progress = anyio.Event()
        child_id = next(self._ids)
        token = _meta_progress_token(root.params)
        pending = _Pending(upstream, root.id, root.method, token)
        self._to_child[child_id] = pending
        upstream.in_flight[str(root.id)] = (root.id, child_id)
        if token is not None:
            self._progress[str(token)] = (upstream, root.id)
        await self._send_child(root.model_copy(update={"id": child_id}))

    async def _client_notification(self, upstream: _Upstream, root: JSONRPCNotification) -> None:
        if root.method == _INITIALIZED:
            if self._initialized_sent:
                return
            self._initialized_sent = True
        elif root.method == _CANCELLED:
            params = dict(root.params or {})
            entry = upstream.in_flight.get(str(params.get("requestId")))
            if entry is None:
                return
            params["requestId"] = entry[1]
            root = root.model_copy(update={"params": params})
        await self._send_child(root)

    # ---- child side --------------------------------------------------------

    async def pump_child(self, read: MemoryObjectReceiveStream[SessionMessage | Exception]) -> None:
        """Relay child messages until the child's stdout closes (the child ended)."""
        async for item in read:
            if isinstance(item, Exception):
                logger.warning("child message rejected: %s", type(item).__name__)
                continue
            root = item.message.root
            if isinstance(root, JSONRPCResponse | JSONRPCError):
                await self._child_response(root)
            elif isinstance(root, JSONRPCRequest):
                await self._child_request(root)
            elif isinstance(root, JSONRPCNotification):
                await self._child_notification(root)

    async def _child_response(self, root: JSONRPCResponse | JSONRPCError) -> None:
        pending = self._to_child.pop(root.id, None) if isinstance(root.id, int) else None
        if pending is None:
            return
        upstream = pending.upstream
        upstream.in_flight.pop(str(pending.original_id), None)
        self._forget_progress(pending)
        if pending.method == _INITIALIZE:
            if isinstance(root, JSONRPCResponse):
                self._init_result = root.result
            event, self._init_in_progress = self._init_in_progress, None
            if event is not None:
                event.set()
        if upstream.session_id in self._sessions:
            await self._send_client(upstream, root.model_copy(update={"id": pending.original_id}))

    async def _child_request(self, root: JSONRPCRequest) -> None:
        candidates = [
            (upstream, original)
            for upstream in self._sessions.values()
            for original, _child in upstream.in_flight.values()
        ]
        related: RequestId | None
        if len(candidates) == 1:
            upstream, related = candidates[0]
        elif not candidates and len(self._sessions) == 1:
            upstream, related = next(iter(self._sessions.values())), None
        else:
            await self._error_to_child(
                root.id, INTERNAL_ERROR, "no single client request to route this request to"
            )
            return
        if root.method == _ELICIT and not upstream.elicitation:
            await self._error_to_child(root.id, METHOD_NOT_FOUND, "client offers no elicitation")
            return
        runner_id = f"runner-{next(self._ids)}"
        self._to_client[(upstream.session_id, runner_id)] = root.id
        await self._send_client(
            upstream, root.model_copy(update={"id": runner_id}), related_request_id=related
        )

    async def _child_notification(self, root: JSONRPCNotification) -> None:
        if root.method == _PROGRESS:
            token = (root.params or {}).get("progressToken")
            target = self._progress.get(str(token))
            if target is not None:
                upstream, original = target
                await self._send_client(upstream, root, related_request_id=original)
            return
        for upstream in list(self._sessions.values()):
            await self._send_client(upstream, root)

    # ---- plumbing ----------------------------------------------------------

    def _forget_progress(self, pending: _Pending | None) -> None:
        if pending is not None and pending.progress_token is not None:
            self._progress.pop(str(pending.progress_token), None)

    async def _send_child(self, root: Any) -> None:
        try:
            await self._child_write.send(SessionMessage(JSONRPCMessage(root)))
        except (anyio.ClosedResourceError, anyio.BrokenResourceError):
            # The child is gone; the runner is shutting down.
            logger.info("child closed before delivery")

    async def _error_to_child(self, request_id: RequestId, code: int, message: str) -> None:
        await self._send_child(
            JSONRPCError(jsonrpc="2.0", id=request_id, error=ErrorData(code=code, message=message))
        )

    async def _send_client(
        self, upstream: _Upstream, root: Any, *, related_request_id: RequestId | None = None
    ) -> None:
        metadata = (
            ServerMessageMetadata(related_request_id=related_request_id)
            if related_request_id is not None
            else None
        )
        try:
            await upstream.write.send(SessionMessage(JSONRPCMessage(root), metadata=metadata))
        except (anyio.ClosedResourceError, anyio.BrokenResourceError):
            logger.info("client session %s closed before delivery", upstream.session_id[:8])


__all__ = ["ChildBridge"]
