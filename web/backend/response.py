# -*- coding: utf-8 -*-
"""
Standardized API response helpers and exception handler.
Provides consistent response format across all API endpoints.

Usage:
    from web.backend.response import success, error, APIError

    @router.get("/example")
    def example():
        return success(data={"count": 42}, message="OK")

    @router.post("/example")
    def create_example():
        if bad_input:
            raise APIError("Invalid input", status_code=400)
        return success(data=new_item, message="Created")
"""
from fastapi import HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from typing import Any, Optional
import logging
import math
import traceback

logger = logging.getLogger(__name__)


def sanitize_validation_errors(obj: Any) -> Any:
    """递归净化校验错误结构中的非有限浮点（NaN / ±Inf）与异常对象，防止 JSON 序列化 500。"""
    if isinstance(obj, float):
        if math.isnan(obj):
            return "NaN"
        if math.isinf(obj):
            return "Infinity" if obj > 0 else "-Infinity"
        return obj
    if isinstance(obj, dict):
        return {str(k): sanitize_validation_errors(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize_validation_errors(v) for v in obj]
    if isinstance(obj, BaseException):
        return str(obj)
    try:
        return jsonable_encoder(obj)
    except Exception:
        return repr(obj)


async def request_validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Global handler for FastAPI RequestValidationError that safely encodes NaN/Infinity inputs."""
    return JSONResponse(
        status_code=422,
        content={"detail": sanitize_validation_errors(exc.errors())},
    )


class StrictJSONRoute(APIRoute):
    """在路由层捕获 RequestValidationError 并净化非有限浮点，即使挂载在裸 FastAPI() 也返回 422 而非 500。"""

    def get_route_handler(self):
        original = super().get_route_handler()

        async def _handler(request: Request):
            try:
                return await original(request)
            except RequestValidationError as exc:
                return JSONResponse(
                    status_code=422,
                    content={"detail": sanitize_validation_errors(exc.errors())},
                )

        return _handler


class APIError(Exception):
    """Raise in any endpoint to return a structured error response."""
    def __init__(self, message: str, status_code: int = 400, detail: Any = None):
        self.message = message
        self.status_code = status_code
        self.detail = detail
        super().__init__(message)


def success(data: Any = None, message: str = "success", **extra) -> dict:
    """Build a success response dict."""
    resp = {"status": "success", "message": message}
    if data is not None:
        resp["data"] = data
    resp.update(extra)
    return resp


def error(message: str = "error", code: int = 500, detail: Any = None, **extra) -> dict:
    """Build an error response dict (for returning in-endpoint)."""
    resp = {"status": "error", "message": message}
    if detail is not None:
        resp["detail"] = detail
    resp.update(extra)
    return resp


async def api_error_handler(request: Request, exc: APIError) -> JSONResponse:
    """Global handler for APIError exceptions."""
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "status": "error",
            "message": exc.message,
            "detail": exc.detail,
        },
    )


async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """Sanitize 5xx HTTPException details while preserving 4xx validation feedback."""
    detail = exc.detail
    if exc.status_code >= 500:
        logger.error(f"HTTPException {exc.status_code} on {request.method} {request.url.path}: {exc.detail}")
        detail = "服务器内部错误"
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "status": "error",
            "message": "error",
            "detail": detail,
        },
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Global handler for unhandled exceptions — log traceback and return 500."""
    logger.error(f"Unhandled exception on {request.method} {request.url.path}: {exc}")
    logger.error(traceback.format_exc())
    return JSONResponse(
        status_code=500,
        content={
            "status": "error",
            "message": "服务器内部错误",
            "detail": "服务器内部错误",
        },
    )
