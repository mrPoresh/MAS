from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    field_validator,
)

from intent_platform.application.admin_promotions import NewPromotion
from intent_platform.application.admin_users import NewTestUser
from intent_platform.domain.base import OpaqueId, UtcDateTime
from intent_platform.storage.business_models import (
    DisplayText as PromotionDisplayText,
)
from intent_platform.storage.business_models import (
    LanguageCode as PromotionLanguageCode,
)
from intent_platform.storage.business_models import (
    PromotionPresentation,
    PromotionRecord,
    PromotionRecordPage,
)
from intent_platform.storage.identity import (
    CountryCode,
    NonNegativeAmount,
    NormalizedEmail,
    RoleCode,
    UserRecord,
    UserRecordPage,
)

from .models import StrictApiModel

AdminResourceId = OpaqueId
DecimalAmountText = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=33,
        pattern=r"^(?:0|[1-9][0-9]{0,23})(?:\.[0-9]{1,8})?$",
    ),
]
_AMOUNT_ADAPTER = TypeAdapter(NonNegativeAmount)


def _roles_from_json_array(value: object) -> object:
    if isinstance(value, list):
        return tuple(value)
    return value


AdminCreateRoles = Annotated[
    tuple[RoleCode, ...],
    BeforeValidator(_roles_from_json_array),
    Field(max_length=32),
]


class AdminUserListQuery(BaseModel):
    """HTTP query values are text, but unknown and out-of-range values fail closed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    limit: Annotated[int, Field(ge=1, le=100)] = 50
    after_user_id: AdminResourceId | None = None


class AdminUserCreateRequest(StrictApiModel):
    email: NormalizedEmail
    country: CountryCode
    roles: AdminCreateRoles = ()
    turnover: DecimalAmountText = "0"
    total_deposit: DecimalAmountText = "0"
    is_active: bool = True

    @field_validator("roles")
    @classmethod
    def validate_unique_roles(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("roles must be unique")
        return value

    @field_validator("turnover", "total_deposit")
    @classmethod
    def validate_decimal_contract(cls, value: str) -> str:
        amount = _AMOUNT_ADAPTER.validate_python(Decimal(value), strict=True)
        return format(amount, "f")

    def to_draft(self) -> NewTestUser:
        return NewTestUser(
            email=self.email,
            country=self.country,
            roles=self.roles,
            turnover=Decimal(self.turnover),
            total_deposit=Decimal(self.total_deposit),
            is_active=self.is_active,
        )


class AdminUserResponse(StrictApiModel):
    tenant_id: AdminResourceId
    user_id: AdminResourceId
    email: NormalizedEmail
    country: CountryCode
    roles: tuple[RoleCode, ...]
    turnover: DecimalAmountText
    total_deposit: DecimalAmountText
    is_active: bool
    revision: Annotated[int, Field(ge=1)]
    created_at: UtcDateTime
    updated_at: UtcDateTime

    @classmethod
    def from_record(cls, record: UserRecord) -> AdminUserResponse:
        return cls(
            tenant_id=record.tenant_id,
            user_id=record.user_id,
            email=record.email,
            country=record.country,
            roles=record.roles,
            turnover=format(record.turnover, "f"),
            total_deposit=format(record.total_deposit, "f"),
            is_active=record.is_active,
            revision=record.revision,
            created_at=record.created_at,
            updated_at=record.updated_at,
        )


class AdminUserPageResponse(StrictApiModel):
    tenant_id: AdminResourceId
    items: tuple[AdminUserResponse, ...]
    next_after_user_id: AdminResourceId | None = None

    @classmethod
    def from_page(cls, page: UserRecordPage) -> AdminUserPageResponse:
        return cls(
            tenant_id=page.tenant_id,
            items=tuple(AdminUserResponse.from_record(item) for item in page.items),
            next_after_user_id=page.next_after_user_id,
        )


IsoDateTimeText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=20, max_length=40),
]
_UTC_DATETIME_ADAPTER = TypeAdapter(UtcDateTime)


def _parse_utc_instant(value: str) -> datetime:
    """Accept text at the HTTP boundary, but only an offset-aware instant."""

    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("must be an ISO-8601 datetime") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("must carry an explicit UTC offset")
    return _UTC_DATETIME_ADAPTER.validate_python(parsed, strict=True)


def _sequence_from_json_array(value: object) -> object:
    if isinstance(value, list):
        return tuple(value)
    return value


AdminCountries = Annotated[
    tuple[CountryCode, ...],
    BeforeValidator(_sequence_from_json_array),
    Field(min_length=1, max_length=64),
]


class AdminPromotionListQuery(BaseModel):
    """HTTP query values are text, but unknown and out-of-range values fail closed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    limit: Annotated[int, Field(ge=1, le=100)] = 50
    after_promotion_id: AdminResourceId | None = None


class AdminConversationListQuery(BaseModel):
    """HTTP query values are text, but unknown and out-of-range values fail closed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    limit: Annotated[int, Field(ge=1, le=100)] = 50
    after_conversation_id: AdminResourceId | None = None


class AdminPromotionPresentation(StrictApiModel):
    language: PromotionLanguageCode
    name: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=160),
    ]
    description: PromotionDisplayText


AdminPresentations = Annotated[
    tuple[AdminPromotionPresentation, ...],
    BeforeValidator(_sequence_from_json_array),
    Field(min_length=1, max_length=8),
]


class AdminPromotionCreateRequest(StrictApiModel):
    promotion_id: AdminResourceId
    eligible_countries: AdminCountries
    presentations: AdminPresentations
    enabled: bool = True
    active_from: IsoDateTimeText
    active_until: IsoDateTimeText | None = None

    @field_validator("active_from", "active_until")
    @classmethod
    def validate_offset_aware_instant(cls, value: str | None) -> str | None:
        if value is None:
            return None
        _parse_utc_instant(value)
        return value

    @field_validator("eligible_countries")
    @classmethod
    def validate_unique_countries(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("eligible_countries must be unique")
        return value

    @field_validator("presentations")
    @classmethod
    def validate_unique_languages(
        cls,
        value: tuple[AdminPromotionPresentation, ...],
    ) -> tuple[AdminPromotionPresentation, ...]:
        languages = tuple(item.language for item in value)
        if len(languages) != len(set(languages)):
            raise ValueError("presentations must not repeat a language")
        return value

    def to_draft(self) -> NewPromotion:
        return NewPromotion(
            promotion_id=self.promotion_id,
            eligible_countries=self.eligible_countries,
            presentations=tuple(
                PromotionPresentation(
                    language=item.language,
                    name=item.name,
                    description=item.description,
                )
                for item in self.presentations
            ),
            enabled=self.enabled,
            active_from=_parse_utc_instant(self.active_from),
            active_until=(
                None if self.active_until is None else _parse_utc_instant(self.active_until)
            ),
        )


class AdminPromotionEnabledRequest(StrictApiModel):
    enabled: bool


class AdminPromotionResponse(StrictApiModel):
    tenant_id: AdminResourceId
    promotion_id: AdminResourceId
    eligible_countries: tuple[CountryCode, ...]
    presentations: tuple[AdminPromotionPresentation, ...]
    enabled: bool
    active_from: UtcDateTime
    active_until: UtcDateTime | None = None
    revision: Annotated[int, Field(ge=1)]

    @classmethod
    def from_record(cls, record: PromotionRecord) -> AdminPromotionResponse:
        return cls(
            tenant_id=record.tenant_id,
            promotion_id=record.promotion_id,
            eligible_countries=record.eligible_countries,
            presentations=tuple(
                AdminPromotionPresentation(
                    language=item.language,
                    name=item.name,
                    description=item.description,
                )
                for item in record.presentations
            ),
            enabled=record.enabled,
            active_from=record.active_from,
            active_until=record.active_until,
            revision=record.revision,
        )


class AdminPromotionPageResponse(StrictApiModel):
    tenant_id: AdminResourceId
    items: tuple[AdminPromotionResponse, ...]
    next_after_promotion_id: AdminResourceId | None = None

    @classmethod
    def from_page(cls, page: PromotionRecordPage) -> AdminPromotionPageResponse:
        return cls(
            tenant_id=page.tenant_id,
            items=tuple(
                AdminPromotionResponse.from_record(item) for item in page.items
            ),
            next_after_promotion_id=page.next_after_promotion_id,
        )
