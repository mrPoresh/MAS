from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Annotated, Literal, Protocol

from pydantic import Field, ValidationError, model_validator

from intent_platform.application.model_gateway import (
    ModelCallBudgetExceeded,
    ModelCallReservation,
)
from intent_platform.application.read_executor import ReadReservation
from intent_platform.domain.base import ContractModel, Fingerprint, OpaqueId
from intent_platform.domain.context import RunContext
from intent_platform.domain.limits import ExecutionLimits
from intent_platform.domain.run import RunUsage
from intent_platform.storage.tenant import (
    assert_tenant_scope,
    require_opaque_lookup_id,
    require_tenant_id,
)


class RunBudgetError(RuntimeError):
    """Base failure for the durable per-run reservation ledger."""


class RunBudgetNotInitialized(RunBudgetError):
    def __init__(self) -> None:
        super().__init__("run budget is not initialized")


class RunBudgetScopeMismatch(RunBudgetError):
    def __init__(self) -> None:
        super().__init__("run budget does not match the exact initialized scope")


class RunBudgetContractError(RunBudgetError):
    def __init__(self, message: str = "stored run budget contract is invalid") -> None:
        super().__init__(message)


class RunBudgetStorageError(RunBudgetError):
    def __init__(self) -> None:
        super().__init__("run budget storage operation failed")


class RunBudgetContentionError(RunBudgetError):
    def __init__(self) -> None:
        super().__init__("run budget reservation contention could not be resolved")


class ReadUsageBudgetExceeded(RunBudgetError):
    def __init__(self) -> None:
        super().__init__("read-call budget is exhausted")


class _Collection(Protocol):
    def insert_one(self, document: dict[str, object]) -> object: ...

    def find_one(self, query: dict[str, object]) -> Mapping[str, object] | None: ...

    def find_one_and_update(
        self,
        query: dict[str, object],
        update: dict[str, object],
        **kwargs: object,
    ) -> Mapping[str, object] | None: ...


class _StoredModelCallReservation(ContractModel):
    attempt_id: OpaqueId
    reserved_at: datetime

    @model_validator(mode="after")
    def require_utc_time(self) -> _StoredModelCallReservation:
        _utc_datetime(self.reserved_at, field_name="reserved_at")
        return self


class _StoredReadReservation(ContractModel):
    reservation_key: Fingerprint
    read_tool_calls: Annotated[int, Field(ge=1, le=4)]
    parallel_reads_observed: Annotated[int, Field(ge=1, le=4)]
    reserved_at: datetime

    @model_validator(mode="after")
    def require_utc_time(self) -> _StoredReadReservation:
        _utc_datetime(self.reserved_at, field_name="reserved_at")
        return self


class _StoredRunBudget(ContractModel):
    budget_schema_version: Literal["1.0"]
    budget_revision: Annotated[int, Field(ge=0)]
    tenant_id: OpaqueId
    run_id: OpaqueId
    conversation_id: OpaqueId
    turn_id: OpaqueId
    turn_fingerprint: Fingerprint
    context_fingerprint: Fingerprint
    limits: ExecutionLimits
    model_call_reservations: tuple[_StoredModelCallReservation, ...]
    read_reservations: tuple[_StoredReadReservation, ...]
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def validate_ledger(self) -> _StoredRunBudget:
        created_at = _utc_datetime(self.created_at, field_name="created_at")
        updated_at = _utc_datetime(self.updated_at, field_name="updated_at")
        if updated_at < created_at:
            raise ValueError("updated_at cannot precede created_at")
        expected_revision = len(self.model_call_reservations) + len(
            self.read_reservations
        )
        if self.budget_revision != expected_revision:
            raise ValueError("budget revision does not match append-only reservations")
        attempt_ids = tuple(item.attempt_id for item in self.model_call_reservations)
        if len(attempt_ids) != len(set(attempt_ids)):
            raise ValueError("model-call reservation IDs must be unique")
        read_keys = tuple(item.reservation_key for item in self.read_reservations)
        if len(read_keys) != len(set(read_keys)):
            raise ValueError("read reservation keys must be unique")
        if len(self.model_call_reservations) > self.limits.max_model_calls:
            raise ValueError("stored model reservations exceed the immutable limit")
        if (
            sum(item.read_tool_calls for item in self.read_reservations)
            > self.limits.max_read_tool_calls
        ):
            raise ValueError("stored read reservations exceed the immutable limit")
        if any(
            item.parallel_reads_observed > self.limits.max_parallel_read_tools
            for item in self.read_reservations
        ):
            raise ValueError("stored parallel reads exceed the immutable limit")
        return self


class MongoRunBudget:
    """Tenant-bound append-only CAS ledger for model and read reservations.

    The ledger lives in ``run_budgets``, not in ``runs``. They describe the same
    run but are different records: this one is opened before the run starts and
    appended to while it works, while a run record is written once at the end.
    Sharing a collection put a budget under the unique ``(tenant_id, turn_id)``
    index that a run record needs, so writing the record raised a duplicate key
    that ``record_run`` read as a redelivery and discarded - losing the run.

    The unique ``(tenant_id, run_id)`` index on ``run_budgets`` is required for
    concurrent initialization. Usage is always derived from the reservation
    records; ``budget_revision`` only guards compare-and-swap mutations.
    """

    _MAX_CAS_ATTEMPTS = 16

    #: The one collection a ledger may never live in. Run records claim a unique
    #: (tenant_id, turn_id) there, and a ledger arriving first takes that slot -
    #: so the record's insert fails as a duplicate and is discarded as a
    #: redelivery, losing the run silently.
    FORBIDDEN_COLLECTION = "runs"

    def __init__(self, collection: _Collection, *, tenant_id: str) -> None:
        name = getattr(collection, "name", None)
        if name == self.FORBIDDEN_COLLECTION:
            raise RunBudgetContractError(
                "a model-call ledger cannot share the runs collection"
            )
        self._collection = collection
        self._tenant_id = require_tenant_id(tenant_id)

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def initialize_run(self, context: RunContext, created_at: datetime) -> None:
        self._require_context(context)
        normalized_created_at = _utc_datetime(created_at, field_name="created_at")
        document = self._initial_document(context, normalized_created_at)
        try:
            self._collection.insert_one(document)
            return
        except Exception as exc:
            if not _is_duplicate_key_error(exc):
                raise RunBudgetStorageError() from None

        existing = self._load(context.run_id)
        self._assert_exact_context(existing, context)

    def reserve_call(
        self,
        *,
        tenant_id: OpaqueId,
        run_id: OpaqueId,
        attempt_id: OpaqueId,
        max_calls: int,
        reserved_at: datetime,
    ) -> ModelCallReservation:
        assert_tenant_scope(self._tenant_id, tenant_id)
        safe_run_id = require_opaque_lookup_id(run_id, field_name="run_id")
        safe_attempt_id = require_opaque_lookup_id(attempt_id, field_name="attempt_id")
        safe_max_calls = _positive_int(
            max_calls,
            field_name="max_calls",
            ceiling=ExecutionLimits.PLATFORM_MAX_MODEL_CALLS,
        )
        normalized_reserved_at = _utc_datetime(
            reserved_at,
            field_name="reserved_at",
        )

        for _ in range(self._MAX_CAS_ATTEMPTS):
            current = self._load(safe_run_id)
            self._assert_model_scope(current, safe_run_id, safe_max_calls)
            existing_index = _model_reservation_index(current, safe_attempt_id)
            if existing_index is not None:
                existing = current.model_call_reservations[existing_index]
                return ModelCallReservation(
                    tenant_id=self._tenant_id,
                    run_id=safe_run_id,
                    attempt_id=existing.attempt_id,
                    call_number=existing_index + 1,
                    reserved_at=existing.reserved_at,
                    replayed=True,
                )
            if len(current.model_call_reservations) >= safe_max_calls:
                raise ModelCallBudgetExceeded("model-call budget is exhausted")

            record = {
                "attempt_id": safe_attempt_id,
                "reserved_at": normalized_reserved_at,
            }
            updated = self._compare_and_append(
                current,
                array_field="model_call_reservations",
                record=record,
                reserved_at=normalized_reserved_at,
            )
            if updated is None:
                continue
            self._assert_model_scope(updated, safe_run_id, safe_max_calls)
            updated_index = _model_reservation_index(updated, safe_attempt_id)
            if updated_index is None:
                raise RunBudgetContractError()
            stored = updated.model_call_reservations[updated_index]
            return ModelCallReservation(
                tenant_id=self._tenant_id,
                run_id=safe_run_id,
                attempt_id=stored.attempt_id,
                call_number=updated_index + 1,
                reserved_at=stored.reserved_at,
            )
        raise RunBudgetContentionError()

    def reserved_calls(self, *, tenant_id: OpaqueId, run_id: OpaqueId) -> int:
        assert_tenant_scope(self._tenant_id, tenant_id)
        safe_run_id = require_opaque_lookup_id(run_id, field_name="run_id")
        current = self._load(safe_run_id)
        self._assert_model_scope(
            current,
            safe_run_id,
            current.limits.max_model_calls,
        )
        return len(current.model_call_reservations)

    def reserve_reads(
        self,
        context: RunContext,
        *,
        reservation_key: Fingerprint,
        read_tool_calls: int,
        parallel_reads_observed: int,
    ) -> ReadReservation:
        self._require_context(context)
        safe_key = _fingerprint(reservation_key, field_name="reservation_key")
        safe_read_calls = _positive_int(
            read_tool_calls,
            field_name="read_tool_calls",
            ceiling=ExecutionLimits.PLATFORM_MAX_READ_CALLS,
        )
        safe_parallel_reads = _positive_int(
            parallel_reads_observed,
            field_name="parallel_reads_observed",
            ceiling=ExecutionLimits.PLATFORM_MAX_PARALLEL_READS,
        )
        if safe_parallel_reads > safe_read_calls:
            raise RunBudgetContractError(
                "parallel_reads_observed cannot exceed read_tool_calls"
            )

        for _ in range(self._MAX_CAS_ATTEMPTS):
            current = self._load(context.run_id)
            self._assert_exact_context(current, context)
            existing = _read_reservation(current, safe_key)
            if existing is not None:
                if (
                    existing.read_tool_calls != safe_read_calls
                    or existing.parallel_reads_observed != safe_parallel_reads
                ):
                    raise RunBudgetContractError(
                        "read reservation replay changed its exact usage delta"
                    )
                return self._read_ack(current, existing, replayed=True)

            usage = _usage(current)
            if (
                usage.read_tool_calls + safe_read_calls
                > current.limits.max_read_tool_calls
                or safe_parallel_reads > current.limits.max_parallel_read_tools
            ):
                raise ReadUsageBudgetExceeded()

            reserved_at = datetime.now(UTC)
            record = {
                "reservation_key": safe_key,
                "read_tool_calls": safe_read_calls,
                "parallel_reads_observed": safe_parallel_reads,
                "reserved_at": reserved_at,
            }
            updated = self._compare_and_append(
                current,
                array_field="read_reservations",
                record=record,
                reserved_at=reserved_at,
            )
            if updated is None:
                continue
            self._assert_exact_context(updated, context)
            stored = _read_reservation(updated, safe_key)
            if stored is None:
                raise RunBudgetContractError()
            if (
                stored.read_tool_calls != safe_read_calls
                or stored.parallel_reads_observed != safe_parallel_reads
            ):
                raise RunBudgetContractError()
            return self._read_ack(updated, stored, replayed=False)
        raise RunBudgetContentionError()

    def _require_context(self, context: RunContext) -> None:
        if not isinstance(context, RunContext):
            raise RunBudgetContractError("run budget requires a strict RunContext")
        assert_tenant_scope(self._tenant_id, context.tenant_id)

    def _initial_document(
        self,
        context: RunContext,
        created_at: datetime,
    ) -> dict[str, object]:
        return {
            "budget_schema_version": "1.0",
            "budget_revision": 0,
            "tenant_id": self._tenant_id,
            "run_id": context.run_id,
            "conversation_id": context.conversation_id,
            "turn_id": context.turn_id,
            "turn_fingerprint": context.turn_fingerprint,
            "context_fingerprint": context.canonical_fingerprint(),
            "limits": context.limits.model_dump(mode="python"),
            "model_call_reservations": [],
            "read_reservations": [],
            "created_at": created_at,
            "updated_at": created_at,
        }

    def _load(self, run_id: str) -> _StoredRunBudget:
        try:
            document = self._collection.find_one(
                {"tenant_id": self._tenant_id, "run_id": run_id}
            )
        except Exception:
            raise RunBudgetStorageError() from None
        if document is None:
            raise RunBudgetNotInitialized()
        return _parse_document(document)

    def _compare_and_append(
        self,
        current: _StoredRunBudget,
        *,
        array_field: Literal["model_call_reservations", "read_reservations"],
        record: dict[str, object],
        reserved_at: datetime,
    ) -> _StoredRunBudget | None:
        query = _cas_query(current)
        update: dict[str, object] = {
            "$push": {array_field: record},
            "$inc": {"budget_revision": 1},
            "$max": {"updated_at": reserved_at},
        }
        try:
            document = self._collection.find_one_and_update(
                query,
                update,
                return_document=True,
            )
        except Exception:
            raise RunBudgetStorageError() from None
        if document is None:
            return None
        return _parse_document(document)

    @staticmethod
    def _assert_model_scope(
        stored: _StoredRunBudget,
        run_id: str,
        max_calls: int,
    ) -> None:
        if stored.run_id != run_id or stored.limits.max_model_calls != max_calls:
            raise RunBudgetScopeMismatch()

    @staticmethod
    def _assert_exact_context(
        stored: _StoredRunBudget,
        context: RunContext,
    ) -> None:
        if (
            stored.tenant_id != context.tenant_id
            or stored.run_id != context.run_id
            or stored.conversation_id != context.conversation_id
            or stored.turn_id != context.turn_id
            or stored.turn_fingerprint != context.turn_fingerprint
            or stored.context_fingerprint != context.canonical_fingerprint()
            or stored.limits != context.limits
        ):
            raise RunBudgetScopeMismatch()

    def _read_ack(
        self,
        stored_run: _StoredRunBudget,
        reservation: _StoredReadReservation,
        *,
        replayed: bool,
    ) -> ReadReservation:
        return ReadReservation(
            tenant_id=self._tenant_id,
            run_id=stored_run.run_id,
            reservation_key=reservation.reservation_key,
            read_tool_calls=reservation.read_tool_calls,
            parallel_reads_observed=reservation.parallel_reads_observed,
            usage=_usage(stored_run),
            replayed=replayed,
        )


def _parse_document(document: Mapping[str, object]) -> _StoredRunBudget:
    required = (
        "budget_schema_version",
        "budget_revision",
        "tenant_id",
        "run_id",
        "conversation_id",
        "turn_id",
        "turn_fingerprint",
        "context_fingerprint",
        "limits",
        "model_call_reservations",
        "read_reservations",
        "created_at",
        "updated_at",
    )
    try:
        payload = {key: document[key] for key in required}
        payload["model_call_reservations"] = tuple(
            _mapping_items(payload["model_call_reservations"])
        )
        payload["read_reservations"] = tuple(
            _mapping_items(payload["read_reservations"])
        )
        return _StoredRunBudget.model_validate(payload)
    except (KeyError, TypeError, ValueError, ValidationError):
        raise RunBudgetContractError() from None


def _mapping_items(value: object) -> tuple[Mapping[str, object], ...]:
    if not isinstance(value, (list, tuple)):
        raise TypeError("reservation ledger must be an array")
    if any(not isinstance(item, Mapping) for item in value):
        raise TypeError("reservation ledger entries must be documents")
    return tuple(item for item in value if isinstance(item, Mapping))


def _cas_query(stored: _StoredRunBudget) -> dict[str, object]:
    return {
        "budget_schema_version": stored.budget_schema_version,
        "budget_revision": stored.budget_revision,
        "tenant_id": stored.tenant_id,
        "run_id": stored.run_id,
        "conversation_id": stored.conversation_id,
        "turn_id": stored.turn_id,
        "turn_fingerprint": stored.turn_fingerprint,
        "context_fingerprint": stored.context_fingerprint,
        "limits": stored.limits.model_dump(mode="python"),
        "model_call_reservations": [
            item.model_dump(mode="python") for item in stored.model_call_reservations
        ],
        "read_reservations": [
            item.model_dump(mode="python") for item in stored.read_reservations
        ],
    }


def _usage(stored: _StoredRunBudget) -> RunUsage:
    return RunUsage(
        model_calls=len(stored.model_call_reservations),
        read_tool_calls=sum(
            reservation.read_tool_calls for reservation in stored.read_reservations
        ),
        max_parallel_reads_observed=max(
            (
                reservation.parallel_reads_observed
                for reservation in stored.read_reservations
            ),
            default=0,
        ),
    )


def _model_reservation_index(
    stored: _StoredRunBudget,
    attempt_id: str,
) -> int | None:
    return next(
        (
            index
            for index, reservation in enumerate(stored.model_call_reservations)
            if reservation.attempt_id == attempt_id
        ),
        None,
    )


def _read_reservation(
    stored: _StoredRunBudget,
    reservation_key: str,
) -> _StoredReadReservation | None:
    return next(
        (
            reservation
            for reservation in stored.read_reservations
            if reservation.reservation_key == reservation_key
        ),
        None,
    )


def _positive_int(value: object, *, field_name: str, ceiling: int) -> int:
    if type(value) is not int or not 1 <= value <= ceiling:
        raise RunBudgetContractError(
            f"{field_name} must remain within its platform ceiling"
        )
    return value


def _fingerprint(value: object, *, field_name: str) -> str:
    if (
        type(value) is not str
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise RunBudgetContractError(f"{field_name} must be an exact fingerprint")
    return value


def _utc_datetime(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise RunBudgetContractError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _is_duplicate_key_error(exc: Exception) -> bool:
    return getattr(exc, "code", None) == 11000 or type(exc).__name__ == "DuplicateKeyError"
