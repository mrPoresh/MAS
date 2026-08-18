from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Protocol

from fastapi import APIRouter, Body, Depends, Path, Query, status
from fastapi.responses import JSONResponse

from intent_platform.application.admin_promotions import (
    AdminPromotionConflict,
    AdminPromotionMissing,
    AdminPromotionsRejected,
    AdminPromotionsService,
    AdminPromotionsServiceError,
    AdminPromotionsUnavailable,
)
from intent_platform.application.admin_users import (
    AdminUserEmailConflict,
    AdminUserIdConflict,
    AdminUsersRejected,
    AdminUsersService,
    AdminUsersServiceError,
    AdminUsersUnavailable,
)

from .admin_models import (
    AdminPromotionCreateRequest,
    AdminPromotionEnabledRequest,
    AdminPromotionListQuery,
    AdminPromotionPageResponse,
    AdminPromotionResponse,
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
PromotionServiceDependency = Callable[..., AdminPromotionsService]
ClockDependency = Callable[..., Clock]


def create_admin_router(
    *,
    auth_dependency: AuthDependency,
    service_dependency: ServiceDependency,
    clock_dependency: ClockDependency,
    promotion_service_dependency: PromotionServiceDependency | None = None,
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

    if promotion_service_dependency is None:
        return router

    promotions = promotion_service_dependency

    @router.get(
        "/promotions",
        response_model=AdminPromotionPageResponse,
        operation_id="list_admin_promotions",
        responses=_documented_error_responses(conflicts=False),
    )
    def list_admin_promotions(
        query: Annotated[AdminPromotionListQuery, Query()],
        context: Annotated[AdminTenantContext, Depends(auth_dependency)],
        service: Annotated[AdminPromotionsService, Depends(promotions)],
    ) -> AdminPromotionPageResponse | JSONResponse:
        try:
            page = service.list_promotions(
                tenant_id=context.tenant_id,
                after_promotion_id=query.after_promotion_id,
                limit=query.limit,
            )
            return AdminPromotionPageResponse.from_page(page)
        except Exception as exc:
            return _admin_error_response(exc)

    @router.post(
        "/promotions",
        response_model=AdminPromotionResponse,
        status_code=status.HTTP_201_CREATED,
        operation_id="create_admin_promotion",
        responses=_documented_error_responses(conflicts=True),
    )
    def create_admin_promotion(
        payload: Annotated[AdminPromotionCreateRequest, Body()],
        context: Annotated[AdminTenantContext, Depends(auth_dependency)],
        service: Annotated[AdminPromotionsService, Depends(promotions)],
    ) -> AdminPromotionResponse | JSONResponse:
        try:
            record = service.create_promotion(
                tenant_id=context.tenant_id,
                draft=payload.to_draft(),
            )
            return AdminPromotionResponse.from_record(record)
        except Exception as exc:
            return _admin_error_response(exc)

    @router.post(
        "/promotions/{promotion_id}/enabled",
        response_model=AdminPromotionResponse,
        operation_id="set_admin_promotion_enabled",
        responses=_documented_error_responses(conflicts=False, missing=True),
    )
    def set_admin_promotion_enabled(
        promotion_id: Annotated[str, Path(min_length=1, max_length=160)],
        payload: Annotated[AdminPromotionEnabledRequest, Body()],
        context: Annotated[AdminTenantContext, Depends(auth_dependency)],
        service: Annotated[AdminPromotionsService, Depends(promotions)],
    ) -> AdminPromotionResponse | JSONResponse:
        try:
            record = service.set_promotion_enabled(
                tenant_id=context.tenant_id,
                promotion_id=promotion_id,
                enabled=payload.enabled,
            )
            return AdminPromotionResponse.from_record(record)
        except Exception as exc:
            return _admin_error_response(exc)

    return router


def _documented_error_responses(
    *,
    conflicts: bool,
    missing: bool = False,
) -> dict[int | str, dict[str, object]]:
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
    if missing:
        responses[status.HTTP_404_NOT_FOUND] = {"model": ApiErrorResponse}
    return responses


def _admin_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, AdminPromotionConflict):
        return _error_response(
            status_code=status.HTTP_409_CONFLICT,
            code="promotion_id_conflict",
            detail="a promotion with this identifier already exists in this tenant",
        )
    if isinstance(exc, AdminPromotionMissing):
        return _error_response(
            status_code=status.HTTP_404_NOT_FOUND,
            code="promotion_not_found",
            detail="the promotion does not exist in this tenant",
        )
    if isinstance(exc, AdminPromotionsRejected):
        return _error_response(
            status_code=status.HTTP_400_BAD_REQUEST,
            code="admin_promotions_rejected",
            detail="the admin promotions request is invalid",
        )
    if isinstance(exc, AdminPromotionsUnavailable):
        return _error_response(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="admin_promotions_unavailable",
            detail="the admin promotions service is unavailable",
        )
    if isinstance(exc, AdminPromotionsServiceError):
        return _error_response(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="admin_promotions_failed",
            detail="the admin promotions request failed safely",
        )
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
