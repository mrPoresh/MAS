from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from pydantic import ValidationError

from intent_platform.application.ingress import (
    IngressConflictError,
    IngressDisposition,
    IngressRejectedError,
    IngressResult,
    IngressServiceError,
    IngressUnavailableError,
)
from intent_platform.domain.context import InboundEnvelope
from intent_platform.storage.errors import (
    DuplicateUserEmail,
    DuplicateUserId,
    IdentityRepositoryError,
    InactiveUser,
    InvalidLookupKey,
    MongoDriverUnavailable,
    RepositoryContractError,
    TenantScopeMismatch,
    TenantScopeRequired,
    TrustedLookupEmailMissing,
    UserNotFound,
)
from intent_platform.storage.identity import UserRecord
from intent_platform.storage.ingress_models import (
    AssemblyLeaseConflict,
    ConversationBindingConflict,
    InboundPersistRequest,
    IngressConcurrencyError,
    IngressIdempotencyConflict,
    IngressPersistenceError,
    IngressPersistResult,
    IngressReceiptRecord,
    MalformedIngressStorage,
    MongoTransactionRequired,
    TrustedIdentityPin,
    fingerprint_trusted_email,
)


class ActiveUserLookup(Protocol):
    @property
    def tenant_id(self) -> str: ...

    def get_active_by_email(self, email: str) -> UserRecord: ...


class IngressPersistence(Protocol):
    @property
    def tenant_id(self) -> str: ...

    def get_receipt(
        self,
        *,
        source: object,
        source_event_id: object,
    ) -> IngressReceiptRecord | None: ...

    def persist(self, request: InboundPersistRequest) -> IngressPersistResult: ...


IdentityRepositoryFactory = Callable[[str], ActiveUserLookup]
IngressRepositoryFactory = Callable[[str], IngressPersistence]


class MongoIngressApplicationService:
    """Replay immutable receipts or resolve identity before first persistence."""

    def __init__(
        self,
        *,
        identity_repository_factory: IdentityRepositoryFactory,
        ingress_repository_factory: IngressRepositoryFactory,
    ) -> None:
        self._identity_repository_factory = identity_repository_factory
        self._ingress_repository_factory = ingress_repository_factory

    def accept(self, envelope: InboundEnvelope) -> IngressResult:
        if not isinstance(envelope, InboundEnvelope):
            raise IngressRejectedError("ingress requires a strict InboundEnvelope")
        trusted_email = envelope.trusted_lookup_email
        if trusted_email is None:
            raise IngressRejectedError("trusted lookup email is required")

        try:
            ingress_repository = self._ingress_repository_factory(envelope.tenant_id)
            _assert_repository_scope(ingress_repository.tenant_id, envelope.tenant_id)
            receipt = ingress_repository.get_receipt(
                source=envelope.source,
                source_event_id=envelope.source_event_id,
            )
            if receipt is not None:
                return _replay_existing_receipt(
                    envelope=envelope,
                    trusted_email=trusted_email,
                    repository=ingress_repository,
                    receipt=receipt,
                )

            identity_repository = self._identity_repository_factory(envelope.tenant_id)
            _assert_repository_scope(identity_repository.tenant_id, envelope.tenant_id)
            user = identity_repository.get_active_by_email(trusted_email)
            if user.tenant_id != envelope.tenant_id:
                raise TenantScopeMismatch(envelope.tenant_id, user.tenant_id)

            identity = TrustedIdentityPin.from_trusted_email(
                user_id=user.user_id,
                email=user.email,
            )
            persistence_request = _persistence_request(
                envelope,
                identity=identity,
            )

            persisted = ingress_repository.persist(persistence_request)
            return _application_result(persisted, tenant_id=envelope.tenant_id)
        except IngressServiceError:
            raise
        except _REJECTED_IDENTITY_ERRORS as exc:
            raise IngressRejectedError("trusted identity was rejected") from exc
        except _CONFLICT_ERRORS as exc:
            raise IngressConflictError("ingress conflicts with durable state") from exc
        except _UNAVAILABLE_ERRORS as exc:
            raise IngressUnavailableError("ingress dependency is unavailable") from exc
        except (ValidationError, TypeError, ValueError) as exc:
            raise IngressServiceError("ingress contract construction failed") from exc
        except Exception as exc:
            if _is_provider_failure(exc):
                raise IngressUnavailableError("MongoDB provider is unavailable") from exc
            raise


_REJECTED_IDENTITY_ERRORS = (
    UserNotFound,
    InactiveUser,
    InvalidLookupKey,
    TrustedLookupEmailMissing,
)
_CONFLICT_ERRORS = (
    DuplicateUserEmail,
    DuplicateUserId,
    TenantScopeMismatch,
    TenantScopeRequired,
    IngressIdempotencyConflict,
    ConversationBindingConflict,
    IngressConcurrencyError,
)
_UNAVAILABLE_ERRORS = (
    MongoDriverUnavailable,
    RepositoryContractError,
    MongoTransactionRequired,
    MalformedIngressStorage,
    AssemblyLeaseConflict,
    IdentityRepositoryError,
    IngressPersistenceError,
)


def _assert_repository_scope(actual_tenant_id: str, expected_tenant_id: str) -> None:
    if actual_tenant_id != expected_tenant_id:
        raise TenantScopeMismatch(expected_tenant_id, actual_tenant_id)


def _persistence_request(
    envelope: InboundEnvelope,
    *,
    identity: TrustedIdentityPin,
) -> InboundPersistRequest:
    return InboundPersistRequest(
        source=envelope.source,
        source_event_id=envelope.source_event_id,
        conversation_key=envelope.conversation_key,
        identity=identity,
        source_language=envelope.source_language,
        message_text=envelope.message_text,
        received_at=envelope.received_at,
        idempotency_key=envelope.idempotency_key,
    )


def _replay_existing_receipt(
    *,
    envelope: InboundEnvelope,
    trusted_email: str,
    repository: IngressPersistence,
    receipt: IngressReceiptRecord,
) -> IngressResult:
    _assert_repository_scope(receipt.tenant_id, envelope.tenant_id)
    if receipt.source != envelope.source or receipt.source_event_id != envelope.source_event_id:
        raise IngressIdempotencyConflict(envelope.tenant_id)
    if receipt.identity.email_fingerprint != fingerprint_trusted_email(trusted_email):
        raise IngressIdempotencyConflict(envelope.tenant_id)

    replay_request = _persistence_request(envelope, identity=receipt.identity)
    if (
        receipt.idempotency_key != envelope.idempotency_key
        or receipt.request_fingerprint != replay_request.idempotency_fingerprint()
    ):
        raise IngressIdempotencyConflict(envelope.tenant_id)

    persisted = repository.persist(replay_request)
    _assert_repository_scope(persisted.tenant_id, envelope.tenant_id)
    if not persisted.replayed or _persisted_receipt_identity(persisted) != (
        receipt.receipt_id,
        receipt.message_id,
        receipt.conversation_id,
        receipt.assembly_event_id,
        receipt.conversation_revision,
        receipt.message_sequence,
    ):
        raise IngressIdempotencyConflict(envelope.tenant_id)
    return _application_result(persisted, tenant_id=envelope.tenant_id)


def _persisted_receipt_identity(
    persisted: IngressPersistResult,
) -> tuple[str, str, str, str, int, int]:
    return (
        persisted.receipt_id,
        persisted.message_id,
        persisted.conversation_id,
        persisted.assembly_event_id,
        persisted.conversation_revision,
        persisted.message_sequence,
    )


def _application_result(
    persisted: IngressPersistResult,
    *,
    tenant_id: str,
) -> IngressResult:
    _assert_repository_scope(persisted.tenant_id, tenant_id)
    return IngressResult(
        disposition=(
            IngressDisposition.DEDUPLICATED if persisted.replayed else IngressDisposition.ACCEPTED
        ),
        receipt_id=persisted.receipt_id,
        message_id=persisted.message_id,
        conversation_id=persisted.conversation_id,
    )


def _is_provider_failure(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    try:
        from pymongo.errors import PyMongoError
    except (ImportError, ModuleNotFoundError):
        return False
    return isinstance(exc, PyMongoError)
