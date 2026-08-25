"""Deterministic production-worker restart and bounded-load acceptance harness.

The harness runs the real :class:`ActionOutboxWorker` and
:class:`RequestBonusExecutor` against immutable domain commands and a faithful,
tenant-scoped in-memory implementation of the production persistence ports.  It
uses a logical clock and injects two process-crash windows:

* after a durable item is leased but before its effect is recorded;
* after its idempotent effect is recorded but before the queue item is acknowledged.

The first proves expired-lease recovery.  The second proves that the production
executor's tenant-scoped mutation replay cannot repeat an effect.  The resulting
JSON report is diagnostic verification evidence; it is not authoritative domain
Evidence or an execution Receipt.
"""

from __future__ import annotations

import argparse
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, cast

from pydantic import Field, ValidationError, model_validator

from intent_platform.application.action_executors import (
    RequestBonusExecutor,
    SubjectRoleGrant,
)
from intent_platform.application.default_action_policies import (
    default_action_dependency_lock,
)
from intent_platform.application.model_gateway import (
    InMemoryModelCallReservations,
    ModelCallBudgetExceeded,
)
from intent_platform.application.outbox import (
    ActionOutboxWorker,
    OutboxContractError,
    OutboxEntryStatus,
    OutboxRetryableError,
    OutboxTickDisposition,
)
from intent_platform.application.read_planner import ReadPlanner, ReadPlanningError
from intent_platform.domain.assembly import (
    append_message,
    evaluate_candidate,
    start_candidate,
)
from intent_platform.domain.base import (
    ArtifactMeta,
    ArtifactRef,
    ContractModel,
    VersionedRef,
    fingerprint_text,
)
from intent_platform.domain.context import DependencyLock, MessageRecord, RunContext
from intent_platform.domain.decisions import RequestBonusArgs, RevisionFence
from intent_platform.domain.enums import (
    ActionName,
    IntentId,
    MessageAssemblyDisposition,
    SemanticStatus,
    TurnCloseReason,
)
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.domain.inference import IntentHypothesis, UnderstandingResult
from intent_platform.domain.invariants import (
    InvariantViolation,
    assert_understanding_budget,
    reserve_run_usage,
)
from intent_platform.domain.limits import ExecutionLimits
from intent_platform.domain.retrieval import ReadCallSpec, ReadPlan
from intent_platform.domain.run import RunUsage
from intent_platform.domain.scenarios import (
    ReadToolDefinition,
    ReadToolGrant,
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
    ScenarioReadBinding,
)
from intent_platform.storage.outbox_models import ActionOutboxEntry

REPORT_SCHEMA_VERSION: Literal["1.0"] = "1.0"
LOAD_PLAN_VERSION: Literal["p6-recovery-load-v1"] = "p6-recovery-load-v1"


class LoadSuiteConfig(ContractModel):
    """A bounded load shape with deterministic logical-time thresholds."""

    tenant_count: Annotated[int, Field(ge=2, le=8)] = 3
    conversations_per_tenant: Annotated[int, Field(ge=4, le=64)] = 12
    messages_per_conversation: Annotated[
        int,
        Field(ge=2, le=10),
    ] = 3
    ingress_per_tick: Annotated[int, Field(ge=1, le=64)] = 8
    worker_count: Annotated[int, Field(ge=1, le=16)] = 4
    lease_ticks: Annotated[int, Field(ge=2, le=50)] = 4
    delayed_every: Annotated[int, Field(ge=2, le=64)] = 5
    delay_ticks: Annotated[int, Field(ge=1, le=100)] = 6
    duplicate_every: Annotated[int, Field(ge=2, le=64)] = 7
    tick_duration_ms: Annotated[int, Field(ge=1, le=1_000)] = 25
    max_ticks: Annotated[int, Field(ge=20, le=50_000)] = 2_000
    max_backlog_items: Annotated[int, Field(ge=1, le=2_048)] = 96
    max_p95_latency_ms: Annotated[int, Field(ge=1, le=120_000)] = 1_000

    @property
    def unique_message_count(self) -> int:
        return self.tenant_count * self.conversations_per_tenant * self.messages_per_conversation

    @model_validator(mode="after")
    def validate_bounded_shape(self) -> LoadSuiteConfig:
        if self.unique_message_count > 2_048:
            raise ValueError("bounded load cannot contain more than 2048 unique messages")
        if self.max_ticks <= self.lease_ticks + self.delay_ticks:
            raise ValueError("max_ticks must leave room for delay and lease recovery")
        return self


DEFAULT_LOAD_SUITE_CONFIG = LoadSuiteConfig()


class LoadSuiteMutation(StrEnum):
    """Deliberate regressions used to prove that this acceptance gate is sensitive."""

    NONE = "none"
    DROP_ACK = "drop_ack"
    DISABLE_LEASE_RECOVERY = "disable_lease_recovery"
    DISABLE_IDEMPOTENCY = "disable_idempotency"


class PlatformCeilings(ContractModel):
    max_intents: int
    max_read_calls: int
    max_parallel_reads: int
    max_model_calls: int
    max_state_changing_actions: int
    quiet_window_seconds: float
    hard_window_seconds: float
    max_messages: int
    max_characters: int


class ObservedWorkloadMaxima(ContractModel):
    intents: int
    read_calls: int
    parallel_reads: int
    model_calls: int
    state_changing_actions: int
    quiet_window_seconds: float
    hard_window_seconds: float
    messages: int
    characters: int


class CeilingGuardCoverage(ContractModel):
    """Observed outcomes from production ceiling and per-run guard paths."""

    understanding_platform_contract_rejected: bool
    understanding_run_budget_rejected: bool
    planner_run_read_budget_rejected: bool
    planner_parallelism_capped: bool
    read_plan_platform_calls_rejected: bool
    read_plan_platform_parallelism_rejected: bool
    model_reservation_budget_rejected: bool
    model_reservation_platform_limit_rejected: bool
    usage_model_budget_rejected: bool
    usage_read_budget_rejected: bool
    usage_parallel_budget_rejected: bool
    usage_action_budget_rejected: bool
    assembler_message_rollover_enforced: bool
    assembler_character_rejection_enforced: bool
    assembler_platform_character_contract_rejected: bool
    assembler_quiet_closure_enforced: bool
    assembler_hard_closure_enforced: bool
    limits_quiet_platform_rejected: bool
    limits_hard_platform_rejected: bool


class LatencyPercentiles(ContractModel):
    p50_ms: int
    p95_ms: int
    p99_ms: int
    max_ms: int


class CrashBoundaryCoverage(ContractModel):
    after_claim_before_effect_expected: int
    after_claim_before_effect_observed: int
    after_effect_before_ack_expected: int
    after_effect_before_ack_observed: int


class RecoveryLoadMetrics(ContractModel):
    ingress_submissions: int
    accepted_messages: int
    completed_messages: int
    duplicate_submissions: int
    recovered_messages: int
    expired_lease_recoveries: int
    worker_restarts: int
    worker_ticks: int
    command_executed_outcomes: int
    receipt_replayed_outcomes: int
    repository_contract_violations: int
    claim_attempts: int
    retry_claims: int
    effect_records: int
    duplicate_effect_suppressions: int
    delayed_messages: int
    unscoped_idempotency_collisions: int
    backlog_high_watermark: int
    due_backlog_high_watermark: int
    outstanding_messages: int
    drain_ticks: int
    latency: LatencyPercentiles


class AssertionResult(ContractModel):
    name: str
    passed: bool
    actual: str
    expected: str


class RecoveryLoadReport(ContractModel):
    schema_version: Literal["1.0"] = REPORT_SCHEMA_VERSION
    suite_name: Literal["restart-recovery-bounded-load"] = "restart-recovery-bounded-load"
    load_plan_version: Literal["p6-recovery-load-v1"] = LOAD_PLAN_VERSION
    deterministic: Literal[True] = True
    mutation: LoadSuiteMutation = LoadSuiteMutation.NONE
    config: LoadSuiteConfig
    platform_ceilings: PlatformCeilings
    observed_workload_maxima: ObservedWorkloadMaxima
    ceiling_guard_coverage: CeilingGuardCoverage
    crash_boundaries: CrashBoundaryCoverage
    metrics: RecoveryLoadMetrics
    assertions: tuple[AssertionResult, ...]
    passed: bool


_BASE_TIME = datetime(2026, 8, 24, 12, 0, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class _CrashPlan:
    after_claim_before_effect: frozenset[int]
    after_effect_before_ack: frozenset[int]


class _InjectedWorkerCrash(RuntimeError):
    """A deliberate process boundary; supervision replaces the worker instance."""


@dataclass(frozen=True, slots=True)
class _StoredRoleMutation:
    command_fingerprint: str
    subject_id: str
    outcome: SubjectRoleGrant


@dataclass(slots=True)
class _PersistentRoleGrantStore:
    """Durable implementation of the real executor's idempotent mutation port."""

    mutation: LoadSuiteMutation
    after_effect_crash_keys: set[tuple[str, str]] = field(default_factory=set)
    mutations: dict[tuple[str, str], _StoredRoleMutation] = field(default_factory=dict)
    effect_records: int = 0
    duplicate_effect_suppressions: int = 0
    after_effect_crashes: int = 0

    def grant_role_if_absent(
        self,
        *,
        tenant_id: str,
        subject_id: str,
        role: str,
        blocked_by: tuple[str, ...],
        expected_revision: int,
        idempotency_key: str,
        command_fingerprint: str,
        deadline_at: datetime,
        now: datetime,
    ) -> SubjectRoleGrant:
        if role != "bonus_req" or "bonus_req" not in blocked_by:
            raise RuntimeError("load port received an unexpected production action")
        if now > deadline_at:
            raise RuntimeError("load command crossed its immutable deadline")
        scoped_key = tenant_id, idempotency_key
        existing = self.mutations.get(scoped_key)
        if existing is not None:
            if (
                existing.command_fingerprint != command_fingerprint
                or existing.subject_id != subject_id
            ):
                raise RuntimeError("idempotency key was rebound to another exact command")
            if self.mutation == LoadSuiteMutation.DISABLE_IDEMPOTENCY:
                self.effect_records += 1
            else:
                self.duplicate_effect_suppressions += 1
            return existing.outcome

        outcome = SubjectRoleGrant(
            tenant_id=tenant_id,
            subject_id=subject_id,
            granted=True,
            before_revision=expected_revision,
            after_revision=expected_revision + 1,
            committed_at=now,
        )
        self.mutations[scoped_key] = _StoredRoleMutation(
            command_fingerprint=command_fingerprint,
            subject_id=subject_id,
            outcome=outcome,
        )
        self.effect_records += 1
        if scoped_key in self.after_effect_crash_keys:
            self.after_effect_crash_keys.remove(scoped_key)
            self.after_effect_crashes += 1
            raise _InjectedWorkerCrash("after_effect_before_ack")
        return outcome


class _PersistentTenantOutbox:
    """Faithful tenant-scoped persistence port for immutable outbox transitions."""

    def __init__(self, *, tenant_id: str, mutation: LoadSuiteMutation) -> None:
        self.tenant_id = tenant_id
        self.mutation = mutation
        self.entries: dict[str, ActionOutboxEntry] = {}
        self.command_by_idempotency_key: dict[str, str] = {}
        self.receipts: dict[str, ExecutionReceipt] = {}
        self.accepted_ticks: dict[str, int] = {}
        self.available_ticks: dict[str, int] = {}
        self.after_claim_crash_ids: set[str] = set()
        self.recovered_command_ids: set[str] = set()
        self.claim_attempts = 0
        self.expired_lease_recoveries = 0
        self.after_claim_crashes = 0

    def enqueue(self, entry: ActionOutboxEntry, *, accepted_tick: int, available_tick: int) -> bool:
        if entry.tenant_id != self.tenant_id:
            raise RuntimeError("outbox enqueue crossed tenant scope")
        existing_id = self.command_by_idempotency_key.get(entry.idempotency_key)
        if existing_id is not None:
            existing = self.entries[existing_id]
            if existing.command != entry.command or existing.command_id != entry.command_id:
                raise RuntimeError("idempotency key was reused for another command")
            return False
        self.command_by_idempotency_key[entry.idempotency_key] = entry.command_id
        self.entries[entry.command_id] = entry
        self.accepted_ticks[entry.command_id] = accepted_tick
        self.available_ticks[entry.command_id] = available_tick
        return True

    def claim_due_command(
        self,
        *,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> ActionOutboxEntry | None:
        safe_worker_id = str(worker_id)
        candidates: list[tuple[ActionOutboxEntry, bool]] = []
        for entry in self.entries.values():
            expired = (
                entry.status == OutboxEntryStatus.LEASED
                and entry.lease_until is not None
                and entry.lease_until <= now
            )
            recoverable = expired and self.mutation != LoadSuiteMutation.DISABLE_LEASE_RECOVERY
            if entry.available_at <= now and (
                entry.status == OutboxEntryStatus.PENDING or recoverable
            ):
                candidates.append((entry, expired))
        if not candidates:
            return None
        entry, expired = min(
            candidates,
            key=lambda item: (item[0].available_at, item[0].command_id),
        )
        claimed = entry.model_copy(
            update={
                "status": OutboxEntryStatus.LEASED,
                "lease_owner": safe_worker_id,
                "lease_until": lease_until,
                "attempt_count": entry.attempt_count + 1,
                "updated_at": now,
            }
        )
        self.entries[entry.command_id] = claimed
        self.claim_attempts += 1
        if expired:
            self.expired_lease_recoveries += 1
            self.recovered_command_ids.add(entry.command_id)
        if entry.command_id in self.after_claim_crash_ids:
            self.after_claim_crash_ids.remove(entry.command_id)
            self.after_claim_crashes += 1
            raise _InjectedWorkerCrash("after_claim_before_effect")
        return claimed

    def find_receipt(self, *, idempotency_key: object) -> ExecutionReceipt | None:
        return self.receipts.get(str(idempotency_key))

    def complete_with_receipt(
        self,
        *,
        command_id: object,
        worker_id: object,
        receipt: ExecutionReceipt,
        completed_at: datetime,
    ) -> ActionOutboxEntry:
        entry = self._leased(command_id, worker_id, completed_at)
        existing = self.receipts.setdefault(receipt.idempotency_key, receipt)
        if existing != receipt:
            raise OutboxContractError("receipt idempotency key changed its exact outcome")
        if self.mutation == LoadSuiteMutation.DROP_ACK:
            return entry
        completed = entry.model_copy(
            update={
                "status": OutboxEntryStatus.COMPLETED,
                "receipt_id": receipt.receipt_id,
                "last_reason_code": receipt.result_code,
                "lease_owner": None,
                "lease_until": None,
                "updated_at": completed_at,
            }
        )
        self.entries[entry.command_id] = completed
        return completed

    def release_for_retry(
        self,
        *,
        command_id: object,
        worker_id: object,
        now: datetime,
        available_at: datetime,
        reason_code: str,
    ) -> ActionOutboxEntry:
        entry = self._leased(command_id, worker_id, now)
        released = entry.model_copy(
            update={
                "status": OutboxEntryStatus.PENDING,
                "available_at": available_at,
                "last_reason_code": reason_code,
                "lease_owner": None,
                "lease_until": None,
                "updated_at": now,
            }
        )
        self.entries[entry.command_id] = released
        return released

    def dead_letter(
        self,
        *,
        command_id: object,
        worker_id: object,
        now: datetime,
        reason_code: str,
    ) -> ActionOutboxEntry:
        entry = self._leased(command_id, worker_id, now)
        dead = entry.model_copy(
            update={
                "status": OutboxEntryStatus.DEAD_LETTER,
                "last_reason_code": reason_code,
                "lease_owner": None,
                "lease_until": None,
                "updated_at": now,
            }
        )
        self.entries[entry.command_id] = dead
        return dead

    def _leased(self, command_id: object, worker_id: object, now: datetime) -> ActionOutboxEntry:
        entry = self.entries.get(str(command_id))
        if (
            entry is None
            or entry.status != OutboxEntryStatus.LEASED
            or entry.lease_owner != str(worker_id)
            or entry.lease_until is None
            or entry.lease_until <= now
        ):
            raise OutboxRetryableError("the exact production-style lease is not held")
        return entry


class _ProductionRecoveryHarness:
    def __init__(self, config: LoadSuiteConfig, mutation: LoadSuiteMutation) -> None:
        self.config = config
        self.mutation = mutation
        self.tenant_ids = tuple(f"tenant-{index + 1:02d}" for index in range(config.tenant_count))
        self.repositories = {
            tenant_id: _PersistentTenantOutbox(tenant_id=tenant_id, mutation=mutation)
            for tenant_id in self.tenant_ids
        }
        self.role_store = _PersistentRoleGrantStore(mutation=mutation)
        dependency_lock = default_action_dependency_lock()
        self.binding = next(
            item
            for item in dependency_lock.action_bindings
            if item.action == ActionName.REQUEST_BONUS
        )
        self.dependency_fingerprint = dependency_lock.canonical_fingerprint()
        self.executor = RequestBonusExecutor(roles=self.role_store, binding=self.binding)
        self.worker_generations = [0 for _ in range(config.worker_count)]
        self.workers: dict[tuple[int, str, int], ActionOutboxWorker] = {}
        self.duplicate_submissions = 0
        self.worker_restarts = 0
        self.worker_ticks = 0
        self.command_executed_outcomes = 0
        self.receipt_replayed_outcomes = 0
        self.repository_contract_violations = 0
        self.completed_ticks: dict[str, int] = {}
        self.backlog_high_watermark = 0
        self.due_backlog_high_watermark = 0
        self.last_tick = 0
        self.crash_plan = _build_crash_plan(config.unique_message_count)
        self._build_load()

    def run(self) -> RecoveryLoadReport:
        fatal_contract_error = False
        for tick in range(self.config.max_ticks):
            self.last_tick = tick
            self._measure_backlog(tick)
            for worker_slot in range(self.config.worker_count):
                tenant_index = (tick * self.config.worker_count + worker_slot) % len(
                    self.tenant_ids
                )
                tenant_id = self.tenant_ids[tenant_index]
                self.worker_ticks += 1
                try:
                    outcome = self._worker(worker_slot, tenant_id).process_once(self._time_at(tick))
                except _InjectedWorkerCrash:
                    self.worker_restarts += 1
                    self.worker_generations[worker_slot] += 1
                    continue
                except OutboxContractError:
                    self.repository_contract_violations += 1
                    fatal_contract_error = True
                    break
                if outcome.disposition == OutboxTickDisposition.COMMAND_EXECUTED:
                    self.command_executed_outcomes += 1
                elif outcome.disposition == OutboxTickDisposition.RECEIPT_REPLAYED:
                    self.receipt_replayed_outcomes += 1
                if outcome.disposition in {
                    OutboxTickDisposition.COMMAND_EXECUTED,
                    OutboxTickDisposition.RECEIPT_REPLAYED,
                }:
                    assert outcome.command_id is not None
                    self.completed_ticks.setdefault(outcome.command_id, tick)
            if fatal_contract_error or self._all_completed():
                break
        self._measure_backlog(self.last_tick + 1)
        return self._report()

    def _build_load(self) -> None:
        global_index = 0
        for tenant_index, tenant_id in enumerate(self.tenant_ids):
            repository = self.repositories[tenant_id]
            for conversation_index in range(self.config.conversations_per_tenant):
                conversation_id = f"conversation-{conversation_index + 1:03d}"
                for message_index in range(self.config.messages_per_conversation):
                    accepted_tick = global_index // self.config.ingress_per_tick
                    delayed = global_index % self.config.delayed_every == 0
                    available_tick = accepted_tick + (self.config.delay_ticks if delayed else 0)
                    idempotency_key = f"idem-{conversation_index + 1:03d}-{message_index + 1:02d}"
                    command_id = (
                        f"command-{tenant_index + 1:02d}-"
                        f"{conversation_index + 1:03d}-{message_index + 1:02d}"
                    )
                    command = self._command(
                        tenant_id=tenant_id,
                        conversation_id=conversation_id,
                        subject_id=f"subject-{conversation_index + 1:03d}-{message_index + 1:02d}",
                        run_id=f"run-{tenant_index + 1:02d}-{conversation_index + 1:03d}-"
                        f"{message_index + 1:02d}",
                        command_id=command_id,
                        idempotency_key=idempotency_key,
                        created_at=self._time_at(accepted_tick),
                    )
                    entry = ActionOutboxEntry(
                        tenant_id=tenant_id,
                        run_id=command.meta.run_id,
                        command_id=command_id,
                        idempotency_key=idempotency_key,
                        command=command,
                        available_at=self._time_at(available_tick),
                        created_at=self._time_at(accepted_tick),
                        updated_at=self._time_at(accepted_tick),
                    )
                    if not repository.enqueue(
                        entry,
                        accepted_tick=accepted_tick,
                        available_tick=available_tick,
                    ):
                        raise RuntimeError("first exact command submission was rejected")
                    if global_index % self.config.duplicate_every == 0:
                        if repository.enqueue(
                            entry,
                            accepted_tick=accepted_tick,
                            available_tick=available_tick,
                        ):
                            raise RuntimeError("duplicate exact command was accepted twice")
                        self.duplicate_submissions += 1
                    if global_index in self.crash_plan.after_claim_before_effect:
                        repository.after_claim_crash_ids.add(command_id)
                    if global_index in self.crash_plan.after_effect_before_ack:
                        self.role_store.after_effect_crash_keys.add((tenant_id, idempotency_key))
                    global_index += 1

    def _command(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        subject_id: str,
        run_id: str,
        command_id: str,
        idempotency_key: str,
        created_at: datetime,
    ) -> ActionCommand:
        fence = RevisionFence(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            expected_conversation_revision=1,
            subject_id=subject_id,
            expected_subject_revision=0,
        )
        return ActionCommand(
            meta=ArtifactMeta(
                artifact_id=command_id,
                tenant_id=tenant_id,
                run_id=run_id,
                created_at=created_at,
            ),
            command_id=command_id,
            action=ActionName.REQUEST_BONUS,
            action_ref=self.binding.action_ref,
            arguments=RequestBonusArgs(tenant_id=tenant_id, subject_id=subject_id),
            proposal_ref=_artifact_ref("proposal", command_id, tenant_id, run_id),
            authorization_ref=_artifact_ref("authorization", command_id, tenant_id, run_id),
            action_binding_ref=self.binding.binding_ref,
            revision_fence=fence,
            idempotency_key=idempotency_key,
            deadline_at=self._time_at(self.config.max_ticks) + timedelta(seconds=60),
            dependency_fingerprint=self.dependency_fingerprint,
        )

    def _worker(self, worker_slot: int, tenant_id: str) -> ActionOutboxWorker:
        generation = self.worker_generations[worker_slot]
        key = worker_slot, tenant_id, generation
        worker = self.workers.get(key)
        if worker is None:
            tick = timedelta(milliseconds=self.config.tick_duration_ms)
            worker = ActionOutboxWorker(
                self.repositories[tenant_id],
                self.executor,
                worker_id=f"worker-{worker_slot + 1:02d}-generation-{generation:03d}",
                lease_duration=tick * self.config.lease_ticks,
                base_retry_delay=tick,
                max_retry_delay=tick * 16,
            )
            self.workers[key] = worker
        return worker

    def _measure_backlog(self, tick: int) -> None:
        outstanding = 0
        due = 0
        for repository in self.repositories.values():
            for command_id, entry in repository.entries.items():
                if repository.accepted_ticks[command_id] <= tick and (
                    entry.status != OutboxEntryStatus.COMPLETED
                ):
                    outstanding += 1
                    if repository.available_ticks[command_id] <= tick:
                        due += 1
        self.backlog_high_watermark = max(self.backlog_high_watermark, outstanding)
        self.due_backlog_high_watermark = max(self.due_backlog_high_watermark, due)

    def _all_completed(self) -> bool:
        return all(
            entry.status == OutboxEntryStatus.COMPLETED
            for repository in self.repositories.values()
            for entry in repository.entries.values()
        )

    def _time_at(self, tick: int) -> datetime:
        return _BASE_TIME + timedelta(milliseconds=tick * self.config.tick_duration_ms)

    def _report(self) -> RecoveryLoadReport:
        entries = tuple(
            entry
            for repository in self.repositories.values()
            for entry in repository.entries.values()
        )
        completed = sum(entry.status == OutboxEntryStatus.COMPLETED for entry in entries)
        recovered = {
            (repository.tenant_id, command_id)
            for repository in self.repositories.values()
            for command_id in repository.recovered_command_ids
        }
        latencies = [
            (completed_tick - repository.accepted_ticks[command_id] + 1)
            * self.config.tick_duration_ms
            for repository in self.repositories.values()
            for command_id, completed_tick in self.completed_ticks.items()
            if command_id in repository.accepted_ticks
        ]
        idempotency_fanout: dict[str, set[str]] = {}
        for repository in self.repositories.values():
            for idempotency_key in repository.command_by_idempotency_key:
                idempotency_fanout.setdefault(idempotency_key, set()).add(repository.tenant_id)
        metrics = RecoveryLoadMetrics(
            ingress_submissions=len(entries) + self.duplicate_submissions,
            accepted_messages=len(entries),
            completed_messages=completed,
            duplicate_submissions=self.duplicate_submissions,
            recovered_messages=len(recovered),
            expired_lease_recoveries=sum(
                repository.expired_lease_recoveries for repository in self.repositories.values()
            ),
            worker_restarts=self.worker_restarts,
            worker_ticks=self.worker_ticks,
            command_executed_outcomes=self.command_executed_outcomes,
            receipt_replayed_outcomes=self.receipt_replayed_outcomes,
            repository_contract_violations=self.repository_contract_violations,
            claim_attempts=sum(
                repository.claim_attempts for repository in self.repositories.values()
            ),
            retry_claims=max(
                0,
                sum(repository.claim_attempts for repository in self.repositories.values())
                - completed,
            ),
            effect_records=self.role_store.effect_records,
            duplicate_effect_suppressions=self.role_store.duplicate_effect_suppressions,
            delayed_messages=sum(
                repository.available_ticks[command_id] > repository.accepted_ticks[command_id]
                for repository in self.repositories.values()
                for command_id in repository.entries
            ),
            unscoped_idempotency_collisions=sum(
                len(tenants) - 1 for tenants in idempotency_fanout.values() if len(tenants) > 1
            ),
            backlog_high_watermark=self.backlog_high_watermark,
            due_backlog_high_watermark=self.due_backlog_high_watermark,
            outstanding_messages=len(entries) - completed,
            drain_ticks=self.last_tick + 1,
            latency=_latency_percentiles(latencies),
        )
        crashes = CrashBoundaryCoverage(
            after_claim_before_effect_expected=len(self.crash_plan.after_claim_before_effect),
            after_claim_before_effect_observed=sum(
                repository.after_claim_crashes for repository in self.repositories.values()
            ),
            after_effect_before_ack_expected=len(self.crash_plan.after_effect_before_ack),
            after_effect_before_ack_observed=self.role_store.after_effect_crashes,
        )
        ceilings = _platform_ceilings()
        maxima, guard_coverage = _probe_production_ceilings()
        assertions = _build_assertions(
            config=self.config,
            ceilings=ceilings,
            maxima=maxima,
            guard_coverage=guard_coverage,
            metrics=metrics,
            crashes=crashes,
        )
        return RecoveryLoadReport(
            mutation=self.mutation,
            config=self.config,
            platform_ceilings=ceilings,
            observed_workload_maxima=maxima,
            ceiling_guard_coverage=guard_coverage,
            crash_boundaries=crashes,
            metrics=metrics,
            assertions=assertions,
            passed=all(assertion.passed for assertion in assertions),
        )


def run_recovery_load_suite(
    config: LoadSuiteConfig | None = None,
    *,
    mutation: LoadSuiteMutation = LoadSuiteMutation.NONE,
) -> RecoveryLoadReport:
    """Run real application workers over faithful persistent ports and return a report."""

    return _ProductionRecoveryHarness(
        config or DEFAULT_LOAD_SUITE_CONFIG,
        mutation,
    ).run()


def _build_crash_plan(unique_messages: int) -> _CrashPlan:
    before_effect = frozenset((max(2, unique_messages // 9), unique_messages // 2))
    after_effect = frozenset((unique_messages // 4, (unique_messages * 3) // 4))
    if before_effect & after_effect:
        raise ValueError("load shape produced overlapping deterministic crash boundaries")
    return _CrashPlan(
        after_claim_before_effect=before_effect,
        after_effect_before_ack=after_effect,
    )


def _artifact_ref(
    kind: str,
    command_id: str,
    tenant_id: str,
    run_id: str,
) -> ArtifactRef:
    artifact_id = f"{kind}-{command_id}"
    return ArtifactRef(
        artifact_id=artifact_id,
        artifact_kind=f"{kind}_record",
        tenant_id=tenant_id,
        run_id=run_id,
        fingerprint=fingerprint_text("\x1f".join((kind, command_id, tenant_id, run_id))),
    )


def _platform_ceilings() -> PlatformCeilings:
    return PlatformCeilings(
        max_intents=ExecutionLimits.PLATFORM_MAX_INTENTS,
        max_read_calls=ExecutionLimits.PLATFORM_MAX_READ_CALLS,
        max_parallel_reads=ExecutionLimits.PLATFORM_MAX_PARALLEL_READS,
        max_model_calls=ExecutionLimits.PLATFORM_MAX_MODEL_CALLS,
        max_state_changing_actions=ExecutionLimits.PLATFORM_MAX_STATE_CHANGES,
        quiet_window_seconds=ExecutionLimits.PLATFORM_MAX_QUIET_SECONDS,
        hard_window_seconds=ExecutionLimits.PLATFORM_MAX_HARD_SECONDS,
        max_messages=ExecutionLimits.PLATFORM_MAX_MESSAGES,
        max_characters=ExecutionLimits.PLATFORM_MAX_CHARACTERS,
    )


class _CeilingToolDefinitions:
    def __init__(self, definitions: Sequence[ReadToolDefinition]) -> None:
        self._definitions = {
            definition.tool_ref.canonical_fingerprint(): definition for definition in definitions
        }

    def definition_for(self, tool_ref: VersionedRef) -> ReadToolDefinition | None:
        return self._definitions.get(tool_ref.canonical_fingerprint())


def _probe_production_ceilings() -> tuple[ObservedWorkloadMaxima, CeilingGuardCoverage]:
    """Exercise production contracts at and beyond every accepted platform limit."""

    context, planner, scenario = _ceiling_planner_fixture()
    three_intents = _ceiling_understanding(
        context,
        (IntentId.BONUS_REQUEST, IntentId.PAYOUT_STATUS, IntentId.PROMOTIONS),
    )
    assert_understanding_budget(context, three_intents)

    understanding_run_budget_rejected = False
    lower_intent_context = context.model_copy(update={"limits": ExecutionLimits(max_intents=2)})
    try:
        assert_understanding_budget(lower_intent_context, three_intents)
    except InvariantViolation:
        understanding_run_budget_rejected = True

    understanding_platform_contract_rejected = False
    try:
        _ceiling_understanding(
            context,
            (
                IntentId.BONUS_REQUEST,
                IntentId.PAYOUT_STATUS,
                IntentId.PROMOTIONS,
                IntentId.DOCUMENT_STATUS,
            ),
        )
    except ValidationError:
        understanding_platform_contract_rejected = True

    one_intent = _ceiling_understanding(context, (IntentId.BONUS_REQUEST,))
    planned = planner.plan(
        context,
        one_intent,
        scenario,
        created_at=_BASE_TIME,
    )

    planner_run_read_budget_rejected = False
    lower_read_context = context.model_copy(
        update={
            "limits": ExecutionLimits(
                max_read_tool_calls=3,
                max_parallel_read_tools=3,
            )
        }
    )
    try:
        planner.plan(
            lower_read_context,
            one_intent,
            scenario,
            created_at=_BASE_TIME,
        )
    except ReadPlanningError:
        planner_run_read_budget_rejected = True

    lower_parallel_context = context.model_copy(
        update={"limits": ExecutionLimits(max_parallel_read_tools=3)}
    )
    capped = planner.plan(
        lower_parallel_context,
        one_intent,
        scenario,
        created_at=_BASE_TIME,
    )
    planner_parallelism_capped = capped.plan.max_parallelism == 3

    read_plan_platform_calls_rejected = False
    fifth_call = ReadCallSpec(
        meta=_ceiling_meta("read-call-five"),
        call_id="read-five",
        tool_ref=planned.plan.calls[0].tool_ref,
        purpose="fifth platform-overflow read",
    )
    try:
        ReadPlan(
            meta=_ceiling_meta("read-plan-five"),
            calls=planned.plan.calls + (fifth_call,),
            max_parallelism=4,
        )
    except ValidationError:
        read_plan_platform_calls_rejected = True

    read_plan_platform_parallelism_rejected = False
    try:
        ReadPlan(
            meta=_ceiling_meta("read-plan-parallel-five"),
            calls=planned.plan.calls,
            max_parallelism=5,
        )
    except ValidationError:
        read_plan_platform_parallelism_rejected = True

    model_reservations = InMemoryModelCallReservations()
    accepted_model_reservations = []
    for call_number in (1, 2):
        accepted_model_reservations.append(
            model_reservations.reserve_call(
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                attempt_id=f"model-attempt-{call_number}",
                max_calls=2,
                reserved_at=_BASE_TIME,
            )
        )
    model_reservation_budget_rejected = False
    try:
        model_reservations.reserve_call(
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            attempt_id="model-attempt-three",
            max_calls=2,
            reserved_at=_BASE_TIME,
        )
    except ModelCallBudgetExceeded:
        model_reservation_budget_rejected = True

    model_reservation_platform_limit_rejected = False
    try:
        model_reservations.reserve_call(
            tenant_id=context.tenant_id,
            run_id="ceiling-over-model-run",
            attempt_id="model-attempt-over-platform",
            max_calls=3,
            reserved_at=_BASE_TIME,
        )
    except ValueError:
        model_reservation_platform_limit_rejected = True

    accepted_usage = reserve_run_usage(
        context,
        RunUsage(),
        model_calls=2,
        read_tool_calls=4,
        parallel_reads_observed=4,
        state_changing_actions=1,
    )
    usage_model_budget_rejected = _usage_reservation_rejected(
        context,
        accepted_usage,
        model_calls=1,
    )
    usage_read_budget_rejected = _usage_reservation_rejected(
        context,
        accepted_usage,
        read_tool_calls=1,
    )
    usage_parallel_budget_rejected = _usage_reservation_rejected(
        context,
        accepted_usage,
        parallel_reads_observed=5,
    )
    usage_action_budget_rejected = _usage_reservation_rejected(
        context,
        accepted_usage,
        state_changing_actions=1,
    )

    first = start_candidate(
        _ceiling_message(1, "x", _BASE_TIME),
        turn_id="ceiling-turn",
        observed_at=_BASE_TIME,
    )
    if first.candidate is None:
        raise RuntimeError("production assembler rejected a bounded first message")
    message_candidate = first.candidate
    for sequence in range(2, 11):
        appended = append_message(
            message_candidate,
            _ceiling_message(sequence, "x", _BASE_TIME),
            observed_at=_BASE_TIME,
        )
        if appended.candidate is None:
            raise RuntimeError("production assembler lost a bounded candidate")
        message_candidate = appended.candidate
    rollover = append_message(
        message_candidate,
        _ceiling_message(11, "x", _BASE_TIME),
        observed_at=_BASE_TIME,
    )
    assembler_message_rollover_enforced = (
        message_candidate.close_reason == TurnCloseReason.MESSAGE_LIMIT
        and rollover.disposition == MessageAssemblyDisposition.ROLLOVER_REQUIRED
    )

    character_boundary = start_candidate(
        _ceiling_message(1, "x" * 12_000, _BASE_TIME),
        turn_id="ceiling-character-turn",
        observed_at=_BASE_TIME,
    )
    if character_boundary.candidate is None:
        raise RuntimeError("production assembler rejected the exact character ceiling")
    character_candidate = character_boundary.candidate

    oversize = start_candidate(
        _ceiling_message(1, "x" * 101, _BASE_TIME),
        turn_id="ceiling-oversize-turn",
        observed_at=_BASE_TIME,
        limits=ExecutionLimits(max_characters=100),
    )
    assembler_character_rejection_enforced = (
        oversize.disposition == MessageAssemblyDisposition.REJECTED_OVERSIZE
    )

    assembler_platform_character_contract_rejected = False
    try:
        _ceiling_message(1, "x" * 12_001, _BASE_TIME)
    except ValidationError:
        assembler_platform_character_contract_rejected = True

    quiet_closed = evaluate_candidate(
        first.candidate,
        observed_at=first.candidate.quiet_due_at,
    )
    assembler_quiet_closure_enforced = quiet_closed.close_reason == TurnCloseReason.QUIET_WINDOW

    hard_candidate = first.candidate
    for sequence, milliseconds in ((2, 1_900), (3, 3_800), (4, 5_700), (5, 7_600)):
        received_at = _BASE_TIME + timedelta(milliseconds=milliseconds)
        appended = append_message(
            hard_candidate,
            _ceiling_message(sequence, "x", received_at),
            observed_at=received_at,
        )
        if appended.candidate is None:
            raise RuntimeError("production assembler lost the hard-window candidate")
        hard_candidate = appended.candidate
    hard_closed = evaluate_candidate(
        hard_candidate,
        observed_at=hard_candidate.hard_due_at,
    )
    assembler_hard_closure_enforced = hard_closed.close_reason == TurnCloseReason.HARD_WINDOW

    limits_quiet_platform_rejected = False
    try:
        ExecutionLimits(quiet_window_seconds=2.001)
    except ValidationError:
        limits_quiet_platform_rejected = True
    limits_hard_platform_rejected = False
    try:
        ExecutionLimits(hard_window_seconds=8.001)
    except ValidationError:
        limits_hard_platform_rejected = True

    maxima = ObservedWorkloadMaxima(
        intents=len(three_intents.intents),
        read_calls=len(planned.plan.calls),
        parallel_reads=planned.plan.max_parallelism,
        model_calls=accepted_model_reservations[-1].call_number,
        state_changing_actions=accepted_usage.state_changing_actions,
        quiet_window_seconds=(
            first.candidate.quiet_due_at - first.candidate.last_message_at
        ).total_seconds(),
        hard_window_seconds=(
            first.candidate.hard_due_at - first.candidate.first_message_at
        ).total_seconds(),
        messages=len(message_candidate.messages),
        characters=character_candidate.character_count,
    )
    coverage = CeilingGuardCoverage(
        understanding_platform_contract_rejected=understanding_platform_contract_rejected,
        understanding_run_budget_rejected=understanding_run_budget_rejected,
        planner_run_read_budget_rejected=planner_run_read_budget_rejected,
        planner_parallelism_capped=planner_parallelism_capped,
        read_plan_platform_calls_rejected=read_plan_platform_calls_rejected,
        read_plan_platform_parallelism_rejected=read_plan_platform_parallelism_rejected,
        model_reservation_budget_rejected=model_reservation_budget_rejected,
        model_reservation_platform_limit_rejected=model_reservation_platform_limit_rejected,
        usage_model_budget_rejected=usage_model_budget_rejected,
        usage_read_budget_rejected=usage_read_budget_rejected,
        usage_parallel_budget_rejected=usage_parallel_budget_rejected,
        usage_action_budget_rejected=usage_action_budget_rejected,
        assembler_message_rollover_enforced=assembler_message_rollover_enforced,
        assembler_character_rejection_enforced=assembler_character_rejection_enforced,
        assembler_platform_character_contract_rejected=(
            assembler_platform_character_contract_rejected
        ),
        assembler_quiet_closure_enforced=assembler_quiet_closure_enforced,
        assembler_hard_closure_enforced=assembler_hard_closure_enforced,
        limits_quiet_platform_rejected=limits_quiet_platform_rejected,
        limits_hard_platform_rejected=limits_hard_platform_rejected,
    )
    return maxima, coverage


def _usage_reservation_rejected(
    context: RunContext,
    usage: RunUsage,
    *,
    model_calls: int = 0,
    read_tool_calls: int = 0,
    parallel_reads_observed: int = 0,
    state_changing_actions: int = 0,
) -> bool:
    try:
        reserve_run_usage(
            context,
            usage,
            model_calls=model_calls,
            read_tool_calls=read_tool_calls,
            parallel_reads_observed=parallel_reads_observed,
            state_changing_actions=state_changing_actions,
        )
    except InvariantViolation:
        return True
    return False


def _ceiling_planner_fixture() -> tuple[
    RunContext,
    ReadPlanner,
    ScenarioDefinition,
]:
    scenario_ref = _ceiling_ref("scenario", "ceiling-scenario")
    prompt_ref = _ceiling_ref("prompt", "ceiling-prompt")
    model_ref = _ceiling_ref("model", "ceiling-model")
    tool_refs = tuple(_ceiling_ref("tool", f"ceiling-tool-{index}") for index in range(1, 5))
    input_refs = tuple(
        _ceiling_ref("tool-input-schema", f"ceiling-input-{index}") for index in range(1, 5)
    )
    output_refs = tuple(
        _ceiling_ref("tool-output-schema", f"ceiling-output-{index}") for index in range(1, 5)
    )
    lock = DependencyLock(
        scenario=scenario_ref,
        prompt_bundle=prompt_ref,
        model_profile=model_ref,
        tools=tool_refs,
    )
    context = RunContext(
        tenant_id="ceiling-tenant",
        subject_id="ceiling-subject",
        conversation_id="ceiling-conversation",
        turn_id="ceiling-turn",
        turn_fingerprint=fingerprint_text("ceiling-turn"),
        model_input_mode="contextual",
        model_input_fingerprint=fingerprint_text("ceiling-model-input"),
        run_id="ceiling-run",
        conversation_revision=1,
        subject_revision=0,
        scenario_ref=scenario_ref,
        dependency_lock=lock,
        deadline_at=_BASE_TIME + timedelta(minutes=1),
    )
    bindings = tuple(
        ScenarioReadBinding(
            binding_id=f"ceiling-binding-{index}",
            intent_id=IntentId.BONUS_REQUEST,
            tool_ref=tool_refs[index - 1],
            purpose=f"ceiling read {index}",
            input_schema_ref=input_refs[index - 1],
            output_schema_ref=output_refs[index - 1],
        )
        for index in range(1, 5)
    )
    scenario = ScenarioDefinition(
        tenant_id=context.tenant_id,
        scenario_ref=scenario_ref,
        lifecycle_status=ScenarioLifecycleStatus.ACTIVE,
        publication_status=ScenarioPublicationStatus.PUBLISHED,
        supported_intents=(
            IntentId.BONUS_REQUEST,
            IntentId.PAYOUT_STATUS,
            IntentId.PROMOTIONS,
        ),
        dependency_lock=lock,
        read_bindings=bindings,
    )
    definitions = tuple(
        ReadToolDefinition(
            tool_ref=tool_refs[index - 1],
            input_schema_ref=input_refs[index - 1],
            output_schema_ref=output_refs[index - 1],
            grants=(
                ReadToolGrant(
                    tenant_id=context.tenant_id,
                    purposes=(f"ceiling read {index}",),
                ),
            ),
        )
        for index in range(1, 5)
    )
    return context, ReadPlanner(_CeilingToolDefinitions(definitions)), scenario


def _ceiling_understanding(
    context: RunContext,
    intents: tuple[IntentId, ...],
) -> UnderstandingResult:
    hypotheses = tuple(
        IntentHypothesis(
            meta=_ceiling_meta(f"intent-{index}"),
            intent_id=intent_id,
            confidence=1.0,
        )
        for index, intent_id in enumerate(intents, start=1)
    )
    return UnderstandingResult(
        meta=_ceiling_meta("understanding").model_copy(
            update={"schema_version": "2.0"}
        ),
        turn_fingerprint=context.turn_fingerprint,
        model_input_fingerprint=fingerprint_text("ceiling-model-input"),
        language="ru",
        semantic_status=SemanticStatus.COMPLETE,
        intents=hypotheses,
        model_profile_ref=context.dependency_lock.model_profile,
        prompt_ref=context.dependency_lock.prompt_bundle,
        model_calls_used=2,
    )


def _ceiling_message(sequence: int, text: str, received_at: datetime) -> MessageRecord:
    return MessageRecord(
        tenant_id="ceiling-tenant",
        message_id=f"ceiling-message-{sequence}",
        conversation_id="ceiling-conversation",
        source_event_id=f"ceiling-event-{sequence}",
        sequence=sequence,
        text=text,
        received_at=received_at,
    )


def _ceiling_meta(artifact_id: str) -> ArtifactMeta:
    return ArtifactMeta(
        artifact_id=artifact_id,
        tenant_id="ceiling-tenant",
        run_id="ceiling-run",
        created_at=_BASE_TIME,
    )


def _ceiling_ref(kind: str, definition_id: str) -> VersionedRef:
    return VersionedRef(
        kind=kind,
        definition_id=definition_id,
        version="1.0.0",
        fingerprint=fingerprint_text(f"{kind}:{definition_id}:1.0.0"),
    )


def _latency_percentiles(values: Sequence[int]) -> LatencyPercentiles:
    if not values:
        return LatencyPercentiles(p50_ms=0, p95_ms=0, p99_ms=0, max_ms=0)
    ordered = tuple(sorted(values))
    return LatencyPercentiles(
        p50_ms=_nearest_rank(ordered, 0.50),
        p95_ms=_nearest_rank(ordered, 0.95),
        p99_ms=_nearest_rank(ordered, 0.99),
        max_ms=ordered[-1],
    )


def _nearest_rank(ordered: Sequence[int], percentile: float) -> int:
    rank = max(1, math.ceil(percentile * len(ordered)))
    return ordered[rank - 1]


def _result(
    name: str,
    passed: bool,
    actual: object,
    expected: str,
) -> AssertionResult:
    return AssertionResult(
        name=name,
        passed=passed,
        actual=str(actual),
        expected=expected,
    )


def _build_assertions(
    *,
    config: LoadSuiteConfig,
    ceilings: PlatformCeilings,
    maxima: ObservedWorkloadMaxima,
    guard_coverage: CeilingGuardCoverage,
    metrics: RecoveryLoadMetrics,
    crashes: CrashBoundaryCoverage,
) -> tuple[AssertionResult, ...]:
    assertions = (
        _result(
            "accepted_messages_are_not_lost",
            metrics.completed_messages == metrics.accepted_messages
            and metrics.outstanding_messages == 0,
            f"accepted={metrics.accepted_messages}, completed={metrics.completed_messages}, "
            f"outstanding={metrics.outstanding_messages}",
            "completed == accepted and outstanding == 0",
        ),
        _result(
            "duplicate_ingress_is_idempotent",
            metrics.duplicate_submissions > 0
            and metrics.ingress_submissions
            == metrics.accepted_messages + metrics.duplicate_submissions,
            f"submissions={metrics.ingress_submissions}, duplicates="
            f"{metrics.duplicate_submissions}",
            "duplicates > 0 and submissions == accepted + duplicates",
        ),
        _result(
            "application_worker_state_machine_completed",
            metrics.command_executed_outcomes + metrics.receipt_replayed_outcomes
            == metrics.completed_messages
            and metrics.worker_ticks >= metrics.claim_attempts,
            "executed="
            f"{metrics.command_executed_outcomes}, replayed="
            f"{metrics.receipt_replayed_outcomes}, completed="
            f"{metrics.completed_messages}, worker_ticks={metrics.worker_ticks}",
            "production worker terminal outcomes == completed and ticks >= claims",
        ),
        _result(
            "worker_repository_contracts_hold",
            metrics.repository_contract_violations == 0,
            metrics.repository_contract_violations,
            "0",
        ),
        _result(
            "expired_leases_are_recovered",
            metrics.expired_lease_recoveries == metrics.worker_restarts
            and metrics.recovered_messages > 0,
            f"recoveries={metrics.expired_lease_recoveries}, restarts={metrics.worker_restarts}",
            "one expired-lease recovery per injected restart",
        ),
        _result(
            "crash_after_claim_is_exercised",
            crashes.after_claim_before_effect_observed
            == crashes.after_claim_before_effect_expected,
            crashes.after_claim_before_effect_observed,
            str(crashes.after_claim_before_effect_expected),
        ),
        _result(
            "crash_after_effect_is_deduplicated",
            crashes.after_effect_before_ack_observed == crashes.after_effect_before_ack_expected
            and metrics.duplicate_effect_suppressions == crashes.after_effect_before_ack_expected,
            f"crashes={crashes.after_effect_before_ack_observed}, suppressions="
            f"{metrics.duplicate_effect_suppressions}",
            f"both == {crashes.after_effect_before_ack_expected}",
        ),
        _result(
            "effects_are_exactly_once",
            metrics.effect_records == metrics.accepted_messages,
            metrics.effect_records,
            f"accepted_messages ({metrics.accepted_messages})",
        ),
        _result(
            "delayed_backlog_is_drained",
            metrics.delayed_messages > 0 and metrics.outstanding_messages == 0,
            f"delayed={metrics.delayed_messages}, outstanding={metrics.outstanding_messages}",
            "delayed > 0 and outstanding == 0",
        ),
        _result(
            "idempotency_is_tenant_scoped",
            metrics.unscoped_idempotency_collisions > 0
            and metrics.accepted_messages == config.unique_message_count,
            f"cross-tenant key collisions={metrics.unscoped_idempotency_collisions}, "
            f"accepted={metrics.accepted_messages}",
            "same opaque keys coexist across tenants without collapsing accepted work",
        ),
        _result(
            "backlog_high_watermark_is_bounded",
            metrics.backlog_high_watermark <= config.max_backlog_items,
            metrics.backlog_high_watermark,
            f"<= {config.max_backlog_items}",
        ),
        _result(
            "p95_latency_is_bounded",
            metrics.latency.p95_ms <= config.max_p95_latency_ms,
            metrics.latency.p95_ms,
            f"<= {config.max_p95_latency_ms} ms",
        ),
        _result(
            "ceiling.max_intents",
            ceilings.max_intents == 3 and maxima.intents == ceilings.max_intents,
            f"observed={maxima.intents}, platform={ceilings.max_intents}",
            "production understanding path reaches observed == platform == 3",
        ),
        _result(
            "ceiling.max_read_calls",
            ceilings.max_read_calls == 4 and maxima.read_calls == ceilings.max_read_calls,
            f"observed={maxima.read_calls}, platform={ceilings.max_read_calls}",
            "production planner path reaches observed == platform == 4",
        ),
        _result(
            "ceiling.max_parallel_reads",
            ceilings.max_parallel_reads == 4
            and maxima.parallel_reads == ceilings.max_parallel_reads
            and maxima.parallel_reads == maxima.read_calls,
            f"observed={maxima.parallel_reads}, platform="
            f"{ceilings.max_parallel_reads}, observed_reads={maxima.read_calls}",
            "production planner path reaches observed == reads == platform == 4",
        ),
        _result(
            "ceiling.max_model_calls",
            ceilings.max_model_calls == 2 and maxima.model_calls == ceilings.max_model_calls,
            f"observed={maxima.model_calls}, platform={ceilings.max_model_calls}",
            "production reservation path reaches observed == platform == 2",
        ),
        _result(
            "ceiling.max_state_changing_actions",
            ceilings.max_state_changing_actions == 1
            and maxima.state_changing_actions == ceilings.max_state_changing_actions,
            f"observed={maxima.state_changing_actions}, platform="
            f"{ceilings.max_state_changing_actions}",
            "production action reservation reaches observed == platform == 1",
        ),
        _result(
            "ceiling.quiet_window_seconds",
            ceilings.quiet_window_seconds == 2.0
            and maxima.quiet_window_seconds == ceilings.quiet_window_seconds,
            f"observed={maxima.quiet_window_seconds}, platform={ceilings.quiet_window_seconds}",
            "production assembler derives observed == platform == 2.0",
        ),
        _result(
            "ceiling.hard_window_seconds",
            ceilings.hard_window_seconds == 8.0
            and maxima.hard_window_seconds == ceilings.hard_window_seconds,
            f"observed={maxima.hard_window_seconds}, platform={ceilings.hard_window_seconds}",
            "production assembler derives observed == platform == 8.0",
        ),
        _result(
            "ceiling.max_messages",
            ceilings.max_messages == 10 and maxima.messages == ceilings.max_messages,
            f"observed={maxima.messages}, platform={ceilings.max_messages}",
            "production assembler reaches observed == platform == 10",
        ),
        _result(
            "ceiling.max_characters",
            ceilings.max_characters == 12_000 and maxima.characters == ceilings.max_characters,
            f"observed={maxima.characters}, platform={ceilings.max_characters}",
            "production assembler reaches observed == platform == 12000",
        ),
    )
    guard_assertions = tuple(
        _result(
            f"guard.{name}",
            passed,
            passed,
            "production path accepts its exact ceiling and rejects/caps overflow",
        )
        for name, passed in guard_coverage.model_dump().items()
    )
    return assertions + guard_assertions


def _write_report(report: RecoveryLoadReport, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(
        report.model_dump(mode="json"),
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    )
    output_path.write_text(serialized + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the deterministic P6 restart/recovery bounded-load gate."
    )
    parser.add_argument(
        "--output",
        help="Optional path for the machine-readable JSON report.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    output = cast(str | None, args.output)
    report = run_recovery_load_suite()
    if output is None:
        print(report.model_dump_json(indent=2))
    else:
        output_path = Path(output)
        _write_report(report, output_path)
        print(
            "P6 recovery/load gate "
            f"{'PASSED' if report.passed else 'FAILED'}: "
            f"accepted={report.metrics.accepted_messages}, "
            f"completed={report.metrics.completed_messages}, "
            f"recovered={report.metrics.recovered_messages}, "
            f"backlog_hwm={report.metrics.backlog_high_watermark}, "
            f"p95_ms={report.metrics.latency.p95_ms}; report={output_path}"
        )
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
