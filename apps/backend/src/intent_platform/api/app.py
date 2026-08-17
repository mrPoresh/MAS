from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import cast

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.types import ASGIApp, Lifespan, Message, Receive, Scope, Send

from intent_platform.application.ingress import (
    IngressConflictError,
    IngressRejectedError,
    IngressResult,
    IngressService,
    IngressServiceError,
    IngressUnavailableError,
)
from intent_platform.domain.context import InboundEnvelope

from .dependencies import Clock
from .models import ApiErrorResponse
from .routes import router
from .settings import AppSettings


class _IngressNotComposed:
    def accept(self, envelope: InboundEnvelope) -> IngressResult:
        del envelope
        raise IngressUnavailableError("no ingress service was composed")


class _RequestBodyTooLarge(RuntimeError):
    pass


class RequestBodyLimitMiddleware:
    """Reject declared or streamed request bodies above a fixed byte ceiling."""

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        content_length = _content_length(scope)
        if content_length is not None and content_length > self.max_bytes:
            await _send_error(
                scope,
                receive,
                send,
                status_code=413,
                code="request_too_large",
                detail="request body exceeds the configured byte limit",
            )
            return

        received_bytes = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                body = cast(bytes, message.get("body", b""))
                received_bytes += len(body)
                if received_bytes > self.max_bytes:
                    raise _RequestBodyTooLarge
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _RequestBodyTooLarge:
            if response_started:
                raise
            await _send_error(
                scope,
                receive,
                send,
                status_code=413,
                code="request_too_large",
                detail="request body exceeds the configured byte limit",
            )


def create_app(
    *,
    settings: AppSettings | None = None,
    ingress_service: IngressService | None = None,
    clock: Clock | None = None,
    lifespan: Lifespan[FastAPI] | None = None,
) -> FastAPI:
    active_settings = settings or AppSettings()
    application = FastAPI(
        title="Intent-to-Action Platform API",
        version="0.2.0",
        debug=False,
        separate_input_output_schemas=False,
        lifespan=lifespan,
    )
    application.state.settings = active_settings
    application.state.ingress_service = ingress_service or _IngressNotComposed()
    application.state.clock = clock or _utc_now
    application.add_middleware(
        RequestBodyLimitMiddleware,
        max_bytes=active_settings.ingress_max_request_bytes,
    )
    application.include_router(router)
    _register_exception_handlers(application)
    return application


def _register_exception_handlers(application: FastAPI) -> None:
    application.add_exception_handler(
        IngressConflictError,
        _application_error_handler(
            status.HTTP_409_CONFLICT,
            "ingress_conflict",
            "ingress state conflicts with this request",
        ),
    )
    application.add_exception_handler(
        IngressRejectedError,
        _application_error_handler(
            422,
            "ingress_rejected",
            "ingress request was rejected",
        ),
    )
    application.add_exception_handler(
        IngressUnavailableError,
        _application_error_handler(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "ingress_unavailable",
            "ingress service is unavailable",
        ),
    )
    application.add_exception_handler(
        IngressServiceError,
        _application_error_handler(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "ingress_failed",
            "ingress request failed safely",
        ),
    )
    application.add_exception_handler(RequestValidationError, _validation_error_handler)
    application.add_exception_handler(StarletteHTTPException, _http_error_handler)


def _application_error_handler(
    status_code: int,
    code: str,
    detail: str,
) -> Callable[[Request, Exception], Awaitable[Response]]:
    async def handler(request: Request, exc: Exception) -> JSONResponse:
        del request, exc
        return _error_response(status_code=status_code, code=code, detail=detail)

    return handler


async def _validation_error_handler(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):
        raise TypeError("validation handler received an unexpected exception")
    del request, exc
    return _error_response(
        status_code=422,
        code="request_validation_failed",
        detail="request does not match the required schema",
    )


async def _http_error_handler(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    if not isinstance(exc, StarletteHTTPException):
        raise TypeError("HTTP handler received an unexpected exception")
    del request
    safe_details = {
        status.HTTP_400_BAD_REQUEST: ("bad_request", "request is invalid"),
        status.HTTP_401_UNAUTHORIZED: ("unauthorized", "authentication failed"),
        status.HTTP_403_FORBIDDEN: ("forbidden", "request is forbidden"),
        status.HTTP_404_NOT_FOUND: ("not_found", "resource was not found"),
        status.HTTP_405_METHOD_NOT_ALLOWED: ("method_not_allowed", "method is not allowed"),
        status.HTTP_503_SERVICE_UNAVAILABLE: (
            "service_unavailable",
            "service is unavailable",
        ),
    }
    code, detail = safe_details.get(
        exc.status_code,
        ("request_failed", "request failed safely"),
    )
    return _error_response(
        status_code=exc.status_code,
        code=code,
        detail=detail,
        headers=exc.headers,
    )


def _error_response(
    *,
    status_code: int,
    code: str,
    detail: str,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    payload = ApiErrorResponse(code=code, detail=detail)
    return JSONResponse(
        status_code=status_code,
        content=payload.model_dump(mode="json"),
        headers=headers,
    )


async def _send_error(
    scope: Scope,
    receive: Receive,
    send: Send,
    *,
    status_code: int,
    code: str,
    detail: str,
) -> None:
    response = _error_response(status_code=status_code, code=code, detail=detail)
    await response(scope, receive, send)


def _content_length(scope: Scope) -> int | None:
    for raw_name, raw_value in scope.get("headers", ()):
        if raw_name.lower() != b"content-length":
            continue
        try:
            value = int(raw_value)
        except ValueError:
            return None
        return max(value, 0)
    return None


def _utc_now() -> datetime:
    return datetime.now(UTC)
