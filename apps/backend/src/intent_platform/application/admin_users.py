from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from pydantic import ValidationError

from intent_platform.application.admin_config_mutations import (
    AdminConfigMutationForbidden,
    AdminConfigMutationRejected,
    AdminConfigMutationUnavailable,
    build_admin_config_execution,
)
from intent_platform.domain.admin_config_mutations import (
    AdminConfigExecution,
    AdminConfigOperation,
    AdminConfigPrincipal,
    AdminConfigResourceKind,
    AdminConfigTargetRef,
    admin_user_create_payload_fingerprint,
)
from intent_platform.domain.base import ContractModel, fingerprint_text
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.storage.admin_catalog_mutation_models import (
    AdminCatalogMutationContractError,
    UserMutationOutcome,
)
from intent_platform.storage.errors import (
    AdminConfigIdempotencyConflict,
    IdentityRepositoryError,
    InvalidLookupKey,
)
from intent_platform.storage.errors import (
    AdminConfigMutationConflict as AdminConfigStorageConflict,
)
from intent_platform.storage.identity import (
    CountryCode,
    NonNegativeAmount,
    NormalizedEmail,
    RoleCode,
    UserRecord,
    UserRecordPage,
)


class NewTestUser(ContractModel):
    """Provider-neutral user attributes accepted from the local admin boundary."""

    email: NormalizedEmail
    country: CountryCode
    roles: tuple[RoleCode, ...] = ()
    turnover: NonNegativeAmount = Decimal("0")
    total_deposit: NonNegativeAmount = Decimal("0")
    is_active: bool = True


class AdminUserRepository(Protocol):
    @property
    def tenant_id(self) -> str: ...

    def execute_mutation(
        self,
        execution: AdminConfigExecution,
        *,
        create_record: UserRecord,
        completed_at: datetime,
    ) -> UserMutationOutcome: ...

    def list_page(
        self,
        *,
        after_user_id: str | None,
        limit: int,
    ) -> UserRecordPage: ...


AdminUserRepositoryFactory = Callable[[str], AdminUserRepository]


class AdminUsersService(Protocol):
    def create_user(
        self,
        *,
        principal: AdminConfigPrincipal,
        draft: NewTestUser,
        idempotency_key: str,
        now: datetime,
    ) -> UserMutationOutcome: ...

    def list_users(
        self,
        *,
        tenant_id: str,
        after_user_id: str | None,
        limit: int,
    ) -> UserRecordPage: ...


class AdminUsersServiceError(RuntimeError):
    """Base safe error for the local test-user administration use case."""


class AdminUsersRejected(AdminUsersServiceError):
    """The caller supplied an invalid page boundary or application contract."""


class AdminUserEmailConflict(AdminUsersServiceError):
    """A normalized email already belongs to another user in this tenant."""


class AdminUserIdConflict(AdminUsersServiceError):
    """A deterministic user identifier conflicts with stored state."""


class AdminUserMutationConflict(AdminUsersServiceError):
    """Idempotency or concurrent state conflicts with this request."""


class AdminUsersUnavailable(AdminUsersServiceError):
    """The tenant-scoped persistence boundary cannot safely serve this request."""


class AdminUsersForbidden(AdminUsersServiceError):
    """The authenticated admin principal is not permitted to create users."""


def deterministic_admin_user_id(*, tenant_id: str, idempotency_key: str) -> str:
    """Derive one stable server-owned ID from semantic idempotency scope."""

    return (
        "admin-user-"
        + fingerprint_text("\x1f".join(("admin-user-create", tenant_id, idempotency_key)))[:32]
    )


class AdminUsersApplicationService:
    """Create test users only through an owner-authorized durable receipt chain."""

    def __init__(self, *, repository_factory: AdminUserRepositoryFactory) -> None:
        self._repository_factory = repository_factory

    def create_user(
        self,
        *,
        principal: AdminConfigPrincipal,
        draft: NewTestUser,
        idempotency_key: str,
        now: datetime,
    ) -> UserMutationOutcome:
        if not isinstance(draft, NewTestUser):
            raise AdminUsersRejected("create requires a strict NewTestUser")
        if not isinstance(principal, AdminConfigPrincipal):
            raise AdminUsersRejected("create requires an authenticated principal")
        try:
            user_id = deterministic_admin_user_id(
                tenant_id=principal.tenant_id,
                idempotency_key=idempotency_key,
            )
            record = UserRecord(
                tenant_id=principal.tenant_id,
                user_id=user_id,
                email=draft.email,
                country=draft.country,
                roles=draft.roles,
                turnover=draft.turnover,
                total_deposit=draft.total_deposit,
                is_active=draft.is_active,
                revision=1,
                created_at=now,
                updated_at=now,
            )
            execution = build_admin_config_execution(
                principal=principal,
                operation=AdminConfigOperation.CREATE,
                target=AdminConfigTargetRef(
                    tenant_id=principal.tenant_id,
                    resource_kind=AdminConfigResourceKind.USER,
                    resource_id=user_id,
                ),
                expected_revision=0,
                desired_state=None,
                payload_fingerprint=admin_user_create_payload_fingerprint(record),
                idempotency_key=idempotency_key,
                now=now,
            )
            repository = self._scoped_repository(principal.tenant_id)
            outcome = repository.execute_mutation(
                execution,
                create_record=record,
                completed_at=now,
            )
            outcome.validate_for(execution)
            if outcome.receipt.status == ReceiptStatus.COMPLETED:
                self._validate_completed_user(outcome.user, draft=draft)
            return outcome
        except AdminConfigMutationForbidden as exc:
            raise AdminUsersForbidden(str(exc)) from exc
        except AdminConfigMutationRejected as exc:
            raise AdminUsersRejected(str(exc)) from exc
        except AdminConfigMutationUnavailable as exc:
            raise AdminUsersUnavailable(str(exc)) from exc
        except AdminCatalogMutationContractError as exc:
            raise AdminUsersUnavailable(str(exc)) from exc
        except (AdminConfigIdempotencyConflict, AdminConfigStorageConflict) as exc:
            raise AdminUserMutationConflict("user mutation conflicts with stored state") from exc
        except AdminUsersServiceError:
            raise
        except (ValidationError, InvalidLookupKey) as exc:
            raise AdminUsersRejected("user input was rejected") from exc
        except IdentityRepositoryError as exc:
            raise AdminUsersUnavailable("user repository is unavailable") from exc

    def list_users(
        self,
        *,
        tenant_id: str,
        after_user_id: str | None,
        limit: int,
    ) -> UserRecordPage:
        try:
            repository = self._scoped_repository(tenant_id)
            page = repository.list_page(
                after_user_id=after_user_id,
                limit=limit,
            )
            if not isinstance(page, UserRecordPage) or page.tenant_id != tenant_id:
                raise AdminUsersUnavailable("user repository returned a contradictory page scope")
            return page
        except AdminUsersServiceError:
            raise
        except InvalidLookupKey as exc:
            raise AdminUsersRejected("pagination input was rejected") from exc
        except IdentityRepositoryError as exc:
            raise AdminUsersUnavailable("user repository is unavailable") from exc

    def _scoped_repository(self, tenant_id: str) -> AdminUserRepository:
        repository = self._repository_factory(tenant_id)
        if repository.tenant_id != tenant_id:
            raise AdminUsersUnavailable("user repository tenant scope does not match")
        return repository

    @staticmethod
    def _validate_completed_user(
        record: UserRecord | None,
        *,
        draft: NewTestUser,
    ) -> None:
        if record is None or (
            record.email != draft.email
            or record.country != draft.country
            or record.roles != draft.roles
            or record.turnover != draft.turnover
            or record.total_deposit != draft.total_deposit
            or record.is_active is not draft.is_active
        ):
            raise AdminUsersUnavailable("completed user mutation contradicts the requested payload")
