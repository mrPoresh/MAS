from __future__ import annotations

from enum import StrEnum
from typing import Protocol, runtime_checkable

from intent_platform.domain.base import ContractModel, OpaqueId
from intent_platform.domain.context import InboundEnvelope


class IngressDisposition(StrEnum):
    ACCEPTED = "accepted"
    DEDUPLICATED = "deduplicated"


class IngressResult(ContractModel):
    """Stable identifiers returned for both first delivery and replay."""

    disposition: IngressDisposition
    receipt_id: OpaqueId
    message_id: OpaqueId
    conversation_id: OpaqueId


@runtime_checkable
class IngressService(Protocol):
    """Synchronous application boundary implemented by the composition root."""

    def accept(self, envelope: InboundEnvelope) -> IngressResult: ...


class IngressServiceError(RuntimeError):
    """Base application failure; its text must never cross the HTTP boundary."""


class IngressConflictError(IngressServiceError):
    """The request conflicts with durable ingress state."""


class IngressRejectedError(IngressServiceError):
    """The authenticated request cannot be accepted by application policy."""


class IngressUnavailableError(IngressServiceError):
    """Ingress cannot currently reach a required internal dependency."""
