from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import islice
from typing import Any, Protocol

from pydantic import TypeAdapter, ValidationError

from intent_platform.application.admin_bonuses import (
    BonusMutationLedgerRecord,
    BonusMutationOutcome,
)
from intent_platform.domain.admin_config_mutations import (
    AdminConfigExecution,
    AdminConfigOperation,
    AdminConfigReceipt,
    AdminConfigResourceKind,
    expected_admin_config_receipt_id,
    state_payload_fingerprint,
)
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.storage.admin_config_codec import (
    bonus_mutation_ledger_document,
    bonus_mutation_ledger_from_document,
)
from intent_platform.storage.business_codec import (
    bonus_from_document,
    business_document_payload,
)
from intent_platform.storage.business_models import BonusRecord, BonusRecordPage
from intent_platform.storage.errors import (
    AdminConfigIdempotencyConflict,
    AdminConfigMutationConflict,
    IdentityRepositoryError,
    InvalidLookupKey,
    RepositoryContractError,
)
from intent_platform.storage.tenant import (
    assert_tenant_scope,
    require_opaque_lookup_id,
    require_tenant_id,
    tenant_filter,
)

_BONUSES = "bonuses"
_LEDGER = "admin_config_mutation_receipts"
_MAX_TRANSACTION_ATTEMPTS = 3
_UTC_DATETIME = TypeAdapter(datetime)


class _Collection(Protocol):
    def find(self, query: dict[str, object], **kwargs: object) -> Any: ...

    def find_one(
        self,
        query: dict[str, object],
        **kwargs: object,
    ) -> dict[str, Any] | None: ...

    def insert_one(self, document: dict[str, object], **kwargs: object) -> object: ...

    def find_one_and_update(
        self,
        query: dict[str, object],
        update: dict[str, object],
        **kwargs: object,
    ) -> dict[str, Any] | None: ...


class _Database(Protocol):
    def __getitem__(self, name: str) -> _Collection: ...


class _Session(Protocol):
    def __enter__(self) -> _Session: ...

    def __exit__(self, *args: object) -> None: ...

    def start_transaction(self) -> _Session: ...


class _Client(Protocol):
    def start_session(self) -> _Session: ...


class _RetryTransaction(RuntimeError):
    pass


class MongoBonusCatalogRepository:
    """Tenant-fenced catalog plus atomic, receipt-backed admin mutations."""

    def __init__(
        self,
        database: _Database,
        client: _Client,
        *,
        tenant_id: str,
    ) -> None:
        self._database = database
        self._client = client
        self._tenant_id = require_tenant_id(tenant_id)

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def execute_mutation(
        self,
        execution: AdminConfigExecution,
        *,
        create_record: BonusRecord | None,
        completed_at: datetime,
    ) -> BonusMutationOutcome:
        self._validate_execution(execution, create_record=create_record)
        observed_at = _require_completed_at(completed_at)
        if observed_at < execution.proposal.requested_at:
            raise RepositoryContractError(
                "bonus mutation completion cannot predate its proposal"
            )
        persisted_completed_at = _mongo_datetime(observed_at)

        for attempt in range(_MAX_TRANSACTION_ATTEMPTS):
            try:
                with self._client.start_session() as session, session.start_transaction():
                    return self._execute_once(
                        execution,
                        create_record=create_record,
                        observed_at=observed_at,
                        completed_at=persisted_completed_at,
                        session=session,
                    )
            except (AdminConfigIdempotencyConflict, RepositoryContractError):
                raise
            except IdentityRepositoryError:
                raise
            except Exception as exc:
                retryable = isinstance(exc, _RetryTransaction) or _is_retryable(exc)
                if retryable and attempt + 1 < _MAX_TRANSACTION_ATTEMPTS:
                    continue
                if retryable:
                    raise AdminConfigMutationConflict(
                        "admin config mutation lost a concurrent transaction race"
                    ) from exc
                raise IdentityRepositoryError(
                    "bonus mutation storage is unavailable"
                ) from exc
        raise AdminConfigMutationConflict("admin config transaction attempts exhausted")

    def list_page(
        self,
        *,
        after_bonus_id: str | None,
        limit: int,
    ) -> BonusRecordPage:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise InvalidLookupKey("limit")
        query = tenant_filter(self._tenant_id)
        if after_bonus_id is not None:
            safe_cursor = require_opaque_lookup_id(
                after_bonus_id,
                field_name="after_bonus_id",
            )
            query["bonus_id"] = {"$gt": safe_cursor}

        try:
            cursor = self._database[_BONUSES].find(
                query,
                sort=[("bonus_id", 1)],
                limit=limit + 1,
            )
            documents = list(islice(cursor, limit + 1))
            records = tuple(self._record(document) for document in documents)
            has_more = len(records) > limit
            items = records[:limit]
            return BonusRecordPage(
                tenant_id=self._tenant_id,
                items=items,
                next_after_bonus_id=items[-1].bonus_id if has_more else None,
            )
        except (TypeError, ValueError, ValidationError) as exc:
            raise RepositoryContractError("stored bonus page is invalid") from exc
        except (RepositoryContractError, IdentityRepositoryError):
            raise
        except Exception as exc:
            raise IdentityRepositoryError(
                "bonus list storage is unavailable"
            ) from exc

    def _execute_once(
        self,
        execution: AdminConfigExecution,
        *,
        create_record: BonusRecord | None,
        observed_at: datetime,
        completed_at: datetime,
        session: _Session,
    ) -> BonusMutationOutcome:
        replay = self._idempotent_replay(execution, session=session)
        if replay is not None:
            return replay

        current = self._find_record(
            execution.command.target.resource_id,
            session=session,
        )
        if observed_at > execution.command.deadline_at:
            outcome = BonusMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.CANCELLED,
                    before_revision=current.revision if current is not None else 0,
                    result_code="admin_config_command_expired",
                    completed_at=completed_at,
                ),
                bonus=current,
            )
        elif execution.command.operation == AdminConfigOperation.CREATE:
            assert create_record is not None
            outcome = self._create(
                execution,
                record=create_record,
                current=current,
                completed_at=completed_at,
                session=session,
            )
        elif execution.command.operation == AdminConfigOperation.SET_ACTIVE:
            outcome = self._set_active(
                execution,
                current=current,
                completed_at=completed_at,
                session=session,
            )
        else:
            raise RepositoryContractError("bonus repository received another operation")

        self._record_ledger(execution, outcome, session=session)
        return outcome

    def _create(
        self,
        execution: AdminConfigExecution,
        *,
        record: BonusRecord,
        current: BonusRecord | None,
        completed_at: datetime,
        session: _Session,
    ) -> BonusMutationOutcome:
        if current is not None:
            return BonusMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.FAILED,
                    before_revision=current.revision,
                    result_code="bonus_already_exists",
                    completed_at=completed_at,
                ),
                bonus=current,
            )
        document = business_document_payload(record)
        document["_id"] = {
            "tenant_id": self._tenant_id,
            "bonus_id": record.bonus_id,
        }
        self._database[_BONUSES].insert_one(document, session=session)
        return BonusMutationOutcome(
            receipt=self._completed_receipt(
                execution,
                before_revision=0,
                result=record,
                completed_at=completed_at,
            ),
            bonus=record,
        )

    def _set_active(
        self,
        execution: AdminConfigExecution,
        *,
        current: BonusRecord | None,
        completed_at: datetime,
        session: _Session,
    ) -> BonusMutationOutcome:
        if current is None:
            return BonusMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.FAILED,
                    before_revision=0,
                    result_code="bonus_not_found",
                    completed_at=completed_at,
                )
            )
        if current.revision != execution.command.expected_revision:
            return BonusMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.REJECTED_STALE,
                    before_revision=current.revision,
                    result_code="bonus_revision_stale",
                    completed_at=completed_at,
                ),
                bonus=current,
            )
        desired_state = execution.command.desired_state
        assert isinstance(desired_state, bool)
        if current.active is desired_state:
            return BonusMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.FAILED,
                    before_revision=current.revision,
                    result_code="bonus_active_state_unchanged",
                    completed_at=completed_at,
                ),
                bonus=current,
            )
        document = self._database[_BONUSES].find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "bonus_id": current.bonus_id,
                    "revision": current.revision,
                    "active": current.active,
                },
            ),
            {"$set": {"active": desired_state}, "$inc": {"revision": 1}},
            return_document=True,
            session=session,
        )
        if document is None:
            raise _RetryTransaction("bonus compare-and-set lost a race")
        updated = self._record(document)
        if (
            updated.active is not desired_state
            or updated.revision != current.revision + 1
            or updated.country != current.country
            or updated.required_roles != current.required_roles
        ):
            raise RepositoryContractError("bonus active compare-and-set contradicted state")
        return BonusMutationOutcome(
            receipt=self._completed_receipt(
                execution,
                before_revision=current.revision,
                result=updated,
                completed_at=completed_at,
            ),
            bonus=updated,
        )

    def _idempotent_replay(
        self,
        execution: AdminConfigExecution,
        *,
        session: _Session,
    ) -> BonusMutationOutcome | None:
        document = self._database[_LEDGER].find_one(
            tenant_filter(
                self._tenant_id,
                {
                    "resource_kind": AdminConfigResourceKind.BONUS.value,
                    "idempotency_key": execution.command.idempotency_key,
                },
            ),
            session=session,
        )
        if document is None:
            return None
        record = bonus_mutation_ledger_from_document(document)
        if (
            record.tenant_id != self._tenant_id
            or record.execution_fingerprint != execution.semantic_fingerprint()
        ):
            raise AdminConfigIdempotencyConflict(
                "admin config idempotency key was reused for another execution"
            )
        record.outcome.validate_for(execution)
        return record.outcome

    def _record_ledger(
        self,
        execution: AdminConfigExecution,
        outcome: BonusMutationOutcome,
        *,
        session: _Session,
    ) -> None:
        record = BonusMutationLedgerRecord(
            tenant_id=self._tenant_id,
            idempotency_key=execution.command.idempotency_key,
            execution_fingerprint=execution.semantic_fingerprint(),
            execution=execution,
            outcome=outcome,
        )
        self._database[_LEDGER].insert_one(
            bonus_mutation_ledger_document(record),
            session=session,
        )

    def _find_record(
        self,
        bonus_id: str,
        *,
        session: _Session,
    ) -> BonusRecord | None:
        document = self._database[_BONUSES].find_one(
            tenant_filter(self._tenant_id, {"bonus_id": bonus_id}),
            session=session,
        )
        return self._record(document) if document is not None else None

    def _record(self, document: dict[str, Any]) -> BonusRecord:
        try:
            record = bonus_from_document(document)
        except (TypeError, ValueError, ValidationError) as exc:
            raise RepositoryContractError("stored bonus is invalid") from exc
        assert_tenant_scope(self._tenant_id, record.tenant_id)
        return record

    def _validate_execution(
        self,
        execution: AdminConfigExecution,
        *,
        create_record: BonusRecord | None,
    ) -> None:
        if not isinstance(execution, AdminConfigExecution):
            raise RepositoryContractError("bonus mutation requires a strict execution")
        command = execution.command
        if (
            command.tenant_id != self._tenant_id
            or command.target.tenant_id != self._tenant_id
        ):
            raise RepositoryContractError("bonus mutation crossed repository tenant scope")
        if command.target.resource_kind != AdminConfigResourceKind.BONUS:
            raise RepositoryContractError("bonus mutation targets another resource")
        if command.operation == AdminConfigOperation.CREATE:
            if not isinstance(create_record, BonusRecord):
                raise RepositoryContractError("bonus create requires its strict record")
            if (
                create_record.tenant_id != self._tenant_id
                or create_record.bonus_id != command.target.resource_id
                or create_record.revision != 1
                or create_record.canonical_fingerprint() != command.payload_fingerprint
            ):
                raise RepositoryContractError("bonus create record contradicts its command")
        elif command.operation == AdminConfigOperation.SET_ACTIVE:
            if create_record is not None or type(command.desired_state) is not bool:
                raise RepositoryContractError("bonus active command has invalid material")
            if command.payload_fingerprint != state_payload_fingerprint(
                operation=AdminConfigOperation.SET_ACTIVE,
                state=command.desired_state,
            ):
                raise RepositoryContractError("bonus active payload fingerprint is invalid")
        else:
            raise RepositoryContractError("bonus repository received an unsupported operation")

    @staticmethod
    def _receipt(
        execution: AdminConfigExecution,
        *,
        status: ReceiptStatus,
        before_revision: int,
        result_code: str,
        completed_at: datetime,
    ) -> AdminConfigReceipt:
        return AdminConfigReceipt(
            receipt_id=expected_admin_config_receipt_id(
                tenant_id=execution.command.tenant_id,
                command_ref=execution.command.to_ref(),
            ),
            tenant_id=execution.command.tenant_id,
            command_ref=execution.command.to_ref(),
            operation=execution.command.operation,
            target=execution.command.target,
            idempotency_key=execution.command.idempotency_key,
            status=status,
            before_revision=before_revision,
            after_revision=before_revision,
            result_code=result_code,
            completed_at=completed_at,
        )

    @staticmethod
    def _completed_receipt(
        execution: AdminConfigExecution,
        *,
        before_revision: int,
        result: BonusRecord,
        completed_at: datetime,
    ) -> AdminConfigReceipt:
        return AdminConfigReceipt(
            receipt_id=expected_admin_config_receipt_id(
                tenant_id=execution.command.tenant_id,
                command_ref=execution.command.to_ref(),
            ),
            tenant_id=execution.command.tenant_id,
            command_ref=execution.command.to_ref(),
            operation=execution.command.operation,
            target=execution.command.target,
            idempotency_key=execution.command.idempotency_key,
            status=ReceiptStatus.COMPLETED,
            before_revision=before_revision,
            after_revision=before_revision + 1,
            result_fingerprint=result.canonical_fingerprint(),
            result_code="bonus_mutation_completed",
            completed_at=completed_at,
        )


def _require_completed_at(value: datetime) -> datetime:
    try:
        completed_at = _UTC_DATETIME.validate_python(value, strict=True)
    except ValidationError as exc:
        raise RepositoryContractError(
            "bonus mutation completion time must be timezone-aware"
        ) from exc
    if completed_at.tzinfo is None or completed_at.utcoffset() is None:
        raise RepositoryContractError("bonus mutation completion time must be timezone-aware")
    return completed_at.astimezone(UTC)


def _mongo_datetime(value: datetime) -> datetime:
    """Round forward so a persisted completion never predates exact authority."""

    remainder = value.microsecond % 1_000
    if remainder == 0:
        return value
    return value + timedelta(microseconds=1_000 - remainder)


def _is_retryable(exc: Exception) -> bool:
    if getattr(exc, "code", None) == 11000:
        return True
    has_label = getattr(exc, "has_error_label", None)
    return callable(has_label) and bool(
        has_label("TransientTransactionError")
        or has_label("UnknownTransactionCommitResult")
    )
