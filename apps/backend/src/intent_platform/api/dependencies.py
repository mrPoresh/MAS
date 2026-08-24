from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from hmac import compare_digest
from typing import Annotated, cast

from fastapi import Depends, Header, HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import (
    BaseModel,
    ConfigDict,
    SecretStr,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from intent_platform.application.admin_bonuses import AdminBonusesService
from intent_platform.application.admin_promotions import AdminPromotionsService
from intent_platform.application.admin_users import AdminUsersService
from intent_platform.application.audit_replay import AuditReplayService
from intent_platform.application.ingress import IngressService
from intent_platform.application.run_inspection import RunInspectionService
from intent_platform.application.scenario_lifecycle import ScenarioLifecycleService
from intent_platform.application.simulator import SimulatorServicePort
from intent_platform.domain.admin_config_mutations import (
    AdminConfigPrincipal,
    AdminConfigRole,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.scenario_lifecycle import (
    ScenarioAdminPrincipal,
    ScenarioAdminRole,
)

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
AdminActorHeader = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=160),
]
_LOCAL_ADMIN_TESTER_AUTHENTICATOR_REF = VersionedRef(
    kind="authenticator",
    definition_id="local-admin-tester-bearer",
    version="1.0.0",
    fingerprint=fingerprint_text("authenticator:local-admin-tester-bearer:1.0.0"),
)
_LOCAL_ADMIN_OWNER_AUTHENTICATOR_REF = VersionedRef(
    kind="authenticator",
    definition_id="local-admin-owner-bearer",
    version="1.0.0",
    fingerprint=fingerprint_text("authenticator:local-admin-owner-bearer:1.0.0"),
)
_LOCAL_INGRESS_TESTER_AUTHENTICATOR_REF = VersionedRef(
    kind="authenticator",
    definition_id="local-ingress-admin-tester-fallback",
    version="1.0.0",
    fingerprint=fingerprint_text(
        "authenticator:local-ingress-admin-tester-fallback:1.0.0"
    ),
)
_DEFAULT_ADMIN_AUTHENTICATED_AT = datetime(1970, 1, 1, tzinfo=UTC)
_LOCAL_INGRESS_BEARER = HTTPBearer(
    auto_error=False,
    scheme_name="LocalIngressBearer",
    description="Server-configured bearer credential for trusted local ingress.",
)
_LOCAL_ADMIN_BEARER = HTTPBearer(
    auto_error=False,
    scheme_name="LocalAdminBearer",
    description=(
        "Server-configured local admin credential. The matched credential, not "
        "request headers, supplies role and actor authority."
    ),
)


@dataclass(frozen=True, slots=True)
class _AdminCredential:
    actor_id: str
    role: ScenarioAdminRole
    authenticator_ref: VersionedRef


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
    """Tenant and role authority attached by the local admin boundary."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    tenant_id: TenantHeader
    actor_id: AdminActorHeader = "local-admin-tester"
    role: ScenarioAdminRole = ScenarioAdminRole.TESTER
    authenticator_ref: VersionedRef = _LOCAL_ADMIN_TESTER_AUTHENTICATOR_REF
    authenticated_at: datetime = _DEFAULT_ADMIN_AUTHENTICATED_AT

    @model_validator(mode="after")
    def validate_server_owned_authority(self) -> AuthenticatedAdminContext:
        if self.role == ScenarioAdminRole.OWNER:
            valid = (
                self.actor_id == "local-admin-owner"
                and self.authenticator_ref == _LOCAL_ADMIN_OWNER_AUTHENTICATOR_REF
            )
        else:
            valid = self.actor_id == "local-admin-tester" and self.authenticator_ref in (
                _LOCAL_ADMIN_TESTER_AUTHENTICATOR_REF,
                _LOCAL_INGRESS_TESTER_AUTHENTICATOR_REF,
            )
        if not valid:
            raise ValueError("admin authority must come from a server-owned credential")
        return self

    def scenario_principal(self) -> ScenarioAdminPrincipal:
        return ScenarioAdminPrincipal(
            tenant_id=self.tenant_id,
            actor_id=self.actor_id,
            role=self.role,
            authenticator_ref=self.authenticator_ref,
            authenticated_at=self.authenticated_at,
        )

    def admin_config_principal(self) -> AdminConfigPrincipal:
        return AdminConfigPrincipal(
            tenant_id=self.tenant_id,
            actor_id=self.actor_id,
            role=AdminConfigRole(self.role.value),
            authenticator_ref=self.authenticator_ref,
            authenticated_at=self.authenticated_at,
        )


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


def get_admin_bonuses_service(request: Request) -> AdminBonusesService:
    return cast(AdminBonusesService, request.app.state.admin_bonuses_service)


def get_admin_inspection_service(request: Request) -> RunInspectionService:
    return cast(RunInspectionService, request.app.state.admin_inspection_service)


def get_admin_audit_replay_service(request: Request) -> AuditReplayService:
    return cast(AuditReplayService, request.app.state.admin_audit_replay_service)


def get_admin_scenario_editor_service(request: Request) -> ScenarioEditorCompiler:
    return cast(
        ScenarioEditorCompiler,
        request.app.state.admin_scenario_editor_service,
    )


def get_admin_scenario_lifecycle_service(request: Request) -> ScenarioLifecycleService:
    return cast(
        ScenarioLifecycleService,
        request.app.state.admin_scenario_lifecycle_service,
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
    credentials: Annotated[
        HTTPAuthorizationCredentials | None,
        Security(_LOCAL_ADMIN_BEARER),
    ],
    tenant_id: Annotated[str, Header(alias="X-MAS-Tenant-ID")],
    clock: Annotated[Clock, Depends(get_clock)],
) -> AuthenticatedAdminContext:
    settings = get_settings(request)
    if settings.env == RuntimeEnvironment.PRODUCTION:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="local admin API is disabled",
        )
    credential = _resolve_local_admin_credential(settings, credentials)
    if any(
        name in request.headers
        for name in ("X-MAS-Admin-Actor-ID", "X-MAS-Admin-Role")
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="client-supplied admin authority headers are not accepted",
        )
    try:
        context = AuthenticatedAdminContext.model_validate(
            {
                "tenant_id": tenant_id,
                "actor_id": credential.actor_id,
                "role": credential.role,
                "authenticator_ref": credential.authenticator_ref,
                "authenticated_at": clock(),
            }
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="authenticated admin context is invalid",
        ) from exc
    _require_served_tenant(request, context.tenant_id)
    return context


def _resolve_local_admin_credential(
    settings: AppSettings,
    credentials: HTTPAuthorizationCredentials | None,
) -> _AdminCredential:
    explicit_tester = settings.local_admin_tester_token
    tester_secret = explicit_tester or settings.local_ingress_token
    owner_secret = settings.local_admin_owner_token
    if tester_secret is None and owner_secret is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="local admin authentication is not configured",
        )

    scheme = credentials.scheme if credentials is not None else ""
    supplied = credentials.credentials if credentials is not None else ""
    scheme_matches = scheme.casefold() == "bearer"
    owner_matches = _secret_matches(supplied, owner_secret)
    tester_matches = _secret_matches(supplied, tester_secret)
    if not scheme_matches or not (owner_matches or tester_matches):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid bearer credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if owner_matches:
        return _AdminCredential(
            actor_id="local-admin-owner",
            role=ScenarioAdminRole.OWNER,
            authenticator_ref=_LOCAL_ADMIN_OWNER_AUTHENTICATOR_REF,
        )
    return _AdminCredential(
        actor_id="local-admin-tester",
        role=ScenarioAdminRole.TESTER,
        authenticator_ref=(
            _LOCAL_ADMIN_TESTER_AUTHENTICATOR_REF
            if explicit_tester is not None
            else _LOCAL_INGRESS_TESTER_AUTHENTICATOR_REF
        ),
    )


def _secret_matches(supplied: str, configured: SecretStr | None) -> bool:
    expected = configured.get_secret_value() if configured is not None else ""
    return configured is not None and compare_digest(
        supplied.encode("utf-8"),
        expected.encode("utf-8"),
    )
