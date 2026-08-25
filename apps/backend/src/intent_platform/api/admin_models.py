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
    model_validator,
)

from intent_platform.application.admin_bonuses import BonusMutationOutcome, NewBonus
from intent_platform.application.admin_promotions import NewPromotion
from intent_platform.application.admin_users import NewTestUser
from intent_platform.application.run_inspection import (
    ConversationCursorToken,
    ConversationListSpec,
    ConversationSortDirection,
    ConversationSortField,
    LanguageCode,
)
from intent_platform.domain.admin_config_mutations import (
    AdminConfigArtifactRef,
    AdminConfigOperation,
    AdminConfigReceipt,
    AdminConfigTargetRef,
)
from intent_platform.domain.base import Fingerprint, OpaqueId, UtcDateTime
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.storage.admin_catalog_mutation_models import (
    PromotionMutationOutcome,
    UserMutationOutcome,
)
from intent_platform.storage.business_models import (
    BonusRecord,
    BonusRecordPage,
    PromotionPresentation,
    PromotionRecord,
    PromotionRecordPage,
)
from intent_platform.storage.business_models import (
    DisplayText as PromotionDisplayText,
)
from intent_platform.storage.business_models import (
    LanguageCode as PromotionLanguageCode,
)
from intent_platform.storage.identity import (
    CountryCode,
    EmailSearchPrefix,
    NonNegativeAmount,
    NormalizedEmail,
    RoleCode,
    UserProfileReplacement,
    UserRecord,
    UserRecordPage,
    UserSearchResult,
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


class AdminBonusListQuery(BaseModel):
    """Bounded keyset pagination for the authenticated tenant's bonus catalog."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    limit: Annotated[int, Field(ge=1, le=100)] = 50
    after_bonus_id: AdminResourceId | None = None


AdminBonusRoles = Annotated[
    tuple[RoleCode, ...],
    BeforeValidator(_roles_from_json_array),
    Field(max_length=32),
]


class AdminBonusCreateRequest(StrictApiModel):
    bonus_id: AdminResourceId
    country: CountryCode
    required_roles: AdminBonusRoles = ()
    active: bool = True

    @field_validator("required_roles")
    @classmethod
    def validate_unique_required_roles(
        cls,
        value: tuple[str, ...],
    ) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("required_roles must be unique")
        return value

    def to_draft(self) -> NewBonus:
        return NewBonus(
            bonus_id=self.bonus_id,
            country=self.country,
            required_roles=self.required_roles,
            active=self.active,
        )


class AdminBonusActiveRequest(StrictApiModel):
    active: bool
    expected_revision: Annotated[int, Field(ge=1)]


class AdminBonusResponse(StrictApiModel):
    tenant_id: AdminResourceId
    bonus_id: AdminResourceId
    country: CountryCode
    required_roles: tuple[RoleCode, ...]
    active: bool
    revision: Annotated[int, Field(ge=1)]

    @classmethod
    def from_record(cls, record: BonusRecord) -> AdminBonusResponse:
        return cls(
            tenant_id=record.tenant_id,
            bonus_id=record.bonus_id,
            country=record.country,
            required_roles=record.required_roles,
            active=record.active,
            revision=record.revision,
        )


class AdminBonusPageResponse(StrictApiModel):
    tenant_id: AdminResourceId
    items: tuple[AdminBonusResponse, ...]
    next_after_bonus_id: AdminResourceId | None = None

    @classmethod
    def from_page(cls, page: BonusRecordPage) -> AdminBonusPageResponse:
        return cls(
            tenant_id=page.tenant_id,
            items=tuple(AdminBonusResponse.from_record(item) for item in page.items),
            next_after_bonus_id=page.next_after_bonus_id,
        )


class AdminConfigReceiptResponse(StrictApiModel):
    schema_version: str
    receipt_id: AdminResourceId
    tenant_id: AdminResourceId
    command_ref: AdminConfigArtifactRef
    operation: AdminConfigOperation
    target: AdminConfigTargetRef
    idempotency_key: AdminResourceId
    status: ReceiptStatus
    before_revision: Annotated[int, Field(ge=0)]
    after_revision: Annotated[int, Field(ge=0)]
    result_fingerprint: Fingerprint | None = None
    result_code: str
    completed_at: UtcDateTime

    @classmethod
    def from_receipt(cls, receipt: AdminConfigReceipt) -> AdminConfigReceiptResponse:
        return cls.model_validate(receipt.model_dump(mode="python"))


class AdminBonusMutationResponse(StrictApiModel):
    receipt: AdminConfigReceiptResponse
    bonus: AdminBonusResponse | None = None

    @classmethod
    def from_outcome(cls, outcome: BonusMutationOutcome) -> AdminBonusMutationResponse:
        return cls(
            receipt=AdminConfigReceiptResponse.from_receipt(outcome.receipt),
            bonus=(
                AdminBonusResponse.from_record(outcome.bonus) if outcome.bonus is not None else None
            ),
        )


class AdminUserListQuery(BaseModel):
    """Choose either the stable user-id page or one bounded email-prefix search."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    limit: Annotated[int, Field(ge=1, le=100)] = 50
    after_user_id: AdminResourceId | None = None
    email_prefix: EmailSearchPrefix | None = None

    @model_validator(mode="after")
    def validate_listing_mode(self) -> AdminUserListQuery:
        if self.email_prefix is not None:
            if self.after_user_id is not None:
                raise ValueError("email_prefix cannot be combined with after_user_id")
            if self.limit > 25:
                raise ValueError("email-prefix search limit cannot exceed 25")
        return self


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


class AdminUserProfileReplaceRequest(StrictApiModel):
    """Replace only the mutable profile; identity and lifecycle fields are absent."""

    country: CountryCode
    roles: AdminCreateRoles = ()
    turnover: DecimalAmountText = "0"
    total_deposit: DecimalAmountText = "0"
    expected_revision: Annotated[int, Field(ge=1)]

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

    def to_profile(self) -> UserProfileReplacement:
        return UserProfileReplacement(
            country=self.country,
            roles=self.roles,
            turnover=Decimal(self.turnover),
            total_deposit=Decimal(self.total_deposit),
        )


class AdminUserActiveRequest(StrictApiModel):
    active: bool
    expected_revision: Annotated[int, Field(ge=1)]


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


class AdminUserMutationResponse(StrictApiModel):
    receipt: AdminConfigReceiptResponse
    user: AdminUserResponse | None = None

    @classmethod
    def from_outcome(cls, outcome: UserMutationOutcome) -> AdminUserMutationResponse:
        return cls(
            receipt=AdminConfigReceiptResponse.from_receipt(outcome.receipt),
            user=(
                AdminUserResponse.from_record(outcome.user) if outcome.user is not None else None
            ),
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

    @classmethod
    def from_search(cls, result: UserSearchResult) -> AdminUserPageResponse:
        """Expose a bounded search without inventing a user-id pagination cursor."""

        return cls(
            tenant_id=result.tenant_id,
            items=tuple(AdminUserResponse.from_record(item) for item in result.items),
            next_after_user_id=None,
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
    """Bounded filters and keyset order for the authenticated tenant."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    limit: Annotated[int, Field(ge=1, le=100)] = 50
    cursor: ConversationCursorToken | None = None
    email: NormalizedEmail | None = None
    user_id: AdminResourceId | None = None
    conversation_id: AdminResourceId | None = None
    requires_operator: bool | None = None
    preferred_language: LanguageCode | None = None
    sort_by: ConversationSortField = ConversationSortField.UPDATED_AT
    sort_direction: ConversationSortDirection = ConversationSortDirection.DESC

    def to_spec(self) -> ConversationListSpec:
        return ConversationListSpec(
            email=self.email,
            user_id=self.user_id,
            conversation_id=self.conversation_id,
            requires_operator=self.requires_operator,
            preferred_language=self.preferred_language,
            sort_by=self.sort_by,
            sort_direction=self.sort_direction,
        )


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
    expected_revision: Annotated[int, Field(ge=1)]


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


class AdminPromotionMutationResponse(StrictApiModel):
    receipt: AdminConfigReceiptResponse
    promotion: AdminPromotionResponse | None = None

    @classmethod
    def from_outcome(
        cls,
        outcome: PromotionMutationOutcome,
    ) -> AdminPromotionMutationResponse:
        return cls(
            receipt=AdminConfigReceiptResponse.from_receipt(outcome.receipt),
            promotion=(
                AdminPromotionResponse.from_record(outcome.promotion)
                if outcome.promotion is not None
                else None
            ),
        )


class AdminPromotionPageResponse(StrictApiModel):
    tenant_id: AdminResourceId
    items: tuple[AdminPromotionResponse, ...]
    next_after_promotion_id: AdminResourceId | None = None

    @classmethod
    def from_page(cls, page: PromotionRecordPage) -> AdminPromotionPageResponse:
        return cls(
            tenant_id=page.tenant_id,
            items=tuple(AdminPromotionResponse.from_record(item) for item in page.items),
            next_after_promotion_id=page.next_after_promotion_id,
        )
