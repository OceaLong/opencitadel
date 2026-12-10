"""code.execute 回调队列的数据面端点（全部位于 /api 下，受沙箱 Bearer token 中间件保护）。

除 Bearer token 外，会话内的每个请求还必须带：

* `X-OpenCitadel-Execution-Id`：code.execute 执行 id（脚本侧 `OPENCITADEL_EXECUTION_ID`）；
* `X-OpenCitadel-Callback-Token`：内核开会话时提供的执行级回调 token（只有内核持有）。

未知执行、token 错误、会话过期统一 403（`CALLBACK_SESSION_NOT_AUTHORIZED`）。错误响应的
`data.error_code` 为稳定错误码；开会话遇到 `CALLBACK_SESSION_SLOTS_EXHAUSTED`(503) 或
`CALLBACK_SESSION_CONFLICT`(409) 时内核应按沙箱故障处理。
"""

from functools import lru_cache
from typing import Any

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from app.interfaces.schemas.base import Response
from app.services.callbacks import (
    DEFAULT_MAX_CALLS,
    DEFAULT_MAX_IN_FLIGHT,
    DEFAULT_SESSION_TTL_S,
    MAX_WAIT_S,
    CallbackError,
    CallbackErrorPayload,
    CallbackRequest,
    CallbackService,
    CallbackSessionInfo,
)

router = APIRouter(prefix="/callbacks", tags=["回调模块"])

EXECUTION_HEADER = "X-OpenCitadel-Execution-Id"
TOKEN_HEADER = "X-OpenCitadel-Callback-Token"


@lru_cache
def get_callback_service() -> CallbackService:
    return CallbackService()


class OpenCallbackSessionRequest(BaseModel):
    execution_id: str = Field(min_length=1, max_length=64)
    callback_token: str = Field(min_length=32, max_length=256)
    allowed_callbacks: list[str] = Field(default_factory=list)
    max_calls: int = Field(default=DEFAULT_MAX_CALLS, ge=1)
    max_in_flight: int = Field(default=DEFAULT_MAX_IN_FLIGHT, ge=1)
    ttl_s: int = Field(default=DEFAULT_SESSION_TTL_S, ge=1)


class CallbackResultRequest(BaseModel):
    result: dict[str, Any] | None = None
    error: CallbackErrorPayload | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> "CallbackResultRequest":
        if (self.result is None) == (self.error is None):
            raise ValueError("exactly one of result or error is required")
        return self


def _error_response(error: CallbackError) -> JSONResponse:
    """统一响应结构，错误码放在 `data.error_code`，供内核区分（如槽位耗尽按沙箱故障处理）。"""
    return JSONResponse(
        status_code=error.status_code,
        content=Response(
            code=error.status_code, msg=error.msg, data={"error_code": error.code}
        ).model_dump(),
    )


@router.post(path="/sessions", response_model=Response[CallbackSessionInfo])
async def open_callback_session(
    request: OpenCallbackSessionRequest,
    service: CallbackService = Depends(get_callback_service),
) -> Response[CallbackSessionInfo] | JSONResponse:
    """code.execute 开始前由内核调用：登记执行 id、回调 token 与只读回调白名单。"""
    try:
        info = await service.open_session(
            execution_id=request.execution_id,
            callback_token=request.callback_token,
            allowed_callbacks=request.allowed_callbacks,
            max_calls=request.max_calls,
            max_in_flight=request.max_in_flight,
            ttl_s=request.ttl_s,
        )
    except CallbackError as error:
        return _error_response(error)
    return Response.success(data=info)


@router.get(path="/pending", response_model=Response[list[CallbackRequest]])
async def pending_callbacks(
    wait_s: float = Query(default=0, ge=0, le=MAX_WAIT_S),
    redeliver: bool = Query(default=False),
    execution_id: str | None = Header(default=None, alias=EXECUTION_HEADER),
    callback_token: str | None = Header(default=None, alias=TOKEN_HEADER),
    service: CallbackService = Depends(get_callback_service),
) -> Response[list[CallbackRequest]] | JSONResponse:
    """长轮询直到有新回调请求或超时；`redeliver=true` 返回全部尚未回填的请求（崩溃恢复）。"""
    try:
        requests = await service.pending(
            execution_id, callback_token, wait_s=wait_s, redeliver=redeliver
        )
    except CallbackError as error:
        return _error_response(error)
    return Response.success(data=requests)


@router.post(path="/{callback_id}/result", response_model=Response[dict])
async def post_callback_result(
    callback_id: str,
    request: CallbackResultRequest,
    execution_id: str | None = Header(default=None, alias=EXECUTION_HEADER),
    callback_token: str | None = Header(default=None, alias=TOKEN_HEADER),
    service: CallbackService = Depends(get_callback_service),
) -> Response[dict] | JSONResponse:
    """回填一个回调的结果（或错误）并唤醒脚本；同内容重复提交幂等。"""
    try:
        await service.post_result(
            execution_id,
            callback_token,
            callback_id,
            result=request.result,
            error=request.error.model_dump() if request.error is not None else None,
        )
    except CallbackError as error:
        return _error_response(error)
    return Response.success()


@router.delete(path="", response_model=Response[dict])
async def clear_callbacks(
    execution_id: str | None = Header(default=None, alias=EXECUTION_HEADER),
    callback_token: str | None = Header(default=None, alias=TOKEN_HEADER),
    service: CallbackService = Depends(get_callback_service),
) -> Response[dict] | JSONResponse:
    """code.execute 结束时调用：清空该执行的 spool 并关闭会话。"""
    try:
        await service.close_session(execution_id, callback_token)
    except CallbackError as error:
        return _error_response(error)
    return Response.success()
