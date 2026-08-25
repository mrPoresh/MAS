from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import islice
from typing import Any, Protocol, cast

from pydantic import TypeAdapter, ValidationError

from intent_platform.domain.admin_config_mutations import (
    AdminConfigExecution,
    AdminConfigOperation,
    AdminConfigReceipt,
    AdminConfigResourceKind,
    admin_user_create_payload_fingerprint,
    admin_user_profile_payload_fingerprint,
    expected_admin_config_receipt_id,
    state_payload_fingerprint,
)
from intent_platform.domain.base import UtcDateTime
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.storage.admin_catalog_mutation_models import (
    UserMutationLedgerRecord,
    UserMutationOutcome,
)

from .admin_catalog_mutation_codec import (
    user_mutation_ledger_document,
    user_mutation_ledger_from_document,
)
from .errors import (
    AdminConfigIdempotencyConflict,
    AdminConfigMutationConflict,
    DuplicateUserEmail,
    DuplicateUserId,
    IdentityRepositoryError,
    InactiveUser,
    InvalidLookupKey,
    MongoDriverUnavailable,
    RepositoryContractError,
    TenantScopeMismatch,
    UserNotFound,
)
from .identity import (
    UserProfileReplacement,
    UserRecord,
    UserRecordPage,
    UserSearchResult,
    normalize_email,
    normalize_email_prefix,
    user_document_payload,
    user_from_document,
)
from .tenant import (
    assert_tenant_scope,
    require_opaque_lookup_id,
    require_tenant_id,
    tenant_filter,
)


class _Collection(Protocol):
    def create_index(self, keys: list[tuple[str, int]], **kwargs: object) -> object: ...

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
    ) -> dict[str, object] | None: ...

    def find_one_and_update(
        self,
        query: Mapping[str, object],
        update: Mapping[str, object],
        **kwargs: object,
    ) -> dict[str, object] | None: ...


class _Session(AbstractContextManager["_Session"], Protocol):
    def start_transaction(self) -> AbstractContextManager[object]: ...


class _Client(Protocol):
    def start_session(self) -> _Session: ...


_UTC_DATETIME = TypeAdapter(UtcDateTime)


class MongoUserIdentityRepository:
    """PyMongo-compatible adapter with mandatory compound tenant keys."""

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

    @classmethod
    def from_uri(
        cls,
        uri: str,
        *,
        database: str,
        tenant_id: str,
        collection: str = "users",
    ) -> MongoUserIdentityRepository:
        scoped_tenant_id = require_tenant_id(tenant_id)
        try:
            from pymongo import MongoClient
        except (ImportError, ModuleNotFoundError) as exc:
            raise MongoDriverUnavailable() from exc

        client: MongoClient[dict[str, Any]] = MongoClient(uri, tz_aware=True)
        return cls(
            cast(_Collection, client[database][collection]),
            tenant_id=scoped_tenant_id,
            client=cast(_Client, client),
            mutation_collection=cast(
                _Collection,
                client[database]["admin_config_mutation_receipts"],
            ),
        )

    def close(self) -> None:
        close = getattr(self._client, "close", None)
        if callable(close):
            close()

    def ensure_indexes(self) -> None:
        self._collection.create_index(
            [("tenant_id", 1), ("user_id", 1)],
            name="uq_users_tenant_user",
            unique=True,
        )
        self._collection.create_index(
            [("tenant_id", 1), ("email_normalized", 1)],
            name="uq_users_tenant_email",
            unique=True,
        )
        self._collection.create_index(
            [("tenant_id", 1), ("is_active", 1)],
            name="ix_users_tenant_active",
        )
        self._collection.create_index(
            [("tenant_id", 1), ("roles", 1)],
            name="ix_users_tenant_roles",
        )

    def execute_mutation(
        self,
        execution: AdminConfigExecution,
        *,
        create_record: UserRecord | None = None,
        profile: UserProfileReplacement | None = None,
        completed_at: datetime,
    ) -> UserMutationOutcome:
        """Atomically apply one bounded user mutation and persist its exact receipt."""

        self._validate_mutation(
            execution,
            create_record=create_record,
            profile=profile,
        )
        observed_at, persisted_at = self._completion_times(
            completed_at,
            execution=execution,
        )
        persisted_record = (
            create_record.model_copy(
                update={"created_at": persisted_at, "updated_at": persisted_at}
            )
            if create_record is not None
            else None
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
                    current = self._user_in_session(
                        execution.command.target.resource_id,
                        session=session,
                    )
                    outcome = UserMutationOutcome(
                        receipt=self._receipt(
                            execution,
                            status=ReceiptStatus.CANCELLED,
                            before_revision=(current.revision if current is not None else 0),
                            result_code="admin_user_command_expired",
                            completed_at=persisted_at,
                        ),
                        user=current,
                    )
                elif execution.command.operation == AdminConfigOperation.CREATE:
                    assert persisted_record is not None
                    outcome = self._create_user_mutation(
                        execution,
                        record=persisted_record,
                        completed_at=persisted_at,
                        session=session,
                    )
                elif execution.command.operation == AdminConfigOperation.REPLACE_PROFILE:
                    assert profile is not None
                    outcome = self._replace_profile_mutation(
                        execution,
                        profile=profile,
                        completed_at=persisted_at,
                        session=session,
                    )
                else:
                    outcome = self._set_active_mutation(
                        execution,
                        completed_at=persisted_at,
                        session=session,
                    )
                ledger_record = UserMutationLedgerRecord(
                    tenant_id=self._tenant_id,
                    idempotency_key=execution.command.idempotency_key,
                    execution_fingerprint=execution.semantic_fingerprint(),
                    execution=execution,
                    outcome=outcome,
                )
                ledger.insert_one(
                    user_mutation_ledger_document(ledger_record),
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
                        "admin user mutation replay is unavailable"
                    ) from replay_exc
                if replay is not None:
                    return replay
                raise AdminConfigMutationConflict(
                    "admin user transaction lost a race without a durable replay"
                ) from exc
            if isinstance(exc, IdentityRepositoryError):
                raise
            raise IdentityRepositoryError("admin user mutation storage is unavailable") from exc

    def _create_user_mutation(
        self,
        execution: AdminConfigExecution,
        *,
        record: UserRecord,
        completed_at: datetime,
        session: object,
    ) -> UserMutationOutcome:
        current = self._user_in_session(record.user_id, session=session)
        if current is not None:
            return UserMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.FAILED,
                    before_revision=current.revision,
                    result_code="admin_user_id_already_exists",
                    completed_at=completed_at,
                ),
                user=current,
            )
        email_owner = self._user_by_email_in_session(record.email, session=session)
        if email_owner is not None:
            return UserMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.FAILED,
                    before_revision=0,
                    result_code="admin_user_email_already_exists",
                    completed_at=completed_at,
                )
            )
        document = _encode_document(user_document_payload(record))
        document["_id"] = {
            "tenant_id": self._tenant_id,
            "user_id": record.user_id,
        }
        self._collection.insert_one(document, session=session)
        return UserMutationOutcome(
            receipt=self._receipt(
                execution,
                status=ReceiptStatus.COMPLETED,
                before_revision=0,
                after_revision=record.revision,
                result_fingerprint=record.canonical_fingerprint(),
                result_code="admin_user_create_completed",
                completed_at=completed_at,
            ),
            user=record,
        )

    def _replace_profile_mutation(
        self,
        execution: AdminConfigExecution,
        *,
        profile: UserProfileReplacement,
        completed_at: datetime,
        session: object,
    ) -> UserMutationOutcome:
        command = execution.command
        current = self._user_in_session(command.target.resource_id, session=session)
        if current is None:
            return UserMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.FAILED,
                    before_revision=0,
                    result_code="admin_user_not_found",
                    completed_at=completed_at,
                )
            )
        if current.revision != command.expected_revision:
            return UserMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.REJECTED_STALE,
                    before_revision=current.revision,
                    result_code="admin_user_revision_stale",
                    completed_at=completed_at,
                ),
                user=current,
            )
        unchanged = (
            current.country == profile.country
            and current.roles == profile.roles
            and current.turnover == profile.turnover
            and current.total_deposit == profile.total_deposit
        )
        if unchanged:
            return UserMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.FAILED,
                    before_revision=current.revision,
                    result_code="admin_user_profile_unchanged",
                    completed_at=completed_at,
                ),
                user=current,
            )
        document = self._collection.find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "user_id": current.user_id,
                    "revision": current.revision,
                    "email_normalized": current.email,
                    "created_at": current.created_at,
                },
            ),
            {
                "$set": {
                    "country": profile.country,
                    "roles": profile.roles,
                    "turnover": _encode_decimal(profile.turnover),
                    "total_deposit": _encode_decimal(profile.total_deposit),
                    "updated_at": completed_at,
                },
                "$inc": {"revision": 1},
            },
            return_document=True,
            session=session,
        )
        if document is None:
            raise AdminConfigMutationConflict("user profile compare-and-set lost a race")
        updated = self._record(self._tenant_id, document)
        if (
            updated.tenant_id != current.tenant_id
            or updated.user_id != current.user_id
            or updated.email != current.email
            or updated.created_at != current.created_at
            or updated.is_active is not current.is_active
            or updated.country != profile.country
            or updated.roles != profile.roles
            or updated.turnover != profile.turnover
            or updated.total_deposit != profile.total_deposit
            or updated.revision != current.revision + 1
            or updated.updated_at != completed_at
        ):
            raise RepositoryContractError(
                "user profile compare-and-set returned a contradictory record"
            )
        return UserMutationOutcome(
            receipt=self._receipt(
                execution,
                status=ReceiptStatus.COMPLETED,
                before_revision=current.revision,
                after_revision=updated.revision,
                result_fingerprint=updated.canonical_fingerprint(),
                result_code="admin_user_replace_profile_completed",
                completed_at=completed_at,
            ),
            user=updated,
        )

    def _set_active_mutation(
        self,
        execution: AdminConfigExecution,
        *,
        completed_at: datetime,
        session: object,
    ) -> UserMutationOutcome:
        command = execution.command
        current = self._user_in_session(command.target.resource_id, session=session)
        if current is None:
            return UserMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.FAILED,
                    before_revision=0,
                    result_code="admin_user_not_found",
                    completed_at=completed_at,
                )
            )
        if current.revision != command.expected_revision:
            return UserMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.REJECTED_STALE,
                    before_revision=current.revision,
                    result_code="admin_user_revision_stale",
                    completed_at=completed_at,
                ),
                user=current,
            )
        desired = command.desired_state
        assert desired is not None
        if current.is_active is desired:
            return UserMutationOutcome(
                receipt=self._receipt(
                    execution,
                    status=ReceiptStatus.FAILED,
                    before_revision=current.revision,
                    result_code="admin_user_active_state_unchanged",
                    completed_at=completed_at,
                ),
                user=current,
            )
        document = self._collection.find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "user_id": current.user_id,
                    "revision": current.revision,
                    "is_active": current.is_active,
                },
            ),
            {
                "$set": {"is_active": desired, "updated_at": completed_at},
                "$inc": {"revision": 1},
            },
            return_document=True,
            session=session,
        )
        if document is None:
            raise AdminConfigMutationConflict("user active-state compare-and-set lost a race")
        updated = self._record(self._tenant_id, document)
        if (
            updated.tenant_id != current.tenant_id
            or updated.user_id != current.user_id
            or updated.email != current.email
            or updated.created_at != current.created_at
            or updated.country != current.country
            or updated.roles != current.roles
            or updated.turnover != current.turnover
            or updated.total_deposit != current.total_deposit
            or updated.is_active is not desired
            or updated.revision != current.revision + 1
            or updated.updated_at != completed_at
        ):
            raise RepositoryContractError(
                "user active-state compare-and-set returned a contradictory record"
            )
        return UserMutationOutcome(
            receipt=self._receipt(
                execution,
                status=ReceiptStatus.COMPLETED,
                before_revision=current.revision,
                after_revision=updated.revision,
                result_fingerprint=updated.canonical_fingerprint(),
                result_code="admin_user_set_active_completed",
                completed_at=completed_at,
            ),
            user=updated,
        )

    def _validate_mutation(
        self,
        execution: AdminConfigExecution,
        *,
        create_record: UserRecord | None,
        profile: UserProfileReplacement | None,
    ) -> None:
        if not isinstance(execution, AdminConfigExecution):
            raise RepositoryContractError("admin user mutation requires a strict execution")
        command = execution.command
        if command.tenant_id != self._tenant_id or command.target.tenant_id != self._tenant_id:
            raise TenantScopeMismatch(self._tenant_id, command.tenant_id)
        if command.target.resource_kind != AdminConfigResourceKind.USER:
            raise RepositoryContractError("admin user execution targets another resource")
        if command.operation == AdminConfigOperation.CREATE:
            if not isinstance(create_record, UserRecord) or profile is not None:
                raise RepositoryContractError("admin user create requires only a strict record")
            assert_tenant_scope(self._tenant_id, create_record.tenant_id)
            if (
                create_record.user_id != command.target.resource_id
                or create_record.revision != 1
                or command.expected_revision != 0
                or command.desired_state is not None
                or command.payload_fingerprint
                != admin_user_create_payload_fingerprint(create_record)
            ):
                raise RepositoryContractError(
                    "admin user create record contradicts its command target"
                )
            return
        if command.operation == AdminConfigOperation.REPLACE_PROFILE:
            if (
                create_record is not None
                or not isinstance(profile, UserProfileReplacement)
                or command.desired_state is not None
                or command.payload_fingerprint
                != admin_user_profile_payload_fingerprint(profile)
            ):
                raise RepositoryContractError(
                    "admin user profile replacement contradicts its command"
                )
            return
        if command.operation == AdminConfigOperation.SET_ACTIVE:
            if (
                create_record is not None
                or profile is not None
                or type(command.desired_state) is not bool
                or command.payload_fingerprint
                != state_payload_fingerprint(
                    operation=AdminConfigOperation.SET_ACTIVE,
                    state=command.desired_state,
                )
            ):
                raise RepositoryContractError(
                    "admin user active-state change contradicts its command"
                )
            return
        raise RepositoryContractError("admin user operation is outside the bounded catalog")

    def _idempotent_replay(
        self,
        ledger: _Collection,
        execution: AdminConfigExecution,
        *,
        session: object | None,
    ) -> UserMutationOutcome | None:
        document = ledger.find_one(
            tenant_filter(
                self._tenant_id,
                {
                    "resource_kind": AdminConfigResourceKind.USER.value,
                    "idempotency_key": execution.command.idempotency_key,
                },
            ),
            session=session,
        )
        if document is None:
            return None
        expected_fingerprint = execution.semantic_fingerprint()
        if (
            document.get("resource_kind") != AdminConfigResourceKind.USER.value
            or document.get("execution_fingerprint") != expected_fingerprint
        ):
            raise AdminConfigIdempotencyConflict(
                "admin user idempotency key was reused"
            )
        record = user_mutation_ledger_from_document(document)
        if (
            record.tenant_id != self._tenant_id
            or record.execution_fingerprint != expected_fingerprint
        ):
            raise AdminConfigIdempotencyConflict(
                "admin user idempotency key was reused"
            )
        record.outcome.validate_for(execution)
        return record.outcome

    def _mutation_dependencies(self) -> tuple[_Client, _Collection]:
        if self._client is None or self._mutation_collection is None:
            raise IdentityRepositoryError("admin user mutation requires a transactional ledger")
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
                "admin user completion time must be timezone-aware"
            ) from exc
        if observed_at < execution.proposal.requested_at:
            raise RepositoryContractError("admin user completion cannot predate its proposal")
        return observed_at, _mongo_datetime(observed_at)

    def _user_in_session(
        self,
        user_id: str,
        *,
        session: object,
    ) -> UserRecord | None:
        document = self._collection.find_one(
            tenant_filter(self._tenant_id, {"user_id": user_id}),
            session=session,
        )
        return self._record(self._tenant_id, document) if document is not None else None

    def _user_by_email_in_session(
        self,
        email: str,
        *,
        session: object,
    ) -> UserRecord | None:
        document = self._collection.find_one(
            tenant_filter(self._tenant_id, {"email_normalized": email}),
            session=session,
        )
        return self._record(self._tenant_id, document) if document is not None else None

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

    def get_active_by_id(self, user_id: str) -> UserRecord:
        scoped_tenant_id = self._tenant_id
        safe_user_id = require_opaque_lookup_id(user_id, field_name="user_id")
        matches = self._find_at_most_two(tenant_filter(scoped_tenant_id, {"user_id": safe_user_id}))
        if not matches:
            raise UserNotFound(scoped_tenant_id, "user_id", safe_user_id)
        if len(matches) > 1:
            raise DuplicateUserId(scoped_tenant_id, safe_user_id)
        return self._active_record(scoped_tenant_id, matches[0])

    def get_by_id(self, user_id: str) -> UserRecord:
        """Return an admin-visible user regardless of its active state."""

        safe_user_id = require_opaque_lookup_id(user_id, field_name="user_id")
        matches = self._find_at_most_two(
            tenant_filter(self._tenant_id, {"user_id": safe_user_id})
        )
        if not matches:
            raise UserNotFound(self._tenant_id, "user_id", safe_user_id)
        if len(matches) > 1:
            raise DuplicateUserId(self._tenant_id, safe_user_id)
        return self._record(self._tenant_id, matches[0])

    def get_active_by_email(self, email: str) -> UserRecord:
        scoped_tenant_id = self._tenant_id
        try:
            normalized_email = normalize_email(email)
        except ValueError as exc:
            raise InvalidLookupKey("email") from exc
        matches = self._find_at_most_two(
            tenant_filter(scoped_tenant_id, {"email_normalized": normalized_email})
        )
        if not matches:
            raise UserNotFound(scoped_tenant_id, "email", normalized_email)
        if len(matches) > 1:
            raise DuplicateUserEmail(scoped_tenant_id, normalized_email)
        return self._active_record(scoped_tenant_id, matches[0])

    def list_page(
        self,
        *,
        after_user_id: str | None,
        limit: int,
    ) -> UserRecordPage:
        """List active and inactive users using a bounded, stable keyset."""

        if type(limit) is not int or not 1 <= limit <= 100:
            raise InvalidLookupKey("limit")
        query = tenant_filter(self._tenant_id)
        if after_user_id is not None:
            safe_cursor = require_opaque_lookup_id(
                after_user_id,
                field_name="after_user_id",
            )
            # The caller supplies only a validated scalar. The adapter owns the
            # Mongo operator and retains the mandatory tenant fence.
            query["user_id"] = {"$gt": safe_cursor}

        try:
            cursor = self._collection.find(
                query,
                sort=[("user_id", 1)],
                limit=limit + 1,
            )
            documents = list(islice(cursor, limit + 1))
        except Exception as exc:
            raise IdentityRepositoryError("user repository is unavailable") from exc
        try:
            records = tuple(self._record(self._tenant_id, document) for document in documents)
            has_more = len(records) > limit
            items = records[:limit]
            return UserRecordPage(
                tenant_id=self._tenant_id,
                items=items,
                next_after_user_id=items[-1].user_id if has_more else None,
            )
        except (TypeError, ValueError, ValidationError) as exc:
            raise RepositoryContractError("stored user page is invalid") from exc

    def search_by_email_prefix(
        self,
        *,
        email_prefix: str,
        limit: int,
    ) -> UserSearchResult:
        """Use one validated, anchored index range; never accept caller Mongo syntax."""

        if type(limit) is not int or not 1 <= limit <= 25:
            raise InvalidLookupKey("limit")
        try:
            prefix = normalize_email_prefix(email_prefix)
        except ValueError as exc:
            raise InvalidLookupKey("email_prefix") from exc
        query = tenant_filter(
            self._tenant_id,
            {"email_normalized": {"$gte": prefix, "$lt": prefix + "\uffff"}},
        )
        try:
            cursor = self._collection.find(
                query,
                sort=[("email_normalized", 1), ("user_id", 1)],
                limit=limit,
            )
            documents = list(islice(cursor, limit))
            records = tuple(self._record(self._tenant_id, item) for item in documents)
            return UserSearchResult(
                tenant_id=self._tenant_id,
                email_prefix=prefix,
                items=records,
            )
        except (TypeError, ValueError, ValidationError) as exc:
            raise RepositoryContractError("stored user search result is invalid") from exc
        except Exception as exc:
            raise IdentityRepositoryError("user repository is unavailable") from exc

    def _find_at_most_two(self, query: dict[str, object]) -> list[dict[str, object]]:
        try:
            return list(self._collection.find(query, limit=2))
        except Exception as exc:
            raise IdentityRepositoryError("user repository is unavailable") from exc

    @staticmethod
    def _record(tenant_id: str, document: dict[str, object]) -> UserRecord:
        try:
            record = user_from_document(_decode_document(document))
        except (TypeError, ValueError, ValidationError) as exc:
            raise RepositoryContractError("stored user document is invalid") from exc
        assert_tenant_scope(tenant_id, record.tenant_id)
        return record

    @classmethod
    def _active_record(cls, tenant_id: str, document: dict[str, object]) -> UserRecord:
        record = cls._record(tenant_id, document)
        if not record.is_active:
            raise InactiveUser(tenant_id, record.user_id)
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


def _encode_document(payload: dict[str, object]) -> dict[str, object]:
    document = dict(payload)
    document["turnover"] = _encode_decimal(document["turnover"])
    document["total_deposit"] = _encode_decimal(document["total_deposit"])
    return document


def _decode_document(payload: dict[str, object]) -> dict[str, object]:
    document = dict(payload)
    for field in ("turnover", "total_deposit"):
        value = document.get(field)
        to_decimal = getattr(value, "to_decimal", None)
        if callable(to_decimal):
            document[field] = to_decimal()
    return document


def _encode_decimal(value: object) -> object:
    if not isinstance(value, Decimal):
        return value
    try:
        from bson.decimal128 import Decimal128
    except (ImportError, ModuleNotFoundError):
        # A collection double can persist Decimal directly. A real PyMongo
        # collection brings bson.Decimal128 with the optional mongo extra.
        return value
    return Decimal128(value)
