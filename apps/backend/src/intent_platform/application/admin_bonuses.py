from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal, Protocol

from pydantic import Field, ValidationError

from intent_platform.application.admin_config_mutations import (
    AdminConfigMutationForbidden,
    AdminConfigMutationRejected,
    AdminConfigMutationUnavailable,
    build_admin_config_execution,
    validate_admin_config_receipt,
)
from intent_platform.domain.admin_config_mutations import (
    AdminConfigExecution,
    AdminConfigOperation,
    AdminConfigPrincipal,
    AdminConfigReceipt,
    AdminConfigResourceKind,
    AdminConfigTargetRef,
    state_payload_fingerprint,
)
from intent_platform.domain.base import ContractModel, Fingerprint, OpaqueId
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.storage.business_models import BonusRecord, BonusRecordPage, CountryCode
from intent_platform.storage.errors import (
    AdminConfigIdempotencyConflict,
    IdentityRepositoryError,
    InvalidLookupKey,
)
from intent_platform.storage.errors import (
    AdminConfigMutationConflict as AdminConfigStorageConflict,
)
from intent_platform.storage.identity import RoleCode


class NewBonus(ContractModel):
    """Provider-neutral attributes accepted by the bounded admin boundary."""

    bonus_id: OpaqueId
    country: CountryCode
    required_roles: Annotated[tuple[RoleCode, ...], Field(max_length=32)] = ()
    active: bool = True


class AdminBonusRepository(Protocol):
    @property
    def tenant_id(self) -> str: ...

    def execute_mutation(
        self,
        execution: AdminConfigExecution,
        *,
        create_record: BonusRecord | None,
        completed_at: datetime,
    ) -> BonusMutationOutcome: ...

    def list_page(
        self,
        *,
        after_bonus_id: str | None,
        limit: int,
    ) -> BonusRecordPage: ...


AdminBonusRepositoryFactory = Callable[[str], AdminBonusRepository]


class AdminBonusesService(Protocol):
    def create_bonus(
        self,
        *,
        principal: AdminConfigPrincipal,
        draft: NewBonus,
        idempotency_key: str,
        now: datetime,
    ) -> BonusMutationOutcome: ...

    def set_bonus_active(
        self,
        *,
        principal: AdminConfigPrincipal,
        bonus_id: str,
        active: bool,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> BonusMutationOutcome: ...

    def list_bonuses(
        self,
        *,
        tenant_id: str,
        after_bonus_id: str | None,
        limit: int,
    ) -> BonusRecordPage: ...


class AdminBonusesServiceError(RuntimeError):
    """Base safe error for bonus catalog administration."""


class AdminBonusesRejected(AdminBonusesServiceError):
    """The caller supplied an invalid record or page boundary."""


class AdminBonusConflict(AdminBonusesServiceError):
    """Idempotency or concurrent state conflicts with this request."""


class AdminBonusMissing(AdminBonusesServiceError):
    """The requested tenant-scoped bonus does not exist."""


class AdminBonusesUnavailable(AdminBonusesServiceError):
    """The tenant-scoped persistence boundary cannot safely respond."""


class AdminBonusesForbidden(AdminBonusesServiceError):
    """The authenticated admin principal is not permitted to mutate catalogs."""


class BonusMutationOutcome(ContractModel):
    """Receipt-backed outcome; non-completed receipts are never success."""

    receipt: AdminConfigReceipt
    bonus: BonusRecord | None = None

    def validate_for(self, execution: AdminConfigExecution) -> None:
        validate_admin_config_receipt(execution, self.receipt)
        target = execution.command.target
        if target.resource_kind != AdminConfigResourceKind.BONUS:
            raise AdminConfigMutationUnavailable("bonus outcome targets another resource")
        if self.bonus is not None and (
            self.bonus.tenant_id != target.tenant_id
            or self.bonus.bonus_id != target.resource_id
        ):
            raise AdminConfigMutationUnavailable("bonus outcome crossed its target scope")
        if self.receipt.status == ReceiptStatus.COMPLETED:
            if (
                self.bonus is None
                or self.bonus.revision != self.receipt.after_revision
                or self.bonus.canonical_fingerprint()
                != self.receipt.result_fingerprint
            ):
                raise AdminConfigMutationUnavailable(
                    "completed bonus receipt lacks its exact result snapshot"
                )
        elif self.bonus is not None and self.bonus.revision != self.receipt.before_revision:
            raise AdminConfigMutationUnavailable(
                "non-completed bonus outcome changed the observed revision"
            )


class BonusMutationLedgerRecord(ContractModel):
    """Exact replay material stored in the shared admin-config receipt ledger."""

    schema_version: Literal["1.0"] = "1.0"
    tenant_id: OpaqueId
    resource_kind: AdminConfigResourceKind = AdminConfigResourceKind.BONUS
    idempotency_key: OpaqueId
    execution_fingerprint: Fingerprint
    execution: AdminConfigExecution
    outcome: BonusMutationOutcome

    def validate_record(self) -> None:
        if (
            self.resource_kind != AdminConfigResourceKind.BONUS
            or self.execution.command.target.resource_kind
            != AdminConfigResourceKind.BONUS
            or self.execution.command.tenant_id != self.tenant_id
            or self.execution.command.idempotency_key != self.idempotency_key
            or self.execution.semantic_fingerprint() != self.execution_fingerprint
        ):
            raise AdminConfigMutationUnavailable(
                "bonus mutation ledger index fields contradict its execution"
            )
        self.outcome.validate_for(self.execution)


class AdminBonusesApplicationService:
    """Manage catalog facts without turning catalog data into eligibility."""

    def __init__(self, *, repository_factory: AdminBonusRepositoryFactory) -> None:
        self._repository_factory = repository_factory

    def create_bonus(
        self,
        *,
        principal: AdminConfigPrincipal,
        draft: NewBonus,
        idempotency_key: str,
        now: datetime,
    ) -> BonusMutationOutcome:
        if not isinstance(draft, NewBonus):
            raise AdminBonusesRejected("create requires a strict NewBonus")
        if not isinstance(principal, AdminConfigPrincipal):
            raise AdminBonusesRejected("create requires an authenticated principal")
        try:
            repository = self._scoped_repository(principal.tenant_id)
            record = BonusRecord(
                tenant_id=principal.tenant_id,
                bonus_id=draft.bonus_id,
                country=draft.country,
                required_roles=draft.required_roles,
                active=draft.active,
                revision=1,
            )
            execution = build_admin_config_execution(
                principal=principal,
                operation=AdminConfigOperation.CREATE,
                target=AdminConfigTargetRef(
                    tenant_id=principal.tenant_id,
                    resource_kind=AdminConfigResourceKind.BONUS,
                    resource_id=record.bonus_id,
                ),
                expected_revision=0,
                desired_state=None,
                payload_fingerprint=record.canonical_fingerprint(),
                idempotency_key=idempotency_key,
                now=now,
            )
            outcome = repository.execute_mutation(
                execution,
                create_record=record,
                completed_at=now,
            )
            outcome.validate_for(execution)
            return outcome
        except AdminConfigMutationForbidden as exc:
            raise AdminBonusesForbidden(str(exc)) from exc
        except AdminConfigMutationRejected as exc:
            raise AdminBonusesRejected(str(exc)) from exc
        except AdminConfigMutationUnavailable as exc:
            raise AdminBonusesUnavailable(str(exc)) from exc
        except (AdminConfigIdempotencyConflict, AdminConfigStorageConflict) as exc:
            raise AdminBonusConflict("bonus mutation conflicts with stored state") from exc
        except AdminBonusesServiceError:
            raise
        except (ValidationError, InvalidLookupKey) as exc:
            raise AdminBonusesRejected("bonus input was rejected") from exc
        except IdentityRepositoryError as exc:
            raise AdminBonusesUnavailable("bonus repository is unavailable") from exc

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
        if type(active) is not bool:
            raise AdminBonusesRejected("active must be a boolean")
        if not isinstance(principal, AdminConfigPrincipal):
            raise AdminBonusesRejected("active switch requires an authenticated principal")
        try:
            target = AdminConfigTargetRef(
                tenant_id=principal.tenant_id,
                resource_kind=AdminConfigResourceKind.BONUS,
                resource_id=bonus_id,
            )
            execution = build_admin_config_execution(
                principal=principal,
                operation=AdminConfigOperation.SET_ACTIVE,
                target=target,
                expected_revision=expected_revision,
                desired_state=active,
                payload_fingerprint=state_payload_fingerprint(
                    operation=AdminConfigOperation.SET_ACTIVE,
                    state=active,
                ),
                idempotency_key=idempotency_key,
                now=now,
            )
            repository = self._scoped_repository(principal.tenant_id)
            outcome = repository.execute_mutation(
                execution,
                create_record=None,
                completed_at=now,
            )
            outcome.validate_for(execution)
            if outcome.receipt.status == ReceiptStatus.COMPLETED and (
                outcome.bonus is None or outcome.bonus.active is not active
            ):
                raise AdminBonusesUnavailable(
                    "completed bonus mutation contradicts the requested state"
                )
            return outcome
        except AdminConfigMutationForbidden as exc:
            raise AdminBonusesForbidden(str(exc)) from exc
        except AdminConfigMutationRejected as exc:
            raise AdminBonusesRejected(str(exc)) from exc
        except AdminConfigMutationUnavailable as exc:
            raise AdminBonusesUnavailable(str(exc)) from exc
        except (AdminConfigIdempotencyConflict, AdminConfigStorageConflict) as exc:
            raise AdminBonusConflict("bonus mutation conflicts with stored state") from exc
        except AdminBonusesServiceError:
            raise
        except InvalidLookupKey as exc:
            raise AdminBonusesRejected("bonus input was rejected") from exc
        except IdentityRepositoryError as exc:
            raise AdminBonusesUnavailable("bonus repository is unavailable") from exc

    def list_bonuses(
        self,
        *,
        tenant_id: str,
        after_bonus_id: str | None,
        limit: int,
    ) -> BonusRecordPage:
        try:
            repository = self._scoped_repository(tenant_id)
            page = repository.list_page(after_bonus_id=after_bonus_id, limit=limit)
            if not isinstance(page, BonusRecordPage) or page.tenant_id != tenant_id:
                raise AdminBonusesUnavailable(
                    "bonus repository returned a contradictory page scope"
                )
            return page
        except AdminBonusesServiceError:
            raise
        except InvalidLookupKey as exc:
            raise AdminBonusesRejected("pagination input was rejected") from exc
        except IdentityRepositoryError as exc:
            raise AdminBonusesUnavailable("bonus repository is unavailable") from exc

    def _scoped_repository(self, tenant_id: str) -> AdminBonusRepository:
        repository = self._repository_factory(tenant_id)
        if repository.tenant_id != tenant_id:
            raise AdminBonusesUnavailable("bonus repository tenant scope does not match")
        return repository
