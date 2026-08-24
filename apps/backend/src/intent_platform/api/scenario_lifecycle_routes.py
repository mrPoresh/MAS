from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Protocol

from fastapi import APIRouter, Body, Depends, Header, Query, status
from fastapi.responses import JSONResponse

from intent_platform.application.scenario_lifecycle import (
    ScenarioLifecycleConflict,
    ScenarioLifecycleForbidden,
    ScenarioLifecycleMissing,
    ScenarioLifecycleRejected,
    ScenarioLifecycleService,
    ScenarioLifecycleUnavailable,
)
from intent_platform.application.scenario_versions import ScenarioVersionRecord
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.domain.scenario_authoring import (
    ScenarioCompilation,
    ScenarioCompilationStatus,
)
from intent_platform.domain.scenario_lifecycle import (
    ScenarioAdminPrincipal,
    ScenarioLifecycleOperation,
    ScenarioLifecycleReceipt,
)
from intent_platform.domain.scenarios import (
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
)

from .models import ApiErrorResponse
from .scenario_editor_models import (
    AdminScenarioCompileRequest,
    ScenarioEditorCompiler,
    ScenarioEditorUnavailable,
)
from .scenario_lifecycle_models import (
    AdminScenarioAssignmentResponse,
    AdminScenarioLifecycleRequest,
    AdminScenarioLifecycleResponse,
    AdminScenarioVersionListQuery,
    AdminScenarioVersionPageResponse,
    AdminScenarioVersionResponse,
)

Clock = Callable[[], datetime]


class ScenarioAdminContext(Protocol):
    def scenario_principal(self) -> ScenarioAdminPrincipal: ...


ScenarioAuthDependency = Callable[..., ScenarioAdminContext]
ScenarioLifecycleDependency = Callable[..., ScenarioLifecycleService]
ScenarioCompilerDependency = Callable[..., ScenarioEditorCompiler]
ClockDependency = Callable[..., Clock]


def add_scenario_lifecycle_routes(
    router: APIRouter,
    *,
    auth: ScenarioAuthDependency,
    lifecycle: ScenarioLifecycleDependency,
    compiler: ScenarioCompilerDependency,
    clock: ClockDependency,
) -> None:
    """Add bounded authoring mutations without accepting client-owned authority."""

    @router.get(
        "/scenario-editor/versions",
        response_model=AdminScenarioVersionPageResponse,
        operation_id="list_admin_scenario_versions",
        responses=_responses(missing=False, conflict=False),
    )
    def list_versions(
        query: Annotated[AdminScenarioVersionListQuery, Query()],
        context: Annotated[ScenarioAdminContext, Depends(auth)],
        service: Annotated[ScenarioLifecycleService, Depends(lifecycle)],
    ) -> AdminScenarioVersionPageResponse | JSONResponse:
        try:
            page = service.list_versions(
                principal=context.scenario_principal(),
                after_scenario_ref=query.cursor(),
                limit=query.limit,
            )
            return AdminScenarioVersionPageResponse.from_page(page)
        except Exception as exc:
            return _error(exc)

    @router.get(
        "/scenario-editor/active",
        response_model=AdminScenarioAssignmentResponse,
        operation_id="get_admin_active_scenario_assignment",
        responses=_responses(missing=False, conflict=False),
    )
    def active_assignment(
        context: Annotated[ScenarioAdminContext, Depends(auth)],
        service: Annotated[ScenarioLifecycleService, Depends(lifecycle)],
    ) -> AdminScenarioAssignmentResponse | JSONResponse:
        try:
            return AdminScenarioAssignmentResponse(
                assignment=service.get_active_assignment(
                    principal=context.scenario_principal()
                )
            )
        except Exception as exc:
            return _error(exc)

    @router.post(
        "/scenario-editor/drafts",
        response_model=AdminScenarioLifecycleResponse,
        status_code=status.HTTP_201_CREATED,
        operation_id="create_admin_scenario_draft",
        responses=_responses(missing=False, conflict=True),
    )
    def create_draft(
        payload: Annotated[AdminScenarioCompileRequest, Body()],
        idempotency_key: Annotated[
            str,
            Header(alias="Idempotency-Key", min_length=1, max_length=160),
        ],
        context: Annotated[ScenarioAdminContext, Depends(auth)],
        service: Annotated[ScenarioLifecycleService, Depends(lifecycle)],
        scenario_compiler: Annotated[ScenarioEditorCompiler, Depends(compiler)],
        current_clock: Annotated[Clock, Depends(clock)],
    ) -> AdminScenarioLifecycleResponse | JSONResponse:
        try:
            principal = context.scenario_principal()
            now = current_clock()
            compiled = scenario_compiler.compile(
                tenant_id=principal.tenant_id,
                draft=payload.to_domain(),
                created_at=now,
            )
            definition = _compiled_definition(compiled, principal.tenant_id)
            receipt = service.create_draft(
                principal=principal,
                definition=definition,
                idempotency_key=idempotency_key,
                now=now,
            )
            return AdminScenarioLifecycleResponse(
                receipt=receipt,
                version=_completed_result_version(
                    service=service,
                    principal=principal,
                    receipt=receipt,
                ),
            )
        except Exception as exc:
            return _error(exc)

    for operation in ("publish", "activate", "rollback", "revoke"):
        _add_transition_route(
            router,
            operation=operation,
            auth=auth,
            lifecycle=lifecycle,
            clock=clock,
        )


def _add_transition_route(
    router: APIRouter,
    *,
    operation: str,
    auth: ScenarioAuthDependency,
    lifecycle: ScenarioLifecycleDependency,
    clock: ClockDependency,
) -> None:
    @router.post(
        f"/scenario-editor/{operation}",
        response_model=AdminScenarioLifecycleResponse,
        operation_id=f"{operation}_admin_scenario",
        responses=_responses(missing=True, conflict=True),
    )
    def transition(
        payload: Annotated[AdminScenarioLifecycleRequest, Body()],
        idempotency_key: Annotated[
            str,
            Header(alias="Idempotency-Key", min_length=1, max_length=160),
        ],
        context: Annotated[ScenarioAdminContext, Depends(auth)],
        service: Annotated[ScenarioLifecycleService, Depends(lifecycle)],
        current_clock: Annotated[Clock, Depends(clock)],
    ) -> AdminScenarioLifecycleResponse | JSONResponse:
        try:
            method = getattr(service, operation)
            principal = context.scenario_principal()
            receipt = method(
                principal=principal,
                scenario_ref=payload.scenario_ref,
                expected_revision=payload.expected_revision,
                idempotency_key=idempotency_key,
                now=current_clock(),
            )
            return AdminScenarioLifecycleResponse(
                receipt=receipt,
                version=_completed_result_version(
                    service=service,
                    principal=principal,
                    receipt=receipt,
                ),
            )
        except Exception as exc:
            return _error(exc)


def _compiled_definition(
    compilation: ScenarioCompilation,
    tenant_id: str,
) -> ScenarioDefinition:
    if (
        not isinstance(compilation, ScenarioCompilation)
        or compilation.status != ScenarioCompilationStatus.COMPILED
        or compilation.scenario is None
        or compilation.audit_trace.tenant_id != tenant_id
        or compilation.scenario.tenant_id != tenant_id
    ):
        raise ScenarioLifecycleRejected("scenario draft did not compile")
    return compilation.scenario


_RESULT_STATE: dict[
    ScenarioLifecycleOperation,
    tuple[ScenarioLifecycleStatus, ScenarioPublicationStatus],
] = {
    ScenarioLifecycleOperation.CREATE_DRAFT: (
        ScenarioLifecycleStatus.INACTIVE,
        ScenarioPublicationStatus.DRAFT,
    ),
    ScenarioLifecycleOperation.PUBLISH: (
        ScenarioLifecycleStatus.INACTIVE,
        ScenarioPublicationStatus.PUBLISHED,
    ),
    ScenarioLifecycleOperation.ACTIVATE: (
        ScenarioLifecycleStatus.ACTIVE,
        ScenarioPublicationStatus.PUBLISHED,
    ),
    ScenarioLifecycleOperation.ROLLBACK: (
        ScenarioLifecycleStatus.ACTIVE,
        ScenarioPublicationStatus.PUBLISHED,
    ),
    ScenarioLifecycleOperation.REVOKE: (
        ScenarioLifecycleStatus.REVOKED,
        ScenarioPublicationStatus.PUBLISHED,
    ),
}


def _completed_result_version(
    *,
    service: ScenarioLifecycleService,
    principal: ScenarioAdminPrincipal,
    receipt: ScenarioLifecycleReceipt,
) -> AdminScenarioVersionResponse | None:
    """Rebuild the exact receipt-time projection from immutable durable content.

    The current record may already have advanced when an idempotent response is replayed.
    Its immutable definition and creation time, combined with the durable receipt, are
    sufficient to reproduce and verify the exact projection attested by that receipt.
    """

    if receipt.status != ReceiptStatus.COMPLETED:
        return None
    if (
        receipt.after_revision != receipt.before_revision + 1
        or receipt.result_fingerprint is None
        or (
            receipt.operation == ScenarioLifecycleOperation.CREATE_DRAFT
            and receipt.before_revision != 0
        )
        or (
            receipt.operation != ScenarioLifecycleOperation.CREATE_DRAFT
            and receipt.before_revision < 1
        )
    ):
        raise ScenarioLifecycleUnavailable("scenario receipt revision is inconsistent")

    current = service.get_version(
        principal=principal,
        scenario_ref=receipt.scenario_ref,
    )
    if current.state_revision < receipt.after_revision:
        raise ScenarioLifecycleUnavailable("scenario result projection is unavailable")
    lifecycle_status, publication_status = _RESULT_STATE[receipt.operation]
    try:
        result = ScenarioVersionRecord.model_validate(
            current.model_dump(mode="python")
            | {
                "lifecycle_status": lifecycle_status,
                "publication_status": publication_status,
                "state_revision": receipt.after_revision,
                "updated_at": receipt.completed_at,
            }
        )
    except (TypeError, ValueError) as exc:
        raise ScenarioLifecycleUnavailable(
            "scenario result projection is invalid"
        ) from exc
    if result.canonical_fingerprint() != receipt.result_fingerprint:
        raise ScenarioLifecycleUnavailable(
            "scenario receipt does not match its result projection"
        )
    return AdminScenarioVersionResponse.from_record(result)


def _responses(*, missing: bool, conflict: bool) -> dict[int | str, dict[str, object]]:
    responses: dict[int | str, dict[str, object]] = {
        status.HTTP_400_BAD_REQUEST: {"model": ApiErrorResponse},
        status.HTTP_401_UNAUTHORIZED: {"model": ApiErrorResponse},
        status.HTTP_403_FORBIDDEN: {"model": ApiErrorResponse},
        422: {"model": ApiErrorResponse},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    }
    if missing:
        responses[status.HTTP_404_NOT_FOUND] = {"model": ApiErrorResponse}
    if conflict:
        responses[status.HTTP_409_CONFLICT] = {"model": ApiErrorResponse}
    return responses


def _error(exc: Exception) -> JSONResponse:
    if isinstance(exc, ScenarioLifecycleRejected):
        return _json(status.HTTP_400_BAD_REQUEST, "scenario_lifecycle_rejected")
    if isinstance(exc, ScenarioLifecycleForbidden):
        return _json(status.HTTP_403_FORBIDDEN, "scenario_lifecycle_forbidden")
    if isinstance(exc, ScenarioLifecycleMissing):
        return _json(status.HTTP_404_NOT_FOUND, "scenario_version_not_found")
    if isinstance(exc, ScenarioLifecycleConflict):
        return _json(status.HTTP_409_CONFLICT, "scenario_lifecycle_conflict")
    if isinstance(exc, ScenarioLifecycleUnavailable | ScenarioEditorUnavailable):
        return _json(status.HTTP_503_SERVICE_UNAVAILABLE, "scenario_lifecycle_unavailable")
    return _json(status.HTTP_500_INTERNAL_SERVER_ERROR, "scenario_lifecycle_failed")


def _json(status_code: int, code: str) -> JSONResponse:
    details = {
        "scenario_lifecycle_rejected": "the scenario lifecycle request is invalid",
        "scenario_lifecycle_forbidden": "the authenticated scenario role is not allowed",
        "scenario_version_not_found": "the scenario version does not exist in this tenant",
        "scenario_lifecycle_conflict": (
            "the scenario lifecycle request conflicts with durable state"
        ),
        "scenario_lifecycle_unavailable": "the scenario lifecycle service is unavailable",
        "scenario_lifecycle_failed": "the scenario lifecycle request failed safely",
    }
    return JSONResponse(
        status_code=status_code,
        content=ApiErrorResponse(code=code, detail=details[code]).model_dump(mode="json"),
    )
