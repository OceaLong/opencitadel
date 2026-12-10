import logging

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from app.interfaces.schemas.base import Response

from .exceptions import AppException

logger = logging.getLogger(__name__)


def _error_data(e: AppException) -> dict:
    """只透出稳定的机器可读错误码（如 SHELL_COMMAND_NOT_STARTED），不回显其它异常数据。"""
    if isinstance(e.data, dict) and isinstance(e.data.get("error_code"), str):
        return {"error_code": e.data["error_code"]}
    return {}


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppException)
    async def app_exception_handler(req: Request, e: AppException) -> JSONResponse:
        """处理 OpenCitadel 沙箱自定义业务异常，将所有状态统一响应结构"""
        logger.error("AppException: %s", e.msg)
        return JSONResponse(
            status_code=e.status_code,
            content=Response(code=e.status_code, msg=e.msg, data=_error_data(e)).model_dump(),
        )

    @app.exception_handler(HTTPException)
    async def http_exception_handler(req: Request, e: HTTPException) -> JSONResponse:
        """处理FastAPI抛出的http异常，将所有状态统一响应结构"""
        logger.error("HttpException: %s", e.detail)
        return JSONResponse(
            status_code=e.status_code,
            content=Response(code=e.status_code, msg=e.detail, data={}).model_dump(),
        )

    @app.exception_handler(Exception)
    async def exception_handler(req: Request, e: Exception) -> JSONResponse:
        """处理 OpenCitadel 沙箱服务中抛出的任意未定义异常，将所有状态码统一响应结构"""
        logger.error("Exception: %s", e)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=Response(
                code=status.HTTP_500_INTERNAL_SERVER_ERROR, msg="服务器出现异常请稍后尝试", data={}
            ).model_dump(),
        )
