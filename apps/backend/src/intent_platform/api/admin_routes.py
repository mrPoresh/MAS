from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Protocol

from fastapi import APIRouter, Body, Depends, Query, status
from fastapi.responses import JSONResponse

from intent_platform.application.admin_users import (
    AdminUserEmailConflict,
    AdminUserIdConflict,
    AdminUsersRejected,
    AdminUsersService,
    AdminUsersServiceError,
    AdminUsersUnavailable,
)

from .admin_models import (
    AdminUserCreateRequest,
    AdminUserListQuery,
    AdminUserPageResponse,
    AdminUserResponse,
)
from .models import ApiErrorResponse

Clock = Callable[[], datetime]


class AdminTenantContext(Protocol):
    @property
    def tenant_id(self) -> str: ...


AuthDependency = Callable[..., AdminTenantContext]
ServiceDependency = Callable[..., AdminUsersService]
ClockDependency = Callable[..., Clock]


def create_admin_router(
    *,
    auth_dependency: AuthDependency,
    service_dependency: ServiceDependency,
    clock_dependency: ClockDependency,
) -> APIRouter:
    """Build admin routes without coupling them to a concrete auth/runtime module."""

    router = APIRouter(prefix="/v1/admin", tags=["admin"])

    @router.get(
        "/users",
        response_model=AdminUserPageResponse,
        operation_id="list_admin_users",
        responses=_documented_error_responses(conflicts=False),
    )
    def list_admin_users(
        query: Annotated[AdminUserListQuery, Query()],
        context: Annotated[AdminTenantContext, Depends(auth_dependency)],
        service: Annotated[AdminUsersService, Depends(service_dependency)],
    ) -> AdminUserPageResponse | JSONResponse:
        try:
            page = service.list_users(
                tenant_id=context.tenant_id,
                after_user_id=query.after_user_id,
                limit=query.limit,
            )
            return AdminUserPageResponse.from_page(page)
        except Exception as exc:
            return _admin_error_response(exc)

    @router.post(
        "/users",
        response_model=AdminUserResponse,
        status_code=status.HTTP_201_CREATED,
        operation_id="create_admin_user",
        responses=_documented_error_responses(conflicts=True),
    )
    def create_admin_user(
        payload: Annotated[AdminUserCreateRequest, Body()],
        context: Annotated[AdminTenantContext, Depends(auth_dependency)],
        service: Annotated[AdminUsersService, Depends(service_dependency)],
        clock: Annotated[Clock, Depends(clock_dependency)],
    ) -> AdminUserResponse | JSONResponse:
        try:
            record = service.create_user(
                tenant_id=context.tenant_id,
                draft=payload.to_draft(),
                now=clock(),
            )
            return AdminUserResponse.from_record(record)
        except Exception as exc:
            return _admin_error_response(exc)

    return router


def _documented_error_responses(*, conflicts: bool) -> dict[int | str, dict[str, object]]:
    responses: dict[int | str, dict[str, object]] = {
        status.HTTP_400_BAD_REQUEST: {"model": ApiErrorResponse},
        status.HTTP_401_UNAUTHORIZED: {"model": ApiErrorResponse},
        413: {"model": ApiErrorResponse},
        422: {"model": ApiErrorResponse},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    }
    if conflicts:
        responses[status.HTTP_409_CONFLICT] = {"model": ApiErrorResponse}
    return responses


def _admin_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, AdminUserEmailConflict):
        return _error_response(
            status_code=status.HTTP_409_CONFLICT,
            code="user_email_conflict",
            detail="a user with this email already exists in this tenant",
        )
    if isinstance(exc, AdminUserIdConflict):
        return _error_response(
            status_code=status.HTTP_409_CONFLICT,
            code="user_id_conflict",
            detail="the generated user identifier already exists",
        )
    if isinstance(exc, AdminUsersRejected):
        return _error_response(
            status_code=status.HTTP_400_BAD_REQUEST,
            code="admin_users_rejected",
            detail="the admin users request is invalid",
        )
    if isinstance(exc, AdminUsersUnavailable):
        return _error_response(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="admin_users_unavailable",
            detail="the admin users service is unavailable",
        )
    if isinstance(exc, AdminUsersServiceError):
        return _error_response(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="admin_users_failed",
            detail="the admin users request failed safely",
        )
    return _error_response(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        code="admin_users_failed",
        detail="the admin users request failed safely",
    )


def _error_response(*, status_code: int, code: str, detail: str) -> JSONResponse:
    payload = ApiErrorResponse(code=code, detail=detail)
    return JSONResponse(
        status_code=status_code,
        content=payload.model_dump(mode="json"),
    )
