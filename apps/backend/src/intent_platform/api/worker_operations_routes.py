from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Protocol, cast

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import JSONResponse

from intent_platform.application.worker_operations import (
    WorkerOperationsApplicationService,
    WorkerOperationsRejected,
    WorkerOperationsServiceError,
    WorkerOperationsUnavailable,
)

from .models import ApiErrorResponse
from .worker_operations_models import (
    AdminWorkerOperationsQuery,
    AdminWorkerOperationsSnapshot,
)

Clock = Callable[[], datetime]


class WorkerOperationsAdminContext(Protocol):
    @property
    def tenant_id(self) -> str: ...


AuthDependency = Callable[..., WorkerOperationsAdminContext]
ServiceDependency = Callable[..., WorkerOperationsApplicationService]
ClockDependency = Callable[..., Clock]


def get_worker_operations_service(request: Request) -> WorkerOperationsApplicationService:
    return cast(
        WorkerOperationsApplicationService,
        request.app.state.worker_operations_service,
    )


def create_worker_operations_router(
    *,
    auth_dependency: AuthDependency,
    service_dependency: ServiceDependency,
    clock_dependency: ClockDependency,
) -> APIRouter:
    router = APIRouter(
        prefix="/v1/admin/operations",
        tags=["admin-worker-operations"],
    )

    @router.get(
        "/worker",
        response_model=AdminWorkerOperationsSnapshot,
        operation_id="get_admin_worker_operations",
        responses=_responses(),
    )
    def get_worker_operations(
        query: Annotated[AdminWorkerOperationsQuery, Query()],
        context: Annotated[WorkerOperationsAdminContext, Depends(auth_dependency)],
        service: Annotated[
            WorkerOperationsApplicationService,
            Depends(service_dependency),
        ],
        current_clock: Annotated[Clock, Depends(clock_dependency)],
    ) -> AdminWorkerOperationsSnapshot | JSONResponse:
        try:
            snapshot = service.get_snapshot(
                tenant_id=context.tenant_id,
                window=query.window,
                now=current_clock(),
            )
            return AdminWorkerOperationsSnapshot.from_snapshot(snapshot)
        except Exception as exc:
            return _error(exc)

    return router


def _responses() -> dict[int | str, dict[str, object]]:
    return {
        status.HTTP_400_BAD_REQUEST: {"model": ApiErrorResponse},
        status.HTTP_401_UNAUTHORIZED: {"model": ApiErrorResponse},
        status.HTTP_403_FORBIDDEN: {"model": ApiErrorResponse},
        422: {"model": ApiErrorResponse},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    }


def _error(exc: Exception) -> JSONResponse:
    if isinstance(exc, WorkerOperationsRejected):
        return _json(
            status.HTTP_400_BAD_REQUEST,
            "worker_operations_rejected",
            "the worker operations request is invalid",
        )
    if isinstance(exc, WorkerOperationsUnavailable):
        return _json(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "worker_operations_unavailable",
            "the worker operations snapshot is unavailable",
        )
    if isinstance(exc, WorkerOperationsServiceError):
        return _json(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "worker_operations_failed",
            "the worker operations request failed safely",
        )
    return _json(
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        "worker_operations_failed",
        "the worker operations request failed safely",
    )


def _json(status_code: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=ApiErrorResponse(code=code, detail=detail).model_dump(mode="json"),
    )
