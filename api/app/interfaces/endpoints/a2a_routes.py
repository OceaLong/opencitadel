import logging
from typing import Any

from fastapi import APIRouter, Depends, Request
from sse_starlette import EventSourceResponse, ServerSentEvent

from app.application.services.a2a_server_service import A2AServerService
from app.domain.repositories.uow import UnitOfWorkFactory
from app.interfaces.auth_dependencies import (
    ServiceKeyContext,
    require_service_api_key,
    service_key_forbidden,
)
from app.interfaces.service_dependencies import (
    get_a2a_server_service,
    get_uow_factory,
)

logger = logging.getLogger(__name__)

well_known_router = APIRouter(tags=["A2A Server"])
a2a_router = APIRouter(tags=["A2A Server"])


@well_known_router.get("/.well-known/agent-card.json")
async def get_agent_card(
    request: Request,
    a2a_server_service: A2AServerService = Depends(get_a2a_server_service),
) -> dict[str, Any]:
    base_url = str(request.base_url).rstrip("/")
    return await a2a_server_service.build_agent_card(base_url)


# Scope each JSON-RPC method needs (P4-06), checked before the method runs.
# A task is an A2A session. Own tasks are the ones this key started (recorded
# when ``message/send`` / ``message/stream`` creates the session):
#
# * new task (``message/send``/``message/stream`` without a contextId):
#   ``a2a:invoke``;
# * continue a task (with a contextId): ``a2a:invoke``; another task of the
#   workspace also needs ``runs:read``;
# * ``tasks/get``: ``runs:read`` reads any task; ``a2a:invoke`` alone reads
#   only its own;
# * ``tasks/cancel``: ``a2a:invoke`` cancels its own tasks; no scope grants
#   cancelling another task, so only a ``legacy_full`` key may
#   (403 ``SERVICE_KEY_TASK_NOT_STARTED``).
_INVOKE = "a2a:invoke"
_READ = "runs:read"


class _KeyTasks:
    """The A2A tasks (sessions) a service key started, in the key owner's scope."""

    def __init__(self, key: ServiceKeyContext, uow_factory: UnitOfWorkFactory) -> None:
        self._key_id = key.key.id
        self._uow_factory = uow_factory

    async def record(self, session_id: str) -> None:
        async with self._uow_factory() as uow:
            await uow.service_api_key.record_task(self._key_id, session_id)
            await uow.commit()

    async def started(self, session_id: str) -> bool:
        async with self._uow_factory() as uow:
            return await uow.service_api_key.started_task(self._key_id, session_id)


async def _require_task_read(key: ServiceKeyContext, tasks: _KeyTasks, payload) -> None:
    if key.key.allows(_READ):
        return
    key.require(_INVOKE)
    task_id = A2AServerService.task_id_from_params(payload)
    if task_id is not None and not await tasks.started(task_id):
        key.require(_READ)


async def _require_invoke(key: ServiceKeyContext, tasks: _KeyTasks, payload) -> None:
    """``a2a:invoke``; continuing a task the key did not start also needs ``runs:read``."""
    key.require(_INVOKE)
    context_id = A2AServerService.context_id_from_params(payload)
    if context_id is not None and not await tasks.started(context_id):
        key.require(_READ)


async def _require_cancel(key: ServiceKeyContext, tasks: _KeyTasks, payload) -> None:
    key.require(_INVOKE)
    if key.key.legacy_full:
        return
    task_id = A2AServerService.task_id_from_params(payload)
    if task_id is not None and not await tasks.started(task_id):
        raise service_key_forbidden(
            "SERVICE_KEY_TASK_NOT_STARTED", "服务 API Key 只能取消自己发起的任务"
        )


@a2a_router.post("")
async def a2a_jsonrpc(
    request: Request,
    payload: dict[str, Any],
    key: ServiceKeyContext = Depends(require_service_api_key),
    uow_factory: UnitOfWorkFactory = Depends(get_uow_factory),
    a2a_server_service: A2AServerService = Depends(get_a2a_server_service),
):
    method = payload.get("method")
    principal, scope = key.principal, key.owner_scope
    tasks = _KeyTasks(key, uow_factory)
    if method == "message/send":
        await _require_invoke(key, tasks, payload)
        return await a2a_server_service.handle_message_send(
            payload, principal=principal, scope=scope, on_session_created=tasks.record
        )
    if method == "message/stream":
        await _require_invoke(key, tasks, payload)

        async def event_generator():
            async for chunk in a2a_server_service.stream_message_events(
                payload, principal=principal, scope=scope, on_session_created=tasks.record
            ):
                yield ServerSentEvent(data=chunk)

        return EventSourceResponse(event_generator())

    if method == "tasks/get":
        await _require_task_read(key, tasks, payload)
        return await a2a_server_service.handle_task_get(payload, principal=principal, scope=scope)
    if method == "tasks/cancel":
        await _require_cancel(key, tasks, payload)
        return await a2a_server_service.handle_task_cancel(
            payload, principal=principal, scope=scope
        )

    request_id = payload.get("id")
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }
