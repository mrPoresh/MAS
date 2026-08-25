from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from intent_platform.application.worker_operations import (
    WORKER_MODEL_CALL_CEILING,
    WorkerActivitySummary,
    WorkerFailureEvent,
    WorkerFailureKind,
    WorkerFailuresSummary,
    WorkerFailureStage,
    WorkerHeartbeatSink,
    WorkerOperationsRepositoryError,
    WorkerOperationsRepositorySnapshot,
    WorkerQueueName,
    WorkerQueueSnapshot,
    WorkerRuntimeHeartbeat,
    WorkerScanCoverage,
    WorkerUsageSummary,
)
from intent_platform.storage.tenant import require_tenant_id

from .worker_operations_models import heartbeat_from_document, heartbeat_to_document

_HEARTBEATS = "worker_runtime_states"
_ASSEMBLY_EVENTS = "assembly_events"
_TURN_CANDIDATES = "turn_candidates"
_TURN_SNAPSHOTS = "turn_snapshots"
_COMMANDS = "action_commands"
_RECEIPTS = "execution_receipts"
_RUNS = "runs"


@dataclass(frozen=True, slots=True)
class _BoundedDocuments:
    documents: tuple[Mapping[str, Any], ...]
    coverage: WorkerScanCoverage


@dataclass(frozen=True, slots=True)
class _QueueResult:
    snapshot: WorkerQueueSnapshot
    failures: tuple[WorkerFailureEvent, ...]


class MongoWorkerHeartbeatSink(WorkerHeartbeatSink):
    """Persist one bounded, secret-free diagnostic row per process instance."""

    def __init__(self, collection: Any) -> None:
        self._collection = collection

    def write(self, heartbeat: WorkerRuntimeHeartbeat) -> None:
        document = heartbeat_to_document(heartbeat)
        try:
            self._collection.replace_one(
                {
                    "tenant_id": heartbeat.tenant_id,
                    "worker_id": heartbeat.worker_id,
                    "instance_id": heartbeat.instance_id,
                },
                document,
                upsert=True,
            )
        except Exception as exc:
            raise WorkerOperationsRepositoryError(
                "worker heartbeat storage is unavailable"
            ) from exc


class MongoWorkerOperationsRepository:
    """Tenant-scoped, bounded projection over durable worker records."""

    def __init__(self, database: Any, *, tenant_id: str) -> None:
        self._database = database
        self._tenant_id = require_tenant_id(tenant_id)

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def snapshot(
        self,
        *,
        now: datetime,
        since: datetime,
        scan_limit: int,
        recent_failure_limit: int,
        heartbeat_limit: int,
    ) -> WorkerOperationsRepositorySnapshot:
        observed_at = _utc_datetime(now, field_name="now")
        window_start = _utc_datetime(since, field_name="since")
        if window_start >= observed_at:
            raise WorkerOperationsRepositoryError("operations window must precede now")
        bounded_scan = _positive_limit(scan_limit, maximum=5_000)
        bounded_failures = _positive_limit(recent_failure_limit, maximum=50)
        bounded_heartbeats = _positive_limit(heartbeat_limit, maximum=8)
        try:
            heartbeat_rows = self._heartbeats(limit=bounded_heartbeats)
            queue_results = self._queues(
                now=observed_at,
                since=window_start,
                limit=bounded_scan,
            )
            run_rows = self._runs(since=window_start, limit=bounded_scan)
            ingress_rows = self._ingress_history(
                since=window_start,
                limit=bounded_scan,
            )
            turn_rows = self._turn_history(since=window_start, limit=bounded_scan)
            command_rows = self._command_history(
                since=window_start,
                limit=bounded_scan,
            )
            receipt_rows = self._receipt_history(
                since=window_start,
                limit=bounded_scan,
            )
            usage, run_activity = _usage_and_run_activity(
                run_rows,
                tenant_id=self._tenant_id,
            )
            command_activity, command_actions = _command_activity(
                command_rows,
                tenant_id=self._tenant_id,
            )
            receipt_activity, receipt_failures = _receipt_activity_and_failures(
                receipt_rows,
                tenant_id=self._tenant_id,
                command_actions=command_actions,
            )
            queues = tuple(item.snapshot for item in queue_results)
            all_failures = [
                *(event for item in queue_results for event in item.failures),
                *receipt_failures,
            ]
            all_failures.sort(key=lambda item: item.observed_at, reverse=True)
            failure_coverage = tuple(
                coverage
                for queue in queues
                for coverage in queue.coverage
            ) + (receipt_rows.coverage,)
            failures = WorkerFailuresSummary(
                retrying_now=sum(item.retries for item in queues),
                dead_letters_in_window=sum(
                    item.dead_letters_in_window for item in queues
                ),
                unsuccessful_receipts_in_window=receipt_activity[0],
                reconciliation_required_in_window=receipt_activity[1],
                recent=tuple(all_failures[:bounded_failures]),
                coverage=failure_coverage,
            )
            activity = WorkerActivitySummary(
                ingress_accepted=_history_count(
                    ingress_rows,
                    tenant_id=self._tenant_id,
                    time_field="created_at",
                ),
                turns_sealed=_history_count(
                    turn_rows,
                    tenant_id=self._tenant_id,
                    time_field="closed_at",
                ),
                runs_recorded=run_activity[0],
                no_action_runs=run_activity[1],
                enqueued_action_runs=run_activity[2],
                completed_commands=command_activity,
                delivered_replies=receipt_activity[2],
                coverage=(
                    ingress_rows.coverage,
                    turn_rows.coverage,
                    run_rows.coverage,
                    command_rows.coverage,
                    receipt_rows.coverage,
                ),
            )
            return WorkerOperationsRepositorySnapshot(
                tenant_id=self._tenant_id,
                heartbeats=tuple(
                    _decode_heartbeat(document, tenant_id=self._tenant_id)
                    for document in heartbeat_rows.documents
                ),
                heartbeat_coverage=heartbeat_rows.coverage,
                queues=queues,
                usage=usage,
                activity=activity,
                failures=failures,
            )
        except WorkerOperationsRepositoryError:
            raise
        except (TypeError, ValueError, ValidationError) as exc:
            raise WorkerOperationsRepositoryError(
                "worker operations projection is invalid"
            ) from exc
        except Exception as exc:
            raise WorkerOperationsRepositoryError(
                "worker operations storage is unavailable"
            ) from exc

    def _heartbeats(self, *, limit: int) -> _BoundedDocuments:
        return _bounded_find(
            self._database[_HEARTBEATS],
            {"tenant_id": self._tenant_id},
            projection={"_id": 0},
            sort=(("updated_at", -1), ("worker_id", 1), ("instance_id", 1)),
            limit=limit,
            source="worker_runtime_states",
        )

    def _queues(
        self,
        *,
        now: datetime,
        since: datetime,
        limit: int,
    ) -> tuple[_QueueResult, ...]:
        return (
            self._assembly_queue(now=now, since=since, limit=limit),
            self._candidate_queue(now=now, limit=limit),
            self._launch_queue(now=now, since=since, limit=limit),
            self._outbox_queue(now=now, since=since, limit=limit),
        )

    def _assembly_queue(
        self,
        *,
        now: datetime,
        since: datetime,
        limit: int,
    ) -> _QueueResult:
        collection = self._database[_ASSEMBLY_EVENTS]
        active = _bounded_find(
            collection,
            {
                "tenant_id": self._tenant_id,
                "status": {"$in": ("pending", "leased")},
            },
            projection={
                "_id": 0,
                "tenant_id": 1,
                "status": 1,
                "due_at": 1,
                "lease_until": 1,
                "attempt_count": 1,
                "updated_at": 1,
            },
            sort=(("due_at", 1), ("event_id", 1)),
            limit=limit,
            source="assembly_events.active",
        )
        dead = _bounded_find(
            collection,
            {
                "tenant_id": self._tenant_id,
                "status": "dead_letter",
                "updated_at": {"$gte": since},
            },
            projection={
                "_id": 0,
                "tenant_id": 1,
                "status": 1,
                "updated_at": 1,
            },
            sort=(("updated_at", -1), ("event_id", 1)),
            limit=limit,
            source="assembly_events.dead",
        )
        return _queue_result(
            queue=WorkerQueueName.ASSEMBLY_EVENTS,
            active=active,
            dead=dead,
            tenant_id=self._tenant_id,
            now=now,
            due_field="due_at",
            stage=WorkerFailureStage.ASSEMBLE,
            generic_retry="assembly_event_retried",
            generic_dead="assembly_event_dead_lettered",
        )

    def _candidate_queue(self, *, now: datetime, limit: int) -> _QueueResult:
        active = _bounded_find(
            self._database[_TURN_CANDIDATES],
            {"tenant_id": self._tenant_id, "snapshot_id": None},
            projection={
                "_id": 0,
                "tenant_id": 1,
                "available_at": 1,
                "lease_until": 1,
                "updated_at": 1,
            },
            sort=(("available_at", 1), ("turn_id", 1)),
            limit=limit,
            source="turn_candidates.active",
        )
        return _queue_result(
            queue=WorkerQueueName.TURN_CANDIDATES,
            active=active,
            dead=None,
            tenant_id=self._tenant_id,
            now=now,
            due_field="available_at",
            stage=WorkerFailureStage.ASSEMBLE,
            generic_retry="turn_candidate_retried",
            generic_dead="turn_candidate_dead_lettered",
        )

    def _launch_queue(
        self,
        *,
        now: datetime,
        since: datetime,
        limit: int,
    ) -> _QueueResult:
        collection = self._database[_TURN_SNAPSHOTS]
        active = _bounded_find(
            collection,
            {
                "tenant_id": self._tenant_id,
                "run_id": None,
                "dead_lettered_at": None,
            },
            projection={
                "_id": 0,
                "tenant_id": 1,
                "available_at": 1,
                "lease_until": 1,
                "attempt_count": 1,
                "last_reason_code": 1,
                "closed_at": 1,
            },
            sort=(("available_at", 1), ("closed_at", 1), ("turn_id", 1)),
            limit=limit,
            source="run_launch.active",
        )
        dead = _bounded_find(
            collection,
            {
                "tenant_id": self._tenant_id,
                "run_id": None,
                "dead_lettered_at": {"$gte": since},
            },
            projection={
                "_id": 0,
                "tenant_id": 1,
                "dead_lettered_at": 1,
                "last_reason_code": 1,
            },
            sort=(("dead_lettered_at", -1), ("turn_id", 1)),
            limit=limit,
            source="run_launch.dead",
        )
        return _queue_result(
            queue=WorkerQueueName.RUN_LAUNCH,
            active=active,
            dead=dead,
            tenant_id=self._tenant_id,
            now=now,
            due_field="available_at",
            stage=WorkerFailureStage.LAUNCH,
            generic_retry="run_launch_retried",
            generic_dead="run_launch_dead_lettered",
            dead_time_field="dead_lettered_at",
        )

    def _outbox_queue(
        self,
        *,
        now: datetime,
        since: datetime,
        limit: int,
    ) -> _QueueResult:
        collection = self._database[_COMMANDS]
        active = _bounded_find(
            collection,
            {
                "tenant_id": self._tenant_id,
                "status": {"$in": ("pending", "leased")},
            },
            projection={
                "_id": 0,
                "tenant_id": 1,
                "run_id": 1,
                "command_id": 1,
                "status": 1,
                "available_at": 1,
                "lease_until": 1,
                "attempt_count": 1,
                "last_reason_code": 1,
                "updated_at": 1,
            },
            sort=(("available_at", 1), ("command_id", 1)),
            limit=limit,
            source="action_outbox.active",
        )
        dead = _bounded_find(
            collection,
            {
                "tenant_id": self._tenant_id,
                "status": "dead_letter",
                "updated_at": {"$gte": since},
            },
            projection={
                "_id": 0,
                "tenant_id": 1,
                "run_id": 1,
                "command_id": 1,
                "status": 1,
                "last_reason_code": 1,
                "updated_at": 1,
            },
            sort=(("updated_at", -1), ("command_id", 1)),
            limit=limit,
            source="action_outbox.dead",
        )
        return _queue_result(
            queue=WorkerQueueName.ACTION_OUTBOX,
            active=active,
            dead=dead,
            tenant_id=self._tenant_id,
            now=now,
            due_field="available_at",
            stage=WorkerFailureStage.EXECUTE,
            generic_retry="action_outbox_retried",
            generic_dead="action_outbox_dead_lettered",
        )

    def _runs(self, *, since: datetime, limit: int) -> _BoundedDocuments:
        return _bounded_find(
            self._database[_RUNS],
            {"tenant_id": self._tenant_id, "created_at": {"$gte": since}},
            projection={
                "_id": 0,
                "tenant_id": 1,
                "run_id": 1,
                "created_at": 1,
                "audit.disposition": 1,
                "audit.understanding.model_calls_used": 1,
                "audit.understanding.usage": 1,
                "audit.reads.call_id": 1,
            },
            sort=(("created_at", -1), ("run_id", 1)),
            limit=limit,
            source="runs.usage",
        )

    def _ingress_history(self, *, since: datetime, limit: int) -> _BoundedDocuments:
        return _bounded_find(
            self._database[_ASSEMBLY_EVENTS],
            {"tenant_id": self._tenant_id, "created_at": {"$gte": since}},
            projection={"_id": 0, "tenant_id": 1, "created_at": 1},
            sort=(("created_at", -1), ("event_id", 1)),
            limit=limit,
            source="assembly_events.history",
        )

    def _turn_history(self, *, since: datetime, limit: int) -> _BoundedDocuments:
        return _bounded_find(
            self._database[_TURN_SNAPSHOTS],
            {"tenant_id": self._tenant_id, "closed_at": {"$gte": since}},
            projection={"_id": 0, "tenant_id": 1, "closed_at": 1},
            sort=(("closed_at", -1), ("turn_id", 1)),
            limit=limit,
            source="turn_snapshots.history",
        )

    def _command_history(self, *, since: datetime, limit: int) -> _BoundedDocuments:
        return _bounded_find(
            self._database[_COMMANDS],
            {
                "tenant_id": self._tenant_id,
                "updated_at": {"$gte": since},
                "status": {"$in": ("completed", "dead_letter")},
            },
            projection={
                "_id": 0,
                "tenant_id": 1,
                "run_id": 1,
                "command_id": 1,
                "status": 1,
                "updated_at": 1,
                "command.action": 1,
            },
            sort=(("updated_at", -1), ("command_id", 1)),
            limit=limit,
            source="action_commands.history",
        )

    def _receipt_history(self, *, since: datetime, limit: int) -> _BoundedDocuments:
        return _bounded_find(
            self._database[_RECEIPTS],
            {"tenant_id": self._tenant_id, "created_at": {"$gte": since}},
            projection={
                "_id": 0,
                "tenant_id": 1,
                "run_id": 1,
                "command_id": 1,
                "receipt_id": 1,
                "created_at": 1,
                "receipt.status": 1,
                "receipt.result_code": 1,
                "receipt.reconciliation_required": 1,
            },
            sort=(("created_at", -1), ("receipt_id", 1)),
            limit=limit,
            source="execution_receipts.history",
        )


def _bounded_find(
    collection: Any,
    query: Mapping[str, object],
    *,
    projection: Mapping[str, int],
    sort: Sequence[tuple[str, int]],
    limit: int,
    source: str,
) -> _BoundedDocuments:
    cursor = collection.find(dict(query), dict(projection))
    cursor = cursor.sort(list(sort)).limit(limit + 1)
    fetched = tuple(cursor)
    truncated = len(fetched) > limit
    documents = fetched[:limit]
    return _BoundedDocuments(
        documents=documents,
        coverage=WorkerScanCoverage(
            source=source,
            scanned=len(documents),
            limit=limit,
            truncated=truncated,
        ),
    )


def _queue_result(
    *,
    queue: WorkerQueueName,
    active: _BoundedDocuments,
    dead: _BoundedDocuments | None,
    tenant_id: str,
    now: datetime,
    due_field: str,
    stage: WorkerFailureStage,
    generic_retry: str,
    generic_dead: str,
    dead_time_field: str = "updated_at",
) -> _QueueResult:
    ready = 0
    scheduled = 0
    leased_live = 0
    expired_leases = 0
    retries = 0
    oldest_due_at: datetime | None = None
    failures: list[WorkerFailureEvent] = []
    for document in active.documents:
        _require_tenant(document, tenant_id)
        due_at = _optional_datetime(document.get(due_field), field_name=due_field)
        if due_at is None:
            due_at = _optional_datetime(document.get("closed_at"), field_name="closed_at")
        if due_at is None:
            due_at = now
        oldest_due_at = due_at if oldest_due_at is None else min(oldest_due_at, due_at)
        lease_until = _optional_datetime(
            document.get("lease_until"),
            field_name="lease_until",
        )
        if lease_until is not None and lease_until > now:
            leased_live += 1
        elif lease_until is not None:
            expired_leases += 1
        elif due_at <= now:
            ready += 1
        else:
            scheduled += 1
        attempt_count = _optional_nonnegative_int(
            document.get("attempt_count"),
            field_name="attempt_count",
        )
        if attempt_count is not None and attempt_count > 1:
            retries += 1
            observed_at = _optional_datetime(
                document.get("updated_at"),
                field_name="updated_at",
            ) or due_at
            failures.append(
                _failure_event(
                    document,
                    stage=stage,
                    kind=WorkerFailureKind.RETRY,
                    reason_code=_reason(document.get("last_reason_code"), generic_retry),
                    observed_at=observed_at,
                )
            )
    dead_documents = dead.documents if dead is not None else ()
    for document in dead_documents:
        _require_tenant(document, tenant_id)
        failures.append(
            _failure_event(
                document,
                stage=stage,
                kind=WorkerFailureKind.DEAD_LETTER,
                reason_code=_reason(document.get("last_reason_code"), generic_dead),
                observed_at=_required_datetime(
                    document.get(dead_time_field),
                    field_name=dead_time_field,
                ),
            )
        )
    coverage = (active.coverage,) if dead is None else (active.coverage, dead.coverage)
    oldest_age_ms = (
        max(0, int((now - oldest_due_at).total_seconds() * 1_000))
        if oldest_due_at is not None
        else None
    )
    return _QueueResult(
        snapshot=WorkerQueueSnapshot(
            queue=queue,
            ready=ready,
            scheduled=scheduled,
            leased_live=leased_live,
            expired_leases=expired_leases,
            retries=retries,
            dead_letters_in_window=len(dead_documents),
            oldest_due_at=oldest_due_at,
            oldest_due_age_ms=oldest_age_ms,
            counts_are_lower_bounds=any(item.truncated for item in coverage),
            coverage=coverage,
        ),
        failures=tuple(failures),
    )


def _usage_and_run_activity(
    rows: _BoundedDocuments,
    *,
    tenant_id: str,
) -> tuple[WorkerUsageSummary, tuple[int, int, int]]:
    with_usage = 0
    missing = 0
    model_calls = 0
    max_model_calls = 0
    model_call_ceiling_violations = 0
    read_calls = 0
    input_tokens = 0
    output_tokens = 0
    total_tokens = 0
    cost = 0
    latency = 0
    max_parallel = 0
    no_action = 0
    enqueued = 0
    for document in rows.documents:
        _require_tenant(document, tenant_id)
        _required_datetime(document.get("created_at"), field_name="created_at")
        audit = document.get("audit")
        if audit is None:
            missing += 1
            continue
        audit_mapping = _mapping(audit, field_name="audit")
        disposition = audit_mapping.get("disposition")
        if disposition == "no_action":
            no_action += 1
        elif disposition == "enqueued":
            enqueued += 1
        understanding = audit_mapping.get("understanding")
        if understanding is None:
            missing += 1
            continue
        understanding_mapping = _mapping(understanding, field_name="understanding")
        usage = understanding_mapping.get("usage")
        if usage is None:
            missing += 1
            continue
        usage_mapping = _mapping(usage, field_name="usage")
        item_input = _nonnegative_int(
            usage_mapping.get("input_tokens"),
            field_name="input_tokens",
        )
        item_output = _nonnegative_int(
            usage_mapping.get("output_tokens"),
            field_name="output_tokens",
        )
        item_total = _nonnegative_int(
            usage_mapping.get("total_tokens"),
            field_name="total_tokens",
        )
        if item_total != item_input + item_output:
            raise WorkerOperationsRepositoryError("stored run token accounting is invalid")
        item_parallel = _nonnegative_int(
            usage_mapping.get("max_parallel_reads_observed"),
            field_name="max_parallel_reads_observed",
        )
        if item_parallel > 4:
            raise WorkerOperationsRepositoryError("stored parallel-read usage is invalid")
        item_model_calls = _nonnegative_int(
            understanding_mapping.get("model_calls_used"),
            field_name="model_calls_used",
        )
        model_calls += item_model_calls
        max_model_calls = max(max_model_calls, item_model_calls)
        if item_model_calls > WORKER_MODEL_CALL_CEILING:
            model_call_ceiling_violations += 1
        reads = audit_mapping.get("reads", ())
        if not isinstance(reads, Sequence) or isinstance(reads, (str, bytes)):
            raise WorkerOperationsRepositoryError("stored run reads are invalid")
        if len(reads) > 4:
            raise WorkerOperationsRepositoryError("stored run read usage exceeds its ceiling")
        read_calls += len(reads)
        input_tokens += item_input
        output_tokens += item_output
        total_tokens += item_total
        cost += _nonnegative_int(
            usage_mapping.get("cost_microunits"),
            field_name="cost_microunits",
        )
        latency += _nonnegative_int(
            usage_mapping.get("latency_ms"),
            field_name="latency_ms",
        )
        max_parallel = max(max_parallel, item_parallel)
        with_usage += 1
    usage_summary = WorkerUsageSummary(
        runs_scanned=len(rows.documents),
        runs_with_usage=with_usage,
        records_missing_usage=missing,
        model_calls=model_calls,
        max_model_calls_observed=max_model_calls,
        model_call_ceiling_violations=model_call_ceiling_violations,
        read_calls=read_calls,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cost_microunits=cost,
        model_latency_ms=latency,
        max_parallel_reads_observed=max_parallel,
        coverage=rows.coverage,
    )
    return usage_summary, (len(rows.documents), no_action, enqueued)


def _history_count(
    rows: _BoundedDocuments,
    *,
    tenant_id: str,
    time_field: str,
) -> int:
    for document in rows.documents:
        _require_tenant(document, tenant_id)
        _required_datetime(document.get(time_field), field_name=time_field)
    return len(rows.documents)


def _command_activity(
    rows: _BoundedDocuments,
    *,
    tenant_id: str,
) -> tuple[int, dict[str, str]]:
    completed = 0
    actions: dict[str, str] = {}
    for document in rows.documents:
        _require_tenant(document, tenant_id)
        _required_datetime(document.get("updated_at"), field_name="updated_at")
        command_id = _required_id(document.get("command_id"), field_name="command_id")
        command = _mapping(document.get("command"), field_name="command")
        action = command.get("action")
        if not isinstance(action, str) or action not in {
            "request_bonus",
            "mark_operator_required",
            "store_reply",
        }:
            raise WorkerOperationsRepositoryError("stored command action is invalid")
        actions[command_id] = action
        if document.get("status") == "completed":
            completed += 1
    return completed, actions


def _receipt_activity_and_failures(
    rows: _BoundedDocuments,
    *,
    tenant_id: str,
    command_actions: Mapping[str, str],
) -> tuple[tuple[int, int, int], tuple[WorkerFailureEvent, ...]]:
    unsuccessful = 0
    reconciliation = 0
    delivered = 0
    failures: list[WorkerFailureEvent] = []
    for document in rows.documents:
        _require_tenant(document, tenant_id)
        observed_at = _required_datetime(document.get("created_at"), field_name="created_at")
        command_id = _required_id(document.get("command_id"), field_name="command_id")
        receipt = _mapping(document.get("receipt"), field_name="receipt")
        status = receipt.get("status")
        if not isinstance(status, str) or status not in {
            "completed",
            "failed",
            "ambiguous",
            "rejected_stale",
            "cancelled",
        }:
            raise WorkerOperationsRepositoryError("stored receipt status is invalid")
        result_code = _reason(receipt.get("result_code"), "receipt_outcome_unknown")
        requires_reconciliation = receipt.get("reconciliation_required")
        if not isinstance(requires_reconciliation, bool):
            raise WorkerOperationsRepositoryError(
                "stored receipt reconciliation flag is invalid"
            )
        if status == "completed" and command_actions.get(command_id) == "store_reply":
            delivered += 1
        if status != "completed":
            unsuccessful += 1
        if requires_reconciliation:
            reconciliation += 1
        if status != "completed" or requires_reconciliation:
            failures.append(
                _failure_event(
                    document,
                    stage=WorkerFailureStage.RECEIPT,
                    kind=(
                        WorkerFailureKind.RECONCILIATION
                        if requires_reconciliation
                        else WorkerFailureKind.RECEIPT_FAILURE
                    ),
                    reason_code=result_code,
                    observed_at=observed_at,
                )
            )
    return (unsuccessful, reconciliation, delivered), tuple(failures)


def _failure_event(
    document: Mapping[str, Any],
    *,
    stage: WorkerFailureStage,
    kind: WorkerFailureKind,
    reason_code: str,
    observed_at: datetime,
) -> WorkerFailureEvent:
    run_id = document.get("run_id")
    command_id = document.get("command_id")
    return WorkerFailureEvent(
        stage=stage,
        kind=kind,
        reason_code=reason_code,
        observed_at=observed_at,
        run_id=_optional_id(run_id, field_name="run_id"),
        command_id=_optional_id(command_id, field_name="command_id"),
    )


def _decode_heartbeat(
    document: Mapping[str, Any],
    *,
    tenant_id: str,
) -> WorkerRuntimeHeartbeat:
    heartbeat = heartbeat_from_document(document)
    if heartbeat.tenant_id != tenant_id:
        raise WorkerOperationsRepositoryError("stored heartbeat crossed tenant scope")
    return heartbeat


def _require_tenant(document: Mapping[str, Any], tenant_id: str) -> None:
    if document.get("tenant_id") != tenant_id:
        raise WorkerOperationsRepositoryError("operations row crossed tenant scope")


def _mapping(value: object, *, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise WorkerOperationsRepositoryError(f"stored {field_name} is invalid")
    return value


def _required_datetime(value: object, *, field_name: str) -> datetime:
    parsed = _optional_datetime(value, field_name=field_name)
    if parsed is None:
        raise WorkerOperationsRepositoryError(f"stored {field_name} is missing")
    return parsed


def _optional_datetime(value: object, *, field_name: str) -> datetime | None:
    if value is None:
        return None
    return _utc_datetime(value, field_name=field_name)


def _utc_datetime(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise WorkerOperationsRepositoryError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _nonnegative_int(value: object, *, field_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise WorkerOperationsRepositoryError(f"stored {field_name} is invalid")
    return value


def _optional_nonnegative_int(value: object, *, field_name: str) -> int | None:
    if value is None:
        return None
    return _nonnegative_int(value, field_name=field_name)


def _required_id(value: object, *, field_name: str) -> str:
    result = _optional_id(value, field_name=field_name)
    if result is None:
        raise WorkerOperationsRepositoryError(f"stored {field_name} is missing")
    return result


def _optional_id(value: object, *, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 160:
        raise WorkerOperationsRepositoryError(f"stored {field_name} is invalid")
    return value.strip()


def _reason(value: object, fallback: str) -> str:
    if value is None:
        return fallback
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 120:
        raise WorkerOperationsRepositoryError("stored reason code is invalid")
    return value.strip()


def _positive_limit(value: object, *, maximum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= maximum:
        raise WorkerOperationsRepositoryError("operations scan limit is invalid")
    return value
