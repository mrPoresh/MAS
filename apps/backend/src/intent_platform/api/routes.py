from __future__ import annotations

from datetime import UTC
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import ValidationError

from intent_platform.application.ingress import (
    IngressDisposition,
    IngressResult,
    IngressService,
    IngressServiceError,
)
from intent_platform.application.simulator import SimulatorRun, SimulatorServicePort
from intent_platform.domain.context import InboundEnvelope

from .dependencies import (
    AuthenticatedIngressContext,
    Clock,
    get_clock,
    get_ingress_service,
    get_settings,
    get_simulator_service,
    require_local_ingress_context,
)
from .models import (
    AdminSimulationRunRequest,
    AdminSimulationRunResponse,
    ApiErrorResponse,
    HealthResponse,
    IngressMessageRequest,
    IngressMessageResponse,
    PublicConfigResponse,
)
from .settings import AppSettings, RuntimeEnvironment

router = APIRouter()


@router.post(
    "/v1/admin/simulator/runs",
    response_model=AdminSimulationRunResponse,
    operation_id="run_admin_simulation",
    tags=["admin-simulator"],
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": ApiErrorResponse},
        status.HTTP_401_UNAUTHORIZED: {"model": ApiErrorResponse},
        status.HTTP_403_FORBIDDEN: {"model": ApiErrorResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        422: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
def run_admin_simulation(
    payload: AdminSimulationRunRequest,
    context: Annotated[
        AuthenticatedIngressContext,
        Depends(require_local_ingress_context),
    ],
    service: Annotated[SimulatorServicePort, Depends(get_simulator_service)],
    settings: Annotated[AppSettings, Depends(get_settings)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> AdminSimulationRunResponse:
    if settings.env == RuntimeEnvironment.PRODUCTION:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="experimental simulator is disabled",
        )
    observed_at = clock()
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="simulator clock is unavailable",
        )
    try:
        request = payload.to_application()
    except (ValidationError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="simulation request is invalid",
        ) from exc
    result = service.simulate(
        request,
        tenant_id=context.tenant_id,
        trusted_email=context.trusted_lookup_email,
        source_language=context.source_language,
        observed_at=observed_at.astimezone(UTC),
    )
    if not isinstance(result, SimulatorRun):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="simulator returned an invalid result",
        )
    return AdminSimulationRunResponse.from_result(result)


@router.get(
    "/health/live",
    response_model=HealthResponse,
    operation_id="get_liveness",
    tags=["health"],
)
def get_liveness() -> HealthResponse:
    return HealthResponse(status="ok")


@router.get(
    "/health/config",
    response_model=PublicConfigResponse,
    operation_id="get_public_configuration",
    tags=["health"],
)
def get_public_configuration(
    settings: Annotated[AppSettings, Depends(get_settings)],
) -> PublicConfigResponse:
    return PublicConfigResponse(
        environment=settings.env.value,
        ingress_source=settings.ingress_source,
        ingress_max_request_bytes=settings.ingress_max_request_bytes,
        simulator_max_request_bytes=settings.simulator_max_request_bytes,
        mongo_database=settings.mongo_database,
        openai_configured=settings.openai_api_key is not None,
        openai_model=settings.openai_model,
    )


@router.post(
    "/v1/ingress/messages",
    response_model=IngressMessageResponse,
    status_code=status.HTTP_202_ACCEPTED,
    operation_id="accept_ingress_message",
    tags=["ingress"],
    responses={
        status.HTTP_200_OK: {
            "model": IngressMessageResponse,
            "description": "The idempotent replay was already accepted.",
        },
        status.HTTP_400_BAD_REQUEST: {"model": ApiErrorResponse},
        status.HTTP_401_UNAUTHORIZED: {"model": ApiErrorResponse},
        status.HTTP_403_FORBIDDEN: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        413: {"model": ApiErrorResponse},
        422: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
def accept_ingress_message(
    payload: IngressMessageRequest,
    response: Response,
    context: Annotated[
        AuthenticatedIngressContext,
        Depends(require_local_ingress_context),
    ],
    service: Annotated[IngressService, Depends(get_ingress_service)],
    settings: Annotated[AppSettings, Depends(get_settings)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> IngressMessageResponse:
    received_at = clock()
    if received_at.tzinfo is None or received_at.utcoffset() is None:
        raise IngressServiceError("server clock returned a naive timestamp")

    try:
        envelope = InboundEnvelope(
            tenant_id=context.tenant_id,
            source=settings.ingress_source,
            source_event_id=payload.source_event_id,
            conversation_key=payload.conversation_key,
            trusted_lookup_email=context.trusted_lookup_email,
            source_language=context.source_language,
            message_text=payload.message_text,
            received_at=received_at.astimezone(UTC),
            idempotency_key=payload.idempotency_key,
        )
    except (ValidationError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="authenticated ingress request is invalid",
        ) from exc

    result = service.accept(envelope)
    if not isinstance(result, IngressResult):
        raise IngressServiceError("ingress service returned an invalid result")
    if result.disposition == IngressDisposition.DEDUPLICATED:
        response.status_code = status.HTTP_200_OK
    return IngressMessageResponse.from_result(result)
