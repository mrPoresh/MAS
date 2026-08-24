from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Annotated, Protocol

from pydantic import Field, ValidationError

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
    admin_promotion_create_payload_fingerprint,
    state_payload_fingerprint,
)
from intent_platform.domain.base import ContractModel, OpaqueId
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.storage.admin_catalog_mutation_models import (
    AdminCatalogMutationContractError,
    PromotionMutationOutcome,
)
from intent_platform.storage.business_models import (
    CountryCode,
    PromotionPresentation,
    PromotionRecord,
    PromotionRecordPage,
)
from intent_platform.storage.errors import (
    AdminConfigIdempotencyConflict,
    IdentityRepositoryError,
    InvalidLookupKey,
)
from intent_platform.storage.errors import (
    AdminConfigMutationConflict as AdminConfigStorageConflict,
)


class NewPromotion(ContractModel):
    """Provider-neutral promotion attributes accepted from the local admin boundary."""

    promotion_id: OpaqueId
    eligible_countries: Annotated[tuple[CountryCode, ...], Field(min_length=1, max_length=64)]
    presentations: Annotated[
        tuple[PromotionPresentation, ...],
        Field(min_length=1, max_length=8),
    ]
    enabled: bool = True
    active_from: datetime
    active_until: datetime | None = None


class AdminPromotionRepository(Protocol):
    @property
    def tenant_id(self) -> str: ...

    def execute_mutation(
        self,
        execution: AdminConfigExecution,
        *,
        create_record: PromotionRecord | None,
        completed_at: datetime,
    ) -> PromotionMutationOutcome: ...

    def list_page(
        self,
        *,
        after_promotion_id: str | None,
        limit: int,
    ) -> PromotionRecordPage: ...


AdminPromotionRepositoryFactory = Callable[[str], AdminPromotionRepository]


class AdminPromotionsService(Protocol):
    def create_promotion(
        self,
        *,
        principal: AdminConfigPrincipal,
        draft: NewPromotion,
        idempotency_key: str,
        now: datetime,
    ) -> PromotionMutationOutcome: ...

    def set_promotion_enabled(
        self,
        *,
        principal: AdminConfigPrincipal,
        promotion_id: str,
        enabled: bool,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> PromotionMutationOutcome: ...

    def list_promotions(
        self,
        *,
        tenant_id: str,
        after_promotion_id: str | None,
        limit: int,
    ) -> PromotionRecordPage: ...


class AdminPromotionsServiceError(RuntimeError):
    """Base safe error for the local promotion catalog use case."""


class AdminPromotionsRejected(AdminPromotionsServiceError):
    """The caller supplied an invalid promotion, page boundary, or contract."""


class AdminPromotionConflict(AdminPromotionsServiceError):
    """Idempotency or concurrent state conflicts with this request."""


class AdminPromotionMissing(AdminPromotionsServiceError):
    """The requested tenant-scoped promotion does not exist."""


class AdminPromotionsUnavailable(AdminPromotionsServiceError):
    """The tenant-scoped persistence boundary cannot safely respond."""


class AdminPromotionsForbidden(AdminPromotionsServiceError):
    """The authenticated admin principal is not permitted to mutate promotions."""


class AdminPromotionsApplicationService:
    """Manage promotions only through owner-authorized receipt-backed commands."""

    def __init__(self, *, repository_factory: AdminPromotionRepositoryFactory) -> None:
        self._repository_factory = repository_factory

    def create_promotion(
        self,
        *,
        principal: AdminConfigPrincipal,
        draft: NewPromotion,
        idempotency_key: str,
        now: datetime,
    ) -> PromotionMutationOutcome:
        if not isinstance(draft, NewPromotion):
            raise AdminPromotionsRejected("create requires a strict NewPromotion")
        if not isinstance(principal, AdminConfigPrincipal):
            raise AdminPromotionsRejected("create requires an authenticated principal")
        try:
            record = PromotionRecord(
                tenant_id=principal.tenant_id,
                promotion_id=draft.promotion_id,
                eligible_countries=draft.eligible_countries,
                presentations=draft.presentations,
                enabled=draft.enabled,
                active_from=_persisted_instant(draft.active_from),
                active_until=(
                    _persisted_instant(draft.active_until)
                    if draft.active_until is not None
                    else None
                ),
                revision=1,
            )
            execution = build_admin_config_execution(
                principal=principal,
                operation=AdminConfigOperation.CREATE,
                target=AdminConfigTargetRef(
                    tenant_id=principal.tenant_id,
                    resource_kind=AdminConfigResourceKind.PROMOTION,
                    resource_id=record.promotion_id,
                ),
                expected_revision=0,
                desired_state=None,
                payload_fingerprint=admin_promotion_create_payload_fingerprint(record),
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
                self._validate_completed_create(outcome.promotion, draft=draft)
            return outcome
        except AdminConfigMutationForbidden as exc:
            raise AdminPromotionsForbidden(str(exc)) from exc
        except AdminConfigMutationRejected as exc:
            raise AdminPromotionsRejected(str(exc)) from exc
        except AdminConfigMutationUnavailable as exc:
            raise AdminPromotionsUnavailable(str(exc)) from exc
        except AdminCatalogMutationContractError as exc:
            raise AdminPromotionsUnavailable(str(exc)) from exc
        except (AdminConfigIdempotencyConflict, AdminConfigStorageConflict) as exc:
            raise AdminPromotionConflict("promotion mutation conflicts with stored state") from exc
        except AdminPromotionsServiceError:
            raise
        except (ValidationError, InvalidLookupKey) as exc:
            raise AdminPromotionsRejected("promotion input was rejected") from exc
        except IdentityRepositoryError as exc:
            raise AdminPromotionsUnavailable("promotion repository is unavailable") from exc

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
        if type(enabled) is not bool:
            raise AdminPromotionsRejected("enabled must be a boolean")
        if not isinstance(principal, AdminConfigPrincipal):
            raise AdminPromotionsRejected("enable switch requires an authenticated principal")
        try:
            execution = build_admin_config_execution(
                principal=principal,
                operation=AdminConfigOperation.SET_ENABLED,
                target=AdminConfigTargetRef(
                    tenant_id=principal.tenant_id,
                    resource_kind=AdminConfigResourceKind.PROMOTION,
                    resource_id=promotion_id,
                ),
                expected_revision=expected_revision,
                desired_state=enabled,
                payload_fingerprint=state_payload_fingerprint(
                    operation=AdminConfigOperation.SET_ENABLED,
                    state=enabled,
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
                outcome.promotion is None or outcome.promotion.enabled is not enabled
            ):
                raise AdminPromotionsUnavailable(
                    "completed promotion mutation contradicts the requested state"
                )
            return outcome
        except AdminConfigMutationForbidden as exc:
            raise AdminPromotionsForbidden(str(exc)) from exc
        except AdminConfigMutationRejected as exc:
            raise AdminPromotionsRejected(str(exc)) from exc
        except AdminConfigMutationUnavailable as exc:
            raise AdminPromotionsUnavailable(str(exc)) from exc
        except AdminCatalogMutationContractError as exc:
            raise AdminPromotionsUnavailable(str(exc)) from exc
        except (AdminConfigIdempotencyConflict, AdminConfigStorageConflict) as exc:
            raise AdminPromotionConflict("promotion mutation conflicts with stored state") from exc
        except AdminPromotionsServiceError:
            raise
        except InvalidLookupKey as exc:
            raise AdminPromotionsRejected("promotion input was rejected") from exc
        except IdentityRepositoryError as exc:
            raise AdminPromotionsUnavailable("promotion repository is unavailable") from exc

    def list_promotions(
        self,
        *,
        tenant_id: str,
        after_promotion_id: str | None,
        limit: int,
    ) -> PromotionRecordPage:
        try:
            repository = self._scoped_repository(tenant_id)
            page = repository.list_page(
                after_promotion_id=after_promotion_id,
                limit=limit,
            )
            if not isinstance(page, PromotionRecordPage) or page.tenant_id != tenant_id:
                raise AdminPromotionsUnavailable(
                    "promotion repository returned a contradictory page scope"
                )
            return page
        except AdminPromotionsServiceError:
            raise
        except InvalidLookupKey as exc:
            raise AdminPromotionsRejected("pagination input was rejected") from exc
        except IdentityRepositoryError as exc:
            raise AdminPromotionsUnavailable("promotion repository is unavailable") from exc

    def _scoped_repository(self, tenant_id: str) -> AdminPromotionRepository:
        repository = self._repository_factory(tenant_id)
        if repository.tenant_id != tenant_id:
            raise AdminPromotionsUnavailable("promotion repository tenant scope does not match")
        return repository

    @staticmethod
    def _validate_completed_create(
        record: PromotionRecord | None,
        *,
        draft: NewPromotion,
    ) -> None:
        if record is None or (
            record.promotion_id != draft.promotion_id
            or record.eligible_countries != draft.eligible_countries
            or record.presentations != draft.presentations
            or record.enabled is not draft.enabled
            or record.active_from != _persisted_instant(draft.active_from)
            or record.active_until
            != (_persisted_instant(draft.active_until) if draft.active_until is not None else None)
        ):
            raise AdminPromotionsUnavailable(
                "completed promotion mutation contradicts the requested payload"
            )
def _persisted_instant(value: datetime) -> datetime:
    """Canonicalize mutable catalog instants to MongoDB millisecond precision."""

    remainder = value.microsecond % 1_000
    if remainder == 0:
        return value
    return value + timedelta(microseconds=1_000 - remainder)
