from __future__ import annotations

import re
from collections.abc import Mapping
from types import MappingProxyType

from pydantic import model_validator

from intent_platform.domain.base import ContractModel
from intent_platform.storage.business_models import (
    DocumentStatusCategory,
    PayoutStatusCategory,
    RawStatus,
    SafeStatusReason,
)


class PayoutStatusMapping(ContractModel):
    raw_status: RawStatus
    normalized_category: PayoutStatusCategory
    safe_reason: SafeStatusReason | None = None

    @model_validator(mode="after")
    def validate_mapping(self) -> PayoutStatusMapping:
        if self.normalized_category != payout_category_for_raw(self.raw_status):
            raise ValueError("payout mapping category contradicts raw_status")
        if not is_allowlisted_payout_reason(self.normalized_category, self.safe_reason):
            raise ValueError("payout mapping safe reason is not allowlisted for category")
        return self


class DocumentStatusMapping(ContractModel):
    raw_status: RawStatus
    normalized_category: DocumentStatusCategory
    safe_reason: SafeStatusReason | None = None

    @model_validator(mode="after")
    def validate_mapping(self) -> DocumentStatusMapping:
        if self.normalized_category != document_category_for_raw(self.raw_status):
            raise ValueError("document mapping category contradicts raw_status")
        if not is_allowlisted_document_reason(
            self.normalized_category,
            self.safe_reason,
        ):
            raise ValueError("document mapping safe reason is not allowlisted for category")
        return self


_PAYOUT_STATUS_ALIASES: Mapping[str, PayoutStatusCategory] = MappingProxyType(
    {
        "created": PayoutStatusCategory.PENDING,
        "pending": PayoutStatusCategory.PENDING,
        "pending_review": PayoutStatusCategory.PENDING,
        "queued": PayoutStatusCategory.PENDING,
        "in_progress": PayoutStatusCategory.PROCESSING,
        "processing": PayoutStatusCategory.PROCESSING,
        "sent": PayoutStatusCategory.PROCESSING,
        "completed": PayoutStatusCategory.COMPLETED,
        "paid": PayoutStatusCategory.COMPLETED,
        "succeeded": PayoutStatusCategory.COMPLETED,
        "canceled": PayoutStatusCategory.CANCELLED,
        "cancelled": PayoutStatusCategory.CANCELLED,
        "declined": PayoutStatusCategory.CANCELLED,
        "error": PayoutStatusCategory.FAILED,
        "failed": PayoutStatusCategory.FAILED,
    }
)

_DOCUMENT_STATUS_ALIASES: Mapping[str, DocumentStatusCategory] = MappingProxyType(
    {
        "created": DocumentStatusCategory.PENDING,
        "pending": DocumentStatusCategory.PENDING,
        "submitted": DocumentStatusCategory.PENDING,
        "in_review": DocumentStatusCategory.REVIEWING,
        "review": DocumentStatusCategory.REVIEWING,
        "reviewing": DocumentStatusCategory.REVIEWING,
        "accepted": DocumentStatusCategory.ACCEPTED,
        "approved": DocumentStatusCategory.ACCEPTED,
        "verified": DocumentStatusCategory.ACCEPTED,
        "declined": DocumentStatusCategory.REJECTED,
        "rejected": DocumentStatusCategory.REJECTED,
        "expired": DocumentStatusCategory.EXPIRED,
    }
)

_PAYOUT_CANCELLED_BY_CUSTOMER = SafeStatusReason(
    code="payout.cancelled_by_customer",
    message="The payout was cancelled at your request.",
)
_PAYOUT_PAYMENT_METHOD_UNAVAILABLE = SafeStatusReason(
    code="payout.payment_method_unavailable",
    message="The selected payout method is currently unavailable.",
)
_PAYOUT_VERIFICATION_REQUIRED = SafeStatusReason(
    code="payout.verification_required",
    message="Additional account verification is required before payout.",
)
_PAYOUT_REASON_ALIASES: Mapping[
    PayoutStatusCategory, Mapping[str, SafeStatusReason]
] = MappingProxyType(
    {
        PayoutStatusCategory.CANCELLED: MappingProxyType(
            {
                "customer_cancelled": _PAYOUT_CANCELLED_BY_CUSTOMER,
                "payment_method_unavailable": _PAYOUT_PAYMENT_METHOD_UNAVAILABLE,
                "verification_required": _PAYOUT_VERIFICATION_REQUIRED,
            }
        ),
        PayoutStatusCategory.FAILED: MappingProxyType(
            {
                "payment_method_unavailable": _PAYOUT_PAYMENT_METHOD_UNAVAILABLE,
                "verification_required": _PAYOUT_VERIFICATION_REQUIRED,
            }
        ),
    }
)

_DOCUMENT_IMAGE_UNREADABLE = SafeStatusReason(
    code="document.image_unreadable",
    message="The document image is not clear enough to verify.",
)
_DOCUMENT_EXPIRED = SafeStatusReason(
    code="document.expired",
    message="The submitted document has expired.",
)
_DOCUMENT_NAME_MISMATCH = SafeStatusReason(
    code="document.name_mismatch",
    message="The name on the document does not match the account.",
)
_DOCUMENT_UNSUPPORTED_TYPE = SafeStatusReason(
    code="document.unsupported_type",
    message="This document type cannot be used for verification.",
)
_DOCUMENT_REASON_ALIASES: Mapping[
    DocumentStatusCategory, Mapping[str, SafeStatusReason]
] = MappingProxyType(
    {
        DocumentStatusCategory.REJECTED: MappingProxyType(
            {
                "blurry_image": _DOCUMENT_IMAGE_UNREADABLE,
                "document_expired": _DOCUMENT_EXPIRED,
                "expired_document": _DOCUMENT_EXPIRED,
                "name_mismatch": _DOCUMENT_NAME_MISMATCH,
                "unsupported_document_type": _DOCUMENT_UNSUPPORTED_TYPE,
            }
        ),
        DocumentStatusCategory.EXPIRED: MappingProxyType(
            {
                "document_expired": _DOCUMENT_EXPIRED,
                "expired_document": _DOCUMENT_EXPIRED,
            }
        ),
    }
)

_PAYOUT_GENERIC_REASONS: Mapping[PayoutStatusCategory, SafeStatusReason] = MappingProxyType(
    {
        PayoutStatusCategory.CANCELLED: SafeStatusReason(
            code="payout.cancelled",
            message="The payout was cancelled. Contact support if you need more information.",
        ),
        PayoutStatusCategory.FAILED: SafeStatusReason(
            code="payout.failed",
            message="The payout could not be completed. Contact support for assistance.",
        ),
        PayoutStatusCategory.UNKNOWN: SafeStatusReason(
            code="payout.status_unavailable",
            message="The current payout status is unavailable. Contact support for assistance.",
        ),
    }
)

_DOCUMENT_GENERIC_REASONS: Mapping[
    DocumentStatusCategory, SafeStatusReason
] = MappingProxyType(
    {
        DocumentStatusCategory.REJECTED: SafeStatusReason(
            code="document.rejected",
            message="The document could not be accepted. Contact support for more information.",
        ),
        DocumentStatusCategory.EXPIRED: SafeStatusReason(
            code="document.expired",
            message="The submitted document has expired.",
        ),
        DocumentStatusCategory.UNKNOWN: SafeStatusReason(
            code="document.status_unavailable",
            message="The current document status is unavailable. Contact support for assistance.",
        ),
    }
)

def is_allowlisted_payout_reason(
    category: PayoutStatusCategory,
    safe_reason: SafeStatusReason | None,
) -> bool:
    """Return whether an exact curated payout reason is valid for the category."""

    generic_reason = _PAYOUT_GENERIC_REASONS.get(category)
    if generic_reason is None:
        return safe_reason is None
    if safe_reason is None:
        return False
    if category == PayoutStatusCategory.UNKNOWN:
        return safe_reason == generic_reason
    category_aliases = _PAYOUT_REASON_ALIASES.get(category)
    return safe_reason == generic_reason or (
        category_aliases is not None and safe_reason in category_aliases.values()
    )


def is_allowlisted_document_reason(
    category: DocumentStatusCategory,
    safe_reason: SafeStatusReason | None,
) -> bool:
    """Return whether an exact curated document reason is valid for the category."""

    generic_reason = _DOCUMENT_GENERIC_REASONS.get(category)
    if generic_reason is None:
        return safe_reason is None
    if safe_reason is None:
        return False
    if category == DocumentStatusCategory.UNKNOWN:
        return safe_reason == generic_reason
    category_aliases = _DOCUMENT_REASON_ALIASES.get(category)
    return safe_reason == generic_reason or (
        category_aliases is not None and safe_reason in category_aliases.values()
    )


def normalize_payout_status(
    raw_status: str,
    *,
    raw_reason: str | None = None,
) -> PayoutStatusMapping:
    """Map provider vocabulary while preventing raw failure details from reaching a user."""

    category = payout_category_for_raw(raw_status)
    reason = None
    if category in _PAYOUT_GENERIC_REASONS:
        if category == PayoutStatusCategory.UNKNOWN:
            reason = _PAYOUT_GENERIC_REASONS[category]
        else:
            reason_key = _optional_normalized_key(raw_reason, field_name="raw_reason")
            reason = _PAYOUT_REASON_ALIASES[category].get(
                reason_key,
                _PAYOUT_GENERIC_REASONS[category],
            )
    return PayoutStatusMapping(
        raw_status=raw_status,
        normalized_category=category,
        safe_reason=reason,
    )


def normalize_document_status(
    raw_status: str,
    *,
    raw_reason: str | None = None,
) -> DocumentStatusMapping:
    """Map document states and expose only curated rejection explanations."""

    category = document_category_for_raw(raw_status)
    reason = None
    if category in _DOCUMENT_GENERIC_REASONS:
        if category == DocumentStatusCategory.UNKNOWN:
            reason = _DOCUMENT_GENERIC_REASONS[category]
        else:
            reason_key = _optional_normalized_key(raw_reason, field_name="raw_reason")
            reason = _DOCUMENT_REASON_ALIASES[category].get(
                reason_key,
                _DOCUMENT_GENERIC_REASONS[category],
            )
    return DocumentStatusMapping(
        raw_status=raw_status,
        normalized_category=category,
        safe_reason=reason,
    )


def payout_category_for_raw(raw_status: str) -> PayoutStatusCategory:
    """Return the canonical provider-neutral payout category for one raw status."""

    status_key = _normalized_key(raw_status, field_name="raw_status")
    return _PAYOUT_STATUS_ALIASES.get(status_key, PayoutStatusCategory.UNKNOWN)


def document_category_for_raw(raw_status: str) -> DocumentStatusCategory:
    """Return the canonical provider-neutral document category for one raw status."""

    status_key = _normalized_key(raw_status, field_name="raw_status")
    return _DOCUMENT_STATUS_ALIASES.get(status_key, DocumentStatusCategory.UNKNOWN)


def _optional_normalized_key(value: str | None, *, field_name: str) -> str:
    if value is None:
        return ""
    return _normalized_key(value, field_name=field_name)


def _normalized_key(value: str, *, field_name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{field_name} must be a string")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} cannot be empty")
    if len(stripped) > 120:
        raise ValueError(f"{field_name} cannot exceed 120 characters")
    if any(ord(character) < 32 for character in stripped):
        raise ValueError(f"{field_name} cannot contain control characters")
    return re.sub(r"[^a-z0-9]+", "_", stripped.casefold()).strip("_")
