from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from hmac import compare_digest
from typing import Annotated, cast

from fastapi import Depends, Header, HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError, field_validator

from intent_platform.application.admin_promotions import AdminPromotionsService
from intent_platform.application.admin_users import AdminUsersService
from intent_platform.application.ingress import IngressService
from intent_platform.application.run_inspection import RunInspectionService
from intent_platform.application.simulator import SimulatorServicePort

from .scenario_editor_models import ScenarioEditorCompiler
from .settings import AppSettings, RuntimeEnvironment

Clock = Callable[[], datetime]
TenantHeader = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$"),
]
EmailHeader = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=3, max_length=320),
]
LanguageHeader = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z]{2}(?:-[A-Z]{2})?$"),
]
_LOCAL_INGRESS_BEARER = HTTPBearer(
    auto_error=False,
    scheme_name="LocalIngressBearer",
    description="Server-configured bearer credential for trusted local ingress.",
)


class AuthenticatedIngressContext(BaseModel):
    """Identity attributes attached by the authenticated local caller."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    tenant_id: TenantHeader
    trusted_lookup_email: EmailHeader
    source_language: LanguageHeader

    @field_validator("trusted_lookup_email")
    @classmethod
    def validate_trusted_email(cls, value: str) -> str:
        if value.count("@") != 1 or value.startswith("@") or value.endswith("@"):
            raise ValueError("trusted email has invalid shape")
        if any(ord(character) < 33 or ord(character) == 127 for character in value):
            raise ValueError("trusted email contains whitespace or control characters")
        if any(character in value for character in ',:;<>[]\\"()'):
            raise ValueError("trusted email contains unsupported separators")
        local, domain = value.rsplit("@", 1)
        if local.startswith(".") or local.endswith(".") or ".." in local:
            raise ValueError("trusted email local part has invalid dot placement")
        if any(
            not label or label.startswith("-") or label.endswith("-") for label in domain.split(".")
        ):
            raise ValueError("trusted email domain has invalid labels")
        return value


class AuthenticatedAdminContext(BaseModel):
    """Tenant scope attached by the authenticated local admin boundary."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    tenant_id: TenantHeader


def get_settings(request: Request) -> AppSettings:
    return cast(AppSettings, request.app.state.settings)


def get_ingress_service(request: Request) -> IngressService:
    return cast(IngressService, request.app.state.ingress_service)


def get_simulator_service(request: Request) -> SimulatorServicePort:
    return cast(SimulatorServicePort, request.app.state.simulator_service)


def get_admin_users_service(request: Request) -> AdminUsersService:
    return cast(AdminUsersService, request.app.state.admin_users_service)


def get_admin_promotions_service(request: Request) -> AdminPromotionsService:
    return cast(AdminPromotionsService, request.app.state.admin_promotions_service)


def get_admin_inspection_service(request: Request) -> RunInspectionService:
    return cast(RunInspectionService, request.app.state.admin_inspection_service)


def get_admin_scenario_editor_service(request: Request) -> ScenarioEditorCompiler:
    return cast(
        ScenarioEditorCompiler,
        request.app.state.admin_scenario_editor_service,
    )


def get_clock(request: Request) -> Clock:
    return cast(Clock, request.app.state.clock)


def verify_local_ingress_bearer(
    request: Request,
    credentials: Annotated[
        HTTPAuthorizationCredentials | None,
        Security(_LOCAL_INGRESS_BEARER),
    ],
) -> None:
    settings = get_settings(request)
    configured_token = settings.local_ingress_token
    if configured_token is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="local ingress is not configured",
        )

    scheme = credentials.scheme if credentials is not None else ""
    supplied_token = credentials.credentials if credentials is not None else ""
    expected_token = configured_token.get_secret_value()
    token_matches = compare_digest(
        supplied_token.encode("utf-8"),
        expected_token.encode("utf-8"),
    )
    if scheme.casefold() != "bearer" or not token_matches:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid bearer credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _require_served_tenant(request: Request, tenant_id: str) -> None:
    """Reject a well-formed tenant this deployment does not serve.

    A valid bearer token proves the caller may talk to this API; it does not
    say which brand they may act as. Without this check any syntactically legal
    header opened a fresh tenant-shaped namespace on first write, so a typo
    became a brand nobody could see from the brand it was meant to be.

    The detail never names the served tenants: the caller learns that this one
    is not served, not which ones are.
    """

    if not get_settings(request).serves_tenant(tenant_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="tenant is not served by this deployment",
        )


def require_local_ingress_context(
    request: Request,
    authenticated: Annotated[None, Depends(verify_local_ingress_bearer)],
    tenant_id: Annotated[str, Header(alias="X-MAS-Tenant-ID")],
    trusted_email: Annotated[str, Header(alias="X-MAS-Trusted-Email")],
    source_language: Annotated[str, Header(alias="X-MAS-Source-Language")],
) -> AuthenticatedIngressContext:
    del authenticated

    try:
        context = AuthenticatedIngressContext.model_validate(
            {
                "tenant_id": tenant_id,
                "trusted_lookup_email": trusted_email,
                "source_language": source_language,
            }
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="authenticated ingress context is invalid",
        ) from exc
    _require_served_tenant(request, context.tenant_id)
    return context


def require_local_admin_context(
    request: Request,
    authenticated: Annotated[None, Depends(verify_local_ingress_bearer)],
    tenant_id: Annotated[str, Header(alias="X-MAS-Tenant-ID")],
) -> AuthenticatedAdminContext:
    del authenticated
    if get_settings(request).env == RuntimeEnvironment.PRODUCTION:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="local admin API is disabled",
        )
    try:
        context = AuthenticatedAdminContext.model_validate({"tenant_id": tenant_id})
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="authenticated admin context is invalid",
        ) from exc
    _require_served_tenant(request, context.tenant_id)
    return context
