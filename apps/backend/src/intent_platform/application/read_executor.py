from __future__ import annotations

import json
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from time import monotonic
from typing import Annotated, Protocol

from pydantic import Field, model_validator

from intent_platform.application.read_planner import (
    PlannedReadBatch,
    PlannedReadContract,
)
from intent_platform.domain.base import (
    ArtifactMeta,
    ContractModel,
    Fingerprint,
    OpaqueId,
    VersionedRef,
    fingerprint_text,
)
from intent_platform.domain.context import RunContext
from intent_platform.domain.enums import ReadCallStatus
from intent_platform.domain.evidence import EvidenceItem
from intent_platform.domain.invariants import assert_read_plan_budget, assert_run_usage
from intent_platform.domain.limits import ExecutionLimits
from intent_platform.domain.read_outcomes import (
    AuthoritativeRevision,
    AuthoritativeVersionMap,
    EvidenceReadOutcome,
    EvidenceReadStatus,
)
from intent_platform.domain.retrieval import ReadCallResult, ReadCallSpec
from intent_platform.domain.run import RunUsage
from intent_platform.domain.scenarios import ReadToolDefinition
from intent_platform.observability import (
    TraceContext,
    activate_trace,
    bind_current_context,
    current_trace,
    get_flow_recorder,
    new_trace,
)


class ReadRegistryError(LookupError):
    """A plan references a tool, schema, or grant outside the explicit registry."""


class ReadExecutionContractError(ValueError):
    """A reservation or tool result violated the provider-neutral read contract."""


class ReadReservationReplayError(RuntimeError):
    """A reserved batch replay cannot re-run tools without durable result replay."""


class ReadToolOutput(ContractModel):
    """One terminal call result and its typed authoritative read, when available."""

    result: ReadCallResult
    read_outcome: EvidenceReadOutcome | None = None

    @model_validator(mode="after")
    def validate_exact_references(self) -> ReadToolOutput:
        item_refs = tuple(
            item.to_ref()
            for item in (() if self.read_outcome is None else self.read_outcome.items)
        )
        if self.result.evidence_refs != item_refs:
            raise ValueError("read result must reference its exact Evidence items in order")
        _validate_read_status_mapping(self.result, self.read_outcome)
        return self


class ReadToolHandler(Protocol):
    """Synchronous provider-neutral port; handlers used in parallel must be thread-safe."""

    def read(
        self,
        context: RunContext,
        call: ReadCallSpec,
        contract: PlannedReadContract,
    ) -> ReadToolOutput: ...


class ReadReservation(ContractModel):
    tenant_id: OpaqueId
    run_id: OpaqueId
    reservation_key: Fingerprint
    read_tool_calls: Annotated[
        int,
        Field(ge=1, le=ExecutionLimits.PLATFORM_MAX_READ_CALLS),
    ]
    parallel_reads_observed: Annotated[
        int,
        Field(ge=1, le=ExecutionLimits.PLATFORM_MAX_PARALLEL_READS),
    ]
    usage: RunUsage
    replayed: bool = False


class ReadUsageReservationPort(Protocol):
    """Atomically persist-or-replay one exact reservation before any tool I/O."""

    def reserve_reads(
        self,
        context: RunContext,
        *,
        reservation_key: Fingerprint,
        read_tool_calls: int,
        parallel_reads_observed: int,
    ) -> ReadReservation: ...


@dataclass(frozen=True, slots=True)
class RegisteredReadTool:
    definition: ReadToolDefinition
    handler: ReadToolHandler


class ReadToolRegistry:
    """Immutable allowlist keyed by the complete versioned tool reference."""

    def __init__(self, registrations: Iterable[RegisteredReadTool]) -> None:
        by_ref: dict[tuple[str, str, str, str], RegisteredReadTool] = {}
        for registration in registrations:
            key = _ref_key(registration.definition.tool_ref)
            if key in by_ref:
                raise ValueError("read tool registry cannot repeat an exact tool version")
            by_ref[key] = registration
        self._by_ref = by_ref

    def definition_for(self, tool_ref: VersionedRef) -> ReadToolDefinition | None:
        registration = self._by_ref.get(_ref_key(tool_ref))
        return None if registration is None else registration.definition

    def resolve(
        self,
        context: RunContext,
        call: ReadCallSpec,
        contract: PlannedReadContract,
    ) -> RegisteredReadTool:
        registration = self._by_ref.get(_ref_key(call.tool_ref))
        if registration is None:
            raise ReadRegistryError("read plan references an unregistered tool version")
        definition = registration.definition
        if definition.tool_ref != call.tool_ref:
            raise ReadRegistryError("read registry reference does not match exactly")
        if (
            definition.input_schema_ref != contract.input_schema_ref
            or definition.output_schema_ref != contract.output_schema_ref
        ):
            raise ReadRegistryError("read plan schemas do not match the registered tool")
        if not definition.grants_access(
            tenant_id=context.tenant_id,
            purpose=call.purpose,
        ):
            raise ReadRegistryError("tool is not granted for this tenant and purpose")
        if any(
            argument.tenant_id != context.tenant_id
            or argument.run_id != context.run_id
            for argument in call.arguments
        ):
            raise ReadRegistryError("read call input crossed tenant or run scope")
        argument_kinds = tuple(argument.artifact_kind for argument in call.arguments)
        if argument_kinds != definition.input_artifact_kinds:
            raise ReadRegistryError("read call inputs do not match the registered schema")
        return registration


class ReadExecutionOutcome(ContractModel):
    reservation: ReadReservation
    results: Annotated[tuple[ReadCallResult, ...], Field(min_length=1, max_length=4)]
    read_outcomes: Annotated[
        tuple[EvidenceReadOutcome | None, ...],
        Field(min_length=1, max_length=4),
    ]

    @model_validator(mode="after")
    def validate_scope(self) -> ReadExecutionOutcome:
        if len(self.read_outcomes) != len(self.results):
            raise ValueError("typed read outcomes must align with result order")
        if any(
            result.meta.tenant_id != self.reservation.tenant_id
            or result.meta.run_id != self.reservation.run_id
            for result in self.results
        ):
            raise ValueError("read execution outcome crossed reservation scope")
        for result, outcome in zip(self.results, self.read_outcomes, strict=True):
            _validate_read_status_mapping(result, outcome)
            if outcome is not None and (
                outcome.tenant_id != self.reservation.tenant_id
                or outcome.run_id != self.reservation.run_id
            ):
                raise ValueError("typed read outcome crossed reservation scope")

        item_refs = tuple(item.to_ref() for item in self.evidence_items)
        if len(item_refs) != len(set(item_refs)):
            raise ValueError("read outcome cannot share Evidence between calls")
        revisions: dict[tuple[object, str], int] = {}
        for revision in self.authoritative_revisions:
            key = (revision.revision_scope, revision.resource_id)
            existing = revisions.get(key)
            if existing is not None and existing != revision.source_revision:
                raise ValueError("read outcomes contain conflicting authoritative revisions")
            revisions[key] = revision.source_revision
        return self

    @property
    def evidence_items(self) -> tuple[EvidenceItem, ...]:
        return tuple(
            item
            for outcome in self.read_outcomes
            if outcome is not None
            for item in outcome.items
        )

    @property
    def authoritative_revisions(self) -> tuple[AuthoritativeRevision, ...]:
        return tuple(
            revision
            for outcome in self.read_outcomes
            if outcome is not None
            for revision in outcome.authoritative_revisions
        )

    def authoritative_version_map(self) -> AuthoritativeVersionMap:
        unique: dict[tuple[object, str], AuthoritativeRevision] = {}
        for revision in self.authoritative_revisions:
            key = (revision.revision_scope, revision.resource_id)
            unique.setdefault(key, revision)
        return AuthoritativeVersionMap(
            tenant_id=self.reservation.tenant_id,
            run_id=self.reservation.run_id,
            revisions=tuple(unique.values()),
        )


class ReadExecutor:
    def __init__(
        self,
        registry: ReadToolRegistry,
        reservations: ReadUsageReservationPort,
    ) -> None:
        self._registry = registry
        self._reservations = reservations

    def execute(
        self,
        context: RunContext,
        batch: PlannedReadBatch,
        *,
        timeout_seconds: float | None = None,
    ) -> ReadExecutionOutcome:
        if timeout_seconds is not None and timeout_seconds <= 0:
            raise ReadExecutionContractError("read execution deadline has expired")
        execution_started = monotonic()
        try:
            assert_read_plan_budget(context, batch.plan)
        except ValueError as exc:
            raise ReadExecutionContractError(
                "read plan violates the pinned run budget"
            ) from exc
        waves = _validate_and_build_waves(batch)

        # Resolve every exact ref/schema/grant/input before reservation or tool I/O.
        registrations = {
            call.call_id: self._registry.resolve(context, call, contract)
            for call, contract in zip(
                batch.plan.calls,
                batch.contracts,
                strict=True,
            )
        }
        actual_parallelism = min(
            batch.plan.max_parallelism,
            max(len(wave) for wave in waves),
        )
        reservation_key = _logical_reservation_key(context, batch)
        reservation = self._reservations.reserve_reads(
            context,
            reservation_key=reservation_key,
            read_tool_calls=len(batch.plan.calls),
            parallel_reads_observed=actual_parallelism,
        )
        _validate_reservation(
            context,
            reservation,
            reservation_key=reservation_key,
            read_tool_calls=len(batch.plan.calls),
            parallel_reads_observed=actual_parallelism,
        )
        if reservation.replayed:
            raise ReadReservationReplayError(
                "read reservation was replayed; durable result replay is unavailable"
            )

        calls_by_id = {call.call_id: call for call in batch.plan.calls}
        outputs_by_id: dict[str, ReadToolOutput] = {}
        for wave in waves:
            executable: list[ReadCallSpec] = []
            for call_id in wave:
                call = calls_by_id[call_id]
                dependency_results = tuple(
                    outputs_by_id[dependency].result
                    for dependency in call.depends_on
                )
                if dependency_results and any(
                    result.status != ReadCallStatus.COMPLETED
                    for result in dependency_results
                ):
                    outputs_by_id[call_id] = _synthetic_output(
                        call,
                        status=ReadCallStatus.CANCELLED,
                        error_code="dependency_not_completed",
                    )
                else:
                    executable.append(call)

            for start in range(0, len(executable), batch.plan.max_parallelism):
                chunk = executable[start : start + batch.plan.max_parallelism]
                remaining_execution_seconds = (
                    None
                    if timeout_seconds is None
                    else max(
                        0.0,
                        timeout_seconds - (monotonic() - execution_started),
                    )
                )
                chunk_results = self._execute_independent_chunk(
                    context,
                    chunk,
                    registrations,
                    contracts_by_id={
                        contract.call_id: contract
                        for contract in batch.contracts
                    },
                    timeout_seconds=remaining_execution_seconds,
                )
                outputs_by_id.update(
                    (output.result.call_id, output) for output in chunk_results
                )

        ordered_outputs = tuple(
            outputs_by_id[call.call_id] for call in batch.plan.calls
        )
        return ReadExecutionOutcome(
            reservation=reservation,
            results=tuple(output.result for output in ordered_outputs),
            read_outcomes=tuple(output.read_outcome for output in ordered_outputs),
        )

    def _execute_independent_chunk(
        self,
        context: RunContext,
        calls: list[ReadCallSpec],
        registrations: dict[str, RegisteredReadTool],
        contracts_by_id: dict[str, PlannedReadContract],
        timeout_seconds: float | None,
    ) -> tuple[ReadToolOutput, ...]:
        if not calls:
            return ()
        if timeout_seconds is not None and timeout_seconds <= 0:
            return tuple(
                _synthetic_output(
                    call,
                    status=ReadCallStatus.FAILED,
                    error_code="tool_execution_timed_out",
                )
                for call in calls
            )
        pool = ThreadPoolExecutor(
            max_workers=len(calls),
            thread_name_prefix="intent-read",
        )
        started_at = monotonic()
        try:
            futures = tuple(
                pool.submit(
                    bind_current_context(
                        self._invoke_observed,
                        context,
                        call,
                        contracts_by_id[call.call_id],
                        registrations[call.call_id],
                        _read_trace(),
                    )
                )
                for call in calls
            )
            # Fan-in follows plan order, never completion order.
            outputs: list[ReadToolOutput] = []
            for call, future in zip(calls, futures, strict=True):
                elapsed_seconds = monotonic() - started_at
                remaining_seconds = max(0.0, call.timeout_ms / 1000 - elapsed_seconds)
                if timeout_seconds is not None:
                    remaining_seconds = min(
                        remaining_seconds,
                        max(0.0, timeout_seconds - elapsed_seconds),
                    )
                try:
                    outputs.append(future.result(timeout=remaining_seconds))
                except FutureTimeoutError:
                    future.cancel()
                    outputs.append(
                        _synthetic_output(
                            call,
                            status=ReadCallStatus.FAILED,
                            error_code="tool_execution_timed_out",
                        )
                    )
            return tuple(outputs)
        finally:
            # Read handlers are side-effect free. A provider that ignores its
            # timeout may finish in the background, but it cannot hold the API
            # response or mutate application state.
            pool.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def _invoke_observed(
        context: RunContext,
        call: ReadCallSpec,
        contract: PlannedReadContract,
        registration: RegisteredReadTool,
        trace: TraceContext,
    ) -> ReadToolOutput:
        with activate_trace(trace):
            recorder = get_flow_recorder()
            if recorder is None:
                return ReadExecutor._invoke(context, call, contract, registration)
            with recorder.stage(
                event="read.call",
                stage="read_execute",
                trace=trace,
                fields={
                    "tenant_id": context.tenant_id,
                    "run_id": context.run_id,
                    "call_id": call.call_id,
                },
            ):
                output = ReadExecutor._invoke(context, call, contract, registration)
            recorder.emit(
                event="read.call.outcome",
                stage="read_execute",
                status=output.result.status.value,
                trace=trace,
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                call_id=call.call_id,
            )
            return output

    @staticmethod
    def _invoke(
        context: RunContext,
        call: ReadCallSpec,
        contract: PlannedReadContract,
        registration: RegisteredReadTool,
    ) -> ReadToolOutput:
        try:
            output = registration.handler.read(context, call, contract)
        except Exception:
            return _synthetic_output(
                call,
                status=ReadCallStatus.FAILED,
                error_code="tool_execution_failed",
            )
        if not isinstance(output, ReadToolOutput):
            raise ReadExecutionContractError("read handler returned an invalid output type")
        output_bytes = len(output.model_dump_json().encode("utf-8"))
        if output_bytes > call.output_limit_bytes:
            return _synthetic_output(
                call,
                status=ReadCallStatus.FAILED,
                error_code="tool_output_limit_exceeded",
            )
        _validate_tool_output(
            context,
            call,
            contract,
            registration.definition,
            output,
        )
        return output


def _read_trace() -> TraceContext:
    parent = current_trace()
    return parent.child() if parent is not None else new_trace()


def _validate_and_build_waves(batch: PlannedReadBatch) -> tuple[tuple[str, ...], ...]:
    contracts_by_id = {contract.call_id: contract for contract in batch.contracts}
    calls_by_id = {call.call_id: call for call in batch.plan.calls}
    roots: list[str] = []
    dependents: list[str] = []
    for call, contract in zip(batch.plan.calls, batch.contracts, strict=True):
        if not call.depends_on:
            roots.append(call.call_id)
            continue
        dependents.append(call.call_id)
        for dependency_id in call.depends_on:
            dependency = calls_by_id[dependency_id]
            if dependency.depends_on:
                raise ReadExecutionContractError(
                    "read dependency depth cannot exceed one"
                )
            if contracts_by_id[dependency_id].intent_id != contract.intent_id:
                raise ReadExecutionContractError(
                    "read dependencies cannot cross intent owners"
                )
    waves = tuple(wave for wave in (tuple(roots), tuple(dependents)) if wave)
    if not waves:
        raise ReadExecutionContractError("read execution requires at least one call")
    return waves


def _validate_reservation(
    context: RunContext,
    reservation: ReadReservation,
    *,
    reservation_key: Fingerprint,
    read_tool_calls: int,
    parallel_reads_observed: int,
) -> None:
    if (
        reservation.tenant_id != context.tenant_id
        or reservation.run_id != context.run_id
    ):
        raise ReadExecutionContractError("read reservation crossed run scope")
    if reservation.reservation_key != reservation_key:
        raise ReadExecutionContractError("read reservation acknowledged another plan")
    if reservation.read_tool_calls != read_tool_calls:
        raise ReadExecutionContractError("read reservation acknowledged another call count")
    if reservation.parallel_reads_observed != parallel_reads_observed:
        raise ReadExecutionContractError(
            "read reservation acknowledged another parallelism"
        )
    try:
        assert_run_usage(context, reservation.usage)
    except ValueError as exc:
        raise ReadExecutionContractError("read reservation exceeds run limits") from exc
    if reservation.usage.read_tool_calls < read_tool_calls:
        raise ReadExecutionContractError("read reservation did not count every call")
    if reservation.usage.max_parallel_reads_observed < parallel_reads_observed:
        raise ReadExecutionContractError("read reservation understated parallelism")


def _validate_tool_output(
    context: RunContext,
    call: ReadCallSpec,
    contract: PlannedReadContract,
    definition: ReadToolDefinition,
    output: ReadToolOutput,
) -> None:
    result = output.result
    if (
        result.meta.tenant_id != context.tenant_id
        or result.meta.run_id != context.run_id
    ):
        raise ReadExecutionContractError("read result crossed tenant or run scope")
    if result.call_id != call.call_id or result.tool_ref != call.tool_ref:
        raise ReadExecutionContractError("read result does not match its exact call")
    terminal_statuses = {
        ReadCallStatus.COMPLETED,
        ReadCallStatus.INSUFFICIENT,
        ReadCallStatus.FAILED,
        ReadCallStatus.CANCELLED,
        ReadCallStatus.SUPERSEDED,
    }
    if result.status not in terminal_statuses:
        raise ReadExecutionContractError("read handler returned a non-terminal status")
    evidence_keys = [
        (
            evidence_ref.tenant_id,
            evidence_ref.run_id,
            evidence_ref.artifact_id,
            evidence_ref.fingerprint,
        )
        for evidence_ref in result.evidence_refs
    ]
    if len(evidence_keys) != len(set(evidence_keys)):
        raise ReadExecutionContractError("read result repeated an Evidence reference")
    if any(
        evidence_ref.tenant_id != context.tenant_id
        or evidence_ref.run_id != context.run_id
        or evidence_ref.artifact_kind not in definition.output_artifact_kinds
        for evidence_ref in result.evidence_refs
    ):
        raise ReadExecutionContractError("read result violates the output schema or scope")
    outcome = output.read_outcome
    expected_refs = tuple(
        item.to_ref()
        for item in (() if outcome is None else outcome.items)
    )
    if result.evidence_refs != expected_refs:
        raise ReadExecutionContractError(
            "read result does not reference its exact typed Evidence"
        )
    try:
        _validate_read_status_mapping(result, outcome)
    except ValueError as exc:
        raise ReadExecutionContractError(
            "read result status contradicts its typed outcome"
        ) from exc
    if outcome is not None and (
        outcome.tenant_id != context.tenant_id
        or outcome.run_id != context.run_id
        or outcome.intent_id != contract.intent_id
        or outcome.purpose != call.purpose
    ):
        raise ReadExecutionContractError(
            "typed read outcome violates call intent, purpose, or scope"
        )
    if outcome is not None:
        expected_revisions = tuple(
            AuthoritativeRevision(
                revision_scope=item.revision_scope,
                resource_id=item.resource_id,
                source_revision=item.source_revision,
            )
            for item in outcome.items
        )
        if outcome.authoritative_revisions != expected_revisions:
            raise ReadExecutionContractError(
                "typed read outcome revisions do not match its Evidence"
            )
    for item in (() if outcome is None else outcome.items):
        if (
            item.meta.tenant_id != context.tenant_id
            or item.meta.run_id != context.run_id
            or item.intent_id != contract.intent_id
            or item.subject_id != context.subject_id
            or item.purpose != call.purpose
            or item.source_ref != call.tool_ref
            or any(
                fact.meta.tenant_id != context.tenant_id
                or fact.meta.run_id != context.run_id
                for fact in item.facts
            )
        ):
            raise ReadExecutionContractError(
                "Evidence item violates call intent, purpose, source, subject, or scope"
            )
    if result.status == ReadCallStatus.COMPLETED and not result.evidence_refs:
        raise ReadExecutionContractError("completed read result requires Evidence")
    if result.status == ReadCallStatus.COMPLETED and result.error_code is not None:
        raise ReadExecutionContractError("completed read result cannot contain an error")
    non_success_statuses = {
        ReadCallStatus.INSUFFICIENT,
        ReadCallStatus.FAILED,
        ReadCallStatus.CANCELLED,
        ReadCallStatus.SUPERSEDED,
    }
    if result.status in non_success_statuses and not result.error_code:
        raise ReadExecutionContractError("non-successful read requires an error code")
    if (
        result.status
        in {
            ReadCallStatus.FAILED,
            ReadCallStatus.CANCELLED,
            ReadCallStatus.SUPERSEDED,
        }
        and result.evidence_refs
    ):
        raise ReadExecutionContractError(
            "failed, cancelled, or superseded read cannot supply Evidence"
        )


def _synthetic_output(
    call: ReadCallSpec,
    *,
    status: ReadCallStatus,
    error_code: str,
) -> ReadToolOutput:
    return ReadToolOutput(
        result=ReadCallResult(
            meta=ArtifactMeta(
                artifact_id=f"read-result-{fingerprint_text(call.call_id)[:32]}",
                tenant_id=call.meta.tenant_id,
                run_id=call.meta.run_id,
                created_at=call.meta.created_at,
            ),
            call_id=call.call_id,
            tool_ref=call.tool_ref,
            status=status,
            error_code=error_code,
            duration_ms=0,
        )
    )


def _validate_read_status_mapping(
    result: ReadCallResult,
    outcome: EvidenceReadOutcome | None,
) -> None:
    if outcome is None:
        if result.status not in {
            ReadCallStatus.FAILED,
            ReadCallStatus.CANCELLED,
            ReadCallStatus.SUPERSEDED,
        }:
            raise ValueError("terminal read without typed outcome has an invalid status")
        return

    if outcome.status == EvidenceReadStatus.COMPLETE:
        if result.status != ReadCallStatus.COMPLETED or result.error_code is not None:
            raise ValueError("complete typed read must map to a completed call")
        return

    expected_code = outcome.code.value if outcome.code is not None else None
    if result.status != ReadCallStatus.INSUFFICIENT or result.error_code != expected_code:
        raise ValueError("non-complete typed read must map to an exact insufficient call")


def _ref_key(ref: VersionedRef) -> tuple[str, str, str, str]:
    return (ref.kind, ref.definition_id, ref.version, ref.fingerprint)


def _logical_reservation_key(
    context: RunContext,
    batch: PlannedReadBatch,
) -> Fingerprint:
    """Fingerprint logical reads without timestamp-bearing artifact metadata."""

    payload = {
        "tenant_id": context.tenant_id,
        "run_id": context.run_id,
        "turn_fingerprint": context.turn_fingerprint,
        "max_parallelism": batch.plan.max_parallelism,
        "calls": [
            {
                "call_id": call.call_id,
                "tool_ref": call.tool_ref.model_dump(mode="json"),
                "purpose": call.purpose,
                "arguments": [
                    argument.model_dump(mode="json") for argument in call.arguments
                ],
                "depends_on": list(call.depends_on),
                "timeout_ms": call.timeout_ms,
                "output_limit_bytes": call.output_limit_bytes,
                "contract": contract.model_dump(mode="json"),
            }
            for call, contract in zip(
                batch.plan.calls,
                batch.contracts,
                strict=True,
            )
        ],
    }
    return fingerprint_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    )
