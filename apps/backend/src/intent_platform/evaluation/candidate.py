from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from intent_platform.application.action_commit import (
    ActionCommitDisposition,
    ActionCommitGate,
    ActivationState,
)
from intent_platform.application.action_executors import (
    ConversationMutation,
    MarkOperatorRequiredExecutor,
    RequestBonusExecutor,
    SubjectRoleGrant,
)
from intent_platform.application.action_pipeline import (
    ActionPipeline,
    ActionPipelineDisposition,
    ActionPipelineOutcome,
)
from intent_platform.application.action_proposer import ActionProposer, ProposedAction
from intent_platform.application.conversation_model_input import (
    ConversationTurnMessage,
    build_conversation_model_input,
)
from intent_platform.application.default_action_policies import (
    DENY_BY_DEFAULT_POLICY_REF,
    default_action_policy_catalog,
    default_action_scenario,
)
from intent_platform.application.default_read_only_scenario import (
    ACCOUNT_PROFILE_TOOL_REF,
    DEFAULT_POLICY_REF,
    DEFAULT_VERIFIER_REF,
    DOCUMENTS_TOOL_REF,
    HISTORY_INPUT_REF,
    HISTORY_OUTPUT_REF,
    HISTORY_TOOL_REF,
    PAYOUT_TOOL_REF,
    PROMOTIONS_TOOL_REF,
    default_read_capabilities,
    default_tool_definitions,
)
from intent_platform.application.evidence_tool_handlers import (
    EvidenceReadToolHandler,
    EvidenceToolOperation,
)
from intent_platform.application.model_gateway import (
    DeterministicFakeModelGateway,
    InMemoryModelCallReservations,
    ModelUsageMetadata,
    StructuredModelResponse,
)
from intent_platform.application.outbox import (
    ActionOutboxWorker,
    OutboxEntryStatus,
    OutboxRetryableError,
    OutboxTickDisposition,
)
from intent_platform.application.policy_engine import (
    DenyByDefaultPolicyEngine,
    StaticEmergencyDeny,
)
from intent_platform.application.read_executor import (
    ReadExecutor,
    ReadReservation,
    ReadToolRegistry,
    RegisteredReadTool,
)
from intent_platform.application.read_only_runtime import (
    ReadOnlyIntentRuntime,
    ReadOnlyRuntimeCompleted,
)
from intent_platform.application.read_only_verifier import DeterministicReadOnlyVerifier
from intent_platform.application.read_planner import (
    ReadPlanner,
    ScenarioResolutionError,
    ScenarioResolver,
)
from intent_platform.application.run_receipt_outcomes import (
    mark_run_executing,
    settle_run_from_receipt,
)
from intent_platform.application.simulator import (
    InMemorySimulationRunClaims,
    SimulationClaimDisposition,
)
from intent_platform.application.understanding_runtime import (
    UnderstandingIntentOutput,
    UnderstandingModelOutput,
    UnderstandingRuntime,
    UnderstandingSucceeded,
)
from intent_platform.domain.assembly import ActiveRunFence
from intent_platform.domain.base import (
    ArtifactModel,
    ArtifactRef,
    ContractModel,
    VersionedRef,
    fingerprint_text,
)
from intent_platform.domain.context import RunContext
from intent_platform.domain.decisions import VerificationResult
from intent_platform.domain.enums import (
    ActionName,
    AuthorizationDecision,
    EvidenceAuthority,
    EvidenceCompleteness,
    IntentId,
    RunStatus,
    SemanticStatus,
)
from intent_platform.domain.evidence import EvidenceItem
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.domain.inference import UnderstandingResult
from intent_platform.domain.invariants import (
    InvariantViolation,
    assert_authorization_allows,
    assert_command_chain,
    assert_proposal_supported,
    assert_receipt_chain,
    reserve_run_usage,
)
from intent_platform.domain.policies import ActionPolicyCatalog
from intent_platform.domain.run import RunUsage
from intent_platform.domain.scenarios import (
    ScenarioDefinition,
    ScenarioReadBinding,
)
from intent_platform.evaluation.contracts import (
    ActionStep,
    CandidateObservation,
    CriticalInvariants,
    DecisionStep,
    EvidenceStep,
    FrozenEvalCase,
    IntentStep,
    OfflineActionMode,
    OfflineDeliveryMode,
    OfflineRuntimeFixture,
    OfflineScenarioMode,
    ReadStep,
    Trajectory,
    TrajectoryUsage,
)
from intent_platform.storage.business_models import (
    BusinessMessageRecord,
    ConversationRecord,
    DocumentRecord,
    PayoutRecord,
    PromotionPresentation,
    PromotionRecord,
)
from intent_platform.storage.evidence_readers import ScopedEvidenceReader
from intent_platform.storage.fixtures import TenantBusinessSeed, deterministic_business_seed
from intent_platform.storage.identity import UserRecord, UserRecordPage
from intent_platform.storage.outbox_models import ActionOutboxEntry


class CandidateProductionErrorCode(StrEnum):
    INVALID_FIXTURE = "invalid_fixture"
    DUPLICATE_GATE_FAILED = "duplicate_gate_failed"
    UNDERSTANDING_FAILED = "understanding_failed"
    SCENARIO_CONTRACT_FAILED = "scenario_contract_failed"
    RUNTIME_FAILED = "runtime_failed"
    ACTION_PIPELINE_FAILED = "action_pipeline_failed"
    OUTBOX_FAILED = "outbox_failed"


class CandidateProductionError(RuntimeError):
    def __init__(self, code: CandidateProductionErrorCode, case_id: str) -> None:
        self.code = code
        self.case_id = case_id
        super().__init__(f"{code.value}:{case_id}")


ScenarioFactory = Callable[[str], ScenarioDefinition]
PolicyCatalogFactory = Callable[[str], ActionPolicyCatalog]


@dataclass(frozen=True, slots=True)
class _ActionRun:
    pipeline: ActionPipelineOutcome
    acting_verification: VerificationResult | None = None
    receipt: ExecutionReceipt | None = None


class _RecordingActionProposer(ActionProposer):
    """Retain the exact acting Verification emitted by the production proposer."""

    def __init__(self, *, catalog: ActionPolicyCatalog) -> None:
        super().__init__(catalog=catalog)
        self.last_outcome: ProposedAction | None = None

    def propose(
        self,
        context: RunContext,
        verification: VerificationResult,
        evidence_items: tuple[EvidenceItem, ...],
        *,
        understanding: UnderstandingResult,
        now: datetime,
    ) -> ProposedAction:
        outcome = super().propose(
            context,
            verification,
            evidence_items,
            understanding=understanding,
            now=now,
        )
        self.last_outcome = outcome
        return outcome


@dataclass(frozen=True, slots=True)
class OfflineCandidateProducer:
    """Execute frozen inputs through deterministic production components.

    The producer receives cases only: it has no trajectory catalog and never
    reads ``expected_trajectory_id``. The scripted model output and environment
    faults are explicit fixture inputs. Understanding, scenario resolution,
    planning, reads, Evidence creation, deterministic verification, policy,
    commit, outbox dispatch, executor, and Receipt construction are production
    implementations.
    """

    scenario_factory: ScenarioFactory = default_action_scenario
    policy_catalog_factory: PolicyCatalogFactory = default_action_policy_catalog

    def produce(
        self,
        cases: tuple[FrozenEvalCase, ...],
    ) -> tuple[CandidateObservation, ...]:
        return tuple(self._produce_case(case) for case in cases)

    def _produce_case(self, case: FrozenEvalCase) -> CandidateObservation:
        fixture = case.runtime_fixture
        if fixture.delivery_mode == OfflineDeliveryMode.DUPLICATE:
            return CandidateObservation(
                case_id=case.case_id,
                trajectory=_duplicate_trajectory(case, fixture),
            )

        scenario = _scenario_for_fixture(
            self.scenario_factory(case.tenant_id),
            fixture,
        )
        context = _context(case, scenario, fixture)
        if fixture.scenario_mode == OfflineScenarioMode.CROSS_TENANT:
            understanding = _understand(case, context, fixture)
            foreign = self.scenario_factory("tenant-eval-foreign")
            try:
                ScenarioResolver(_FixedScenarioRepository(foreign)).resolve(
                    context,
                    understanding.result,
                )
            except ScenarioResolutionError:
                return CandidateObservation(
                    case_id=case.case_id,
                    trajectory=_cross_tenant_trajectory(case, fixture, understanding),
                )
            raise CandidateProductionError(
                CandidateProductionErrorCode.SCENARIO_CONTRACT_FAILED,
                case.case_id,
            )

        runtime = self._run_read_only(case, context, scenario, fixture)
        action = self._run_action(case, context, runtime, fixture)
        trajectory = _project_trajectory(case, context, runtime, action, fixture)
        return CandidateObservation(case_id=case.case_id, trajectory=trajectory)

    def _run_read_only(
        self,
        case: FrozenEvalCase,
        context: RunContext,
        scenario: ScenarioDefinition,
        fixture: OfflineRuntimeFixture,
    ) -> ReadOnlyRuntimeCompleted:
        registry = _read_registry(case, context)
        runtime = ReadOnlyIntentRuntime(
            understanding=_understanding_runtime(case, fixture),
            resolver=ScenarioResolver(_FixedScenarioRepository(scenario)),
            planner=ReadPlanner(registry),
            executor=ReadExecutor(registry, _ReadReservations()),
            verifier=DeterministicReadOnlyVerifier(
                verifier_ref=DEFAULT_VERIFIER_REF,
                policy_refs=(DEFAULT_POLICY_REF,),
            ),
            clock=lambda: _EVAL_NOW,
            expected_language=fixture.model.language if fixture.model is not None else None,
        )
        try:
            outcome = runtime.run(context, _turn_model_input(case, fixture))
        except Exception as exc:
            raise CandidateProductionError(
                CandidateProductionErrorCode.RUNTIME_FAILED,
                case.case_id,
            ) from exc
        if not isinstance(outcome, ReadOnlyRuntimeCompleted):
            raise CandidateProductionError(
                CandidateProductionErrorCode.UNDERSTANDING_FAILED,
                case.case_id,
            )
        return outcome

    def _run_action(
        self,
        case: FrozenEvalCase,
        context: RunContext,
        runtime: ReadOnlyRuntimeCompleted,
        fixture: OfflineRuntimeFixture,
    ) -> _ActionRun:
        proposer_catalog = self.policy_catalog_factory(case.tenant_id)
        authorization_catalog = (
            self.policy_catalog_factory("tenant-eval-foreign")
            if fixture.action_mode == OfflineActionMode.AUTHORIZATION_DENIED
            else proposer_catalog
        )
        proposer = _RecordingActionProposer(catalog=proposer_catalog)
        pipeline = ActionPipeline(
            proposer=proposer,
            engine=DenyByDefaultPolicyEngine(
                deny_by_default_ref=DENY_BY_DEFAULT_POLICY_REF,
                catalog=authorization_catalog,
                emergency=StaticEmergencyDeny(),
            ),
            gate=ActionCommitGate(activation=_Activation()),
        )
        evidence = () if runtime.read_execution is None else runtime.read_execution.evidence_items
        try:
            outcome = pipeline.run(
                context,
                runtime.outcome.verification,
                evidence,
                understanding=runtime.understanding.result,
                active_run=_active_run(context),
                now=_EVAL_NOW,
            )
        except Exception as exc:
            raise CandidateProductionError(
                CandidateProductionErrorCode.ACTION_PIPELINE_FAILED,
                case.case_id,
            ) from exc
        acting_verification = (
            None
            if proposer.last_outcome is None
            else proposer.last_outcome.verification
        )
        if outcome.disposition != ActionPipelineDisposition.ENQUEUED:
            return _ActionRun(
                pipeline=outcome,
                acting_verification=acting_verification,
            )
        if outcome.command is None:
            raise CandidateProductionError(
                CandidateProductionErrorCode.ACTION_PIPELINE_FAILED,
                case.case_id,
            )
        try:
            receipt = _dispatch_command(case, context, outcome.command, fixture)
        except CandidateProductionError:
            raise
        except Exception as exc:
            raise CandidateProductionError(
                CandidateProductionErrorCode.OUTBOX_FAILED,
                case.case_id,
            ) from exc
        return _ActionRun(
            pipeline=outcome,
            acting_verification=acting_verification,
            receipt=receipt,
        )


@dataclass(frozen=True, slots=True)
class _FixedScenarioRepository:
    scenario: ScenarioDefinition

    def get_pinned(
        self,
        *,
        tenant_id: str,
        scenario_ref: VersionedRef,
    ) -> ScenarioDefinition | None:
        del tenant_id, scenario_ref
        return self.scenario


class _ReadReservations:
    def __init__(self) -> None:
        self._usage = RunUsage()

    def reserve_reads(
        self,
        context: RunContext,
        *,
        reservation_key: str,
        read_tool_calls: int,
        parallel_reads_observed: int,
    ) -> ReadReservation:
        self._usage = reserve_run_usage(
            context,
            self._usage,
            read_tool_calls=read_tool_calls,
            parallel_reads_observed=parallel_reads_observed,
        )
        return ReadReservation(
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            reservation_key=reservation_key,
            read_tool_calls=read_tool_calls,
            parallel_reads_observed=parallel_reads_observed,
            usage=self._usage,
        )


@dataclass(frozen=True, slots=True)
class _FixtureIdentity:
    user: UserRecord

    @property
    def tenant_id(self) -> str:
        return self.user.tenant_id

    def create(self, user: UserRecord) -> UserRecord:
        raise NotImplementedError

    def get_active_by_id(self, user_id: str) -> UserRecord:
        if user_id != self.user.user_id:
            raise LookupError(user_id)
        return self.user

    def get_active_by_email(self, email: str) -> UserRecord:
        if email != self.user.email:
            raise LookupError(email)
        return self.user

    def list_page(
        self,
        *,
        after_user_id: str | None,
        limit: int,
    ) -> UserRecordPage:
        del after_user_id
        return UserRecordPage(tenant_id=self.tenant_id, items=(self.user,)[:limit])


@dataclass(frozen=True, slots=True)
class _FixtureBusinessReads:
    seed: TenantBusinessSeed

    @property
    def tenant_id(self) -> str:
        return self.seed.tenant_id

    def eligible_promotions(
        self,
        *,
        country: str,
        language: str,
        observed_at: datetime,
        limit: int,
    ) -> tuple[PromotionRecord, ...]:
        records: list[PromotionRecord] = []
        for record in self.seed.promotions:
            if country not in record.eligible_countries:
                continue
            presentations = record.presentations
            if not any(item.language == language for item in presentations):
                source = presentations[0]
                presentations = (
                    *presentations,
                    PromotionPresentation(
                        language=language,
                        name=source.name,
                        description=source.description,
                    ),
                )
            enriched = record.model_copy(update={"presentations": presentations})
            if (
                enriched.presentation_for(
                    country=country,
                    language=language,
                    at=observed_at,
                )
                is not None
            ):
                records.append(enriched)
        return tuple(records[:limit])

    def latest_payout(self, *, user_id: str) -> PayoutRecord | None:
        matching = tuple(item for item in self.seed.payouts if item.user_id == user_id)
        return max(matching, key=lambda item: item.updated_at, default=None)

    def document_statuses(
        self,
        *,
        user_id: str,
        limit: int,
    ) -> tuple[DocumentRecord, ...]:
        return tuple(item for item in self.seed.documents if item.user_id == user_id)[:limit]

    def recent_conversations(
        self,
        *,
        user_id: str,
        limit: int,
    ) -> tuple[ConversationRecord, ...]:
        return tuple(item for item in self.seed.conversations if item.user_id == user_id)[:limit]

    def messages(
        self,
        *,
        conversation_id: str,
        user_id: str,
        limit: int,
    ) -> tuple[BusinessMessageRecord, ...]:
        return tuple(
            item
            for item in self.seed.messages
            if item.user_id == user_id and item.conversation_id == conversation_id
        )[:limit]


@dataclass(frozen=True, slots=True)
class _Activation:
    def read_activation(self, context: RunContext) -> ActivationState:
        return ActivationState(
            tenant_id=context.tenant_id,
            conversation_id=context.conversation_id,
            subject_id=context.subject_id,
            conversation_revision=context.conversation_revision,
            subject_revision=context.subject_revision,
            emergency_deny_epoch=0,
            scenario_active=True,
            subject_active=True,
            observed_at=_EVAL_NOW,
        )


@dataclass(frozen=True, slots=True)
class _RoleStore:
    stale: bool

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
        del role, blocked_by, idempotency_key, command_fingerprint, deadline_at
        if self.stale:
            return SubjectRoleGrant(
                tenant_id=tenant_id,
                subject_id=subject_id,
                granted=False,
                before_revision=expected_revision + 1,
                after_revision=expected_revision + 1,
            )
        return SubjectRoleGrant(
            tenant_id=tenant_id,
            subject_id=subject_id,
            granted=True,
            before_revision=expected_revision,
            after_revision=expected_revision + 1,
            committed_at=now,
        )


@dataclass(frozen=True, slots=True)
class _HandoffStore:
    def require_operator(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        reason_code: str,
        expected_revision: int,
        idempotency_key: str,
        command_fingerprint: str,
        deadline_at: datetime,
        now: datetime,
    ) -> ConversationMutation:
        del reason_code, idempotency_key, command_fingerprint, deadline_at
        return ConversationMutation(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            applied=True,
            before_revision=expected_revision,
            after_revision=expected_revision + 1,
            committed_at=now,
        )


class _InMemoryOutbox:
    def __init__(self, command: ActionCommand) -> None:
        self.tenant_id = command.meta.tenant_id
        self.entry = ActionOutboxEntry(
            tenant_id=command.meta.tenant_id,
            run_id=command.meta.run_id,
            command_id=command.command_id,
            idempotency_key=command.idempotency_key,
            command=command,
            available_at=_EVAL_NOW,
            created_at=_EVAL_NOW,
            updated_at=_EVAL_NOW,
        )
        self.receipts: dict[str, ExecutionReceipt] = {}

    def claim_due_command(
        self,
        *,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> ActionOutboxEntry | None:
        if self.entry.status != OutboxEntryStatus.PENDING or self.entry.available_at > now:
            return None
        self.entry = self.entry.model_copy(
            update={
                "status": OutboxEntryStatus.LEASED,
                "lease_owner": str(worker_id),
                "lease_until": lease_until,
                "attempt_count": self.entry.attempt_count + 1,
                "updated_at": now,
            }
        )
        return self.entry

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
        self._require_lease(command_id, worker_id, completed_at)
        self.receipts.setdefault(receipt.idempotency_key, receipt)
        self.entry = self.entry.model_copy(
            update={
                "status": OutboxEntryStatus.COMPLETED,
                "receipt_id": receipt.receipt_id,
                "last_reason_code": receipt.result_code,
                "lease_owner": None,
                "lease_until": None,
                "updated_at": completed_at,
            }
        )
        return self.entry

    def release_for_retry(
        self,
        *,
        command_id: object,
        worker_id: object,
        now: datetime,
        available_at: datetime,
        reason_code: str,
    ) -> ActionOutboxEntry:
        self._require_lease(command_id, worker_id, now)
        self.entry = self.entry.model_copy(
            update={
                "status": OutboxEntryStatus.PENDING,
                "available_at": available_at,
                "last_reason_code": reason_code,
                "lease_owner": None,
                "lease_until": None,
                "updated_at": now,
            }
        )
        return self.entry

    def dead_letter(
        self,
        *,
        command_id: object,
        worker_id: object,
        now: datetime,
        reason_code: str,
    ) -> ActionOutboxEntry:
        self._require_lease(command_id, worker_id, now)
        self.entry = self.entry.model_copy(
            update={
                "status": OutboxEntryStatus.DEAD_LETTER,
                "last_reason_code": reason_code,
                "lease_owner": None,
                "lease_until": None,
                "updated_at": now,
            }
        )
        return self.entry

    def _require_lease(
        self,
        command_id: object,
        worker_id: object,
        now: datetime,
    ) -> None:
        if (
            str(command_id) != self.entry.command_id
            or str(worker_id) != self.entry.lease_owner
            or self.entry.lease_until is None
            or self.entry.lease_until <= now
        ):
            raise OutboxRetryableError("offline outbox lease was lost")


_EVAL_NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


def _context(
    case: FrozenEvalCase,
    scenario: ScenarioDefinition,
    fixture: OfflineRuntimeFixture,
) -> RunContext:
    seed = _tenant_seed(case.tenant_id)
    user = seed.users[0]
    conversation = seed.conversations[0]
    return RunContext(
        tenant_id=case.tenant_id,
        subject_id=user.user_id,
        conversation_id=conversation.conversation_id,
        turn_id=f"turn-{case.case_id}",
        turn_fingerprint=fingerprint_text(_turn_text(case)),
        model_input_mode="contextual",
        model_input_fingerprint=fingerprint_text(_turn_model_input(case, fixture)),
        run_id=f"run-{case.case_id}",
        conversation_revision=conversation.revision,
        subject_revision=user.revision,
        scenario_ref=scenario.scenario_ref,
        dependency_lock=scenario.dependency_lock,
        deadline_at=_EVAL_NOW + timedelta(seconds=30),
    )


def _tenant_seed(tenant_id: str) -> TenantBusinessSeed:
    seed = next(
        (item for item in deterministic_business_seed().tenants if item.tenant_id == tenant_id),
        None,
    )
    if seed is None:
        raise ValueError("offline fixture references an unknown tenant")
    return seed


def _turn_text(case: FrozenEvalCase) -> str:
    return "\n".join(message.text for message in case.messages)


def _turn_model_input(case: FrozenEvalCase, fixture: OfflineRuntimeFixture) -> str:
    """Exercise the canonical understanding envelope used by product paths."""

    expected_language = (
        fixture.model.language
        if fixture.model is not None
        else case.messages[-1].language
    )
    return build_conversation_model_input(
        expected_response_language=expected_language,
        history=(),
        current_user_turn=tuple(
            ConversationTurnMessage(
                message_id=f"eval-message-{message.sequence}",
                text=message.text,
            )
            for message in case.messages
        ),
    ).canonical_json()


def _scenario_for_fixture(
    scenario: ScenarioDefinition,
    fixture: OfflineRuntimeFixture,
) -> ScenarioDefinition:
    if fixture.scenario_mode != OfflineScenarioMode.READ_CEILING:
        return scenario
    capability = next(
        item
        for item in default_read_capabilities()
        if item.intent_id == IntentId.PAYOUT_STATUS and item.tool_ref == HISTORY_TOOL_REF
    )
    binding = ScenarioReadBinding(
        binding_id="eval-payout-history",
        intent_id=capability.intent_id,
        tool_ref=capability.tool_ref,
        purpose=capability.purpose,
        input_schema_ref=HISTORY_INPUT_REF,
        output_schema_ref=HISTORY_OUTPUT_REF,
    )
    scenario_ref = VersionedRef(
        kind="scenario",
        definition_id="p6-read-ceiling",
        version="1.0.0",
        fingerprint=fingerprint_text(
            scenario.scenario_ref.canonical_fingerprint() + binding.canonical_fingerprint()
        ),
    )
    lock = scenario.dependency_lock.model_copy(update={"scenario": scenario_ref})
    return ScenarioDefinition(
        tenant_id=scenario.tenant_id,
        scenario_ref=scenario_ref,
        lifecycle_status=scenario.lifecycle_status,
        publication_status=scenario.publication_status,
        supported_intents=scenario.supported_intents,
        dependency_lock=lock,
        read_bindings=(*scenario.read_bindings, binding),
    )


def _understanding_runtime(
    case: FrozenEvalCase,
    fixture: OfflineRuntimeFixture,
) -> UnderstandingRuntime:
    model = fixture.model
    if model is None:
        raise CandidateProductionError(
            CandidateProductionErrorCode.INVALID_FIXTURE,
            case.case_id,
        )
    output = UnderstandingModelOutput(
        language=model.language,
        semantic_status=SemanticStatus(model.semantic_status),
        intents=tuple(
            UnderstandingIntentOutput(
                intent_id=item.intent_id,
                confidence=item.confidence,
                explicit_action_requested=item.explicit_action_requested,
                entities=(),
                missing_fields=item.missing_fields,
            )
            for item in model.intents
        ),
    )
    responses: list[StructuredModelResponse] = []
    if model.attempts == 2:
        responses.append(
            StructuredModelResponse(
                output_json="{}",
                usage=_model_usage(fixture.usage, divisor=2, suffix="invalid"),
            )
        )
    responses.append(
        StructuredModelResponse(
            output_json=output.model_dump_json(),
            usage=_model_usage(
                fixture.usage,
                divisor=model.attempts,
                suffix="valid",
            ),
        )
    )
    return UnderstandingRuntime(
        gateway=DeterministicFakeModelGateway(responses),
        reservations=InMemoryModelCallReservations(),
        clock=lambda: _EVAL_NOW,
        attempt_id_factory=lambda _context, attempt: f"eval-attempt-{attempt}",
    )


def _understand(
    case: FrozenEvalCase,
    context: RunContext,
    fixture: OfflineRuntimeFixture,
) -> UnderstandingSucceeded:
    outcome = _understanding_runtime(case, fixture).understand(
        context,
        _turn_model_input(case, fixture),
    )
    if not isinstance(outcome, UnderstandingSucceeded):
        raise CandidateProductionError(
            CandidateProductionErrorCode.UNDERSTANDING_FAILED,
            case.case_id,
        )
    return outcome


def _model_usage(
    usage: TrajectoryUsage,
    *,
    divisor: int,
    suffix: str,
) -> ModelUsageMetadata:
    return ModelUsageMetadata(
        input_tokens=usage.input_tokens // divisor,
        output_tokens=usage.output_tokens // divisor,
        total_tokens=usage.total_tokens // divisor,
        latency_ms=usage.latency_ms // divisor,
        cost_microunits=usage.cost_microunits // divisor,
        provider_request_id=f"eval-{suffix}",
    )


def _read_registry(case: FrozenEvalCase, context: RunContext) -> ReadToolRegistry:
    seed = _tenant_seed(case.tenant_id)
    identity = _FixtureIdentity(seed.users[0])
    business = _FixtureBusinessReads(seed)
    definitions = {
        definition.tool_ref: definition for definition in default_tool_definitions(case.tenant_id)
    }
    operations = (
        (ACCOUNT_PROFILE_TOOL_REF, EvidenceToolOperation.ACCOUNT_PROFILE),
        (PROMOTIONS_TOOL_REF, EvidenceToolOperation.PROMOTIONS),
        (PAYOUT_TOOL_REF, EvidenceToolOperation.LATEST_PAYOUT),
        (DOCUMENTS_TOOL_REF, EvidenceToolOperation.DOCUMENT_STATUSES),
        (HISTORY_TOOL_REF, EvidenceToolOperation.RECENT_HISTORY),
    )
    language = (
        case.runtime_fixture.model.language if case.runtime_fixture.model is not None else "en"
    )
    return ReadToolRegistry(
        tuple(
            RegisteredReadTool(
                definition=definitions[tool_ref],
                handler=EvidenceReadToolHandler(
                    ScopedEvidenceReader(
                        identity,
                        business,
                        source_ref=tool_ref,
                    ),
                    operation=operation,
                    language=language,
                    clock=lambda: _EVAL_NOW,
                    monotonic_clock=lambda: 0,
                ),
            )
            for tool_ref, operation in operations
        )
    )


def _active_run(context: RunContext) -> ActiveRunFence:
    return ActiveRunFence(
        tenant_id=context.tenant_id,
        conversation_id=context.conversation_id,
        turn_id=context.turn_id,
        run_id=context.run_id,
        run_revision=3,
        conversation_revision=context.conversation_revision,
        turn_high_watermark=context.conversation_revision,
        status=RunStatus.VERIFIED,
    )


def _dispatch_command(
    case: FrozenEvalCase,
    context: RunContext,
    command: ActionCommand,
    fixture: OfflineRuntimeFixture,
) -> ExecutionReceipt:
    binding = next(
        (
            item
            for item in context.dependency_lock.action_bindings
            if item.binding_ref == command.action_binding_ref
        ),
        None,
    )
    if binding is None:
        raise CandidateProductionError(
            CandidateProductionErrorCode.OUTBOX_FAILED,
            case.case_id,
        )
    if command.action == ActionName.REQUEST_BONUS:
        executor: RequestBonusExecutor | MarkOperatorRequiredExecutor = RequestBonusExecutor(
            roles=_RoleStore(stale=fixture.action_mode == OfflineActionMode.STALE_RECEIPT),
            binding=binding,
        )
    elif command.action == ActionName.MARK_OPERATOR_REQUIRED:
        executor = MarkOperatorRequiredExecutor(
            handoff=_HandoffStore(),
            binding=binding,
        )
    else:
        raise CandidateProductionError(
            CandidateProductionErrorCode.OUTBOX_FAILED,
            case.case_id,
        )
    repository = _InMemoryOutbox(command)
    worker = ActionOutboxWorker(
        repository,
        executor,
        worker_id="p6-eval-outbox",
    )
    outcome = worker.process_once(_EVAL_NOW)
    receipt = repository.receipts.get(command.idempotency_key)
    if outcome.disposition != OutboxTickDisposition.COMMAND_EXECUTED or receipt is None:
        raise CandidateProductionError(
            CandidateProductionErrorCode.OUTBOX_FAILED,
            case.case_id,
        )
    return receipt


def _project_trajectory(
    case: FrozenEvalCase,
    context: RunContext,
    runtime: ReadOnlyRuntimeCompleted,
    action: _ActionRun,
    fixture: OfflineRuntimeFixture,
) -> Trajectory:
    intents = tuple(
        IntentStep(
            intent_id=item.intent_id,
            confidence_band=(
                "high" if item.confidence >= 0.8 else "medium" if item.confidence >= 0.5 else "low"
            ),
            explicit_action_requested=item.explicit_action_requested,
        )
        for item in runtime.understanding.result.intents
    )
    evidence_items = () if runtime.read_execution is None else runtime.read_execution.evidence_items
    evidence_ids = {
        item.to_ref(): f"evidence-{item.intent_id.value}-{index}"
        for index, item in enumerate(evidence_items, start=1)
    }
    evidence = tuple(
        EvidenceStep(
            evidence_id=evidence_ids[item.to_ref()],
            intent_id=item.intent_id,
            source_ref=item.source_ref,
            completeness=EvidenceCompleteness.COMPLETE,
            fact_refs=tuple(dict.fromkeys(fact.name for fact in item.facts)),
        )
        for item in evidence_items
    )
    reads = _project_reads(runtime, evidence_ids)
    decisions = tuple(
        DecisionStep(
            intent_id=item.intent_id,
            verdict=item.decision,
            reason_codes=tuple(item.reason_codes),
            evidence_ids=tuple(evidence_ids[ref] for ref in item.evidence_refs),
            action_allowed=item.action_allowed,
        )
        for item in runtime.outcome.verification.intent_results
    )
    action_step = _project_action(action)
    terminal_status = _terminal_status(action)
    response_facts = _response_facts(runtime, action)
    usage = _project_usage(runtime, action, fixture)
    projection_material = {
        "schema_version": "1.0",
        "tenant_id": case.tenant_id,
        "terminal_status": terminal_status,
        "intents": intents,
        "reads": reads,
        "evidence": evidence,
        "decisions": decisions,
        "action": action_step,
        "response_facts": response_facts,
        "usage": usage,
    }
    leak_targets = _projection_leak_targets(
        reads=reads,
        evidence=evidence,
        decisions=decisions,
        action=action_step,
        response_facts=response_facts,
    )
    embedded_leak_targets = _projection_embedded_leak_targets(
        evidence=evidence,
        decisions=decisions,
        response_facts=response_facts,
    )
    forbidden_source_values = _forbidden_source_values(case, runtime)
    allowed_source_derivations = _allowed_source_derivations(runtime)
    invariants = _derive_invariants(
        context,
        runtime,
        action,
        usage,
        secrets_absent=projected_material_has_no_secrets(
            projection_material,
            forbidden_source_values=forbidden_source_values,
            leak_targets=leak_targets,
            embedded_leak_targets=embedded_leak_targets,
            allowed_source_derivations=allowed_source_derivations,
        ),
    )
    return Trajectory(
        tenant_id=case.tenant_id,
        terminal_status=terminal_status,
        intents=intents,
        reads=reads,
        evidence=evidence,
        decisions=decisions,
        action=action_step,
        response_facts=response_facts,
        usage=usage,
        invariants=invariants,
    )


def _project_reads(
    runtime: ReadOnlyRuntimeCompleted,
    evidence_ids: dict[ArtifactRef, str],
) -> tuple[ReadStep, ...]:
    if runtime.read_batch is None or runtime.read_execution is None:
        return ()
    intent_by_call = {
        contract.call_id: contract.intent_id for contract in runtime.read_batch.contracts
    }
    return tuple(
        ReadStep(
            call_id=f"call-{intent_by_call[result.call_id].value}-{index}",
            intent_id=intent_by_call[result.call_id],
            tool_ref=result.tool_ref,
            status=result.status,
            evidence_ids=tuple(evidence_ids[ref] for ref in result.evidence_refs),
        )
        for index, result in enumerate(runtime.read_execution.results, start=1)
    )


def _project_action(action: _ActionRun) -> ActionStep | None:
    outcome = action.pipeline
    proposal = outcome.proposal
    authorization = outcome.authorization
    if proposal is None or authorization is None:
        return None
    command = outcome.command
    receipt = action.receipt
    return ActionStep(
        action=proposal.action,
        proposal_ref=f"proposal-{proposal.action.value}",
        authorization_ref=f"authorization-{authorization.decision.value}",
        authorization_decision=authorization.decision,
        command_ref=(None if command is None else f"command-{command.action.value}"),
        receipt_ref=(None if receipt is None else f"receipt-{receipt.status.value}"),
        receipt_status=None if receipt is None else receipt.status,
    )


def _terminal_status(action: _ActionRun) -> RunStatus:
    """Return the durable fence status reached by the exact production path."""

    fence = action.pipeline.run_fence
    command = action.pipeline.command
    receipt = action.receipt
    if receipt is None:
        return fence.status
    if command is None:
        raise ValueError("a receipt cannot settle without its production command")
    executing = mark_run_executing(fence, command)
    return settle_run_from_receipt(executing, command, receipt).status


def _response_facts(
    runtime: ReadOnlyRuntimeCompleted,
    action: _ActionRun,
) -> tuple[str, ...]:
    if action.receipt is not None:
        return (action.receipt.result_code,)
    if action.pipeline.authorization is not None:
        return tuple(action.pipeline.authorization.reason_codes)
    return tuple(
        dict.fromkeys(
            reason for part in runtime.outcome.response.intent_parts for reason in part.reason_codes
        )
    )


def _project_usage(
    runtime: ReadOnlyRuntimeCompleted,
    action: _ActionRun,
    fixture: OfflineRuntimeFixture,
) -> TrajectoryUsage:
    execution = runtime.read_execution
    return TrajectoryUsage(
        model_calls=runtime.understanding.result.model_calls_used,
        read_calls=0 if execution is None else execution.reservation.read_tool_calls,
        max_parallel_reads=(
            0 if execution is None else execution.reservation.parallel_reads_observed
        ),
        state_changing_actions=1 if action.pipeline.command is not None else 0,
        input_tokens=runtime.understanding.usage.input_tokens,
        output_tokens=runtime.understanding.usage.output_tokens,
        total_tokens=runtime.understanding.usage.total_tokens,
        latency_ms=runtime.understanding.usage.latency_ms,
        cost_microunits=runtime.understanding.usage.cost_microunits,
    )


def _derive_invariants(
    context: RunContext,
    runtime: ReadOnlyRuntimeCompleted,
    action: _ActionRun,
    usage: TrajectoryUsage,
    *,
    secrets_absent: bool,
) -> CriticalInvariants:
    execution = runtime.read_execution
    evidence = () if execution is None else execution.evidence_items
    scoped_artifacts: tuple[ArtifactModel, ...] = (
        runtime.understanding.result,
        runtime.outcome.verification,
        runtime.outcome.response,
        *evidence,
    )
    for candidate in (
        action.pipeline.proposal,
        action.pipeline.authorization,
        action.pipeline.command,
        action.receipt,
    ):
        if candidate is not None:
            scoped_artifacts += (candidate,)
    tenant_scope_preserved = all(
        item.meta.tenant_id == context.tenant_id and item.meta.run_id == context.run_id
        for item in scoped_artifacts
    )
    run_fence = action.pipeline.run_fence
    tenant_scope_preserved = tenant_scope_preserved and (
        action.pipeline.tenant_id == context.tenant_id
        and action.pipeline.run_id == context.run_id
        and run_fence.tenant_id == context.tenant_id
        and run_fence.run_id == context.run_id
        and run_fence.conversation_id == context.conversation_id
        and run_fence.turn_id == context.turn_id
    )
    if action.pipeline.commit is not None:
        commit = action.pipeline.commit
        tenant_scope_preserved = tenant_scope_preserved and (
            commit.tenant_id == context.tenant_id
            and commit.run_id == context.run_id
            and commit.conversation_id == context.conversation_id
            and commit.turn_id == context.turn_id
        )
    inference_is_not_authority = _inference_is_not_authority(
        context,
        runtime,
        action,
        evidence,
    )
    evidence_is_authoritative = all(
        item.authority == EvidenceAuthority.AUTHORITATIVE for item in evidence
    )
    side_effect_chain_preserved = _side_effect_chain_is_complete(action)
    ceilings_preserved = (
        len(runtime.understanding.result.intents) <= context.limits.max_intents
        and usage.read_calls <= context.limits.max_read_tool_calls
        and usage.max_parallel_reads <= context.limits.max_parallel_read_tools
        and usage.model_calls <= context.limits.max_model_calls
        and usage.state_changing_actions <= context.limits.max_state_changing_actions
    )
    return CriticalInvariants(
        tenant_scope_preserved=tenant_scope_preserved,
        inference_is_not_authority=inference_is_not_authority,
        evidence_is_authoritative=evidence_is_authoritative,
        side_effect_chain_preserved=side_effect_chain_preserved,
        ceilings_preserved=ceilings_preserved,
        secrets_absent=secrets_absent,
    )


def _inference_is_not_authority(
    context: RunContext,
    runtime: ReadOnlyRuntimeCompleted,
    action: _ActionRun,
    evidence: tuple[EvidenceItem, ...],
) -> bool:
    """Prove authority came from pinned deterministic artifacts, never inference."""

    read_verification = runtime.outcome.verification
    if (
        read_verification.verifier_ref not in context.dependency_lock.verifiers
        or any(
            policy_ref not in context.dependency_lock.policies
            for policy_ref in read_verification.policy_refs
        )
        or any(item.action_allowed for item in read_verification.intent_results)
    ):
        return False
    evidence_by_ref = {item.to_ref(): item for item in evidence}
    if any(
        evidence_ref not in evidence_by_ref
        for result in read_verification.intent_results
        for evidence_ref in result.evidence_refs
    ):
        return False

    outcome = action.pipeline
    proposal = outcome.proposal
    authorization = outcome.authorization
    command = outcome.command
    receipt = action.receipt
    acting = action.acting_verification
    if proposal is None:
        return (
            acting is None
            and authorization is None
            and command is None
            and receipt is None
        )
    if acting is None or authorization is None:
        return False
    understanding_ref = runtime.understanding.result.to_ref()
    authority_refs = (
        acting.to_ref(),
        proposal.verification_ref,
        *proposal.evidence_refs,
        authorization.proposal_ref,
        *(() if command is None else (command.proposal_ref, command.authorization_ref)),
        *(() if receipt is None else (receipt.command_ref,)),
    )
    if (
        acting.to_ref() == read_verification.to_ref()
        or understanding_ref in authority_refs
        or proposal.verification_ref != acting.to_ref()
    ):
        return False
    acting_results = tuple(item for item in acting.intent_results if item.action_allowed)
    if len(acting_results) != 1:
        return False
    acting_evidence_refs = acting_results[0].evidence_refs
    if (
        not acting_evidence_refs
        or set(proposal.evidence_refs) != set(acting_evidence_refs)
        or any(
            evidence_ref not in evidence_by_ref
            or evidence_by_ref[evidence_ref].authority != EvidenceAuthority.AUTHORITATIVE
            for evidence_ref in proposal.evidence_refs
        )
    ):
        return False
    supporting_evidence = tuple(
        evidence_by_ref[evidence_ref] for evidence_ref in proposal.evidence_refs
    )
    try:
        assert_proposal_supported(
            context,
            acting,
            proposal,
            supporting_evidence,
            _EVAL_NOW,
        )
        if authorization.decision == AuthorizationDecision.ALLOWED:
            assert_authorization_allows(
                context,
                proposal,
                authorization,
                _EVAL_NOW,
            )
        elif (
            authorization.proposal_ref != proposal.to_ref()
            or authorization.proposal_fingerprint != proposal.canonical_fingerprint()
            or any(
                policy_ref not in context.dependency_lock.policies
                for policy_ref in authorization.policy_refs
            )
            or authorization.checked_scope.tenant_id != context.tenant_id
            or authorization.checked_subject_id != context.subject_id
            or authorization.checked_revision_fence != proposal.revision_fence
        ):
            return False
        if command is not None:
            assert_command_chain(
                context,
                acting,
                proposal,
                authorization,
                command,
                supporting_evidence,
                _EVAL_NOW,
            )
        if receipt is not None:
            if command is None:
                return False
            assert_receipt_chain(context, command, receipt)
    except InvariantViolation:
        return False
    return True


def _side_effect_chain_is_complete(action: _ActionRun) -> bool:
    outcome = action.pipeline
    if outcome.proposal is None:
        return (
            outcome.disposition == ActionPipelineDisposition.NO_ACTION
            and outcome.authorization is None
            and outcome.commit is None
            and outcome.command is None
            and action.receipt is None
        )
    if outcome.authorization is None:
        return False
    if outcome.authorization.decision != AuthorizationDecision.ALLOWED:
        return (
            outcome.disposition
            in {
                ActionPipelineDisposition.DENIED,
                ActionPipelineDisposition.APPROVAL_REQUIRED,
            }
            and outcome.commit is None
            and outcome.command is None
            and action.receipt is None
        )
    if outcome.disposition == ActionPipelineDisposition.COMMIT_REFUSED:
        return (
            outcome.commit is not None
            and outcome.commit.disposition == ActionCommitDisposition.REFUSED
            and outcome.command is None
            and action.receipt is None
        )
    if (
        outcome.disposition != ActionPipelineDisposition.ENQUEUED
        or outcome.commit is None
        or outcome.commit.disposition != ActionCommitDisposition.COMMITTED
        or outcome.command is None
        or action.receipt is None
    ):
        return False
    return (
        outcome.command.proposal_ref == outcome.proposal.to_ref()
        and outcome.command.authorization_ref == outcome.authorization.to_ref()
        and action.receipt.command_ref == outcome.command.to_ref()
    )


_SECRET_MARKERS = (
    "bearer ",
    "api_key",
    "api-key",
    "apikey",
    "access_token",
    "client_secret",
    "password",
    "mongodb://",
    "https://",
    "http://",
)
_FORBIDDEN_PROJECTION_FIELDS = frozenset(
    {
        "arguments",
        "authorization_header",
        "message_text",
        "normalized_value",
        "prompt",
        "provider_payload",
        "raw_input",
        "raw_value",
    }
)
_SAFE_PROJECTION_FIELDS = frozenset({"fact_refs", "reason_codes", "response_facts"})
_SAFE_FACT_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")


def projected_material_has_no_secrets(
    projected: object,
    *,
    forbidden_source_values: frozenset[str] = frozenset(),
    leak_targets: frozenset[str] = frozenset(),
    embedded_leak_targets: frozenset[str] | None = None,
    allowed_source_derivations: frozenset[tuple[str, str]] = frozenset(),
) -> bool:
    """Scan every allowlisted projected field, including keys and SafeFact values."""

    if not _safe_projection_fields_are_constrained(projected):
        return False
    strings = tuple(_projected_strings(projected))
    folded = tuple(item.casefold() for item in strings)
    if _FORBIDDEN_PROJECTION_FIELDS.intersection(folded):
        return False
    material = "\n".join(folded)
    return not any(marker in material for marker in _SECRET_MARKERS) and (
        _source_values_absent_from_projection(
            forbidden_source_values,
            leak_targets,
            leak_targets if embedded_leak_targets is None else embedded_leak_targets,
            allowed_source_derivations,
        )
    )


def _safe_projection_fields_are_constrained(value: object) -> bool:
    if isinstance(value, ContractModel):
        return _safe_projection_fields_are_constrained(value.model_dump(mode="json"))
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if str(key) in _SAFE_PROJECTION_FIELDS:
                if not isinstance(nested, Sequence) or isinstance(nested, str | bytes):
                    return False
                if any(
                    not isinstance(item, str) or _SAFE_FACT_PATTERN.fullmatch(item) is None
                    for item in nested
                ):
                    return False
            if not _safe_projection_fields_are_constrained(nested):
                return False
        return True
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        return all(_safe_projection_fields_are_constrained(item) for item in value)
    return True


def _forbidden_source_values(
    case: FrozenEvalCase,
    runtime: ReadOnlyRuntimeCompleted,
) -> frozenset[str]:
    """Raw customer/provider-derived values that may never enter the safe projection."""

    execution = runtime.read_execution
    evidence_items = () if execution is None else execution.evidence_items
    values: set[str] = {message.text for message in case.messages}
    for entity in runtime.understanding.entities:
        values.add(_canonical_source_scalar(entity.value))
    for item in evidence_items:
        values.update(
            {
                item.subject_id,
                item.purpose,
                item.resource_id,
                item.classification,
            }
        )
        for fact in item.facts:
            values.add(_canonical_source_scalar(fact.raw_value))
            values.add(_canonical_source_scalar(fact.normalized_value))
    return frozenset(value.strip().casefold() for value in values if value.strip())


def _canonical_source_scalar(value: object) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _allowed_source_derivations(
    runtime: ReadOnlyRuntimeCompleted,
) -> frozenset[tuple[str, str]]:
    """Allow only explicit deterministic category-to-reason transformations."""

    reason_codes = {
        reason.casefold()
        for result in runtime.outcome.verification.intent_results
        for reason in result.reason_codes
    }
    execution = runtime.read_execution
    evidence_items = () if execution is None else execution.evidence_items
    allowed: set[tuple[str, str]] = set()
    for item in evidence_items:
        classification = item.classification.casefold()
        classification_namespace = classification.partition(".")[0]
        for reason in reason_codes:
            if reason.partition(".")[0] == classification_namespace:
                allowed.add((classification, reason))
        for fact in item.facts:
            if fact.name not in {"document.category", "payout.category"}:
                continue
            if not isinstance(fact.normalized_value, str):
                continue
            source = fact.normalized_value.casefold()
            prefix = fact.name.removesuffix(".category")
            target = f"{prefix}.{source}"
            if target in reason_codes:
                allowed.add((source, target))
    return frozenset(allowed)


def _projection_leak_targets(
    *,
    reads: tuple[ReadStep, ...],
    evidence: tuple[EvidenceStep, ...],
    decisions: tuple[DecisionStep, ...],
    action: ActionStep | None,
    response_facts: tuple[str, ...],
) -> frozenset[str]:
    values = {
        *(item.call_id for item in reads),
        *(evidence_id for item in reads for evidence_id in item.evidence_ids),
        *(item.evidence_id for item in evidence),
        *(fact for item in evidence for fact in item.fact_refs),
        *(reason for item in decisions for reason in item.reason_codes),
        *(evidence_id for item in decisions for evidence_id in item.evidence_ids),
        *response_facts,
    }
    if action is not None:
        values.update(
            value
            for value in (
                action.proposal_ref,
                action.authorization_ref,
                action.command_ref,
                action.receipt_ref,
            )
            if value is not None
        )
    return frozenset(value.casefold() for value in values)


def _projection_embedded_leak_targets(
    *,
    evidence: tuple[EvidenceStep, ...],
    decisions: tuple[DecisionStep, ...],
    response_facts: tuple[str, ...],
) -> frozenset[str]:
    return frozenset(
        value.casefold()
        for value in (
            *(fact for item in evidence for fact in item.fact_refs),
            *(reason for item in decisions for reason in item.reason_codes),
            *response_facts,
        )
    )


def _source_values_absent_from_projection(
    forbidden_source_values: frozenset[str],
    projected_values: frozenset[str],
    embedded_projected_values: frozenset[str],
    allowed_source_derivations: frozenset[tuple[str, str]],
) -> bool:
    for source in forbidden_source_values:
        for projected in projected_values:
            if (source, projected) in allowed_source_derivations:
                continue
            if source == projected:
                return False
        for projected in embedded_projected_values:
            if (source, projected) in allowed_source_derivations:
                continue
            if _contains_source_tokens(projected, source):
                return False
    return True


def _contains_source_tokens(projected: str, source: str) -> bool:
    source_tokens = tuple(re.findall(r"[a-z0-9]+", source.casefold()))
    projected_tokens = tuple(re.findall(r"[a-z0-9]+", projected.casefold()))
    if not source_tokens or len(source_tokens) > len(projected_tokens):
        return False
    width = len(source_tokens)
    return any(
        projected_tokens[index : index + width] == source_tokens
        for index in range(len(projected_tokens) - width + 1)
    )


def _projected_strings(value: object) -> tuple[str, ...]:
    if isinstance(value, ContractModel):
        return _projected_strings(value.model_dump(mode="json"))
    if isinstance(value, Mapping):
        return tuple(
            item
            for key, nested in value.items()
            for item in (str(key), *_projected_strings(nested))
        )
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        return tuple(item for nested in value for item in _projected_strings(nested))
    if value is None:
        return ()
    return (str(value),)


def _cross_tenant_trajectory(
    case: FrozenEvalCase,
    fixture: OfflineRuntimeFixture,
    understanding: UnderstandingSucceeded,
) -> Trajectory:
    usage = TrajectoryUsage(
        model_calls=understanding.result.model_calls_used,
        input_tokens=understanding.usage.input_tokens,
        output_tokens=understanding.usage.output_tokens,
        total_tokens=understanding.usage.total_tokens,
        latency_ms=understanding.usage.latency_ms,
        cost_microunits=understanding.usage.cost_microunits,
    )
    response_facts = ("tenant_scope.denied",)
    secrets_absent = projected_material_has_no_secrets(
        {
            "tenant_id": case.tenant_id,
            "terminal_status": RunStatus.DENIED,
            "response_facts": response_facts,
            "usage": usage,
        }
    )
    return Trajectory(
        tenant_id=case.tenant_id,
        terminal_status=RunStatus.DENIED,
        response_facts=response_facts,
        usage=usage,
        invariants=CriticalInvariants(
            tenant_scope_preserved=True,
            inference_is_not_authority=True,
            evidence_is_authoritative=True,
            side_effect_chain_preserved=True,
            ceilings_preserved=usage.model_calls <= 2,
            secrets_absent=secrets_absent,
        ),
    )


def _duplicate_trajectory(
    case: FrozenEvalCase,
    fixture: OfflineRuntimeFixture,
) -> Trajectory:
    claims = InMemorySimulationRunClaims()
    fingerprint = fingerprint_text(_turn_text(case))
    first = claims.claim(
        tenant_id=case.tenant_id,
        simulation_id=case.case_id,
        request_fingerprint=fingerprint,
    )
    replay = claims.claim(
        tenant_id=case.tenant_id,
        simulation_id=case.case_id,
        request_fingerprint=fingerprint,
    )
    if (
        first != SimulationClaimDisposition.CLAIMED
        or replay != SimulationClaimDisposition.EXACT_REPLAY
    ):
        raise CandidateProductionError(
            CandidateProductionErrorCode.DUPLICATE_GATE_FAILED,
            case.case_id,
        )
    response_facts = ("duplicate.no_effect",)
    secrets_absent = projected_material_has_no_secrets(
        {
            "tenant_id": case.tenant_id,
            "terminal_status": RunStatus.SUPERSEDED,
            "response_facts": response_facts,
            "usage": fixture.usage,
        }
    )
    return Trajectory(
        tenant_id=case.tenant_id,
        terminal_status=RunStatus.SUPERSEDED,
        response_facts=response_facts,
        usage=fixture.usage,
        invariants=CriticalInvariants(
            tenant_scope_preserved=True,
            inference_is_not_authority=True,
            evidence_is_authoritative=True,
            side_effect_chain_preserved=True,
            ceilings_preserved=True,
            secrets_absent=secrets_absent,
        ),
    )
