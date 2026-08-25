from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Protocol

from fastapi import APIRouter, Body, Depends, Header, Path, Query, status
from fastapi.responses import JSONResponse

from intent_platform.application.admin_bonuses import (
    AdminBonusConflict,
    AdminBonusesForbidden,
    AdminBonusesRejected,
    AdminBonusesService,
    AdminBonusesServiceError,
    AdminBonusesUnavailable,
    AdminBonusMissing,
)
from intent_platform.application.admin_promotions import (
    AdminPromotionConflict,
    AdminPromotionMissing,
    AdminPromotionsForbidden,
    AdminPromotionsRejected,
    AdminPromotionsService,
    AdminPromotionsServiceError,
    AdminPromotionsUnavailable,
)
from intent_platform.application.admin_users import (
    AdminUserEmailConflict,
    AdminUserIdConflict,
    AdminUserMutationConflict,
    AdminUserNotFound,
    AdminUsersForbidden,
    AdminUsersRejected,
    AdminUsersService,
    AdminUsersServiceError,
    AdminUsersUnavailable,
)
from intent_platform.application.audit_replay import (
    AuditReplay,
    AuditReplayIncomplete,
    AuditReplayMalformed,
    AuditReplayMissing,
    AuditReplayRejected,
    AuditReplayService,
    AuditReplayServiceError,
    AuditReplayUnavailable,
    ComparativeAuditReplay,
)
from intent_platform.application.run_inspection import (
    ConversationDetail,
    ConversationPage,
    RunInspection,
    RunInspectionLost,
    RunInspectionMissing,
    RunInspectionRejected,
    RunInspectionService,
    RunInspectionServiceError,
    RunInspectionUnavailable,
)
from intent_platform.application.scenario_lifecycle import ScenarioLifecycleService
from intent_platform.domain.admin_config_mutations import AdminConfigPrincipal
from intent_platform.domain.scenario_authoring import (
    ScenarioCompilation,
    ScenarioCompilerCatalog,
)
from intent_platform.domain.scenario_lifecycle import ScenarioAdminPrincipal

from .admin_models import (
    AdminBonusActiveRequest,
    AdminBonusCreateRequest,
    AdminBonusListQuery,
    AdminBonusMutationResponse,
    AdminBonusPageResponse,
    AdminConversationListQuery,
    AdminPromotionCreateRequest,
    AdminPromotionEnabledRequest,
    AdminPromotionListQuery,
    AdminPromotionMutationResponse,
    AdminPromotionPageResponse,
    AdminUserActiveRequest,
    AdminUserCreateRequest,
    AdminUserListQuery,
    AdminUserMutationResponse,
    AdminUserPageResponse,
    AdminUserProfileReplaceRequest,
    AdminUserResponse,
)
from .models import ApiErrorResponse
from .scenario_editor_models import (
    AdminScenarioCompileRequest,
    ScenarioEditorCompiler,
    ScenarioEditorUnavailable,
)
from .scenario_lifecycle_routes import add_scenario_lifecycle_routes

Clock = Callable[[], datetime]


class AdminTenantContext(Protocol):
    @property
    def tenant_id(self) -> str: ...

    def scenario_principal(self) -> ScenarioAdminPrincipal: ...

    def admin_config_principal(self) -> AdminConfigPrincipal: ...


AuthDependency = Callable[..., AdminTenantContext]
ServiceDependency = Callable[..., AdminUsersService]
PromotionServiceDependency = Callable[..., AdminPromotionsService]
BonusServiceDependency = Callable[..., AdminBonusesService]
InspectionServiceDependency = Callable[..., RunInspectionService]
AuditReplayServiceDependency = Callable[..., AuditReplayService]
ScenarioEditorServiceDependency = Callable[..., ScenarioEditorCompiler]
ScenarioLifecycleServiceDependency = Callable[..., ScenarioLifecycleService]
ClockDependency = Callable[..., Clock]


def create_admin_router(
    *,
    auth_dependency: AuthDependency,
    service_dependency: ServiceDependency,
    clock_dependency: ClockDependency,
    promotion_service_dependency: PromotionServiceDependency | None = None,
    bonus_service_dependency: BonusServiceDependency | None = None,
    inspection_service_dependency: InspectionServiceDependency | None = None,
    audit_replay_service_dependency: AuditReplayServiceDependency | None = None,
    scenario_editor_service_dependency: ScenarioEditorServiceDependency | None = None,
    scenario_lifecycle_service_dependency: ScenarioLifecycleServiceDependency | None = None,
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
            if query.email_prefix is not None:
                result = service.search_users(
                    tenant_id=context.tenant_id,
                    email_prefix=query.email_prefix,
                    limit=query.limit,
                )
                return AdminUserPageResponse.from_search(result)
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
        response_model=AdminUserMutationResponse,
        operation_id="create_admin_user",
        responses=_documented_error_responses(conflicts=True),
    )
    def create_admin_user(
        payload: Annotated[AdminUserCreateRequest, Body()],
        idempotency_key: Annotated[
            str,
            Header(alias="Idempotency-Key", min_length=1, max_length=160),
        ],
        context: Annotated[AdminTenantContext, Depends(auth_dependency)],
        service: Annotated[AdminUsersService, Depends(service_dependency)],
        clock: Annotated[Clock, Depends(clock_dependency)],
    ) -> AdminUserMutationResponse | JSONResponse:
        try:
            outcome = service.create_user(
                principal=context.admin_config_principal(),
                draft=payload.to_draft(),
                idempotency_key=idempotency_key,
                now=clock(),
            )
            return AdminUserMutationResponse.from_outcome(outcome)
        except Exception as exc:
            return _admin_error_response(exc)

    @router.get(
        "/users/{user_id}",
        response_model=AdminUserResponse,
        operation_id="get_admin_user",
        responses=_documented_error_responses(conflicts=False, missing=True),
    )
    def get_admin_user(
        user_id: Annotated[str, Path(min_length=1, max_length=160)],
        context: Annotated[AdminTenantContext, Depends(auth_dependency)],
        service: Annotated[AdminUsersService, Depends(service_dependency)],
    ) -> AdminUserResponse | JSONResponse:
        try:
            return AdminUserResponse.from_record(
                service.get_user(tenant_id=context.tenant_id, user_id=user_id)
            )
        except Exception as exc:
            return _admin_error_response(exc)

    @router.post(
        "/users/{user_id}/profile",
        response_model=AdminUserMutationResponse,
        operation_id="replace_admin_user_profile",
        responses=_documented_error_responses(conflicts=True, missing=True),
    )
    def replace_admin_user_profile(
        user_id: Annotated[str, Path(min_length=1, max_length=160)],
        payload: Annotated[AdminUserProfileReplaceRequest, Body()],
        idempotency_key: Annotated[
            str,
            Header(alias="Idempotency-Key", min_length=1, max_length=160),
        ],
        context: Annotated[AdminTenantContext, Depends(auth_dependency)],
        service: Annotated[AdminUsersService, Depends(service_dependency)],
        clock: Annotated[Clock, Depends(clock_dependency)],
    ) -> AdminUserMutationResponse | JSONResponse:
        try:
            outcome = service.replace_user_profile(
                principal=context.admin_config_principal(),
                user_id=user_id,
                profile=payload.to_profile(),
                expected_revision=payload.expected_revision,
                idempotency_key=idempotency_key,
                now=clock(),
            )
            return AdminUserMutationResponse.from_outcome(outcome)
        except Exception as exc:
            return _admin_error_response(exc)

    @router.post(
        "/users/{user_id}/active",
        response_model=AdminUserMutationResponse,
        operation_id="set_admin_user_active",
        responses=_documented_error_responses(conflicts=True, missing=True),
    )
    def set_admin_user_active(
        user_id: Annotated[str, Path(min_length=1, max_length=160)],
        payload: Annotated[AdminUserActiveRequest, Body()],
        idempotency_key: Annotated[
            str,
            Header(alias="Idempotency-Key", min_length=1, max_length=160),
        ],
        context: Annotated[AdminTenantContext, Depends(auth_dependency)],
        service: Annotated[AdminUsersService, Depends(service_dependency)],
        clock: Annotated[Clock, Depends(clock_dependency)],
    ) -> AdminUserMutationResponse | JSONResponse:
        try:
            outcome = service.set_user_active(
                principal=context.admin_config_principal(),
                user_id=user_id,
                active=payload.active,
                expected_revision=payload.expected_revision,
                idempotency_key=idempotency_key,
                now=clock(),
            )
            return AdminUserMutationResponse.from_outcome(outcome)
        except Exception as exc:
            return _admin_error_response(exc)

    if inspection_service_dependency is not None:
        _add_inspection_routes(router, auth_dependency, inspection_service_dependency)

    if audit_replay_service_dependency is not None:
        _add_audit_replay_routes(
            router,
            auth_dependency,
            audit_replay_service_dependency,
        )

    if scenario_editor_service_dependency is not None:
        _add_scenario_editor_routes(
            router,
            auth_dependency,
            scenario_editor_service_dependency,
            clock_dependency,
        )
        if scenario_lifecycle_service_dependency is not None:
            add_scenario_lifecycle_routes(
                router,
                auth=auth_dependency,
                lifecycle=scenario_lifecycle_service_dependency,
                compiler=scenario_editor_service_dependency,
                clock=clock_dependency,
            )
    elif scenario_lifecycle_service_dependency is not None:
        raise ValueError("scenario lifecycle requires the server-owned compiler")

    if bonus_service_dependency is not None:
        _add_bonus_routes(
            router,
            auth_dependency,
            bonus_service_dependency,
            clock_dependency,
        )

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
        response_model=AdminPromotionMutationResponse,
        operation_id="create_admin_promotion",
        responses=_documented_error_responses(conflicts=True),
    )
    def create_admin_promotion(
        payload: Annotated[AdminPromotionCreateRequest, Body()],
        idempotency_key: Annotated[
            str,
            Header(alias="Idempotency-Key", min_length=1, max_length=160),
        ],
        context: Annotated[AdminTenantContext, Depends(auth_dependency)],
        service: Annotated[AdminPromotionsService, Depends(promotions)],
        clock: Annotated[Clock, Depends(clock_dependency)],
    ) -> AdminPromotionMutationResponse | JSONResponse:
        try:
            outcome = service.create_promotion(
                principal=context.admin_config_principal(),
                draft=payload.to_draft(),
                idempotency_key=idempotency_key,
                now=clock(),
            )
            return AdminPromotionMutationResponse.from_outcome(outcome)
        except Exception as exc:
            return _admin_error_response(exc)

    @router.post(
        "/promotions/{promotion_id}/enabled",
        response_model=AdminPromotionMutationResponse,
        operation_id="set_admin_promotion_enabled",
        responses=_documented_error_responses(conflicts=False, missing=True),
    )
    def set_admin_promotion_enabled(
        promotion_id: Annotated[str, Path(min_length=1, max_length=160)],
        payload: Annotated[AdminPromotionEnabledRequest, Body()],
        idempotency_key: Annotated[
            str,
            Header(alias="Idempotency-Key", min_length=1, max_length=160),
        ],
        context: Annotated[AdminTenantContext, Depends(auth_dependency)],
        service: Annotated[AdminPromotionsService, Depends(promotions)],
        clock: Annotated[Clock, Depends(clock_dependency)],
    ) -> AdminPromotionMutationResponse | JSONResponse:
        try:
            outcome = service.set_promotion_enabled(
                principal=context.admin_config_principal(),
                promotion_id=promotion_id,
                enabled=payload.enabled,
                expected_revision=payload.expected_revision,
                idempotency_key=idempotency_key,
                now=clock(),
            )
            return AdminPromotionMutationResponse.from_outcome(outcome)
        except Exception as exc:
            return _admin_error_response(exc)

    return router


def _add_bonus_routes(
    router: APIRouter,
    auth: AuthDependency,
    bonuses: BonusServiceDependency,
    clock: ClockDependency,
) -> None:
    """Expose a bounded catalog boundary; no endpoint grants eligibility."""

    @router.get(
        "/bonuses",
        response_model=AdminBonusPageResponse,
        operation_id="list_admin_bonuses",
        responses=_documented_error_responses(conflicts=False),
    )
    def list_admin_bonuses(
        query: Annotated[AdminBonusListQuery, Query()],
        context: Annotated[AdminTenantContext, Depends(auth)],
        service: Annotated[AdminBonusesService, Depends(bonuses)],
    ) -> AdminBonusPageResponse | JSONResponse:
        try:
            page = service.list_bonuses(
                tenant_id=context.tenant_id,
                after_bonus_id=query.after_bonus_id,
                limit=query.limit,
            )
            return AdminBonusPageResponse.from_page(page)
        except Exception as exc:
            return _bonus_error_response(exc)

    @router.post(
        "/bonuses",
        response_model=AdminBonusMutationResponse,
        operation_id="create_admin_bonus",
        responses=_documented_error_responses(conflicts=True),
    )
    def create_admin_bonus(
        payload: Annotated[AdminBonusCreateRequest, Body()],
        idempotency_key: Annotated[
            str,
            Header(alias="Idempotency-Key", min_length=1, max_length=160),
        ],
        context: Annotated[AdminTenantContext, Depends(auth)],
        service: Annotated[AdminBonusesService, Depends(bonuses)],
        now: Annotated[Clock, Depends(clock)],
    ) -> AdminBonusMutationResponse | JSONResponse:
        try:
            outcome = service.create_bonus(
                principal=context.admin_config_principal(),
                draft=payload.to_draft(),
                idempotency_key=idempotency_key,
                now=now(),
            )
            return AdminBonusMutationResponse.from_outcome(outcome)
        except Exception as exc:
            return _bonus_error_response(exc)

    @router.post(
        "/bonuses/{bonus_id}/active",
        response_model=AdminBonusMutationResponse,
        operation_id="set_admin_bonus_active",
        responses=_documented_error_responses(conflicts=False, missing=True),
    )
    def set_admin_bonus_active(
        bonus_id: Annotated[str, Path(min_length=1, max_length=160)],
        payload: Annotated[AdminBonusActiveRequest, Body()],
        idempotency_key: Annotated[
            str,
            Header(alias="Idempotency-Key", min_length=1, max_length=160),
        ],
        context: Annotated[AdminTenantContext, Depends(auth)],
        service: Annotated[AdminBonusesService, Depends(bonuses)],
        now: Annotated[Clock, Depends(clock)],
    ) -> AdminBonusMutationResponse | JSONResponse:
        try:
            outcome = service.set_bonus_active(
                principal=context.admin_config_principal(),
                bonus_id=bonus_id,
                active=payload.active,
                expected_revision=payload.expected_revision,
                idempotency_key=idempotency_key,
                now=now(),
            )
            return AdminBonusMutationResponse.from_outcome(outcome)
        except Exception as exc:
            return _bonus_error_response(exc)


def _bonus_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, AdminBonusesServiceError):
        return _admin_error_response(exc)
    return _error_response(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        code="admin_bonuses_failed",
        detail="the admin bonuses request failed safely",
    )


def _add_scenario_editor_routes(
    router: APIRouter,
    auth: AuthDependency,
    scenario_editor: ScenarioEditorServiceDependency,
    clock_dependency: ClockDependency,
) -> None:
    """Expose only the safe catalog and pure structured compiler."""

    @router.get(
        "/scenario-editor/catalog",
        response_model=ScenarioCompilerCatalog,
        operation_id="get_admin_scenario_editor_catalog",
        responses=_documented_error_responses(conflicts=False),
    )
    def get_scenario_editor_catalog(
        context: Annotated[AdminTenantContext, Depends(auth)],
        compiler: Annotated[ScenarioEditorCompiler, Depends(scenario_editor)],
    ) -> ScenarioCompilerCatalog | JSONResponse:
        try:
            catalog = compiler.catalog_for(context.tenant_id)
            if (
                not isinstance(catalog, ScenarioCompilerCatalog)
                or catalog.tenant_id != context.tenant_id
            ):
                raise RuntimeError("scenario catalog crossed the authenticated tenant")
            return catalog
        except Exception as exc:
            return _scenario_editor_error_response(exc)

    @router.post(
        "/scenario-editor/compile",
        response_model=ScenarioCompilation,
        operation_id="compile_admin_scenario",
        responses=_documented_error_responses(conflicts=False),
    )
    def compile_scenario(
        payload: Annotated[AdminScenarioCompileRequest, Body()],
        context: Annotated[AdminTenantContext, Depends(auth)],
        compiler: Annotated[ScenarioEditorCompiler, Depends(scenario_editor)],
        clock: Annotated[Clock, Depends(clock_dependency)],
    ) -> ScenarioCompilation | JSONResponse:
        try:
            compilation = compiler.compile(
                tenant_id=context.tenant_id,
                draft=payload.to_domain(),
                created_at=clock(),
            )
            if (
                not isinstance(compilation, ScenarioCompilation)
                or compilation.audit_trace.tenant_id != context.tenant_id
            ):
                raise RuntimeError("scenario compilation crossed the authenticated tenant")
            return compilation
        except Exception as exc:
            return _scenario_editor_error_response(exc)


def _add_inspection_routes(
    router: APIRouter,
    auth_dependency: AuthDependency,
    inspection: InspectionServiceDependency,
) -> None:
    """Read-only views over what already happened; nothing here mutates."""

    @router.get(
        "/conversations",
        response_model=ConversationPage,
        operation_id="list_admin_conversations",
        responses=_documented_error_responses(conflicts=False),
    )
    def list_admin_conversations(
        query: Annotated[AdminConversationListQuery, Query()],
        context: Annotated[AdminTenantContext, Depends(auth_dependency)],
        service: Annotated[RunInspectionService, Depends(inspection)],
    ) -> ConversationPage | JSONResponse:
        try:
            return service.list_conversations(
                tenant_id=context.tenant_id,
                spec=query.to_spec(),
                cursor=query.cursor,
                limit=query.limit,
            )
        except Exception as exc:
            return _inspection_error_response(exc)

    @router.get(
        "/conversations/{conversation_id}",
        response_model=ConversationDetail,
        operation_id="get_admin_conversation",
        responses=_documented_error_responses(conflicts=False, missing=True),
    )
    def get_admin_conversation(
        conversation_id: Annotated[str, Path(min_length=1, max_length=160)],
        context: Annotated[AdminTenantContext, Depends(auth_dependency)],
        service: Annotated[RunInspectionService, Depends(inspection)],
    ) -> ConversationDetail | JSONResponse:
        try:
            return service.get_conversation(
                tenant_id=context.tenant_id,
                conversation_id=conversation_id,
            )
        except Exception as exc:
            return _inspection_error_response(exc)

    @router.get(
        "/runs/{run_id}",
        response_model=RunInspection,
        operation_id="get_admin_run",
        responses=_documented_error_responses(conflicts=False, missing=True),
    )
    def get_admin_run(
        run_id: Annotated[str, Path(min_length=1, max_length=160)],
        context: Annotated[AdminTenantContext, Depends(auth_dependency)],
        service: Annotated[RunInspectionService, Depends(inspection)],
    ) -> RunInspection | JSONResponse:
        try:
            return service.get_run(tenant_id=context.tenant_id, run_id=run_id)
        except Exception as exc:
            return _inspection_error_response(exc)


def _add_audit_replay_routes(
    router: APIRouter,
    auth_dependency: AuthDependency,
    replay: AuditReplayServiceDependency,
) -> None:
    """Expose recorded-output replay only through authenticated GETs."""

    @router.get(
        "/runs/{run_id}/audit-replay",
        response_model=AuditReplay,
        operation_id="replay_admin_run_audit",
        responses=_documented_error_responses(
            conflicts=True,
            missing=True,
        ),
    )
    def replay_admin_run_audit(
        run_id: Annotated[str, Path(min_length=1, max_length=160)],
        context: Annotated[AdminTenantContext, Depends(auth_dependency)],
        service: Annotated[AuditReplayService, Depends(replay)],
    ) -> AuditReplay | JSONResponse:
        try:
            return service.replay(tenant_id=context.tenant_id, run_id=run_id)
        except Exception as exc:
            return _audit_replay_error_response(exc)

    @router.get(
        "/runs/{baseline_run_id}/comparative-replay",
        response_model=ComparativeAuditReplay,
        operation_id="compare_admin_run_audits",
        responses=_documented_error_responses(
            conflicts=True,
            missing=True,
        ),
    )
    def compare_admin_run_audits(
        baseline_run_id: Annotated[str, Path(min_length=1, max_length=160)],
        candidate_run_id: Annotated[
            str,
            Query(min_length=1, max_length=160),
        ],
        context: Annotated[AdminTenantContext, Depends(auth_dependency)],
        service: Annotated[AuditReplayService, Depends(replay)],
    ) -> ComparativeAuditReplay | JSONResponse:
        try:
            return service.compare(
                tenant_id=context.tenant_id,
                baseline_run_id=baseline_run_id,
                candidate_run_id=candidate_run_id,
            )
        except Exception as exc:
            return _audit_replay_error_response(exc)


def _audit_replay_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, AuditReplayMissing):
        return _error_response(
            status_code=status.HTTP_404_NOT_FOUND,
            code="audit_replay_not_found",
            detail="the recorded run does not exist in this tenant",
        )
    if isinstance(exc, AuditReplayRejected):
        return _error_response(
            status_code=status.HTTP_400_BAD_REQUEST,
            code="audit_replay_rejected",
            detail="the audit replay request is invalid",
        )
    if isinstance(exc, AuditReplayIncomplete):
        return _error_response(
            status_code=status.HTTP_409_CONFLICT,
            code="audit_replay_incomplete",
            detail="the run does not have a complete recorded trajectory",
        )
    if isinstance(exc, AuditReplayUnavailable):
        return _error_response(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="audit_replay_unavailable",
            detail="recorded outputs are unavailable",
        )
    if isinstance(exc, AuditReplayMalformed):
        return _error_response(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="audit_replay_malformed",
            detail="recorded outputs failed the replay contract",
        )
    if isinstance(exc, AuditReplayServiceError):
        return _error_response(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="audit_replay_failed",
            detail="audit replay failed safely",
        )
    return _error_response(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        code="audit_replay_failed",
        detail="audit replay failed safely",
    )


def _documented_error_responses(
    *,
    conflicts: bool,
    missing: bool = False,
) -> dict[int | str, dict[str, object]]:
    responses: dict[int | str, dict[str, object]] = {
        status.HTTP_400_BAD_REQUEST: {"model": ApiErrorResponse},
        status.HTTP_401_UNAUTHORIZED: {"model": ApiErrorResponse},
        status.HTTP_403_FORBIDDEN: {"model": ApiErrorResponse},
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


def _inspection_error_response(exc: Exception) -> JSONResponse:
    # Checked before the general case, which it subclasses.
    if isinstance(exc, RunInspectionLost):
        return _error_response(
            status_code=status.HTTP_404_NOT_FOUND,
            code="inspection_run_record_lost",
            detail=(
                "this run was launched, but its record was lost before the "
                "model-call ledger was moved out of the runs collection; no "
                "trace was ever written for it"
            ),
        )
    if isinstance(exc, RunInspectionMissing):
        return _error_response(
            status_code=status.HTTP_404_NOT_FOUND,
            code="inspection_not_found",
            detail="the conversation or run does not exist in this tenant",
        )
    if isinstance(exc, RunInspectionRejected):
        return _error_response(
            status_code=status.HTTP_400_BAD_REQUEST,
            code="admin_inspection_rejected",
            detail="the admin inspection request is invalid",
        )
    if isinstance(exc, RunInspectionUnavailable):
        return _error_response(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="admin_inspection_unavailable",
            detail="the admin inspection service is unavailable",
        )
    if isinstance(exc, RunInspectionServiceError):
        return _error_response(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="admin_inspection_failed",
            detail="the admin inspection request failed safely",
        )
    return _error_response(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        code="admin_inspection_failed",
        detail="the admin inspection request failed safely",
    )


def _admin_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, AdminBonusConflict):
        return _error_response(
            status_code=status.HTTP_409_CONFLICT,
            code="admin_config_mutation_conflict",
            detail="the admin configuration mutation conflicts with stored state",
        )
    if isinstance(exc, AdminBonusMissing):
        return _error_response(
            status_code=status.HTTP_404_NOT_FOUND,
            code="bonus_not_found",
            detail="the bonus does not exist in this tenant",
        )
    if isinstance(exc, AdminBonusesRejected):
        return _error_response(
            status_code=status.HTTP_400_BAD_REQUEST,
            code="admin_bonuses_rejected",
            detail="the admin bonuses request is invalid",
        )
    if isinstance(exc, AdminBonusesForbidden):
        return _error_response(
            status_code=status.HTTP_403_FORBIDDEN,
            code="admin_config_owner_required",
            detail="owner authority is required for catalog mutations",
        )
    if isinstance(exc, AdminBonusesUnavailable):
        return _error_response(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="admin_bonuses_unavailable",
            detail="the admin bonuses service is unavailable",
        )
    if isinstance(exc, AdminBonusesServiceError):
        return _error_response(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="admin_bonuses_failed",
            detail="the admin bonuses request failed safely",
        )
    if isinstance(exc, AdminPromotionConflict):
        return _error_response(
            status_code=status.HTTP_409_CONFLICT,
            code="admin_config_mutation_conflict",
            detail="the admin configuration mutation conflicts with stored state",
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
    if isinstance(exc, AdminPromotionsForbidden):
        return _error_response(
            status_code=status.HTTP_403_FORBIDDEN,
            code="admin_config_owner_required",
            detail="owner authority is required for catalog mutations",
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
    if isinstance(exc, AdminUserMutationConflict):
        return _error_response(
            status_code=status.HTTP_409_CONFLICT,
            code="admin_config_mutation_conflict",
            detail="the admin configuration mutation conflicts with stored state",
        )
    if isinstance(exc, AdminUserNotFound):
        return _error_response(
            status_code=status.HTTP_404_NOT_FOUND,
            code="user_not_found",
            detail="the user does not exist in this tenant",
        )
    if isinstance(exc, AdminUsersRejected):
        return _error_response(
            status_code=status.HTTP_400_BAD_REQUEST,
            code="admin_users_rejected",
            detail="the admin users request is invalid",
        )
    if isinstance(exc, AdminUsersForbidden):
        return _error_response(
            status_code=status.HTTP_403_FORBIDDEN,
            code="admin_config_owner_required",
            detail="owner authority is required for catalog mutations",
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


def _scenario_editor_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, ScenarioEditorUnavailable):
        return _error_response(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="scenario_editor_unavailable",
            detail="the scenario editor compiler is unavailable",
        )
    return _error_response(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        code="scenario_editor_failed",
        detail="scenario compilation failed safely",
    )


def _error_response(*, status_code: int, code: str, detail: str) -> JSONResponse:
    payload = ApiErrorResponse(code=code, detail=detail)
    return JSONResponse(
        status_code=status_code,
        content=payload.model_dump(mode="json"),
    )
