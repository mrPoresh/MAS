from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event

from intent_platform.application.read_executor import (
    ReadExecutionContractError,
    ReadExecutor,
    ReadRegistryError,
    ReadReservation,
    ReadReservationReplayError,
    ReadToolOutput,
    ReadToolRegistry,
    RegisteredReadTool,
)
from intent_platform.application.read_planner import (
    PlannedReadBatch,
    PlannedReadContract,
    ReadPlanner,
)
from intent_platform.domain.base import (
    ArtifactMeta,
    VersionedRef,
    fingerprint_text,
)
from intent_platform.domain.context import DependencyLock, RunContext
from intent_platform.domain.enums import (
    EvidenceAuthority,
    EvidenceRevisionScope,
    IntentId,
    ReadCallStatus,
    SemanticStatus,
)
from intent_platform.domain.evidence import EvidenceFact, EvidenceItem
from intent_platform.domain.inference import IntentHypothesis, UnderstandingResult
from intent_platform.domain.invariants import reserve_run_usage
from intent_platform.domain.read_outcomes import (
    AuthoritativeRevision,
    EvidenceReadCode,
    EvidenceReadOutcome,
    EvidenceReadStatus,
)
from intent_platform.domain.retrieval import ReadCallResult, ReadCallSpec
from intent_platform.domain.run import RunUsage
from intent_platform.domain.scenarios import (
    ReadToolDefinition,
    ReadToolGrant,
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
    ScenarioReadBinding,
)

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


def ref(kind: str, definition_id: str) -> VersionedRef:
    return VersionedRef(
        kind=kind,
        definition_id=definition_id,
        version="1.0.0",
        fingerprint=fingerprint_text(f"{kind}:{definition_id}"),
    )


SCENARIO = ref("scenario", "support")
PROMPT = ref("prompt", "understand")
MODEL = ref("model", "gpt")
PROFILE_TOOL = ref("tool", "profile")
PAYOUT_TOOL = ref("tool", "payout")
PROFILE_INPUT = ref("tool-input-schema", "profile-input")
PROFILE_OUTPUT = ref("tool-output-schema", "profile-output")
PAYOUT_INPUT = ref("tool-input-schema", "payout-input")
PAYOUT_OUTPUT = ref("tool-output-schema", "payout-output")
LOCK = DependencyLock(
    scenario=SCENARIO,
    prompt_bundle=PROMPT,
    model_profile=MODEL,
    tools=(PROFILE_TOOL, PAYOUT_TOOL),
)


def meta(artifact_id: str, *, tenant_id: str = "tenant-a") -> ArtifactMeta:
    return ArtifactMeta(
        artifact_id=artifact_id,
        tenant_id=tenant_id,
        run_id="run-1",
        created_at=NOW,
    )


def context() -> RunContext:
    return RunContext(
        tenant_id="tenant-a",
        subject_id="user-1",
        conversation_id="conversation-1",
        turn_id="turn-1",
        turn_fingerprint=fingerprint_text("turn"),
        model_input_mode="contextual",
        model_input_fingerprint=fingerprint_text("text"),
        run_id="run-1",
        conversation_revision=1,
        subject_revision=1,
        scenario_ref=SCENARIO,
        dependency_lock=LOCK,
        deadline_at=NOW + timedelta(seconds=30),
    )


def understanding() -> UnderstandingResult:
    intent = IntentHypothesis(
        meta=meta("intent"),
        intent_id=IntentId.PAYOUT_STATUS,
        confidence=0.95,
    )
    return UnderstandingResult(
        meta=meta("understanding").model_copy(update={"schema_version": "2.0"}),
        turn_fingerprint=fingerprint_text("turn"),
        model_input_fingerprint=fingerprint_text("text"),
        language="ru",
        semantic_status=SemanticStatus.COMPLETE,
        intents=(intent,),
        model_profile_ref=MODEL,
        prompt_ref=PROMPT,
    )


def binding(
    binding_id: str,
    tool: VersionedRef,
    purpose: str,
    *,
    depends_on: tuple[str, ...] = (),
) -> ScenarioReadBinding:
    return ScenarioReadBinding(
        binding_id=binding_id,
        intent_id=IntentId.PAYOUT_STATUS,
        tool_ref=tool,
        purpose=purpose,
        input_schema_ref=PROFILE_INPUT if tool == PROFILE_TOOL else PAYOUT_INPUT,
        output_schema_ref=PROFILE_OUTPUT if tool == PROFILE_TOOL else PAYOUT_OUTPUT,
        depends_on=depends_on,
    )


def scenario(*bindings: ScenarioReadBinding) -> ScenarioDefinition:
    return ScenarioDefinition(
        tenant_id="tenant-a",
        scenario_ref=SCENARIO,
        lifecycle_status=ScenarioLifecycleStatus.ACTIVE,
        publication_status=ScenarioPublicationStatus.PUBLISHED,
        supported_intents=(IntentId.PAYOUT_STATUS,),
        dependency_lock=LOCK,
        read_bindings=bindings,
    )


def definition(
    tool: VersionedRef,
    purpose: str,
    *,
    tenant_id: str = "tenant-a",
    input_schema: VersionedRef | None = None,
) -> ReadToolDefinition:
    return ReadToolDefinition(
        tool_ref=tool,
        input_schema_ref=(
            input_schema
            if input_schema is not None
            else PROFILE_INPUT
            if tool == PROFILE_TOOL
            else PAYOUT_INPUT
        ),
        output_schema_ref=PROFILE_OUTPUT if tool == PROFILE_TOOL else PAYOUT_OUTPUT,
        grants=(ReadToolGrant(tenant_id=tenant_id, purposes=(purpose,)),),
    )


def evidence_output(
    call: ReadCallSpec,
    contract: PlannedReadContract,
    *,
    tenant_id: str = "tenant-a",
    value: str = "value",
) -> ReadToolOutput:
    evidence_id = f"evidence-{call.call_id}"
    fact = EvidenceFact(
        meta=meta(f"fact-{call.call_id}", tenant_id=tenant_id),
        name="test.value",
        raw_value=value,
        normalized_value=value,
    )
    item = EvidenceItem(
        meta=meta(evidence_id, tenant_id=tenant_id),
        evidence_id=evidence_id,
        intent_id=contract.intent_id,
        subject_id="user-1",
        purpose=call.purpose,
        source_ref=call.tool_ref,
        revision_scope=EvidenceRevisionScope.SUBJECT,
        resource_id="user-1",
        source_revision=1,
        observed_at=NOW,
        fresh_until=NOW + timedelta(seconds=30),
        authority=EvidenceAuthority.AUTHORITATIVE,
        classification="test.evidence",
        facts=(fact,),
    )
    result = ReadCallResult(
        meta=meta(f"result-{call.call_id}", tenant_id=tenant_id),
        call_id=call.call_id,
        tool_ref=call.tool_ref,
        status=ReadCallStatus.COMPLETED,
        evidence_refs=(item.to_ref(),),
        duration_ms=1,
    )
    read_outcome = EvidenceReadOutcome(
        tenant_id=tenant_id,
        run_id="run-1",
        intent_id=contract.intent_id,
        purpose=call.purpose,
        status=EvidenceReadStatus.COMPLETE,
        items=(item,),
        authoritative_revisions=(
            AuthoritativeRevision(
                revision_scope=item.revision_scope,
                resource_id=item.resource_id,
                source_revision=item.source_revision,
            ),
        ),
    )
    return ReadToolOutput(result=result, read_outcome=read_outcome)


class RecordingHandler:
    def __init__(
        self,
        events: list[str],
        *,
        failing_purpose: str | None = None,
        result_tenant_id: str = "tenant-a",
    ) -> None:
        self.events = events
        self.failing_purpose = failing_purpose
        self.result_tenant_id = result_tenant_id

    def read(
        self,
        run_context: RunContext,
        call: ReadCallSpec,
        contract: PlannedReadContract,
    ) -> ReadToolOutput:
        self.events.append(f"io:{call.purpose}")
        if call.purpose == self.failing_purpose:
            raise RuntimeError("provider detail must not escape")
        return evidence_output(call, contract, tenant_id=self.result_tenant_id)


class CoordinatedHandler:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.barrier = Barrier(2)
        self.fast_completed = Event()
        self.completion_order: list[str] = []

    def read(
        self,
        run_context: RunContext,
        call: ReadCallSpec,
        contract: PlannedReadContract,
    ) -> ReadToolOutput:
        self.events.append(f"io:{call.purpose}")
        self.barrier.wait(timeout=2)
        if call.purpose == "latest_payout":
            self.completion_order.append(call.purpose)
            self.fast_completed.set()
        else:
            if not self.fast_completed.wait(timeout=2):
                raise RuntimeError("independent read was not run in parallel")
            self.completion_order.append(call.purpose)
        return evidence_output(call, contract)


class AlteredEvidenceHandler:
    def __init__(self, **changes: object) -> None:
        self.changes = changes

    def read(
        self,
        run_context: RunContext,
        call: ReadCallSpec,
        contract: PlannedReadContract,
    ) -> ReadToolOutput:
        valid = evidence_output(call, contract)
        assert valid.read_outcome is not None
        item = valid.read_outcome.items[0].model_copy(update=self.changes)
        result = valid.result.model_copy(update={"evidence_refs": (item.to_ref(),)})
        outcome = EvidenceReadOutcome.model_construct(
            **{
                **valid.read_outcome.model_dump(mode="python"),
                "items": (item,),
                "authoritative_revisions": (
                    AuthoritativeRevision(
                        revision_scope=item.revision_scope,
                        resource_id=item.resource_id,
                        source_revision=item.source_revision,
                    ),
                ),
            }
        )
        return ReadToolOutput.model_construct(result=result, read_outcome=outcome)


class NoDataHandler:
    def read(
        self,
        run_context: RunContext,
        call: ReadCallSpec,
        contract: PlannedReadContract,
    ) -> ReadToolOutput:
        return ReadToolOutput(
            result=ReadCallResult(
                meta=meta(f"result-{call.call_id}"),
                call_id=call.call_id,
                tool_ref=call.tool_ref,
                status=ReadCallStatus.INSUFFICIENT,
                error_code="payout.no_records",
                duration_ms=1,
            ),
            read_outcome=EvidenceReadOutcome(
                tenant_id=run_context.tenant_id,
                run_id=run_context.run_id,
                intent_id=contract.intent_id,
                purpose=call.purpose,
                status=EvidenceReadStatus.NO_DATA,
                code=EvidenceReadCode.NO_PAYOUT,
            ),
        )


class BlockingHandler:
    def __init__(self, release: Event) -> None:
        self.release = release

    def read(
        self,
        run_context: RunContext,
        call: ReadCallSpec,
        contract: PlannedReadContract,
    ) -> ReadToolOutput:
        self.release.wait(timeout=1)
        return evidence_output(call, contract)


class FakeReservations:
    def __init__(
        self,
        events: list[str],
        *,
        fail: bool = False,
        acknowledge_usage: bool = True,
    ) -> None:
        self.events = events
        self.fail = fail
        self.acknowledge_usage = acknowledge_usage
        self.calls: list[tuple[str, int, int]] = []
        self.usage = RunUsage()
        self.records: dict[str, ReadReservation] = {}

    def reserve_reads(
        self,
        run_context: RunContext,
        *,
        reservation_key: str,
        read_tool_calls: int,
        parallel_reads_observed: int,
    ) -> ReadReservation:
        self.events.append("reserve")
        self.calls.append(
            (reservation_key, read_tool_calls, parallel_reads_observed)
        )
        if self.fail:
            raise RuntimeError("atomic reservation failed")
        existing = self.records.get(reservation_key)
        if existing is not None:
            if (
                existing.read_tool_calls != read_tool_calls
                or existing.parallel_reads_observed != parallel_reads_observed
                or existing.tenant_id != run_context.tenant_id
                or existing.run_id != run_context.run_id
            ):
                raise RuntimeError("reservation key was reused with another scope or delta")
            return existing.model_copy(update={"replayed": True})
        if self.acknowledge_usage:
            self.usage = reserve_run_usage(
                run_context,
                self.usage,
                read_tool_calls=read_tool_calls,
                parallel_reads_observed=parallel_reads_observed,
            )
        reservation = ReadReservation(
            tenant_id=run_context.tenant_id,
            run_id=run_context.run_id,
            reservation_key=reservation_key,
            read_tool_calls=read_tool_calls,
            parallel_reads_observed=parallel_reads_observed,
            usage=self.usage,
        )
        self.records[reservation_key] = reservation
        return reservation


def planned_batch(
    registry: ReadToolRegistry,
    *bindings: ScenarioReadBinding,
) -> PlannedReadBatch:
    scenario_definition = scenario(*bindings)
    return ReadPlanner(registry).plan(
        context(),
        understanding(),
        scenario_definition,
        created_at=NOW,
    )


class ReadExecutorTests(unittest.TestCase):
    def test_reserves_before_io_parallelizes_only_the_independent_wave_and_fans_in(self) -> None:
        events: list[str] = []
        handler = CoordinatedHandler(events)
        registry = ReadToolRegistry(
            (
                RegisteredReadTool(
                    definition(PROFILE_TOOL, "subject_profile"),
                    handler,
                ),
                RegisteredReadTool(
                    definition(PAYOUT_TOOL, "latest_payout"),
                    handler,
                ),
            )
        )
        batch = planned_batch(
            registry,
            binding("profile", PROFILE_TOOL, "subject_profile"),
            binding("payout", PAYOUT_TOOL, "latest_payout"),
        )
        reservations = FakeReservations(events)

        outcome = ReadExecutor(registry, reservations).execute(context(), batch)

        self.assertEqual("reserve", events[0])
        self.assertEqual(["latest_payout", "subject_profile"], handler.completion_order)
        self.assertEqual(
            tuple(call.call_id for call in batch.plan.calls),
            tuple(result.call_id for result in outcome.results),
        )
        self.assertTrue(
            all(result.status == ReadCallStatus.COMPLETED for result in outcome.results)
        )
        self.assertEqual(2, len(outcome.evidence_items))
        self.assertEqual(
            tuple(
                evidence_ref
                for result in outcome.results
                for evidence_ref in result.evidence_refs
            ),
            tuple(item.to_ref() for item in outcome.evidence_items),
        )
        self.assertEqual(2, outcome.reservation.read_tool_calls)
        self.assertEqual(2, outcome.reservation.parallel_reads_observed)

    def test_failed_attempt_is_counted_and_blocks_dependent_io(self) -> None:
        events: list[str] = []
        handler = RecordingHandler(events, failing_purpose="subject_profile")
        registry = ReadToolRegistry(
            (
                RegisteredReadTool(
                    definition(PROFILE_TOOL, "subject_profile"),
                    handler,
                ),
                RegisteredReadTool(
                    definition(PAYOUT_TOOL, "latest_payout"),
                    handler,
                ),
            )
        )
        batch = planned_batch(
            registry,
            binding("profile", PROFILE_TOOL, "subject_profile"),
            binding(
                "payout",
                PAYOUT_TOOL,
                "latest_payout",
                depends_on=("profile",),
            ),
        )

        outcome = ReadExecutor(registry, FakeReservations(events)).execute(
            context(),
            batch,
        )

        self.assertEqual(["reserve", "io:subject_profile"], events)
        self.assertEqual(
            (ReadCallStatus.FAILED, ReadCallStatus.CANCELLED),
            tuple(result.status for result in outcome.results),
        )
        self.assertEqual(2, outcome.reservation.usage.read_tool_calls)
        self.assertEqual("tool_execution_failed", outcome.results[0].error_code)
        self.assertEqual("dependency_not_completed", outcome.results[1].error_code)

    def test_exact_batch_replay_fails_closed_without_repeating_tool_io(self) -> None:
        events: list[str] = []
        handler = RecordingHandler(events)
        registry = ReadToolRegistry(
            (
                RegisteredReadTool(
                    definition(PROFILE_TOOL, "subject_profile"),
                    handler,
                ),
            )
        )
        batch = planned_batch(
            registry,
            binding("profile", PROFILE_TOOL, "subject_profile"),
        )
        reservations = FakeReservations(events)
        executor = ReadExecutor(registry, reservations)

        first = executor.execute(context(), batch)
        with self.assertRaises(ReadReservationReplayError):
            executor.execute(context(), batch)

        self.assertFalse(first.reservation.replayed)
        self.assertEqual(
            ["reserve", "io:subject_profile", "reserve"],
            events,
        )
        self.assertEqual(1, reservations.usage.read_tool_calls)

    def test_rebuilt_logical_plan_replays_same_reservation_without_io(self) -> None:
        events: list[str] = []
        handler = RecordingHandler(events)
        registry = ReadToolRegistry(
            (
                RegisteredReadTool(
                    definition(PROFILE_TOOL, "subject_profile"),
                    handler,
                ),
            )
        )
        selected_binding = binding("profile", PROFILE_TOOL, "subject_profile")
        first_batch = planned_batch(registry, selected_binding)
        second_batch = ReadPlanner(registry).plan(
            context(),
            understanding(),
            scenario(selected_binding),
            created_at=NOW + timedelta(seconds=1),
        )
        self.assertEqual(
            first_batch.plan.calls[0].call_id,
            second_batch.plan.calls[0].call_id,
        )
        self.assertNotEqual(
            first_batch.canonical_fingerprint(),
            second_batch.canonical_fingerprint(),
        )
        reservations = FakeReservations(events)
        executor = ReadExecutor(registry, reservations)

        executor.execute(context(), first_batch)
        with self.assertRaises(ReadReservationReplayError):
            executor.execute(context(), second_batch)

        self.assertEqual(["reserve", "io:subject_profile", "reserve"], events)
        self.assertEqual(1, len(reservations.records))

    def test_timeout_and_output_limit_return_typed_failures(self) -> None:
        release = Event()
        timeout_registry = ReadToolRegistry(
            (
                RegisteredReadTool(
                    definition(PROFILE_TOOL, "subject_profile"),
                    BlockingHandler(release),
                ),
            )
        )
        timeout_batch = planned_batch(
            timeout_registry,
            binding("profile", PROFILE_TOOL, "subject_profile"),
        )
        timeout_call = timeout_batch.plan.calls[0].model_copy(
            update={"timeout_ms": 1}
        )
        timeout_batch = timeout_batch.model_copy(
            update={
                "plan": timeout_batch.plan.model_copy(
                    update={"calls": (timeout_call,)}
                )
            }
        )
        timeout_outcome = ReadExecutor(
            timeout_registry,
            FakeReservations([]),
        ).execute(context(), timeout_batch)
        release.set()
        self.assertEqual(ReadCallStatus.FAILED, timeout_outcome.results[0].status)
        self.assertEqual(
            "tool_execution_timed_out",
            timeout_outcome.results[0].error_code,
        )

        output_registry = ReadToolRegistry(
            (
                RegisteredReadTool(
                    definition(PROFILE_TOOL, "subject_profile"),
                    RecordingHandler([]),
                ),
            )
        )
        output_batch = planned_batch(
            output_registry,
            binding("profile", PROFILE_TOOL, "subject_profile"),
        )
        output_call = output_batch.plan.calls[0].model_copy(
            update={"output_limit_bytes": 100}
        )
        output_batch = output_batch.model_copy(
            update={
                "plan": output_batch.plan.model_copy(
                    update={"calls": (output_call,)}
                )
            }
        )
        output_outcome = ReadExecutor(
            output_registry,
            FakeReservations([]),
        ).execute(context(), output_batch)
        self.assertEqual(ReadCallStatus.FAILED, output_outcome.results[0].status)
        self.assertEqual(
            "tool_output_limit_exceeded",
            output_outcome.results[0].error_code,
        )

    def test_no_data_remains_a_typed_insufficient_result_without_fake_evidence(self) -> None:
        registry = ReadToolRegistry(
            (
                RegisteredReadTool(
                    definition(PAYOUT_TOOL, "latest_payout"),
                    NoDataHandler(),
                ),
            )
        )
        batch = planned_batch(
            registry,
            binding("payout", PAYOUT_TOOL, "latest_payout"),
        )

        outcome = ReadExecutor(registry, FakeReservations([])).execute(
            context(),
            batch,
        )

        self.assertEqual(ReadCallStatus.INSUFFICIENT, outcome.results[0].status)
        self.assertEqual("payout.no_records", outcome.results[0].error_code)
        self.assertEqual((), outcome.evidence_items)

    def test_preflights_the_whole_registry_before_reservation_or_any_io(self) -> None:
        events: list[str] = []
        handler = RecordingHandler(events)
        planning_registry = ReadToolRegistry(
            (
                RegisteredReadTool(
                    definition(PROFILE_TOOL, "subject_profile"),
                    handler,
                ),
                RegisteredReadTool(
                    definition(PAYOUT_TOOL, "latest_payout"),
                    handler,
                ),
            )
        )
        batch = planned_batch(
            planning_registry,
            binding("profile", PROFILE_TOOL, "subject_profile"),
            binding("payout", PAYOUT_TOOL, "latest_payout"),
        )
        execution_registry = ReadToolRegistry(
            (
                RegisteredReadTool(
                    definition(PROFILE_TOOL, "subject_profile"),
                    handler,
                ),
            )
        )
        reservations = FakeReservations(events)

        with self.assertRaises(ReadRegistryError):
            ReadExecutor(execution_registry, reservations).execute(context(), batch)

        self.assertEqual([], events)
        self.assertEqual([], reservations.calls)

    def test_exact_schema_and_tenant_purpose_grant_are_rechecked_before_reserve(self) -> None:
        events: list[str] = []
        handler = RecordingHandler(events)
        valid_registry = ReadToolRegistry(
            (
                RegisteredReadTool(
                    definition(PROFILE_TOOL, "subject_profile"),
                    handler,
                ),
            )
        )
        batch = planned_batch(
            valid_registry,
            binding("profile", PROFILE_TOOL, "subject_profile"),
        )
        wrong_schema = ref("tool-input-schema", "other-profile-input")
        invalid_definitions = (
            definition(
                PROFILE_TOOL,
                "subject_profile",
                input_schema=wrong_schema,
            ),
            definition(
                PROFILE_TOOL,
                "subject_profile",
                tenant_id="tenant-b",
            ),
        )
        for invalid_definition in invalid_definitions:
            with self.subTest(definition=invalid_definition):
                registry = ReadToolRegistry(
                    (RegisteredReadTool(invalid_definition, handler),)
                )
                reservations = FakeReservations(events)
                with self.assertRaises(ReadRegistryError):
                    ReadExecutor(registry, reservations).execute(context(), batch)
                self.assertEqual([], reservations.calls)
        self.assertEqual([], events)

    def test_reservation_failure_or_understatement_prevents_io(self) -> None:
        for reservations in (
            FakeReservations([], fail=True),
            FakeReservations([], acknowledge_usage=False),
        ):
            events = reservations.events
            handler = RecordingHandler(events)
            registry = ReadToolRegistry(
                (
                    RegisteredReadTool(
                        definition(PROFILE_TOOL, "subject_profile"),
                        handler,
                    ),
                )
            )
            batch = planned_batch(
                registry,
                binding("profile", PROFILE_TOOL, "subject_profile"),
            )
            with self.subTest(reservations=reservations):
                with self.assertRaises((RuntimeError, ReadExecutionContractError)):
                    ReadExecutor(registry, reservations).execute(context(), batch)
                self.assertEqual(["reserve"], events)

    def test_rejects_cross_tenant_tool_output_after_counting_the_attempt(self) -> None:
        events: list[str] = []
        handler = RecordingHandler(events, result_tenant_id="tenant-b")
        registry = ReadToolRegistry(
            (
                RegisteredReadTool(
                    definition(PROFILE_TOOL, "subject_profile"),
                    handler,
                ),
            )
        )
        batch = planned_batch(
            registry,
            binding("profile", PROFILE_TOOL, "subject_profile"),
        )
        reservations = FakeReservations(events)

        with self.assertRaisesRegex(ReadExecutionContractError, "scope"):
            ReadExecutor(registry, reservations).execute(context(), batch)

        self.assertEqual(["reserve", "io:subject_profile"], events)
        self.assertEqual(1, reservations.usage.read_tool_calls)

    def test_rejects_evidence_with_another_intent_or_purpose(self) -> None:
        cases = (
            {"intent_id": IntentId.BONUS_REQUEST},
            {"purpose": "another exact purpose"},
        )
        for changes in cases:
            handler = AlteredEvidenceHandler(**changes)
            registry = ReadToolRegistry(
                (
                    RegisteredReadTool(
                        definition(PROFILE_TOOL, "subject_profile"),
                        handler,
                    ),
                )
            )
            batch = planned_batch(
                registry,
                binding("profile", PROFILE_TOOL, "subject_profile"),
            )
            reservations = FakeReservations([])
            with self.subTest(changes=changes), self.assertRaisesRegex(
                ReadExecutionContractError,
                "intent|purpose",
            ):
                ReadExecutor(registry, reservations).execute(context(), batch)
            self.assertEqual(1, reservations.usage.read_tool_calls)


if __name__ == "__main__":
    unittest.main()
