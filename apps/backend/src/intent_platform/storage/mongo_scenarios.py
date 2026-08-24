from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from itertools import islice
from time import sleep
from typing import Any, Protocol

from pydantic import TypeAdapter, ValidationError

from intent_platform.application.scenario_versions import (
    ScenarioAssignment,
    ScenarioAssignmentKey,
    ScenarioIdempotencyConflict,
    ScenarioLifecycleLedgerRecord,
    ScenarioRuntimeLane,
    ScenarioStoreContractError,
    ScenarioStoreError,
    ScenarioStoreScopeMismatch,
    ScenarioVersionConflict,
    ScenarioVersionPage,
    ScenarioVersionProvenance,
    ScenarioVersionRecord,
    immutable_scenario_definition,
    require_lane_compatible_definition,
    scenario_version_provenance_for_lane,
)
from intent_platform.domain.base import UtcDateTime, VersionedRef
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.domain.scenario_lifecycle import (
    ScenarioLifecycleExecution,
    ScenarioLifecycleOperation,
    ScenarioLifecycleReceipt,
    expected_scenario_receipt_id,
)
from intent_platform.domain.scenarios import (
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
)
from intent_platform.storage.scenario_codec import (
    scenario_assignment_document,
    scenario_assignment_from_document,
    scenario_lifecycle_document,
    scenario_lifecycle_from_document,
    scenario_ref_key,
    scenario_version_document,
    scenario_version_from_document,
)
from intent_platform.storage.tenant import require_tenant_id, tenant_filter

_VERSIONS = "scenario_versions"
_ASSIGNMENTS = "scenario_assignments"
_LIFECYCLE = "scenario_lifecycle_receipts"
_ASSIGNMENT_KEY = TypeAdapter(ScenarioAssignmentKey)
_UTC_DATETIME = TypeAdapter(UtcDateTime)
_RACE_REPLAY_ATTEMPTS = 5
_RACE_REPLAY_DELAY_SECONDS = 0.01


class _Collection(Protocol):
    def find_one(
        self,
        query: Mapping[str, Any],
        *,
        session: object | None = ...,
    ) -> dict[str, Any] | None: ...

    def find(self, query: Mapping[str, Any], **kwargs: object) -> Any: ...

    def insert_one(
        self,
        document: Mapping[str, Any],
        *,
        session: object | None = ...,
    ) -> object: ...

    def find_one_and_update(
        self,
        query: Mapping[str, Any],
        update: Mapping[str, Any],
        *,
        return_document: bool = ...,
        session: object | None = ...,
    ) -> dict[str, Any] | None: ...


class _Database(Protocol):
    def __getitem__(self, name: str) -> _Collection: ...


class _Session(AbstractContextManager["_Session"], Protocol):
    def start_transaction(self) -> AbstractContextManager[object]: ...


class _Client(Protocol):
    def start_session(self) -> _Session: ...


class MongoScenarioVersionRepository:
    """Strict tenant/assignment-scoped durable scenario read side.

    Resolution has no fallback. The exact pinned ref must also be the current
    assignment, and the assignment must pin the same state revision that is
    still Active and Published in the version collection.
    """

    def __init__(
        self,
        database: _Database,
        client: _Client,
        *,
        tenant_id: str,
        assignment_key: str,
    ) -> None:
        self._database = database
        self._client = client
        self._tenant_id = require_tenant_id(tenant_id)
        try:
            self._assignment_key = _ASSIGNMENT_KEY.validate_python(
                assignment_key,
                strict=True,
            )
        except ValidationError as exc:
            raise ValueError("assignment_key is invalid") from exc
        try:
            self._lane = ScenarioRuntimeLane(self._assignment_key)
        except ValueError as exc:
            raise ValueError("assignment_key is not a supported runtime lane") from exc
        self._provenance = scenario_version_provenance_for_lane(self._lane)

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    @property
    def assignment_key(self) -> str:
        return self._assignment_key

    @property
    def lane(self) -> ScenarioRuntimeLane:
        return self._lane

    @property
    def provenance(self) -> ScenarioVersionProvenance:
        return self._provenance

    def get_version(self, scenario_ref: VersionedRef) -> ScenarioVersionRecord | None:
        safe_key = scenario_ref_key(scenario_ref)
        try:
            document = self._database[_VERSIONS].find_one(
                tenant_filter(
                    self._tenant_id,
                    {"lane": self._lane.value, "scenario_key": safe_key},
                )
            )
        except ScenarioStoreError:
            raise
        except Exception as exc:
            raise ScenarioStoreError("scenario version storage is unavailable") from exc
        if document is None:
            return None
        return self._decode_version(document)

    def list_versions(
        self,
        *,
        after_scenario_ref: VersionedRef | None,
        limit: int,
    ) -> ScenarioVersionPage:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("scenario version page limit must be in [1, 100]")
        query = tenant_filter(self._tenant_id, {"lane": self._lane.value})
        if after_scenario_ref is not None:
            query["scenario_key"] = {"$gt": scenario_ref_key(after_scenario_ref)}
        try:
            documents = list(
                islice(
                    self._database[_VERSIONS].find(
                        query,
                        sort=[("scenario_key", 1)],
                        limit=limit + 1,
                    ),
                    limit + 1,
                )
            )
        except ScenarioStoreError:
            raise
        except Exception as exc:
            raise ScenarioStoreError("scenario version storage is unavailable") from exc
        records = tuple(self._decode_version(document) for document in documents)
        has_more = len(records) > limit
        items = records[:limit]
        return ScenarioVersionPage(
            tenant_id=self._tenant_id,
            lane=self._lane,
            items=items,
            next_after_scenario_ref=items[-1].scenario_ref if has_more else None,
        )

    def get_active_assignment(self) -> ScenarioAssignment | None:
        try:
            document = self._database[_ASSIGNMENTS].find_one(
                tenant_filter(
                    self._tenant_id,
                    {"assignment_key": self._assignment_key},
                )
            )
        except ScenarioStoreError:
            raise
        except Exception as exc:
            raise ScenarioStoreError("scenario assignment storage is unavailable") from exc
        if document is None:
            return None
        assignment = self._decode_assignment(document)
        if assignment.scenario_ref is None:
            return None
        return assignment

    def get_active_definition(self) -> ScenarioDefinition | None:
        assignment = self.get_active_assignment()
        if assignment is None or assignment.scenario_ref is None:
            return None
        record = self.get_version(assignment.scenario_ref)
        if not self._assignment_matches_record(assignment, record):
            return None
        assert record is not None
        return record.resolved_definition()

    def get_pinned(
        self,
        *,
        tenant_id: str,
        scenario_ref: VersionedRef,
    ) -> ScenarioDefinition | None:
        if require_tenant_id(tenant_id) != self._tenant_id:
            raise ScenarioStoreScopeMismatch(
                "scenario lookup crossed the repository tenant scope"
            )
        assignment = self.get_active_assignment()
        if (
            assignment is None
            or assignment.scenario_ref is None
            or assignment.scenario_ref != scenario_ref
        ):
            return None
        record = self.get_version(scenario_ref)
        if not self._assignment_matches_record(assignment, record):
            return None
        assert record is not None
        return record.resolved_definition()

    def execute_lifecycle(
        self,
        execution: ScenarioLifecycleExecution,
        *,
        definition: ScenarioDefinition | None,
        completed_at: datetime,
    ) -> ScenarioLifecycleReceipt:
        """Execute one authorized command and persist its receipt atomically."""

        self._validate_execution(execution, definition=definition)
        try:
            exact_observed_at = _UTC_DATETIME.validate_python(completed_at, strict=True)
        except ValidationError as exc:
            raise ScenarioStoreContractError(
                "scenario lifecycle completion time must be timezone-aware"
            ) from exc
        if exact_observed_at < execution.proposal.requested_at:
            raise ScenarioStoreContractError(
                "scenario lifecycle completion cannot predate its proposal"
            )
        command_expired = exact_observed_at > execution.command.deadline_at
        persisted_at = _mongo_datetime(exact_observed_at)

        try:
            with self._client.start_session() as session, session.start_transaction():
                replay = self._idempotent_replay(execution, session=session)
                if replay is not None:
                    return replay
                if command_expired:
                    receipt = self._receipt(
                        execution,
                        status=ReceiptStatus.CANCELLED,
                        before_revision=self._observed_revision(
                            execution.command.scenario_ref,
                            session=session,
                        ),
                        result_code="scenario_command_expired",
                        completed_at=persisted_at,
                    )
                else:
                    receipt = self._apply_lifecycle(
                        execution,
                        definition=definition,
                        completed_at=persisted_at,
                        session=session,
                    )
                self._record_lifecycle(execution, receipt, session=session)
                return receipt
        except ScenarioIdempotencyConflict:
            raise
        except ScenarioVersionConflict:
            replay = self._idempotent_replay_after_race(execution)
            if replay is not None:
                return replay
            raise
        except ScenarioStoreError:
            raise
        except Exception as exc:
            if _is_duplicate_key_error(exc):
                replay = self._idempotent_replay_after_race(execution)
                if replay is not None:
                    return replay
                raise ScenarioVersionConflict(
                    "scenario lifecycle mutation lost a unique-key race"
                ) from exc
            if _is_transaction_conflict(exc):
                replay = self._idempotent_replay_after_race(execution)
                if replay is not None:
                    return replay
                raise ScenarioVersionConflict(
                    "scenario lifecycle transaction lost a concurrent race"
                ) from exc
            raise ScenarioStoreError("scenario lifecycle storage is unavailable") from exc

    def _validate_execution(
        self,
        execution: ScenarioLifecycleExecution,
        *,
        definition: ScenarioDefinition | None,
    ) -> None:
        if not isinstance(execution, ScenarioLifecycleExecution):
            raise ScenarioStoreContractError(
                "scenario mutation requires a strict lifecycle execution"
            )
        if execution.proposal.tenant_id != self._tenant_id:
            raise ScenarioStoreScopeMismatch(
                "scenario lifecycle execution crossed the repository tenant"
            )
        operation = execution.command.operation
        if operation == ScenarioLifecycleOperation.CREATE_DRAFT:
            if not isinstance(definition, ScenarioDefinition):
                raise ScenarioStoreContractError(
                    "create-draft execution requires its strict definition"
                )
            if (
                definition.tenant_id != self._tenant_id
                or definition.scenario_ref != execution.command.scenario_ref
            ):
                raise ScenarioStoreScopeMismatch(
                    "create-draft definition crossed its execution scope"
                )
            if (
                definition.lifecycle_status != ScenarioLifecycleStatus.INACTIVE
                or definition.publication_status != ScenarioPublicationStatus.DRAFT
            ):
                raise ScenarioStoreContractError(
                    "create-draft definition must remain inactive and unpublished"
                )
            require_lane_compatible_definition(
                definition,
                lane=self._lane,
                provenance=self._provenance,
            )
            if (
                definition.canonical_fingerprint()
                != execution.proposal.definition_fingerprint
            ):
                raise ScenarioStoreContractError(
                    "create-draft definition fingerprint differs from its proposal"
                )
        elif definition is not None:
            raise ScenarioStoreContractError(
                "scenario transition execution cannot replace immutable content"
            )

    def _idempotent_replay(
        self,
        execution: ScenarioLifecycleExecution,
        *,
        session: object,
    ) -> ScenarioLifecycleReceipt | None:
        document = self._database[_LIFECYCLE].find_one(
            tenant_filter(
                self._tenant_id,
                {
                    "lane": self._lane.value,
                    "idempotency_key": execution.command.idempotency_key,
                },
            ),
            session=session,
        )
        if document is None:
            return None
        record = scenario_lifecycle_from_document(document)
        if (
            record.tenant_id != self._tenant_id
            or record.lane != self._lane
            or record.stable_execution_fingerprint
            != execution.stable_fingerprint()
        ):
            raise ScenarioIdempotencyConflict(
                "scenario lifecycle idempotency key was reused"
            )
        return record.receipt

    def _idempotent_replay_after_race(
        self,
        execution: ScenarioLifecycleExecution,
    ) -> ScenarioLifecycleReceipt | None:
        """Absorb an exact concurrent winner once its transaction is visible."""

        for attempt in range(_RACE_REPLAY_ATTEMPTS):
            try:
                replay = self._idempotent_replay(execution, session=None)
            except (ScenarioIdempotencyConflict, ScenarioStoreError):
                raise
            except Exception as exc:
                raise ScenarioStoreError(
                    "scenario lifecycle replay storage is unavailable"
                ) from exc
            if replay is not None:
                return replay
            if attempt + 1 < _RACE_REPLAY_ATTEMPTS:
                sleep(_RACE_REPLAY_DELAY_SECONDS)
        return None

    def _apply_lifecycle(
        self,
        execution: ScenarioLifecycleExecution,
        *,
        definition: ScenarioDefinition | None,
        completed_at: datetime,
        session: object,
    ) -> ScenarioLifecycleReceipt:
        operation = execution.command.operation
        if operation == ScenarioLifecycleOperation.CREATE_DRAFT:
            assert definition is not None
            return self._create_draft(
                execution,
                definition=definition,
                completed_at=completed_at,
                session=session,
            )
        if operation == ScenarioLifecycleOperation.PUBLISH:
            return self._publish(
                execution,
                completed_at=completed_at,
                session=session,
            )
        if operation in (
            ScenarioLifecycleOperation.ACTIVATE,
            ScenarioLifecycleOperation.ROLLBACK,
        ):
            return self._activate(
                execution,
                completed_at=completed_at,
                session=session,
            )
        if operation == ScenarioLifecycleOperation.REVOKE:
            return self._revoke(
                execution,
                completed_at=completed_at,
                session=session,
            )
        raise ScenarioStoreContractError("unknown scenario lifecycle operation")

    def _create_draft(
        self,
        execution: ScenarioLifecycleExecution,
        *,
        definition: ScenarioDefinition,
        completed_at: datetime,
        session: object,
    ) -> ScenarioLifecycleReceipt:
        existing = self._version_in_session(definition.scenario_ref, session=session)
        if existing is not None:
            return self._receipt(
                execution,
                status=ReceiptStatus.FAILED,
                before_revision=existing.state_revision,
                result_code="scenario_version_already_exists",
                completed_at=completed_at,
            )
        immutable = immutable_scenario_definition(definition)
        record = ScenarioVersionRecord(
            tenant_id=self._tenant_id,
            lane=self._lane,
            provenance=self._provenance,
            definition=immutable,
            definition_fingerprint=immutable.canonical_fingerprint(),
            lifecycle_status=ScenarioLifecycleStatus.INACTIVE,
            publication_status=ScenarioPublicationStatus.DRAFT,
            state_revision=1,
            created_at=completed_at,
            updated_at=completed_at,
        )
        self._database[_VERSIONS].insert_one(
            scenario_version_document(record),
            session=session,
        )
        return self._completed_receipt(execution, before_revision=0, result=record)

    def _publish(
        self,
        execution: ScenarioLifecycleExecution,
        *,
        completed_at: datetime,
        session: object,
    ) -> ScenarioLifecycleReceipt:
        current = self._version_in_session(
            execution.command.scenario_ref,
            session=session,
        )
        rejected = self._transition_precondition_receipt(
            execution,
            current,
            completed_at=completed_at,
        )
        if rejected is not None:
            return rejected
        assert current is not None
        if (
            current.lifecycle_status != ScenarioLifecycleStatus.INACTIVE
            or current.publication_status != ScenarioPublicationStatus.DRAFT
        ):
            return self._receipt(
                execution,
                status=ReceiptStatus.FAILED,
                before_revision=current.state_revision,
                result_code="scenario_publish_transition_invalid",
                completed_at=completed_at,
            )
        updated = self._update_version_state(
            current,
            lifecycle_status=ScenarioLifecycleStatus.INACTIVE,
            publication_status=ScenarioPublicationStatus.PUBLISHED,
            completed_at=completed_at,
            session=session,
        )
        return self._completed_receipt(
            execution,
            before_revision=current.state_revision,
            result=updated,
        )

    def _activate(
        self,
        execution: ScenarioLifecycleExecution,
        *,
        completed_at: datetime,
        session: object,
    ) -> ScenarioLifecycleReceipt:
        target = self._version_in_session(
            execution.command.scenario_ref,
            session=session,
        )
        rejected = self._transition_precondition_receipt(
            execution,
            target,
            completed_at=completed_at,
        )
        if rejected is not None:
            return rejected
        assert target is not None
        if (
            target.lifecycle_status != ScenarioLifecycleStatus.INACTIVE
            or target.publication_status != ScenarioPublicationStatus.PUBLISHED
        ):
            return self._receipt(
                execution,
                status=ReceiptStatus.FAILED,
                before_revision=target.state_revision,
                result_code="scenario_activation_target_invalid",
                completed_at=completed_at,
            )

        assignment = self._assignment_in_session(session=session)
        operation = execution.command.operation
        if assignment is None and operation == ScenarioLifecycleOperation.ROLLBACK:
            return self._receipt(
                execution,
                status=ReceiptStatus.FAILED,
                before_revision=target.state_revision,
                result_code="scenario_rollback_requires_active_assignment",
                completed_at=completed_at,
            )
        if assignment is not None and assignment.scenario_ref == target.scenario_ref:
            return self._receipt(
                execution,
                status=ReceiptStatus.FAILED,
                before_revision=target.state_revision,
                result_code="scenario_version_already_active",
                completed_at=completed_at,
            )

        if assignment is not None:
            if assignment.scenario_ref is None:
                raise ScenarioStoreContractError(
                    "durable active assignment cannot contain an empty ref"
                )
            previous = self._version_in_session(
                assignment.scenario_ref,
                session=session,
            )
            if (
                previous is None
                or previous.state_revision != assignment.scenario_state_revision
                or previous.lifecycle_status != ScenarioLifecycleStatus.ACTIVE
                or previous.publication_status != ScenarioPublicationStatus.PUBLISHED
            ):
                raise ScenarioStoreContractError(
                    "active scenario assignment differs from its version state"
                )
            target_order = _version_order_key(target)
            active_order = _version_order_key(previous)
            if (
                operation == ScenarioLifecycleOperation.ACTIVATE
                and target_order <= active_order
            ):
                return self._receipt(
                    execution,
                    status=ReceiptStatus.FAILED,
                    before_revision=target.state_revision,
                    result_code="scenario_activation_direction_invalid",
                    completed_at=completed_at,
                )
            if (
                operation == ScenarioLifecycleOperation.ROLLBACK
                and target_order >= active_order
            ):
                return self._receipt(
                    execution,
                    status=ReceiptStatus.FAILED,
                    before_revision=target.state_revision,
                    result_code="scenario_rollback_direction_invalid",
                    completed_at=completed_at,
                )
            self._update_version_state(
                previous,
                lifecycle_status=ScenarioLifecycleStatus.INACTIVE,
                publication_status=ScenarioPublicationStatus.PUBLISHED,
                completed_at=completed_at,
                session=session,
            )

        active = self._update_version_state(
            target,
            lifecycle_status=ScenarioLifecycleStatus.ACTIVE,
            publication_status=ScenarioPublicationStatus.PUBLISHED,
            completed_at=completed_at,
            session=session,
        )
        self._switch_assignment(
            assignment,
            active,
            completed_at=completed_at,
            session=session,
        )
        return self._completed_receipt(
            execution,
            before_revision=target.state_revision,
            result=active,
        )

    def _revoke(
        self,
        execution: ScenarioLifecycleExecution,
        *,
        completed_at: datetime,
        session: object,
    ) -> ScenarioLifecycleReceipt:
        current = self._version_in_session(
            execution.command.scenario_ref,
            session=session,
        )
        rejected = self._transition_precondition_receipt(
            execution,
            current,
            completed_at=completed_at,
        )
        if rejected is not None:
            return rejected
        assert current is not None
        assignment = self._assignment_in_session(session=session)
        if (
            current.lifecycle_status == ScenarioLifecycleStatus.ACTIVE
            or (assignment is not None and assignment.scenario_ref == current.scenario_ref)
        ):
            return self._receipt(
                execution,
                status=ReceiptStatus.FAILED,
                before_revision=current.state_revision,
                result_code="active_scenario_requires_switch_before_revoke",
                completed_at=completed_at,
            )
        if (
            current.lifecycle_status != ScenarioLifecycleStatus.INACTIVE
            or current.publication_status != ScenarioPublicationStatus.PUBLISHED
        ):
            return self._receipt(
                execution,
                status=ReceiptStatus.FAILED,
                before_revision=current.state_revision,
                result_code="scenario_revoke_transition_invalid",
                completed_at=completed_at,
            )
        revoked = self._update_version_state(
            current,
            lifecycle_status=ScenarioLifecycleStatus.REVOKED,
            publication_status=ScenarioPublicationStatus.PUBLISHED,
            completed_at=completed_at,
            session=session,
        )
        return self._completed_receipt(
            execution,
            before_revision=current.state_revision,
            result=revoked,
        )

    def _transition_precondition_receipt(
        self,
        execution: ScenarioLifecycleExecution,
        current: ScenarioVersionRecord | None,
        *,
        completed_at: datetime,
    ) -> ScenarioLifecycleReceipt | None:
        expected = execution.command.expected_revision
        assert expected is not None
        if current is None:
            return self._receipt(
                execution,
                status=ReceiptStatus.FAILED,
                before_revision=0,
                result_code="scenario_version_not_found",
                completed_at=completed_at,
            )
        if current.state_revision != expected:
            return self._receipt(
                execution,
                status=ReceiptStatus.REJECTED_STALE,
                before_revision=current.state_revision,
                result_code="scenario_state_revision_stale",
                completed_at=completed_at,
            )
        return None

    def _update_version_state(
        self,
        current: ScenarioVersionRecord,
        *,
        lifecycle_status: ScenarioLifecycleStatus,
        publication_status: ScenarioPublicationStatus,
        completed_at: datetime,
        session: object,
    ) -> ScenarioVersionRecord:
        document = self._database[_VERSIONS].find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "lane": self._lane.value,
                    "scenario_key": scenario_ref_key(current.scenario_ref),
                    "state_revision": current.state_revision,
                    "lifecycle_status": current.lifecycle_status.value,
                    "publication_status": current.publication_status.value,
                },
            ),
            {
                "$set": {
                    "lifecycle_status": lifecycle_status.value,
                    "publication_status": publication_status.value,
                    "updated_at": completed_at,
                },
                "$inc": {"state_revision": 1},
            },
            return_document=True,
            session=session,
        )
        if document is None:
            raise ScenarioVersionConflict(
                "scenario version state compare-and-set lost a race"
            )
        return self._decode_version(document)

    def _switch_assignment(
        self,
        current: ScenarioAssignment | None,
        target: ScenarioVersionRecord,
        *,
        completed_at: datetime,
        session: object,
    ) -> ScenarioAssignment:
        if current is None:
            assignment = ScenarioAssignment(
                tenant_id=self._tenant_id,
                assignment_key=self._assignment_key,
                scenario_ref=target.scenario_ref,
                scenario_state_revision=target.state_revision,
                assignment_revision=1,
                created_at=completed_at,
                updated_at=completed_at,
            )
            self._database[_ASSIGNMENTS].insert_one(
                scenario_assignment_document(assignment),
                session=session,
            )
            return assignment
        document = self._database[_ASSIGNMENTS].find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "assignment_key": self._assignment_key,
                    "assignment_revision": current.assignment_revision,
                    "scenario_ref": (
                        current.scenario_ref.model_dump(mode="json")
                        if current.scenario_ref is not None
                        else None
                    ),
                    "scenario_state_revision": current.scenario_state_revision,
                },
            ),
            {
                "$set": {
                    "scenario_ref": target.scenario_ref.model_dump(mode="json"),
                    "scenario_state_revision": target.state_revision,
                    "updated_at": completed_at,
                },
                "$inc": {"assignment_revision": 1},
            },
            return_document=True,
            session=session,
        )
        if document is None:
            raise ScenarioVersionConflict(
                "scenario assignment compare-and-set lost a race"
            )
        return self._decode_assignment(document)

    def _version_in_session(
        self,
        scenario_ref: VersionedRef,
        *,
        session: object,
    ) -> ScenarioVersionRecord | None:
        document = self._database[_VERSIONS].find_one(
            tenant_filter(
                self._tenant_id,
                {
                    "lane": self._lane.value,
                    "scenario_key": scenario_ref_key(scenario_ref),
                },
            ),
            session=session,
        )
        return self._decode_version(document) if document is not None else None

    def _assignment_in_session(self, *, session: object) -> ScenarioAssignment | None:
        document = self._database[_ASSIGNMENTS].find_one(
            tenant_filter(
                self._tenant_id,
                {"assignment_key": self._assignment_key},
            ),
            session=session,
        )
        return self._decode_assignment(document) if document is not None else None

    def _observed_revision(
        self,
        scenario_ref: VersionedRef,
        *,
        session: object,
    ) -> int:
        current = self._version_in_session(scenario_ref, session=session)
        return current.state_revision if current is not None else 0

    def _completed_receipt(
        self,
        execution: ScenarioLifecycleExecution,
        *,
        before_revision: int,
        result: ScenarioVersionRecord,
    ) -> ScenarioLifecycleReceipt:
        return self._receipt(
            execution,
            status=ReceiptStatus.COMPLETED,
            before_revision=before_revision,
            after_revision=result.state_revision,
            result_fingerprint=result.canonical_fingerprint(),
            result_code=f"scenario_{execution.command.operation.value}_completed",
            completed_at=result.updated_at,
        )

    def _receipt(
        self,
        execution: ScenarioLifecycleExecution,
        *,
        status: ReceiptStatus,
        before_revision: int,
        result_code: str,
        completed_at: datetime,
        after_revision: int | None = None,
        result_fingerprint: str | None = None,
    ) -> ScenarioLifecycleReceipt:
        command = execution.command
        command_ref = command.to_ref()
        return ScenarioLifecycleReceipt(
            receipt_id=expected_scenario_receipt_id(
                tenant_id=self._tenant_id,
                command_ref=command_ref,
            ),
            tenant_id=self._tenant_id,
            command_ref=command_ref,
            operation=command.operation,
            scenario_ref=command.scenario_ref,
            idempotency_key=command.idempotency_key,
            status=status,
            before_revision=before_revision,
            after_revision=(
                before_revision if after_revision is None else after_revision
            ),
            result_fingerprint=result_fingerprint,
            result_code=result_code,
            completed_at=completed_at,
        )

    def _record_lifecycle(
        self,
        execution: ScenarioLifecycleExecution,
        receipt: ScenarioLifecycleReceipt,
        *,
        session: object,
    ) -> None:
        record = ScenarioLifecycleLedgerRecord(
            tenant_id=self._tenant_id,
            lane=self._lane,
            idempotency_key=execution.command.idempotency_key,
            execution_fingerprint=execution.canonical_fingerprint(),
            stable_execution_fingerprint=execution.stable_fingerprint(),
            execution=execution,
            receipt=receipt,
        )
        self._database[_LIFECYCLE].insert_one(
            scenario_lifecycle_document(record),
            session=session,
        )

    def _assignment_matches_record(
        self,
        assignment: ScenarioAssignment,
        record: ScenarioVersionRecord | None,
    ) -> bool:
        return bool(
            record is not None
            and record.lane == self._lane
            and assignment.scenario_ref == record.scenario_ref
            and assignment.scenario_state_revision == record.state_revision
            and record.lifecycle_status == ScenarioLifecycleStatus.ACTIVE
            and record.publication_status == ScenarioPublicationStatus.PUBLISHED
        )

    def _decode_version(self, document: Mapping[str, Any]) -> ScenarioVersionRecord:
        try:
            record = scenario_version_from_document(document)
        except (KeyError, TypeError, ValueError, ValidationError) as exc:
            if isinstance(exc, ScenarioStoreContractError):
                raise
            raise ScenarioStoreContractError("stored scenario version is invalid") from exc
        if record.tenant_id != self._tenant_id or record.lane != self._lane:
            raise ScenarioStoreScopeMismatch(
                "stored scenario version crossed the repository scope"
            )
        return record

    def _decode_assignment(self, document: Mapping[str, Any]) -> ScenarioAssignment:
        try:
            assignment = scenario_assignment_from_document(document)
        except (KeyError, TypeError, ValueError, ValidationError) as exc:
            if isinstance(exc, ScenarioStoreContractError):
                raise
            raise ScenarioStoreContractError("stored scenario assignment is invalid") from exc
        if (
            assignment.tenant_id != self._tenant_id
            or assignment.assignment_key != self._assignment_key
        ):
            raise ScenarioStoreScopeMismatch(
                "stored scenario assignment crossed its repository scope"
            )
        return assignment


def _is_duplicate_key_error(exc: Exception) -> bool:
    return getattr(exc, "code", None) == 11000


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


def _version_order_key(record: ScenarioVersionRecord) -> tuple[datetime, str]:
    """Use server-owned creation time with a deterministic immutable tie-break."""

    return record.created_at, scenario_ref_key(record.scenario_ref)
