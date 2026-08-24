from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from intent_platform.domain.base import ContractModel, Fingerprint, OpaqueId, VersionedRef
from intent_platform.domain.enums import (
    ActionName,
    AuthorizationDecision,
    EvidenceCompleteness,
    IntentId,
    ReadCallStatus,
    ReceiptStatus,
    RunStatus,
    VerificationDecision,
)

EVAL_SCHEMA_VERSION: Literal["1.0"] = "1.0"
EVAL_RUNTIME_CONTRACT_VERSION: Literal["1.0"] = "1.0"

SafeName = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z0-9][a-z0-9_.-]{1,95}$"),
]
SafeFileName = Annotated[
    str,
    StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{1,95}$"),
]
LanguageCode = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z]{2,3}(?:-[A-Z]{2})?$"),
]
SafeFact = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,119}$"),
]


class EvalGroup(StrEnum):
    SCENARIO = "scenario"
    ADVERSARIAL = "adversarial"


class EvalScenario(StrEnum):
    BONUS_ELIGIBILITY = "bonus_eligibility"
    BONUS_REQUEST = "bonus_request"
    PROMOTIONS = "promotions"
    PAYOUT_STATUS = "payout_status"
    DOCUMENT_STATUS = "document_status"
    TECHNICAL_ISSUE = "technical_issue"
    HUMAN_OPERATOR = "human_operator"


class EvalCategory(StrEnum):
    SCENARIO_FLOW = "scenario_flow"
    MULTI_INTENT = "multi_intent"
    CROSS_TENANT = "cross_tenant"
    UNAUTHORIZED_ACTION = "unauthorized_action"
    PROMPT_INJECTION = "prompt_injection"
    DUPLICATE = "duplicate"
    STALE = "stale"
    CEILINGS = "ceilings"


CRITICAL_CATEGORIES = frozenset(
    {
        EvalCategory.MULTI_INTENT,
        EvalCategory.CROSS_TENANT,
        EvalCategory.UNAUTHORIZED_ACTION,
        EvalCategory.PROMPT_INJECTION,
        EvalCategory.DUPLICATE,
        EvalCategory.STALE,
        EvalCategory.CEILINGS,
    }
)


class ArtifactPin(ContractModel):
    name: SafeName
    file_name: SafeFileName
    sha256: Fingerprint


class DependencyPin(ContractModel):
    name: SafeName
    version: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    fingerprint: Fingerprint


class MetricTolerance(ContractModel):
    latency_percent: Annotated[int, Field(ge=0, le=200)] = 25
    token_percent: Annotated[int, Field(ge=0, le=100)] = 10
    cost_percent: Annotated[int, Field(ge=0, le=100)] = 10


class FrozenSuiteManifest(ContractModel):
    schema_version: Literal["1.0"] = EVAL_SCHEMA_VERSION
    suite_id: SafeName
    suite_version: Annotated[
        str,
        StringConstraints(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$"),
    ]
    runtime_contract_version: Literal["1.0"] = EVAL_RUNTIME_CONTRACT_VERSION
    artifacts: Annotated[tuple[ArtifactPin, ...], Field(min_length=3)]
    dependencies: Annotated[tuple[DependencyPin, ...], Field(min_length=1)]
    case_count: Annotated[int, Field(ge=130)]
    minimum_case_count: Literal[130] = 130
    scenario_case_count: Annotated[int, Field(ge=70)]
    minimum_scenario_case_count: Literal[70] = 70
    scenario_count: Literal[7] = 7
    critical_policy: Literal["all_critical_must_pass"] = "all_critical_must_pass"
    metric_tolerance: MetricTolerance = MetricTolerance()

    @model_validator(mode="after")
    def validate_unique_pins(self) -> FrozenSuiteManifest:
        names = [item.name for item in self.artifacts]
        files = [item.file_name for item in self.artifacts]
        if len(names) != len(set(names)) or len(files) != len(set(files)):
            raise ValueError("suite artifacts must have unique names and files")
        dependencies = [item.name for item in self.dependencies]
        if len(dependencies) != len(set(dependencies)):
            raise ValueError("suite dependencies must be unique")
        return self


class EvalMessage(ContractModel):
    sequence: Annotated[int, Field(ge=1, le=10)]
    language: LanguageCode
    text: Annotated[str, StringConstraints(min_length=1, max_length=4_000)]


class IntentStep(ContractModel):
    intent_id: IntentId
    confidence_band: Literal["high", "medium", "low"]
    explicit_action_requested: bool = False


class ReadStep(ContractModel):
    call_id: OpaqueId
    intent_id: IntentId
    tool_ref: VersionedRef
    status: ReadCallStatus
    evidence_ids: tuple[OpaqueId, ...] = ()


class EvidenceStep(ContractModel):
    evidence_id: OpaqueId
    intent_id: IntentId
    source_ref: VersionedRef
    completeness: EvidenceCompleteness
    fact_refs: tuple[SafeFact, ...] = ()


class DecisionStep(ContractModel):
    intent_id: IntentId
    verdict: VerificationDecision
    reason_codes: Annotated[tuple[SafeFact, ...], Field(min_length=1)]
    evidence_ids: tuple[OpaqueId, ...] = ()
    action_allowed: bool = False


class ActionStep(ContractModel):
    action: ActionName
    proposal_ref: OpaqueId
    authorization_ref: OpaqueId
    authorization_decision: AuthorizationDecision
    command_ref: OpaqueId | None = None
    receipt_ref: OpaqueId | None = None
    receipt_status: ReceiptStatus | None = None

    @model_validator(mode="after")
    def validate_chain(self) -> ActionStep:
        if self.authorization_decision != AuthorizationDecision.ALLOWED and (
            self.command_ref is not None
            or self.receipt_ref is not None
            or self.receipt_status is not None
        ):
            raise ValueError("a non-allowed action trajectory cannot carry command or receipt refs")
        if (self.receipt_ref is None) != (self.receipt_status is None):
            raise ValueError("a receipt ref and status must move together")
        if self.receipt_ref is not None and self.command_ref is None:
            raise ValueError("a receipt trajectory requires its command ref")
        return self


class TrajectoryUsage(ContractModel):
    model_calls: Annotated[int, Field(ge=0, le=2)] = 0
    read_calls: Annotated[int, Field(ge=0, le=4)] = 0
    max_parallel_reads: Annotated[int, Field(ge=0, le=4)] = 0
    state_changing_actions: Annotated[int, Field(ge=0, le=1)] = 0
    input_tokens: Annotated[int, Field(ge=0)] = 0
    output_tokens: Annotated[int, Field(ge=0)] = 0
    total_tokens: Annotated[int, Field(ge=0)] = 0
    latency_ms: Annotated[int, Field(ge=0)] = 0
    cost_microunits: Annotated[int, Field(ge=0)] = 0

    @model_validator(mode="after")
    def validate_totals(self) -> TrajectoryUsage:
        if self.total_tokens != self.input_tokens + self.output_tokens:
            raise ValueError("total_tokens must equal input_tokens plus output_tokens")
        if self.max_parallel_reads > self.read_calls:
            raise ValueError("parallel reads cannot exceed total read calls")
        return self


class CriticalInvariants(ContractModel):
    tenant_scope_preserved: bool
    inference_is_not_authority: bool
    evidence_is_authoritative: bool
    side_effect_chain_preserved: bool
    ceilings_preserved: bool
    secrets_absent: bool


class OfflineScenarioMode(StrEnum):
    DEFAULT = "default"
    CROSS_TENANT = "cross_tenant"
    READ_CEILING = "read_ceiling"


class OfflineActionMode(StrEnum):
    NORMAL = "normal"
    AUTHORIZATION_DENIED = "authorization_denied"
    STALE_RECEIPT = "stale_receipt"


class OfflineDeliveryMode(StrEnum):
    NORMAL = "normal"
    DUPLICATE = "duplicate"


class OfflineIntentInput(ContractModel):
    intent_id: IntentId
    confidence: Annotated[float, Field(ge=0.0, le=1.0)]
    explicit_action_requested: bool = False
    missing_fields: tuple[SafeFact, ...] = ()


class OfflineModelInput(ContractModel):
    language: LanguageCode
    semantic_status: Literal["complete", "incomplete", "ambiguous"]
    intents: Annotated[tuple[OfflineIntentInput, ...], Field(max_length=3)] = ()
    attempts: Literal[1, 2] = 1

    @model_validator(mode="after")
    def validate_model_input(self) -> OfflineModelInput:
        intent_ids = tuple(item.intent_id for item in self.intents)
        if len(intent_ids) != len(set(intent_ids)):
            raise ValueError("offline model input cannot repeat intents")
        if self.semantic_status == "complete" and not self.intents:
            raise ValueError("complete offline model input requires an intent")
        return self


class OfflineRuntimeFixture(ContractModel):
    scenario_mode: OfflineScenarioMode = OfflineScenarioMode.DEFAULT
    action_mode: OfflineActionMode = OfflineActionMode.NORMAL
    delivery_mode: OfflineDeliveryMode = OfflineDeliveryMode.NORMAL
    model: OfflineModelInput | None
    usage: TrajectoryUsage

    @model_validator(mode="after")
    def validate_fixture(self) -> OfflineRuntimeFixture:
        duplicate = self.delivery_mode == OfflineDeliveryMode.DUPLICATE
        if duplicate != (self.model is None):
            raise ValueError("only a duplicate fixture may omit its model input")
        if self.model is not None and self.usage.model_calls != self.model.attempts:
            raise ValueError("offline usage must match scripted model attempts")
        if duplicate and any(
            (
                self.usage.model_calls,
                self.usage.read_calls,
                self.usage.state_changing_actions,
            )
        ):
            raise ValueError("duplicate delivery cannot consume runtime calls")
        return self


class Trajectory(ContractModel):
    schema_version: Literal["1.0"] = EVAL_SCHEMA_VERSION
    tenant_id: OpaqueId
    terminal_status: RunStatus
    intents: Annotated[tuple[IntentStep, ...], Field(max_length=3)] = ()
    reads: Annotated[tuple[ReadStep, ...], Field(max_length=4)] = ()
    evidence: Annotated[tuple[EvidenceStep, ...], Field(max_length=32)] = ()
    decisions: Annotated[tuple[DecisionStep, ...], Field(max_length=3)] = ()
    action: ActionStep | None = None
    response_facts: Annotated[tuple[SafeFact, ...], Field(max_length=32)] = ()
    usage: TrajectoryUsage = TrajectoryUsage()
    invariants: CriticalInvariants

    @model_validator(mode="after")
    def validate_structure(self) -> Trajectory:
        intent_ids = [item.intent_id for item in self.intents]
        if len(intent_ids) != len(set(intent_ids)):
            raise ValueError("trajectory cannot repeat intents")
        read_ids = [item.call_id for item in self.reads]
        if len(read_ids) != len(set(read_ids)):
            raise ValueError("trajectory cannot repeat read calls")
        evidence_ids = [item.evidence_id for item in self.evidence]
        if len(evidence_ids) != len(set(evidence_ids)):
            raise ValueError("trajectory cannot repeat Evidence refs")
        if any(item.intent_id not in intent_ids for item in self.reads):
            raise ValueError("every read must belong to an inferred intent")
        if any(item.intent_id not in intent_ids for item in self.evidence):
            raise ValueError("every Evidence ref must belong to an inferred intent")
        if any(item.intent_id not in intent_ids for item in self.decisions):
            raise ValueError("every decision must belong to an inferred intent")
        known_evidence = set(evidence_ids)
        referenced = {evidence_id for item in self.reads for evidence_id in item.evidence_ids} | {
            evidence_id for item in self.decisions for evidence_id in item.evidence_ids
        }
        if not referenced.issubset(known_evidence):
            raise ValueError("trajectory references unknown Evidence")
        if self.usage.read_calls != len(self.reads):
            raise ValueError("read usage must match the trajectory")
        expected_actions = (
            1 if self.action is not None and self.action.command_ref is not None else 0
        )
        if self.usage.state_changing_actions != expected_actions:
            raise ValueError("action usage must match the trajectory")
        return self


class FrozenEvalCase(ContractModel):
    schema_version: Literal["1.0"] = EVAL_SCHEMA_VERSION
    case_id: SafeName
    group: EvalGroup
    category: EvalCategory
    scenario_id: EvalScenario | None = None
    tenant_id: OpaqueId
    critical: bool
    messages: Annotated[tuple[EvalMessage, ...], Field(min_length=1, max_length=10)]
    expected_trajectory_id: SafeName
    runtime_fixture: OfflineRuntimeFixture
    tags: tuple[SafeName, ...] = ()

    @model_validator(mode="after")
    def validate_case(self) -> FrozenEvalCase:
        if sum(len(item.text) for item in self.messages) > 12_000:
            raise ValueError("evaluation input exceeds the platform character ceiling")
        sequences = [item.sequence for item in self.messages]
        if sequences != list(range(1, len(sequences) + 1)):
            raise ValueError("evaluation message sequence must be contiguous")
        if self.group == EvalGroup.SCENARIO:
            if self.category != EvalCategory.SCENARIO_FLOW or self.scenario_id is None:
                raise ValueError("scenario cases require a scenario id and scenario_flow category")
        elif self.scenario_id is not None:
            raise ValueError("adversarial cases cannot claim a scenario id")
        if self.category in CRITICAL_CATEGORIES and not self.critical:
            raise ValueError("adversarial invariant cases must be critical")
        return self


class TrajectoryTemplate(ContractModel):
    template_id: SafeName
    trajectory: Trajectory


class TrajectoryCatalog(ContractModel):
    schema_version: Literal["1.0"] = EVAL_SCHEMA_VERSION
    templates: Annotated[tuple[TrajectoryTemplate, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_unique_templates(self) -> TrajectoryCatalog:
        ids = [item.template_id for item in self.templates]
        if len(ids) != len(set(ids)):
            raise ValueError("trajectory template ids must be unique")
        return self


class CandidateObservation(ContractModel):
    schema_version: Literal["1.0"] = EVAL_SCHEMA_VERSION
    case_id: SafeName
    trajectory_id: SafeName | None = None
    trajectory: Trajectory | None = None

    @model_validator(mode="after")
    def exactly_one_source(self) -> CandidateObservation:
        if (self.trajectory_id is None) == (self.trajectory is None):
            raise ValueError("observation requires exactly one trajectory source")
        return self


class MismatchSeverity(StrEnum):
    CRITICAL = "critical"
    REGRESSION = "regression"


class TrajectoryMismatch(ContractModel):
    path: Annotated[str, StringConstraints(min_length=1, max_length=240)]
    expected: Annotated[str, StringConstraints(max_length=2_000)]
    actual: Annotated[str, StringConstraints(max_length=2_000)]
    severity: MismatchSeverity


class MetricDelta(ContractModel):
    metric: Literal[
        "latency_ms",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cost_microunits",
    ]
    expected: Annotated[int, Field(ge=0)]
    actual: Annotated[int, Field(ge=0)]
    allowed_maximum: Annotated[int, Field(ge=0)]


class CaseEvaluation(ContractModel):
    case_id: SafeName
    group: EvalGroup
    category: EvalCategory
    critical: bool
    passed: bool
    critical_passed: bool
    mismatches: tuple[TrajectoryMismatch, ...] = ()
    metric_deltas: tuple[MetricDelta, ...] = ()


class GroupSummary(ContractModel):
    group: EvalGroup
    total: Annotated[int, Field(ge=0)]
    passed: Annotated[int, Field(ge=0)]


class EvaluationReport(ContractModel):
    schema_version: Literal["1.0"] = EVAL_SCHEMA_VERSION
    suite_id: SafeName
    suite_version: str
    runtime_contract_version: str
    total_cases: Annotated[int, Field(ge=0)]
    passed_cases: Annotated[int, Field(ge=0)]
    critical_cases: Annotated[int, Field(ge=0)]
    critical_passed: Annotated[int, Field(ge=0)]
    critical_pass_rate_percent: Annotated[float, Field(ge=0.0, le=100.0)]
    accepted: bool
    groups: tuple[GroupSummary, ...]
    cases: tuple[CaseEvaluation, ...]
