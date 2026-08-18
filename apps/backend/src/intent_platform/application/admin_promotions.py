from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Protocol

from pydantic import Field, ValidationError

from intent_platform.domain.base import ContractModel, OpaqueId
from intent_platform.storage.business_models import (
    CountryCode,
    PromotionPresentation,
    PromotionRecord,
    PromotionRecordPage,
)
from intent_platform.storage.errors import (
    DuplicatePromotionId,
    IdentityRepositoryError,
    InvalidLookupKey,
    PromotionNotFound,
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

    def create(self, promotion: PromotionRecord) -> PromotionRecord: ...

    def set_enabled(self, *, promotion_id: str, enabled: bool) -> PromotionRecord: ...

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
        tenant_id: str,
        draft: NewPromotion,
    ) -> PromotionRecord: ...

    def set_promotion_enabled(
        self,
        *,
        tenant_id: str,
        promotion_id: str,
        enabled: bool,
    ) -> PromotionRecord: ...

    def list_promotions(
        self,
        *,
        tenant_id: str,
        after_promotion_id: str | None,
        limit: int,
    ) -> PromotionRecordPage: ...


class AdminPromotionsServiceError(RuntimeError):
    """Base error exposed by the local promotion catalog use case."""


class AdminPromotionsRejected(AdminPromotionsServiceError):
    """The caller supplied an invalid promotion, page boundary, or contract."""


class AdminPromotionConflict(AdminPromotionsServiceError):
    """The promotion id already exists in this tenant."""


class AdminPromotionMissing(AdminPromotionsServiceError):
    """The promotion does not exist in this tenant."""


class AdminPromotionsUnavailable(AdminPromotionsServiceError):
    """The tenant-scoped repository cannot safely serve this request."""


class AdminPromotionsApplicationService:
    """Manage the promotion catalog without accepting client-owned tenant scope."""

    def __init__(self, *, repository_factory: AdminPromotionRepositoryFactory) -> None:
        self._repository_factory = repository_factory

    def create_promotion(
        self,
        *,
        tenant_id: str,
        draft: NewPromotion,
    ) -> PromotionRecord:
        if not isinstance(draft, NewPromotion):
            raise AdminPromotionsRejected("create requires a strict NewPromotion")
        try:
            repository = self._scoped_repository(tenant_id)
            record = PromotionRecord(
                tenant_id=tenant_id,
                promotion_id=draft.promotion_id,
                eligible_countries=draft.eligible_countries,
                presentations=draft.presentations,
                enabled=draft.enabled,
                active_from=draft.active_from,
                active_until=draft.active_until,
                revision=1,
            )
            persisted = repository.create(record)
            if not isinstance(persisted, PromotionRecord) or persisted != record:
                raise AdminPromotionsUnavailable(
                    "promotion repository returned a contradictory create result"
                )
            return persisted
        except DuplicatePromotionId as exc:
            raise AdminPromotionConflict("promotion id already exists") from exc
        except AdminPromotionsServiceError:
            raise
        except ValidationError as exc:
            # A rejected promotion is a caller mistake: every field on the draft
            # is client-supplied, so this is never a server-owned contract break.
            raise AdminPromotionsRejected("promotion input was rejected") from exc
        except InvalidLookupKey as exc:
            raise AdminPromotionsRejected("promotion input was rejected") from exc
        except IdentityRepositoryError as exc:
            raise AdminPromotionsUnavailable("promotion repository is unavailable") from exc
        except Exception as exc:
            if _is_provider_failure(exc):
                raise AdminPromotionsUnavailable(
                    "promotion repository is unavailable"
                ) from exc
            raise

    def set_promotion_enabled(
        self,
        *,
        tenant_id: str,
        promotion_id: str,
        enabled: bool,
    ) -> PromotionRecord:
        if type(enabled) is not bool:
            raise AdminPromotionsRejected("enabled must be a boolean")
        try:
            repository = self._scoped_repository(tenant_id)
            record = repository.set_enabled(promotion_id=promotion_id, enabled=enabled)
            if not isinstance(record, PromotionRecord) or record.tenant_id != tenant_id:
                raise AdminPromotionsUnavailable(
                    "promotion repository returned a contradictory record scope"
                )
            return record
        except PromotionNotFound as exc:
            raise AdminPromotionMissing("promotion does not exist") from exc
        except AdminPromotionsServiceError:
            raise
        except InvalidLookupKey as exc:
            raise AdminPromotionsRejected("promotion input was rejected") from exc
        except IdentityRepositoryError as exc:
            raise AdminPromotionsUnavailable("promotion repository is unavailable") from exc
        except Exception as exc:
            if _is_provider_failure(exc):
                raise AdminPromotionsUnavailable(
                    "promotion repository is unavailable"
                ) from exc
            raise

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
        except Exception as exc:
            if _is_provider_failure(exc):
                raise AdminPromotionsUnavailable(
                    "promotion repository is unavailable"
                ) from exc
            raise

    def _scoped_repository(self, tenant_id: str) -> AdminPromotionRepository:
        repository = self._repository_factory(tenant_id)
        if repository.tenant_id != tenant_id:
            raise AdminPromotionsUnavailable(
                "promotion repository tenant scope does not match"
            )
        return repository


def _is_provider_failure(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    try:
        from pymongo.errors import PyMongoError
    except (ImportError, ModuleNotFoundError):
        return False
    return isinstance(exc, PyMongoError)
