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
from intent_platform.domain.context import InboundEnvelope

from .dependencies import (
    AuthenticatedIngressContext,
    Clock,
    get_clock,
    get_ingress_service,
    get_settings,
    require_local_ingress_context,
)
from .models import (
    ApiErrorResponse,
    HealthResponse,
    IngressMessageRequest,
    IngressMessageResponse,
    PublicConfigResponse,
)
from .settings import AppSettings

router = APIRouter()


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
        mongo_database=settings.mongo_database,
        openai_configured=settings.openai_api_key is not None,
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
