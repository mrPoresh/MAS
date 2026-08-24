from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from itertools import islice
from typing import Any, Protocol

from pydantic import TypeAdapter, ValidationError

from intent_platform.domain.admin_config_mutations import (
    AdminConfigExecution,
    AdminConfigOperation,
    AdminConfigReceipt,
    AdminConfigResourceKind,
    admin_promotion_create_payload_fingerprint,
    expected_admin_config_receipt_id,
    state_payload_fingerprint,
)
from intent_platform.domain.base import UtcDateTime
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.storage.admin_catalog_mutation_codec import (
    promotion_mutation_ledger_document,
    promotion_mutation_ledger_from_document,
)
from intent_platform.storage.admin_catalog_mutation_models import (
    PromotionMutationLedgerRecord,
    PromotionMutationOutcome,
)
from intent_platform.storage.business_codec import (
    business_document_payload,
    promotion_from_document,
)
from intent_platform.storage.business_models import PromotionRecord, PromotionRecordPage
from intent_platform.storage.errors import (
    AdminConfigIdempotencyConflict,
    AdminConfigMutationConflict,
    IdentityRepositoryError,
    InvalidLookupKey,
    RepositoryContractError,
    TenantScopeMismatch,
)
from intent_platform.storage.tenant import (
    assert_tenant_scope,
    require_opaque_lookup_id,
    require_tenant_id,
    tenant_filter,
)

_COLLECTION = "promotions"


class _Collection(Protocol):
    def insert_one(
        self,
        document: Mapping[str, object],
        *,
        session: object | None = ...,
    ) -> object: ...

    def find(self, query: dict[str, object], **kwargs: object) -> Any: ...

    def find_one(
        self,
        query: Mapping[str, object],
        *,
        session: object | None = ...,
    ) -> dict[str, Any] | None: ...

    def find_one_and_update(
        self,
        query: dict[str, object],
        update: dict[str, object],
        **kwargs: object,
    ) -> dict[str, Any] | None: ...


class _Session(AbstractContextManager["_Session"], Protocol):
    def start_transaction(self) -> AbstractContextManager[object]: ...


class _Client(Protocol):
    def start_session(self) -> _Session: ...


_UTC_DATETIME = TypeAdapter(UtcDateTime)


class MongoPromotionCatalogRepository:
    """Tenant-scoped promotion catalog writes for the local admin boundary.

    The catalog is read by the run path, so every write keeps the exact shape the
    reader validates: eligibility is a bounded country list, presentations are one
    per language, and the enable switch never rewrites content.
    """

    def __init__(
        self,
        collection: _Collection,
        *,
        tenant_id: str,
        client: _Client | None = None,
        mutation_collection: _Collection | None = None,
    ) -> None:
        self._collection = collection
        self._tenant_id = require_tenant_id(tenant_id)
        self._client = client
        self._mutation_collection = mutation_collection

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def execute_mutation(
        self,
        execution: AdminConfigExecution,
        *,
        create_record: PromotionRecord | None,
        completed_at: datetime,
    ) -> PromotionMutationOutcome:
        """Atomically mutate one promotion and store the exact generic receipt."""

        self._validate_mutation(execution, create_record=create_record)
        observed_at, persisted_at = self._completion_times(
            completed_at,
            execution=execution,
        )
        normalized_create = (
            self._normalized_promotion(create_record) if create_record is not None else None
        )
        client, ledger = self._mutation_dependencies()
        try:
            with client.start_session() as session, session.start_transaction():
                replay = self._idempotent_replay(
                    ledger,
                    execution,
                    session=session,
                )
                if replay is not None:
                    return replay

                if observed_at > execution.command.deadline_at:
                    current = self._promotion_in_session(
                        execution.command.target.resource_id,
                        session=session,
                    )
                    outcome = PromotionMutationOutcome(
                        receipt=self._receipt(
                            execution,
                            status=ReceiptStatus.CANCELLED,
                            before_revision=(current.revision if current is not None else 0),
                            result_code="admin_promotion_command_expired",
                            completed_at=persisted_at,
                        ),
                        promotion=current,
                    )
                elif execution.command.operation == AdminConfigOperation.CREATE:
                    assert normalized_create is not None
                    outcome = self._create_promotion_mutation(
                        execution,
                        record=normalized_create,
                        completed_at=persisted_at,
                        session=session,
                    )
                else:
                    outcome = self._set_enabled_mutation(
                        execution,
                        completed_at=persisted_at,
                        session=session,
                    )
                ledger_record = PromotionMutationLedgerRecord(
                    tenant_id=self._tenant_id,
                    idempotency_key=execution.command.idempotency_key,
                    execution_fingerprint=execution.semantic_fingerprint(),
                    execution=execution,
                    outcome=outcome,
                )
                ledger.insert_one(
                    promotion_mutation_ledger_document(ledger_record),
                    session=session,
                )
                return outcome
        except (AdminConfigIdempotencyConflict, AdminConfigMutationConflict):
            raise
        except Exception as exc:
            if _is_duplicate_key_error(exc) or _is_transaction_conflict(exc):
                try:
                    replay = self._idempotent_replay(
                        ledger,
                        execution,
                        session=None,
                    )
                except AdminConfigIdempotencyConflict:
                    raise
                except Exception as replay_exc:
                    raise IdentityRepositoryError(
                        "admin promotion mutation replay is unavailable"
                    ) from replay_exc
                if replay is not None:
                    return replay
                raise AdminConfigMutationConflict(
                    "admin promotion transaction lost a race without a durable replay"
                ) from exc
            if isinstance(exc, IdentityRepositoryError):
                raise
            raise IdentityRepositoryError(
                "admin promotion mutation storage is unavailable"
            ) from exc

    def _create_promotion_mutation(
        self,
        execution: AdminConfigExecution,
        *,
        record: PromotionRecord,
        completed_at: datetime,
        session: object,
    ) -> PromotionMutationOutcome:
        current = self._promotion_in_session(record.promotion_id, session=session)
        if current is not None:
            return PromotionMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.FAILED,
                    before_revision=current.revision,
                    result_code="admin_promotion_already_exists",
                    completed_at=completed_at,
                ),
                promotion=current,
            )
        document = business_document_payload(record)
        document["_id"] = {
            "tenant_id": self._tenant_id,
            "promotion_id": record.promotion_id,
        }
        self._collection.insert_one(document, session=session)
        return PromotionMutationOutcome(
            receipt=self._receipt(
                execution,
                status=ReceiptStatus.COMPLETED,
                before_revision=0,
                after_revision=record.revision,
                result_fingerprint=record.canonical_fingerprint(),
                result_code="admin_promotion_create_completed",
                completed_at=completed_at,
            ),
            promotion=record,
        )

    def _set_enabled_mutation(
        self,
        execution: AdminConfigExecution,
        *,
        completed_at: datetime,
        session: object,
    ) -> PromotionMutationOutcome:
        command = execution.command
        current = self._promotion_in_session(
            command.target.resource_id,
            session=session,
        )
        if current is None:
            return PromotionMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.FAILED,
                    before_revision=0,
                    result_code="admin_promotion_not_found",
                    completed_at=completed_at,
                )
            )
        if current.revision != command.expected_revision:
            return PromotionMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.REJECTED_STALE,
                    before_revision=current.revision,
                    result_code="admin_promotion_revision_stale",
                    completed_at=completed_at,
                ),
                promotion=current,
            )
        desired = command.desired_state
        assert desired is not None
        if current.enabled is desired:
            return PromotionMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.FAILED,
                    before_revision=current.revision,
                    result_code="admin_promotion_enabled_state_unchanged",
                    completed_at=completed_at,
                ),
                promotion=current,
            )
        document = self._collection.find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "promotion_id": current.promotion_id,
                    "revision": current.revision,
                    "enabled": current.enabled,
                },
            ),
            {"$set": {"enabled": desired}, "$inc": {"revision": 1}},
            return_document=True,
            session=session,
        )
        if document is None:
            raise AdminConfigMutationConflict("promotion compare-and-set lost a concurrent race")
        updated = self._record(document)
        if updated.enabled is not desired or updated.revision != current.revision + 1:
            raise RepositoryContractError(
                "promotion compare-and-set returned a contradictory record"
            )
        return PromotionMutationOutcome(
            receipt=self._receipt(
                execution,
                status=ReceiptStatus.COMPLETED,
                before_revision=current.revision,
                after_revision=updated.revision,
                result_fingerprint=updated.canonical_fingerprint(),
                result_code="admin_promotion_set_enabled_completed",
                completed_at=completed_at,
            ),
            promotion=updated,
        )

    def _validate_mutation(
        self,
        execution: AdminConfigExecution,
        *,
        create_record: PromotionRecord | None,
    ) -> None:
        if not isinstance(execution, AdminConfigExecution):
            raise RepositoryContractError("admin promotion mutation requires a strict execution")
        command = execution.command
        if command.tenant_id != self._tenant_id or command.target.tenant_id != self._tenant_id:
            raise TenantScopeMismatch(self._tenant_id, command.tenant_id)
        if command.target.resource_kind != AdminConfigResourceKind.PROMOTION:
            raise RepositoryContractError("admin promotion execution targets another resource")
        if command.operation == AdminConfigOperation.CREATE:
            normalized_create = (
                self._normalized_promotion(create_record)
                if isinstance(create_record, PromotionRecord)
                else None
            )
            if (
                normalized_create is None
                or normalized_create.tenant_id != self._tenant_id
                or normalized_create.promotion_id != command.target.resource_id
                or normalized_create.revision != 1
                or command.payload_fingerprint
                != admin_promotion_create_payload_fingerprint(normalized_create)
            ):
                raise RepositoryContractError(
                    "admin promotion create record contradicts its command"
                )
        elif command.operation == AdminConfigOperation.SET_ENABLED:
            if (
                create_record is not None
                or type(command.desired_state) is not bool
                or command.payload_fingerprint
                != state_payload_fingerprint(
                    operation=AdminConfigOperation.SET_ENABLED,
                    state=command.desired_state,
                )
            ):
                raise RepositoryContractError("admin promotion state change cannot replace content")
        else:
            raise RepositoryContractError(
                "admin promotion operation is outside the bounded catalog"
            )

    def _idempotent_replay(
        self,
        ledger: _Collection,
        execution: AdminConfigExecution,
        *,
        session: object | None,
    ) -> PromotionMutationOutcome | None:
        document = ledger.find_one(
            tenant_filter(
                self._tenant_id,
                {
                    "resource_kind": AdminConfigResourceKind.PROMOTION.value,
                    "idempotency_key": execution.command.idempotency_key,
                },
            ),
            session=session,
        )
        if document is None:
            return None
        expected_fingerprint = execution.semantic_fingerprint()
        if (
            document.get("resource_kind") != AdminConfigResourceKind.PROMOTION.value
            or document.get("execution_fingerprint") != expected_fingerprint
        ):
            raise AdminConfigIdempotencyConflict(
                "admin promotion idempotency key was reused"
            )
        record = promotion_mutation_ledger_from_document(document)
        if (
            record.tenant_id != self._tenant_id
            or record.execution_fingerprint != expected_fingerprint
        ):
            raise AdminConfigIdempotencyConflict(
                "admin promotion idempotency key was reused"
            )
        record.outcome.validate_for(execution)
        return record.outcome

    def _mutation_dependencies(self) -> tuple[_Client, _Collection]:
        if self._client is None or self._mutation_collection is None:
            raise IdentityRepositoryError(
                "admin promotion mutation requires a transactional ledger"
            )
        return self._client, self._mutation_collection

    @staticmethod
    def _completion_times(
        completed_at: datetime,
        *,
        execution: AdminConfigExecution,
    ) -> tuple[datetime, datetime]:
        try:
            observed_at = _UTC_DATETIME.validate_python(completed_at, strict=True)
        except ValidationError as exc:
            raise RepositoryContractError(
                "admin promotion completion time must be timezone-aware"
            ) from exc
        if observed_at < execution.proposal.requested_at:
            raise RepositoryContractError("admin promotion completion cannot predate its proposal")
        return observed_at, _mongo_datetime(observed_at)

    @staticmethod
    def _normalized_promotion(record: PromotionRecord) -> PromotionRecord:
        return record.model_copy(
            update={
                "active_from": _mongo_datetime(record.active_from),
                "active_until": (
                    _mongo_datetime(record.active_until)
                    if record.active_until is not None
                    else None
                ),
            }
        )

    def _promotion_in_session(
        self,
        promotion_id: str,
        *,
        session: object,
    ) -> PromotionRecord | None:
        document = self._collection.find_one(
            tenant_filter(self._tenant_id, {"promotion_id": promotion_id}),
            session=session,
        )
        return self._record(document) if document is not None else None

    def _receipt(
        self,
        execution: AdminConfigExecution,
        *,
        status: ReceiptStatus,
        before_revision: int,
        result_code: str,
        completed_at: datetime,
        after_revision: int | None = None,
        result_fingerprint: str | None = None,
    ) -> AdminConfigReceipt:
        command = execution.command
        command_ref = command.to_ref()
        return AdminConfigReceipt(
            receipt_id=expected_admin_config_receipt_id(
                tenant_id=self._tenant_id,
                command_ref=command_ref,
            ),
            tenant_id=self._tenant_id,
            command_ref=command_ref,
            operation=command.operation,
            target=command.target,
            idempotency_key=command.idempotency_key,
            status=status,
            before_revision=before_revision,
            after_revision=(before_revision if after_revision is None else after_revision),
            result_fingerprint=result_fingerprint,
            result_code=result_code,
            completed_at=completed_at,
        )

    def list_page(
        self,
        *,
        after_promotion_id: str | None,
        limit: int,
    ) -> PromotionRecordPage:
        """List the catalog using a bounded, stable keyset over promotion_id."""

        if type(limit) is not int or not 1 <= limit <= 100:
            raise InvalidLookupKey("limit")
        query = tenant_filter(self._tenant_id)
        if after_promotion_id is not None:
            safe_cursor = require_opaque_lookup_id(
                after_promotion_id,
                field_name="after_promotion_id",
            )
            # The caller supplies only a validated scalar. The adapter owns the
            # Mongo operator and retains the mandatory tenant fence.
            query["promotion_id"] = {"$gt": safe_cursor}

        try:
            cursor = self._collection.find(
                query,
                sort=[("promotion_id", 1)],
                limit=limit + 1,
            )
            documents = list(islice(cursor, limit + 1))
        except Exception as exc:
            raise IdentityRepositoryError("promotion repository is unavailable") from exc
        try:
            records = tuple(self._record(document) for document in documents)
            has_more = len(records) > limit
            items = records[:limit]
            return PromotionRecordPage(
                tenant_id=self._tenant_id,
                items=items,
                next_after_promotion_id=items[-1].promotion_id if has_more else None,
            )
        except (TypeError, ValueError, ValidationError) as exc:
            raise RepositoryContractError("stored promotion page is invalid") from exc

    def _record(self, document: dict[str, Any]) -> PromotionRecord:
        try:
            record = promotion_from_document(document)
        except (TypeError, ValueError, ValidationError) as exc:
            raise RepositoryContractError("stored promotion is invalid") from exc
        assert_tenant_scope(self._tenant_id, record.tenant_id)
        return record


def _is_duplicate_key_error(exc: Exception) -> bool:
    return getattr(exc, "code", None) == 11000 or type(exc).__name__ == "DuplicateKeyError"


def _is_transaction_conflict(exc: Exception) -> bool:
    if getattr(exc, "code", None) in {112, 244, 251}:
        return True
    label_check = getattr(exc, "has_error_label", None)
    if not callable(label_check):
        return False
    try:
        return bool(label_check("TransientTransactionError"))
    except Exception:
        return False


def _mongo_datetime(value: datetime) -> datetime:
    """Round forward to MongoDB's millisecond precision before fingerprinting."""

    remainder = value.microsecond % 1_000
    if remainder == 0:
        return value
    return value + timedelta(microseconds=1_000 - remainder)
