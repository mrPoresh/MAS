from __future__ import annotations

import re
import unicodedata
from decimal import Decimal
from typing import Annotated, Protocol, runtime_checkable

from pydantic import BeforeValidator, Field, StringConstraints, model_validator

from intent_platform.domain.base import ContractModel, OpaqueId, UtcDateTime
from intent_platform.domain.context import InboundEnvelope

from .errors import TrustedLookupEmailMissing
from .tenant import assert_tenant_scope

_LOCAL_PART = re.compile(r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+$")
_DOMAIN_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_EMAIL_PREFIX = re.compile(r"^[a-z0-9!#$%&'*+/=?^_`{|}~.@-]{1,128}$")


def normalize_email(value: object) -> str:
    """Normalize a trusted exact-match key without provider-specific rewrites."""

    if not isinstance(value, str):
        raise ValueError("email must be a string")
    candidate = unicodedata.normalize("NFKC", value.strip())
    if candidate.count("@") != 1:
        raise ValueError("email must contain exactly one @")
    local, domain = candidate.rsplit("@", 1)
    if not local or len(local) > 64 or not _LOCAL_PART.fullmatch(local):
        raise ValueError("email local part has invalid shape")
    if local.startswith(".") or local.endswith(".") or ".." in local:
        raise ValueError("email local part has invalid dot placement")
    try:
        ascii_domain = domain.encode("idna").decode("ascii").casefold()
    except UnicodeError as exc:
        raise ValueError("email domain is invalid") from exc
    labels = ascii_domain.split(".")
    if (
        not ascii_domain
        or len(ascii_domain) > 255
        or any(not _DOMAIN_LABEL.fullmatch(label) for label in labels)
    ):
        raise ValueError("email domain has invalid shape")
    normalized = f"{local.casefold()}@{ascii_domain}"
    if len(normalized) > 320:
        raise ValueError("email is too long")
    return normalized


def _normalize_country(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("country must be a string")
    return value.strip().upper()


def normalize_email_prefix(value: object) -> str:
    """Normalize a bounded indexed email prefix without accepting Mongo syntax."""

    if not isinstance(value, str):
        raise ValueError("email prefix must be a string")
    candidate = unicodedata.normalize("NFKC", value.strip()).casefold()
    if _EMAIL_PREFIX.fullmatch(candidate) is None:
        raise ValueError("email prefix has invalid shape")
    return candidate


NormalizedEmail = Annotated[
    str,
    BeforeValidator(normalize_email),
    StringConstraints(min_length=3, max_length=320),
]
CountryCode = Annotated[
    str,
    BeforeValidator(_normalize_country),
    StringConstraints(pattern=r"^[A-Z]{2}$"),
]
RoleCode = Annotated[
    str,
    StringConstraints(strip_whitespace=True, pattern=r"^[a-z][a-z0-9_.-]{1,63}$"),
]
NonNegativeAmount = Annotated[
    Decimal,
    Field(ge=Decimal("0"), max_digits=24, decimal_places=8),
]
EmailSearchPrefix = Annotated[
    str,
    BeforeValidator(normalize_email_prefix),
    StringConstraints(min_length=1, max_length=128),
]


class UserRecord(ContractModel):
    """Tenant identity snapshot; payout/document histories live in dedicated collections."""

    tenant_id: OpaqueId
    user_id: OpaqueId
    email: NormalizedEmail
    country: CountryCode
    roles: tuple[RoleCode, ...] = ()
    turnover: NonNegativeAmount = Decimal("0")
    total_deposit: NonNegativeAmount = Decimal("0")
    is_active: bool = True
    revision: Annotated[int, Field(ge=1)] = 1
    created_at: UtcDateTime
    updated_at: UtcDateTime

    @model_validator(mode="after")
    def validate_user_snapshot(self) -> UserRecord:
        if len(self.roles) != len(set(self.roles)):
            raise ValueError("user roles must be unique")
        if self.updated_at < self.created_at:
            raise ValueError("updated_at cannot precede created_at")
        return self


class UserProfileReplacement(ContractModel):
    """The complete mutable profile; identity, active state, and clocks are immutable here."""

    country: CountryCode
    roles: Annotated[tuple[RoleCode, ...], Field(max_length=32)] = ()
    turnover: NonNegativeAmount = Decimal("0")
    total_deposit: NonNegativeAmount = Decimal("0")

    @model_validator(mode="after")
    def validate_profile(self) -> UserProfileReplacement:
        if len(self.roles) != len(set(self.roles)):
            raise ValueError("user profile roles must be unique")
        return self


class UserSearchResult(ContractModel):
    """One bounded, tenant-scoped email-prefix result in deterministic order."""

    tenant_id: OpaqueId
    email_prefix: EmailSearchPrefix
    items: Annotated[tuple[UserRecord, ...], Field(max_length=25)]

    @model_validator(mode="after")
    def validate_result(self) -> UserSearchResult:
        if any(item.tenant_id != self.tenant_id for item in self.items):
            raise ValueError("user search contains a cross-tenant record")
        keys = tuple((item.email, item.user_id) for item in self.items)
        if len(keys) != len(set(keys)):
            raise ValueError("user search contains duplicate users")
        if keys != tuple(sorted(keys)):
            raise ValueError("user search must be ordered by email and user_id")
        if any(not item.email.startswith(self.email_prefix) for item in self.items):
            raise ValueError("user search contains an email outside its prefix")
        return self


class UserRecordPage(ContractModel):
    """One stable, tenant-scoped keyset page of users for administration."""

    tenant_id: OpaqueId
    items: tuple[UserRecord, ...]
    next_after_user_id: OpaqueId | None = None

    @model_validator(mode="after")
    def validate_page_scope_and_order(self) -> UserRecordPage:
        user_ids = tuple(item.user_id for item in self.items)
        if any(item.tenant_id != self.tenant_id for item in self.items):
            raise ValueError("user page contains a cross-tenant record")
        if len(user_ids) != len(set(user_ids)):
            raise ValueError("user page contains duplicate user ids")
        if user_ids != tuple(sorted(user_ids)):
            raise ValueError("user page must be ordered by user_id")
        if self.next_after_user_id is not None and (
            not self.items or self.next_after_user_id != self.items[-1].user_id
        ):
            raise ValueError("next cursor must identify the last returned user")
        return self


@runtime_checkable
class UserIdentityRepository(Protocol):
    """Provider-neutral active-user lookup boundary."""

    @property
    def tenant_id(self) -> str: ...

    def get_active_by_id(self, user_id: str) -> UserRecord: ...

    def get_active_by_email(self, email: str) -> UserRecord: ...

    def list_page(
        self,
        *,
        after_user_id: str | None,
        limit: int,
    ) -> UserRecordPage: ...


class TrustedEmailIdentityResolver:
    """Resolve identity exclusively from trusted envelope metadata."""

    def __init__(self, repository: UserIdentityRepository) -> None:
        self._repository = repository

    def resolve(self, envelope: InboundEnvelope) -> UserRecord:
        assert_tenant_scope(self._repository.tenant_id, envelope.tenant_id)
        trusted_email = envelope.trusted_lookup_email
        if trusted_email is None:
            raise TrustedLookupEmailMissing(envelope.tenant_id, envelope.source_event_id)
        return self._repository.get_active_by_email(trusted_email)


def user_document_payload(user: UserRecord) -> dict[str, object]:
    """Return provider-neutral values before a storage adapter encodes them."""

    payload = user.model_dump(mode="python")
    payload["email_normalized"] = payload.pop("email")
    return payload


def user_from_document(payload: dict[str, object]) -> UserRecord:
    """Decode a strict record after the adapter has normalized provider values."""

    values = dict(payload)
    values.pop("_id", None)
    persisted_email = values.pop("email_normalized", None)
    if not isinstance(persisted_email, str):
        raise ValueError("email_normalized must be a string")
    if normalize_email(persisted_email) != persisted_email:
        raise ValueError("email_normalized must already be canonical")
    if "email" in values and normalize_email(values["email"]) != persisted_email:
        raise ValueError("email and email_normalized disagree")
    values["email"] = persisted_email
    roles = values.get("roles")
    if isinstance(roles, list):
        values["roles"] = tuple(roles)
    return UserRecord.model_validate(values)
