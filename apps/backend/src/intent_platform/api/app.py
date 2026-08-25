from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import NoReturn, cast

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.types import ASGIApp, Lifespan, Message, Receive, Scope, Send

from intent_platform.application.admin_bonuses import (
    AdminBonusesService,
    AdminBonusesUnavailable,
    BonusMutationOutcome,
    NewBonus,
)
from intent_platform.application.admin_promotions import (
    AdminPromotionsService,
    AdminPromotionsUnavailable,
    NewPromotion,
)
from intent_platform.application.admin_users import (
    AdminUsersService,
    AdminUsersUnavailable,
    NewTestUser,
)
from intent_platform.application.audit_replay import (
    AuditReplay,
    AuditReplayService,
    AuditReplayUnavailable,
    ComparativeAuditReplay,
)
from intent_platform.application.ingress import (
    IngressConflictError,
    IngressRejectedError,
    IngressResult,
    IngressService,
    IngressServiceError,
    IngressUnavailableError,
)
from intent_platform.application.run_inspection import (
    ConversationDetail,
    ConversationListSpec,
    ConversationPage,
    RunInspection,
    RunInspectionService,
    RunInspectionUnavailable,
)
from intent_platform.application.scenario_lifecycle import (
    ScenarioLifecycleService,
    ScenarioLifecycleUnavailable,
)
from intent_platform.application.simulator import (
    SimulationRequest,
    SimulatorConflictError,
    SimulatorRun,
    SimulatorServiceError,
    SimulatorServicePort,
    SimulatorSubjectNotFound,
    SimulatorUnavailableError,
)
from intent_platform.application.worker_operations import (
    WorkerOperationsApplicationService,
    WorkerOperationsSnapshot,
    WorkerOperationsUnavailable,
    WorkerOperationsWindow,
)
from intent_platform.domain.admin_config_mutations import AdminConfigPrincipal
from intent_platform.domain.context import InboundEnvelope
from intent_platform.domain.scenario_authoring import (
    ScenarioCompilation,
    ScenarioCompilerCatalog,
    ScenarioDraft,
)
from intent_platform.observability import FlowRecorder
from intent_platform.storage.admin_catalog_mutation_models import (
    PromotionMutationOutcome,
    UserMutationOutcome,
)
from intent_platform.storage.business_models import (
    BonusRecordPage,
    PromotionRecordPage,
)
from intent_platform.storage.identity import (
    UserProfileReplacement,
    UserRecord,
    UserRecordPage,
    UserSearchResult,
)

from .admin_routes import create_admin_router
from .dependencies import (
    Clock,
    get_admin_audit_replay_service,
    get_admin_bonuses_service,
    get_admin_inspection_service,
    get_admin_promotions_service,
    get_admin_scenario_editor_service,
    get_admin_scenario_lifecycle_service,
    get_admin_users_service,
    get_clock,
    require_local_admin_context,
)
from .models import ApiErrorResponse
from .routes import router
from .scenario_editor_models import ScenarioEditorCompiler, ScenarioEditorUnavailable
from .settings import AppSettings
from .telemetry import FlowTelemetryMiddleware
from .worker_operations_routes import (
    create_worker_operations_router,
    get_worker_operations_service,
)


class _IngressNotComposed:
    def accept(self, envelope: InboundEnvelope) -> IngressResult:
        del envelope
        raise IngressUnavailableError("no ingress service was composed")


class _SimulatorNotComposed:
    def simulate(
        self,
        request: SimulationRequest,
        *,
        tenant_id: str,
        trusted_email: str,
        source_language: str,
        observed_at: datetime,
    ) -> SimulatorRun:
        del request, tenant_id, trusted_email, source_language, observed_at
        raise SimulatorUnavailableError("no simulator service was composed")


class _AdminInspectionNotComposed:
    def list_conversations(
        self,
        *,
        tenant_id: str,
        spec: ConversationListSpec,
        cursor: str | None,
        limit: int,
    ) -> ConversationPage:
        del tenant_id, spec, cursor, limit
        raise RunInspectionUnavailable("no admin inspection service was composed")

    def get_conversation(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
    ) -> ConversationDetail:
        del tenant_id, conversation_id
        raise RunInspectionUnavailable("no admin inspection service was composed")

    def get_run(self, *, tenant_id: str, run_id: str) -> RunInspection:
        del tenant_id, run_id
        raise RunInspectionUnavailable("no admin inspection service was composed")


class _AdminAuditReplayNotComposed:
    def replay(self, *, tenant_id: str, run_id: str) -> AuditReplay:
        del tenant_id, run_id
        raise AuditReplayUnavailable("no admin audit replay service was composed")

    def compare(
        self,
        *,
        tenant_id: str,
        baseline_run_id: str,
        candidate_run_id: str,
    ) -> ComparativeAuditReplay:
        del tenant_id, baseline_run_id, candidate_run_id
        raise AuditReplayUnavailable("no admin audit replay service was composed")


class _AdminPromotionsNotComposed:
    def create_promotion(
        self,
        *,
        principal: AdminConfigPrincipal,
        draft: NewPromotion,
        idempotency_key: str,
        now: datetime,
    ) -> PromotionMutationOutcome:
        del principal, draft, idempotency_key, now
        raise AdminPromotionsUnavailable("no admin promotions service was composed")

    def set_promotion_enabled(
        self,
        *,
        principal: AdminConfigPrincipal,
        promotion_id: str,
        enabled: bool,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> PromotionMutationOutcome:
        del principal, promotion_id, enabled, expected_revision, idempotency_key, now
        raise AdminPromotionsUnavailable("no admin promotions service was composed")

    def list_promotions(
        self,
        *,
        tenant_id: str,
        after_promotion_id: str | None,
        limit: int,
    ) -> PromotionRecordPage:
        del tenant_id, after_promotion_id, limit
        raise AdminPromotionsUnavailable("no admin promotions service was composed")


class _AdminBonusesNotComposed:
    def create_bonus(
        self,
        *,
        principal: AdminConfigPrincipal,
        draft: NewBonus,
        idempotency_key: str,
        now: datetime,
    ) -> BonusMutationOutcome:
        del principal, draft, idempotency_key, now
        raise AdminBonusesUnavailable("no admin bonuses service was composed")

    def set_bonus_active(
        self,
        *,
        principal: AdminConfigPrincipal,
        bonus_id: str,
        active: bool,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> BonusMutationOutcome:
        del principal, bonus_id, active, expected_revision, idempotency_key, now
        raise AdminBonusesUnavailable("no admin bonuses service was composed")

    def list_bonuses(
        self,
        *,
        tenant_id: str,
        after_bonus_id: str | None,
        limit: int,
    ) -> BonusRecordPage:
        del tenant_id, after_bonus_id, limit
        raise AdminBonusesUnavailable("no admin bonuses service was composed")


class _AdminUsersNotComposed:
    def create_user(
        self,
        *,
        principal: AdminConfigPrincipal,
        draft: NewTestUser,
        idempotency_key: str,
        now: datetime,
    ) -> UserMutationOutcome:
        del principal, draft, idempotency_key, now
        raise AdminUsersUnavailable("no admin users service was composed")

    def list_users(
        self,
        *,
        tenant_id: str,
        after_user_id: str | None,
        limit: int,
    ) -> UserRecordPage:
        del tenant_id, after_user_id, limit
        raise AdminUsersUnavailable("no admin users service was composed")

    def get_user(self, *, tenant_id: str, user_id: str) -> UserRecord:
        del tenant_id, user_id
        raise AdminUsersUnavailable("no admin users service was composed")

    def search_users(
        self,
        *,
        tenant_id: str,
        email_prefix: str,
        limit: int,
    ) -> UserSearchResult:
        del tenant_id, email_prefix, limit
        raise AdminUsersUnavailable("no admin users service was composed")

    def replace_user_profile(
        self,
        *,
        principal: AdminConfigPrincipal,
        user_id: str,
        profile: UserProfileReplacement,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> UserMutationOutcome:
        del principal, user_id, profile, expected_revision, idempotency_key, now
        raise AdminUsersUnavailable("no admin users service was composed")

    def set_user_active(
        self,
        *,
        principal: AdminConfigPrincipal,
        user_id: str,
        active: bool,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> UserMutationOutcome:
        del principal, user_id, active, expected_revision, idempotency_key, now
        raise AdminUsersUnavailable("no admin users service was composed")


class _AdminScenarioEditorNotComposed:
    def catalog_for(self, tenant_id: str) -> ScenarioCompilerCatalog:
        del tenant_id
        raise ScenarioEditorUnavailable("no scenario editor compiler was composed")

    def compile(
        self,
        *,
        tenant_id: str,
        draft: ScenarioDraft,
        created_at: datetime,
    ) -> ScenarioCompilation:
        del tenant_id, draft, created_at
        raise ScenarioEditorUnavailable("no scenario editor compiler was composed")


class _WorkerOperationsNotComposed:
    def get_snapshot(
        self,
        *,
        tenant_id: str,
        window: WorkerOperationsWindow,
        now: datetime,
    ) -> WorkerOperationsSnapshot:
        del tenant_id, window, now
        raise WorkerOperationsUnavailable("no worker operations service was composed")


def _scenario_lifecycle_not_composed(
    *args: object,
    **kwargs: object,
) -> NoReturn:
    del args, kwargs
    raise ScenarioLifecycleUnavailable("no scenario lifecycle service was composed")


class _AdminScenarioLifecycleNotComposed:
    create_draft = staticmethod(_scenario_lifecycle_not_composed)
    publish = staticmethod(_scenario_lifecycle_not_composed)
    activate = staticmethod(_scenario_lifecycle_not_composed)
    rollback = staticmethod(_scenario_lifecycle_not_composed)
    revoke = staticmethod(_scenario_lifecycle_not_composed)
    get_version = staticmethod(_scenario_lifecycle_not_composed)
    list_versions = staticmethod(_scenario_lifecycle_not_composed)
    get_active_assignment = staticmethod(_scenario_lifecycle_not_composed)


class _RequestBodyTooLarge(RuntimeError):
    pass


class RequestBodyLimitMiddleware:
    """Reject declared or streamed request bodies above a fixed byte ceiling."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_bytes: int,
        simulator_max_bytes: int,
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.simulator_max_bytes = simulator_max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_max_bytes = (
            self.simulator_max_bytes
            if scope.get("path") == "/v1/admin/simulator/runs"
            else self.max_bytes
        )
        content_length = _content_length(scope)
        if content_length is not None and content_length > request_max_bytes:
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
                if received_bytes > request_max_bytes:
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
    simulator_service: SimulatorServicePort | None = None,
    admin_users_service: AdminUsersService | None = None,
    admin_promotions_service: AdminPromotionsService | None = None,
    admin_bonuses_service: AdminBonusesService | None = None,
    admin_inspection_service: RunInspectionService | None = None,
    admin_audit_replay_service: AuditReplayService | None = None,
    admin_scenario_editor_service: ScenarioEditorCompiler | None = None,
    admin_scenario_lifecycle_service: ScenarioLifecycleService | None = None,
    worker_operations_service: WorkerOperationsApplicationService | None = None,
    clock: Clock | None = None,
    lifespan: Lifespan[FastAPI] | None = None,
    flow_recorder: FlowRecorder | None = None,
) -> FastAPI:
    active_settings = settings or AppSettings()
    application = FastAPI(
        title="Intent-to-Action Platform API",
        version="0.3.0",
        debug=False,
        separate_input_output_schemas=False,
        lifespan=lifespan,
    )
    application.state.settings = active_settings
    application.state.ingress_service = ingress_service or _IngressNotComposed()
    application.state.simulator_service = simulator_service or _SimulatorNotComposed()
    application.state.admin_users_service = admin_users_service or _AdminUsersNotComposed()
    application.state.admin_promotions_service = (
        admin_promotions_service or _AdminPromotionsNotComposed()
    )
    application.state.admin_bonuses_service = admin_bonuses_service or _AdminBonusesNotComposed()
    application.state.admin_inspection_service = (
        admin_inspection_service or _AdminInspectionNotComposed()
    )
    application.state.admin_audit_replay_service = (
        admin_audit_replay_service or _AdminAuditReplayNotComposed()
    )
    application.state.admin_scenario_editor_service = (
        admin_scenario_editor_service or _AdminScenarioEditorNotComposed()
    )
    application.state.admin_scenario_lifecycle_service = (
        admin_scenario_lifecycle_service or _AdminScenarioLifecycleNotComposed()
    )
    application.state.worker_operations_service = (
        worker_operations_service or _WorkerOperationsNotComposed()
    )
    application.state.clock = clock or _utc_now
    application.add_middleware(
        RequestBodyLimitMiddleware,
        max_bytes=active_settings.ingress_max_request_bytes,
        simulator_max_bytes=active_settings.simulator_max_request_bytes,
    )
    if flow_recorder is not None:
        application.add_middleware(FlowTelemetryMiddleware, recorder=flow_recorder)
    application.include_router(router)
    application.include_router(
        create_admin_router(
            auth_dependency=require_local_admin_context,
            service_dependency=get_admin_users_service,
            clock_dependency=get_clock,
            promotion_service_dependency=get_admin_promotions_service,
            bonus_service_dependency=get_admin_bonuses_service,
            inspection_service_dependency=get_admin_inspection_service,
            audit_replay_service_dependency=get_admin_audit_replay_service,
            scenario_editor_service_dependency=get_admin_scenario_editor_service,
            scenario_lifecycle_service_dependency=get_admin_scenario_lifecycle_service,
        )
    )
    application.include_router(
        create_worker_operations_router(
            auth_dependency=require_local_admin_context,
            service_dependency=get_worker_operations_service,
            clock_dependency=get_clock,
        )
    )
    _register_exception_handlers(application)
    return application


def _register_exception_handlers(application: FastAPI) -> None:
    application.add_exception_handler(
        SimulatorConflictError,
        _application_error_handler(
            status.HTTP_409_CONFLICT,
            "simulator_conflict",
            "simulation id conflicts with an existing run",
        ),
    )
    application.add_exception_handler(
        SimulatorSubjectNotFound,
        _application_error_handler(
            status.HTTP_404_NOT_FOUND,
            "simulator_subject_not_found",
            "simulation subject was not found",
        ),
    )
    application.add_exception_handler(
        SimulatorUnavailableError,
        _application_error_handler(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "simulator_unavailable",
            "simulator service is unavailable",
        ),
    )
    application.add_exception_handler(
        SimulatorServiceError,
        _application_error_handler(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "simulator_failed",
            "simulation failed safely",
        ),
    )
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
