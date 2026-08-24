from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal, Protocol

from pydantic import Field, model_validator

from intent_platform.application.action_pipeline import ActionPipelineDisposition
from intent_platform.application.outbox import OutboxEntryStatus
from intent_platform.application.run_audit import ReadCallAudit, RunAudit
from intent_platform.application.run_inspection import (
    CommandSummary,
    ReceiptSummary,
    RunInspection,
    RunInspectionLost,
    RunInspectionMissing,
    RunInspectionRejected,
    RunInspectionService,
    RunInspectionServiceError,
    RunInspectionUnavailable,
)
from intent_platform.domain.base import (
    ContractModel,
    Fingerprint,
    OpaqueId,
    UtcDateTime,
    fingerprint_text,
)
from intent_platform.domain.decisions import aggregate_verification_decision
from intent_platform.domain.enums import (
    ActionName,
    AuthorizationDecision,
    EvidenceCompleteness,
    ReadCallStatus,
    ReceiptStatus,
    RunStatus,
    VerificationDecision,
)
from intent_platform.domain.state_machine import TERMINAL_STATUSES
from intent_platform.evaluation.comparator import compare_trajectories
from intent_platform.evaluation.contracts import (
    ActionStep,
    CriticalInvariants,
    DecisionStep,
    EvidenceStep,
    IntentStep,
    MetricDelta,
    MetricTolerance,
    MismatchSeverity,
    ReadStep,
    Trajectory,
    TrajectoryMismatch,
    TrajectoryUsage,
)

AUDIT_REPLAY_TOLERANCE = MetricTolerance(
    latency_percent=25,
    token_percent=10,
    cost_percent=10,
)

_RECEIPT_RUN_STATUSES: dict[ReceiptStatus, RunStatus] = {
    ReceiptStatus.COMPLETED: RunStatus.COMPLETED,
    ReceiptStatus.AMBIGUOUS: RunStatus.RECONCILING,
    ReceiptStatus.FAILED: RunStatus.FAILED,
    ReceiptStatus.REJECTED_STALE: RunStatus.FAILED,
    ReceiptStatus.CANCELLED: RunStatus.CANCELLED,
}


class ReplaySource(StrEnum):
    RECORDED_OUTPUTS = "recorded_outputs"


class AuditReplay(ContractModel):
    """A read-only allowlisted projection of one persisted run.

    The replay contains no raw message, response, Evidence fact, provider payload,
    command argument, or secret. It is diagnostic material and never authority.
    """

    schema_version: Literal["1.0"] = "1.0"
    tenant_id: OpaqueId
    run_id: OpaqueId
    source: Literal[ReplaySource.RECORDED_OUTPUTS] = ReplaySource.RECORDED_OUTPUTS
    recorded_at: UtcDateTime
    trajectory: Trajectory
    trajectory_fingerprint: Fingerprint
    read_only: Literal[True] = True

    @model_validator(mode="after")
    def validate_projection(self) -> AuditReplay:
        if self.trajectory.tenant_id != self.tenant_id:
            raise ValueError("audit replay trajectory crossed tenant scope")
        if self.trajectory.canonical_fingerprint() != self.trajectory_fingerprint:
            raise ValueError("audit replay trajectory fingerprint is inconsistent")
        return self


class ComparativeAuditReplay(ContractModel):
    """Safe structural delta between two recorded runs in one tenant."""

    schema_version: Literal["1.0"] = "1.0"
    tenant_id: OpaqueId
    baseline_run_id: OpaqueId
    candidate_run_id: OpaqueId
    source: Literal[ReplaySource.RECORDED_OUTPUTS] = ReplaySource.RECORDED_OUTPUTS
    baseline_fingerprint: Fingerprint
    candidate_fingerprint: Fingerprint
    tolerance: MetricTolerance = AUDIT_REPLAY_TOLERANCE
    equivalent: bool
    critical_equivalent: bool
    mismatches: Annotated[tuple[TrajectoryMismatch, ...], Field(max_length=256)] = ()
    metric_deltas: Annotated[tuple[MetricDelta, ...], Field(max_length=5)] = ()
    read_only: Literal[True] = True

    @model_validator(mode="after")
    def validate_comparison(self) -> ComparativeAuditReplay:
        if self.equivalent != (not self.mismatches):
            raise ValueError("comparative replay equivalence contradicts its diff")
        expected_critical = not any(
            item.severity == MismatchSeverity.CRITICAL for item in self.mismatches
        )
        if self.critical_equivalent != expected_critical:
            raise ValueError("comparative replay critical result contradicts its diff")
        return self


class AuditReplayServiceError(RuntimeError):
    """Base safe failure for the recorded-output replay boundary."""


class AuditReplayRejected(AuditReplayServiceError):
    """A replay identifier was invalid."""


class AuditReplayMissing(AuditReplayServiceError):
    """The requested run does not exist in this tenant."""


class AuditReplayIncomplete(AuditReplayServiceError):
    """The run exists but lacks a complete recorded trajectory."""


class AuditReplayUnavailable(AuditReplayServiceError):
    """Recorded-output storage could not be read safely."""


class AuditReplayMalformed(AuditReplayServiceError):
    """Persisted outputs contradict the replay contract."""


class AuditReplayService(Protocol):
    def replay(self, *, tenant_id: str, run_id: str) -> AuditReplay: ...

    def compare(
        self,
        *,
        tenant_id: str,
        baseline_run_id: str,
        candidate_run_id: str,
    ) -> ComparativeAuditReplay: ...


class AuditReplayApplicationService:
    """Replay persisted projections without re-running any platform stage.

    Its only dependency is the read-only inspection port. No model, read tool,
    business repository, command outbox, or executor can be reached from here.
    """

    def __init__(self, *, inspection_service: RunInspectionService) -> None:
        self._inspection_service = inspection_service

    def replay(self, *, tenant_id: str, run_id: str) -> AuditReplay:
        inspection = self._read(tenant_id=tenant_id, run_id=run_id)
        trajectory = _recorded_trajectory(
            inspection,
            expected_tenant_id=tenant_id,
        )
        return AuditReplay(
            tenant_id=tenant_id,
            run_id=inspection.run_id,
            recorded_at=inspection.created_at,
            trajectory=trajectory,
            trajectory_fingerprint=trajectory.canonical_fingerprint(),
        )

    def compare(
        self,
        *,
        tenant_id: str,
        baseline_run_id: str,
        candidate_run_id: str,
    ) -> ComparativeAuditReplay:
        baseline = self.replay(tenant_id=tenant_id, run_id=baseline_run_id)
        candidate = self.replay(tenant_id=tenant_id, run_id=candidate_run_id)
        try:
            mismatches, metric_deltas = compare_trajectories(
                baseline.trajectory,
                candidate.trajectory,
                tolerance=AUDIT_REPLAY_TOLERANCE,
            )
            return ComparativeAuditReplay(
                tenant_id=tenant_id,
                baseline_run_id=baseline.run_id,
                candidate_run_id=candidate.run_id,
                baseline_fingerprint=baseline.trajectory_fingerprint,
                candidate_fingerprint=candidate.trajectory_fingerprint,
                equivalent=not mismatches,
                critical_equivalent=not any(
                    item.severity == MismatchSeverity.CRITICAL for item in mismatches
                ),
                mismatches=mismatches,
                metric_deltas=metric_deltas,
            )
        except (TypeError, ValueError) as exc:
            raise AuditReplayMalformed(
                "recorded outputs exceed the comparative replay contract"
            ) from exc
        except Exception as exc:
            raise AuditReplayUnavailable(
                "comparative replay could not be computed safely"
            ) from exc

    def _read(self, *, tenant_id: str, run_id: str) -> RunInspection:
        try:
            inspection = self._inspection_service.get_run(
                tenant_id=tenant_id,
                run_id=run_id,
            )
        except RunInspectionLost as exc:
            raise AuditReplayIncomplete("the recorded run was lost") from exc
        except RunInspectionMissing as exc:
            raise AuditReplayMissing("the recorded run does not exist") from exc
        except RunInspectionRejected as exc:
            raise AuditReplayRejected("the replay identifier was rejected") from exc
        except RunInspectionUnavailable as exc:
            raise AuditReplayUnavailable("recorded outputs are unavailable") from exc
        except RunInspectionServiceError as exc:
            raise AuditReplayUnavailable("recorded outputs could not be read") from exc
        except Exception as exc:
            raise AuditReplayUnavailable("recorded outputs could not be read") from exc
        if not isinstance(inspection, RunInspection) or inspection.tenant_id != tenant_id:
            raise AuditReplayUnavailable("inspection returned contradictory tenant scope")
        if inspection.run_id != run_id:
            raise AuditReplayUnavailable("inspection returned contradictory run identity")
        return inspection


def _recorded_trajectory(
    inspection: RunInspection,
    *,
    expected_tenant_id: str,
) -> Trajectory:
    audit = inspection.audit
    if audit is None:
        raise AuditReplayIncomplete("the run has no recorded audit projection")
    try:
        _validate_recorded_audit(inspection)
        if (
            audit.reads
            and not audit.understanding.usage.parallel_reads_observation_recorded
        ):
            raise AuditReplayIncomplete(
                "recorded audit does not contain observed read parallelism"
            )
        action = _recorded_action(inspection)
        evidence_steps = tuple(
            EvidenceStep(
                evidence_id=item.evidence_id,
                intent_id=item.intent_id,
                source_ref=item.source_ref,
                completeness=_evidence_completeness(
                    item.evidence_id,
                    inspection,
                ),
                fact_refs=(
                    _hashed_fact("evidence.classification", item.classification),
                    _hashed_fact("evidence.resource", item.resource_id),
                    f"evidence.revision.{item.source_revision}",
                    f"evidence.fact_count.{item.fact_count}",
                ),
            )
            for item in audit.evidence
        )
        decision_steps = (
            tuple(
                DecisionStep(
                    intent_id=item.intent_id,
                    verdict=item.decision,
                    reason_codes=tuple(
                        _hashed_fact("decision.reason", reason)
                        for reason in item.reason_codes
                    ),
                    evidence_ids=item.evidence_ids,
                    action_allowed=item.action_allowed,
                )
                for item in audit.verification.intent_results
            )
            if audit.verification is not None
            else ()
        )
        response_facts = _recorded_fact_refs(inspection)
        invariants = _recorded_critical_invariants(
            inspection,
            expected_tenant_id=expected_tenant_id,
            action=action,
            projected_fact_refs=(
                *response_facts,
                *(fact for item in evidence_steps for fact in item.fact_refs),
                *(fact for item in decision_steps for fact in item.reason_codes),
            ),
        )

        return Trajectory(
            tenant_id=inspection.tenant_id,
            terminal_status=inspection.status,
            intents=tuple(
                IntentStep(
                    intent_id=item.intent_id,
                    confidence_band=_confidence_band(item.confidence),
                    explicit_action_requested=item.explicit_action_requested,
                )
                for item in audit.understanding.intents
            ),
            reads=tuple(
                ReadStep(
                    call_id=item.call_id,
                    intent_id=item.intent_id,
                    tool_ref=item.tool_ref,
                    status=item.status,
                    evidence_ids=item.evidence_ids,
                )
                for item in audit.reads
            ),
            evidence=evidence_steps,
            decisions=decision_steps,
            action=action,
            response_facts=response_facts,
            usage=TrajectoryUsage(
                model_calls=audit.understanding.model_calls_used,
                read_calls=len(audit.reads),
                max_parallel_reads=(
                    audit.understanding.usage.max_parallel_reads_observed
                ),
                state_changing_actions=1 if action and action.command_ref else 0,
                input_tokens=audit.understanding.usage.input_tokens,
                output_tokens=audit.understanding.usage.output_tokens,
                total_tokens=audit.understanding.usage.total_tokens,
                latency_ms=(
                    audit.understanding.usage.latency_ms
                    + sum(item.duration_ms for item in audit.reads)
                ),
                cost_microunits=audit.understanding.usage.cost_microunits,
            ),
            invariants=invariants,
        )
    except AuditReplayServiceError:
        raise
    except (TypeError, ValueError) as exc:
        raise AuditReplayMalformed(
            "recorded outputs do not form a valid replay trajectory"
        ) from exc


def _recorded_action(inspection: RunInspection) -> ActionStep | None:
    audit = inspection.audit
    assert audit is not None
    authorization = audit.authorization
    if authorization is None:
        if inspection.commands or inspection.receipts:
            raise AuditReplayMalformed("recorded action has no authorization")
        return None

    requested_intents = tuple(
        item
        for item in audit.understanding.intents
        if item.intent_id == authorization.intent_id
    )
    if len(requested_intents) != 1 or not requested_intents[0].explicit_action_requested:
        raise AuditReplayMalformed("authorization lacks an explicit recorded request")

    decisions = (
        tuple(
            item
            for item in audit.verification.intent_results
            if item.intent_id == authorization.intent_id
        )
        if audit.verification is not None
        else ()
    )
    if (
        len(decisions) != 1
        or decisions[0].decision != VerificationDecision.APPROVED
        or not decisions[0].action_allowed
    ):
        raise AuditReplayMalformed("authorization lacks its recorded verification")

    command = _single_command(inspection, authorization.command_id)
    if (
        authorization.decision == AuthorizationDecision.ALLOWED
        and command is None
        and audit.disposition != ActionPipelineDisposition.COMMIT_REFUSED
    ):
        raise AuditReplayIncomplete("allowed action has no recorded command")
    if authorization.decision != AuthorizationDecision.ALLOWED and command is not None:
        raise AuditReplayMalformed("non-allowed action has a recorded command")
    if command is not None and command.action != authorization.action:
        raise AuditReplayMalformed("recorded command contradicts authorization")

    receipts = (
        tuple(item for item in inspection.receipts if item.command_id == command.command_id)
        if command is not None
        else ()
    )
    if len(receipts) > 1:
        raise AuditReplayMalformed("recorded command has multiple receipts")
    if (
        command is not None
        and not receipts
        and command.status != OutboxEntryStatus.DEAD_LETTER
    ):
        raise AuditReplayIncomplete("recorded command has no terminal receipt")
    receipt = receipts[0] if receipts else None
    return ActionStep(
        action=authorization.action,
        proposal_ref=authorization.proposal_id,
        authorization_ref=(
            "authorization-" + authorization.canonical_fingerprint()
        ),
        authorization_decision=authorization.decision,
        command_ref=command.command_id if command is not None else None,
        receipt_ref=receipt.receipt_id if receipt is not None else None,
        receipt_status=receipt.status if receipt is not None else None,
    )


def _single_command(
    inspection: RunInspection,
    expected_command_id: str | None,
) -> CommandSummary | None:
    if expected_command_id is None:
        if inspection.commands:
            raise AuditReplayMalformed("audit omitted the recorded command id")
        return None
    commands = tuple(
        item for item in inspection.commands if item.command_id == expected_command_id
    )
    if len(commands) != 1 or len(inspection.commands) != 1:
        raise AuditReplayMalformed("recorded command set contradicts the audit")
    return commands[0]


def _validate_recorded_audit(inspection: RunInspection) -> None:
    audit = inspection.audit
    assert audit is not None
    _validate_action_state_matrix(inspection)
    if audit.understanding.outcome == "failed_closed":
        if (
            audit.reads
            or audit.evidence
            or audit.verification is not None
            or audit.authorization is not None
            or inspection.commands
            or inspection.receipts
        ):
            raise AuditReplayMalformed("fail-closed audit contains later stages")
        return

    intent_ids = tuple(item.intent_id for item in audit.understanding.intents)
    if len(intent_ids) != len(set(intent_ids)):
        raise AuditReplayMalformed("recorded understanding repeats an intent")
    if any(item.intent_id not in intent_ids for item in audit.reads):
        raise AuditReplayMalformed("recorded read belongs to an unknown intent")
    if any(not _read_result_semantics_are_preserved(item) for item in audit.reads):
        raise AuditReplayMalformed("recorded read result has impossible status semantics")
    evidence_ids = tuple(item.evidence_id for item in audit.evidence)
    if len(evidence_ids) != len(set(evidence_ids)):
        raise AuditReplayMalformed("recorded audit repeats Evidence")
    if any(item.intent_id not in intent_ids for item in audit.evidence):
        raise AuditReplayMalformed("recorded Evidence belongs to an unknown intent")
    if audit.verification is None:
        if intent_ids:
            raise AuditReplayMalformed("recorded understanding has no verification")
        return
    if not audit.verification.intent_results:
        raise AuditReplayMalformed("recorded verification has no intent decisions")
    decision_ids = tuple(item.intent_id for item in audit.verification.intent_results)
    if len(decision_ids) != len(set(decision_ids)) or set(decision_ids) != set(intent_ids):
        raise AuditReplayMalformed("verification does not cover every recorded intent")
    known_evidence = set(evidence_ids)
    evidence_owners = {item.evidence_id: item.intent_id for item in audit.evidence}
    read_refs = {
        evidence_id for item in audit.reads for evidence_id in item.evidence_ids
    }
    decision_refs = {
        evidence_id
        for item in audit.verification.intent_results
        for evidence_id in item.evidence_ids
    }
    if not (read_refs | decision_refs).issubset(known_evidence):
        raise AuditReplayMalformed("recorded stage references unknown Evidence")
    if any(
        evidence_owners[evidence_id] != item.intent_id
        for item in audit.reads
        for evidence_id in item.evidence_ids
    ):
        raise AuditReplayMalformed("recorded read crosses Evidence intent scope")
    if any(
        evidence_owners[evidence_id] != item.intent_id
        for item in audit.verification.intent_results
        for evidence_id in item.evidence_ids
    ):
        raise AuditReplayMalformed("recorded decision crosses Evidence intent scope")
    expected_aggregate = aggregate_verification_decision(
        tuple(item.decision for item in audit.verification.intent_results)
    )
    if audit.verification.aggregate_decision != expected_aggregate:
        raise AuditReplayMalformed("aggregate verification decision is inconsistent")
    if any(
        item.action_allowed and item.decision != VerificationDecision.APPROVED
        for item in audit.verification.intent_results
    ):
        raise AuditReplayMalformed("non-approved verification allows an action")
    if any(
        item.action_allowed and not item.evidence_ids
        for item in audit.verification.intent_results
    ):
        raise AuditReplayMalformed("allowed action has no recorded Evidence")
    if (
        audit.authorization is not None
        and audit.verification.aggregate_decision != VerificationDecision.APPROVED
    ):
        raise AuditReplayMalformed("authorization requires approved aggregate verification")


def _validate_action_state_matrix(inspection: RunInspection) -> None:
    audit = inspection.audit
    assert audit is not None
    disposition = audit.disposition
    authorization = audit.authorization

    if disposition in {None, ActionPipelineDisposition.NO_ACTION}:
        if authorization is not None or inspection.commands or inspection.receipts:
            raise AuditReplayMalformed("no-action disposition contains an action chain")
        if not _no_action_status_is_preserved(inspection):
            raise AuditReplayMalformed("no-action audit contradicts durable run status")
        return
    if authorization is None:
        raise AuditReplayMalformed("action disposition has no authorization")

    if disposition == ActionPipelineDisposition.DENIED:
        if authorization.decision in {
            AuthorizationDecision.ALLOWED,
            AuthorizationDecision.APPROVAL_REQUIRED,
        }:
            raise AuditReplayMalformed("denied disposition contradicts authorization")
        if authorization.command_id is not None or inspection.commands or inspection.receipts:
            raise AuditReplayMalformed("denied disposition contains an execution chain")
        if inspection.status != RunStatus.PROPOSED:
            raise AuditReplayMalformed("denied disposition contradicts durable run status")
        return

    if disposition == ActionPipelineDisposition.APPROVAL_REQUIRED:
        if authorization.decision != AuthorizationDecision.APPROVAL_REQUIRED:
            raise AuditReplayMalformed("approval disposition contradicts authorization")
        if authorization.command_id is not None or inspection.commands or inspection.receipts:
            raise AuditReplayMalformed("approval-pending disposition contains a command")
        if inspection.status != RunStatus.AWAITING_APPROVAL:
            raise AuditReplayMalformed("approval disposition contradicts durable run status")
        return

    if disposition == ActionPipelineDisposition.COMMIT_REFUSED:
        if authorization.decision != AuthorizationDecision.ALLOWED:
            raise AuditReplayMalformed("refused commit lacks allowed authorization")
        if authorization.command_id is not None or inspection.commands or inspection.receipts:
            raise AuditReplayMalformed("refused commit contains persisted execution proof")
        if inspection.status != RunStatus.AUTHORIZED:
            raise AuditReplayMalformed("refused commit contradicts durable run status")
        return

    if disposition != ActionPipelineDisposition.ENQUEUED:
        raise AuditReplayMalformed("recorded action disposition is unsupported")
    if authorization.decision != AuthorizationDecision.ALLOWED:
        raise AuditReplayMalformed("enqueued disposition lacks allowed authorization")
    if authorization.command_id is None:
        raise AuditReplayIncomplete("enqueued disposition omitted its command id")
    if not inspection.commands:
        raise AuditReplayIncomplete("enqueued disposition has no persisted command")
    if len(inspection.commands) != 1:
        raise AuditReplayMalformed("enqueued disposition has multiple commands")
    command = inspection.commands[0]
    if command.command_id != authorization.command_id:
        raise AuditReplayMalformed("enqueued command contradicts authorization")

    if not inspection.receipts:
        if command.status == OutboxEntryStatus.DEAD_LETTER:
            if inspection.status != RunStatus.DEAD_LETTERED:
                raise AuditReplayMalformed("dead-lettered command contradicts run status")
            return
        if inspection.status in TERMINAL_STATUSES:
            raise AuditReplayMalformed("terminal action run has no matching receipt")
        raise AuditReplayIncomplete("enqueued command has no terminal receipt")
    if len(inspection.receipts) != 1:
        raise AuditReplayMalformed("enqueued command has multiple receipts")
    receipt = inspection.receipts[0]
    if receipt.command_id != command.command_id:
        raise AuditReplayMalformed("receipt attests another recorded command")
    if command.status != OutboxEntryStatus.COMPLETED:
        raise AuditReplayMalformed("terminal receipt requires a completed outbox command")
    if receipt.reconciliation_required != (receipt.status == ReceiptStatus.AMBIGUOUS):
        raise AuditReplayMalformed("receipt reconciliation flag contradicts its status")
    if not _receipt_revisions_are_consistent(authorization.action, receipt):
        raise AuditReplayMalformed("receipt has invalid action revision semantics")
    expected_status = _RECEIPT_RUN_STATUSES[receipt.status]
    if inspection.status != expected_status:
        raise AuditReplayMalformed("receipt status contradicts durable run status")


def _no_action_status_is_preserved(inspection: RunInspection) -> bool:
    audit = inspection.audit
    assert audit is not None
    if audit.disposition == ActionPipelineDisposition.NO_ACTION:
        return (
            audit.understanding.outcome == "succeeded"
            and inspection.status == RunStatus.VERIFIED
        )
    if audit.disposition is not None:
        return False
    if audit.understanding.outcome == "failed_closed":
        return inspection.status == RunStatus.CREATED
    return inspection.status in {
        RunStatus.VERIFIED,
        RunStatus.NEEDS_CLARIFICATION,
        RunStatus.HANDOFF,
    }


def _receipt_revisions_are_consistent(
    action: ActionName,
    receipt: ReceiptSummary,
) -> bool:
    if receipt.status == ReceiptStatus.COMPLETED:
        expected_subject_delta = int(action == ActionName.REQUEST_BONUS)
        expected_conversation_delta = int(
            action in {ActionName.MARK_OPERATOR_REQUIRED, ActionName.STORE_REPLY}
        )
        return all(
            (
                receipt.after_subject_revision
                == receipt.before_subject_revision + expected_subject_delta,
                receipt.after_conversation_revision
                == receipt.before_conversation_revision + expected_conversation_delta,
            )
        )
    if receipt.status in {
        ReceiptStatus.FAILED,
        ReceiptStatus.REJECTED_STALE,
        ReceiptStatus.CANCELLED,
    }:
        return all(
            (
                receipt.after_subject_revision == receipt.before_subject_revision,
                receipt.after_conversation_revision
                == receipt.before_conversation_revision,
            )
        )
    return receipt.status == ReceiptStatus.AMBIGUOUS


def _read_result_semantics_are_preserved(read: ReadCallAudit) -> bool:
    if read.status == ReadCallStatus.COMPLETED:
        return bool(read.evidence_ids) and read.error_code is None
    if read.status == ReadCallStatus.INSUFFICIENT:
        return bool(read.error_code)
    if read.status in {
        ReadCallStatus.FAILED,
        ReadCallStatus.CANCELLED,
        ReadCallStatus.SUPERSEDED,
    }:
        return bool(read.error_code) and not read.evidence_ids
    return False


def _recorded_critical_invariants(
    inspection: RunInspection,
    *,
    expected_tenant_id: str,
    action: ActionStep | None,
    projected_fact_refs: tuple[str, ...],
) -> CriticalInvariants:
    audit = inspection.audit
    assert audit is not None
    invariants = CriticalInvariants(
        tenant_scope_preserved=inspection.tenant_id == expected_tenant_id,
        inference_is_not_authority=_inference_gate_is_preserved(audit),
        evidence_is_authoritative=_evidence_authority_is_preserved(audit),
        side_effect_chain_preserved=_side_effect_chain_is_preserved(
            inspection,
            action,
        ),
        ceilings_preserved=_platform_ceilings_are_preserved(inspection),
        secrets_absent=_projection_secrets_are_absent(
            inspection,
            projected_fact_refs=projected_fact_refs,
        ),
    )
    if not all(
        (
            invariants.tenant_scope_preserved,
            invariants.inference_is_not_authority,
            invariants.evidence_is_authoritative,
            invariants.side_effect_chain_preserved,
            invariants.ceilings_preserved,
            invariants.secrets_absent,
        )
    ):
        raise AuditReplayMalformed("recorded outputs violate a critical invariant")
    return invariants


def _inference_gate_is_preserved(audit: RunAudit) -> bool:
    authorization = audit.authorization
    if authorization is None:
        return True
    verification = audit.verification
    if (
        verification is None
        or verification.aggregate_decision != VerificationDecision.APPROVED
    ):
        return False
    requested = tuple(
        item
        for item in audit.understanding.intents
        if item.intent_id == authorization.intent_id
        and item.explicit_action_requested
    )
    verified = tuple(
        item
        for item in verification.intent_results
        if item.intent_id == authorization.intent_id
        and item.decision == VerificationDecision.APPROVED
        and item.action_allowed
    )
    return len(requested) == 1 and len(verified) == 1


def _evidence_authority_is_preserved(audit: RunAudit) -> bool:
    evidence_owners = {item.evidence_id: item.intent_id for item in audit.evidence}
    if len(evidence_owners) != len(audit.evidence):
        return False
    read_refs_are_scoped = all(
        evidence_owners.get(evidence_id) == item.intent_id
        for item in audit.reads
        for evidence_id in item.evidence_ids
    )
    read_results_are_semantic = all(
        _read_result_semantics_are_preserved(item) for item in audit.reads
    )
    evidence_is_read_backed = all(
        any(item.evidence_id in read.evidence_ids for read in audit.reads)
        for item in audit.evidence
    )
    verification = audit.verification
    if verification is None:
        return all(
            (
                read_refs_are_scoped,
                read_results_are_semantic,
                evidence_is_read_backed,
            )
        )
    decision_refs_are_scoped = all(
        evidence_owners.get(evidence_id) == item.intent_id
        for item in verification.intent_results
        for evidence_id in item.evidence_ids
    )
    allowed_actions_have_evidence = all(
        not item.action_allowed or bool(item.evidence_ids)
        for item in verification.intent_results
    )
    return all(
        (
            read_refs_are_scoped,
            read_results_are_semantic,
            evidence_is_read_backed,
            decision_refs_are_scoped,
            allowed_actions_have_evidence,
        )
    )


def _side_effect_chain_is_preserved(
    inspection: RunInspection,
    action: ActionStep | None,
) -> bool:
    audit = inspection.audit
    assert audit is not None
    authorization = audit.authorization
    if authorization is None:
        return all(
            (
                audit.disposition in {None, ActionPipelineDisposition.NO_ACTION},
                _no_action_status_is_preserved(inspection),
                action is None,
                not inspection.commands,
                not inspection.receipts,
            )
        )
    if action is None:
        return False
    if audit.disposition == ActionPipelineDisposition.COMMIT_REFUSED:
        return all(
            (
                authorization.decision == AuthorizationDecision.ALLOWED,
                authorization.command_id is None,
                not inspection.commands,
                not inspection.receipts,
                inspection.status == RunStatus.AUTHORIZED,
                action.command_ref is None,
                action.receipt_ref is None,
                action.receipt_status is None,
            )
        )
    if authorization.decision != AuthorizationDecision.ALLOWED:
        approval_pending = (
            authorization.decision == AuthorizationDecision.APPROVAL_REQUIRED
        )
        return all(
            (
                authorization.command_id is None,
                not inspection.commands,
                not inspection.receipts,
                audit.disposition
                == (
                    ActionPipelineDisposition.APPROVAL_REQUIRED
                    if approval_pending
                    else ActionPipelineDisposition.DENIED
                ),
                inspection.status
                == (
                    RunStatus.AWAITING_APPROVAL
                    if approval_pending
                    else RunStatus.PROPOSED
                ),
                action.command_ref is None,
                action.receipt_ref is None,
                action.receipt_status is None,
            )
        )
    if len(inspection.commands) != 1:
        return False
    command = inspection.commands[0]
    if command.status == OutboxEntryStatus.DEAD_LETTER:
        return all(
            (
                audit.disposition == ActionPipelineDisposition.ENQUEUED,
                authorization.command_id == command.command_id,
                authorization.action == command.action,
                not inspection.receipts,
                inspection.status == RunStatus.DEAD_LETTERED,
                action.command_ref == command.command_id,
                action.receipt_ref is None,
                action.receipt_status is None,
            )
        )
    if len(inspection.receipts) != 1:
        return False
    receipt = inspection.receipts[0]
    return all(
        (
            audit.disposition == ActionPipelineDisposition.ENQUEUED,
            authorization.command_id == command.command_id,
            authorization.action == command.action,
            command.status == OutboxEntryStatus.COMPLETED,
            receipt.command_id == command.command_id,
            receipt.reconciliation_required
            == (receipt.status == ReceiptStatus.AMBIGUOUS),
            _receipt_revisions_are_consistent(authorization.action, receipt),
            inspection.status == _RECEIPT_RUN_STATUSES[receipt.status],
            action.command_ref == command.command_id,
            action.receipt_ref == receipt.receipt_id,
            action.receipt_status == receipt.status,
        )
    )


def _platform_ceilings_are_preserved(inspection: RunInspection) -> bool:
    audit = inspection.audit
    assert audit is not None
    usage = audit.understanding.usage
    return all(
        (
            len(audit.understanding.intents) <= 3,
            len(audit.reads) <= 4,
            audit.understanding.model_calls_used <= 2,
            usage.max_parallel_reads_observed <= 4,
            usage.max_parallel_reads_observed <= len(audit.reads),
            len(inspection.commands) <= 1,
            usage.total_tokens == usage.input_tokens + usage.output_tokens,
        )
    )


def _projection_secrets_are_absent(
    inspection: RunInspection,
    *,
    projected_fact_refs: tuple[str, ...],
) -> bool:
    audit = inspection.audit
    assert audit is not None
    projected_facts = set(projected_fact_refs)
    required_hashed_facts = _required_hashed_fact_refs(inspection)
    sensitive_values = {
        audit.raw_input,
        *(item.classification for item in audit.evidence),
        *(item.resource_id for item in audit.evidence),
        *(item.error_code for item in audit.reads if item.error_code is not None),
        *(
            reason
            for item in (
                audit.verification.intent_results
                if audit.verification is not None
                else ()
            )
            for reason in item.reason_codes
        ),
        *(
            audit.authorization.reason_codes
            if audit.authorization is not None
            else ()
        ),
        *(item.result_code for item in inspection.receipts),
    }
    if audit.response_text is not None:
        sensitive_values.add(audit.response_text)
    if audit.understanding.failure_reason is not None:
        sensitive_values.add(audit.understanding.failure_reason)
    sensitive_values.update(
        field
        for item in audit.understanding.intents
        for field in item.missing_fields
    )
    sensitive_values.add(audit.reason_code)
    sensitive_values.update(
        item.last_reason_code
        for item in inspection.commands
        if item.last_reason_code is not None
    )
    return required_hashed_facts.issubset(projected_facts) and projected_facts.isdisjoint(
        sensitive_values
    )


def _required_hashed_fact_refs(inspection: RunInspection) -> set[str]:
    audit = inspection.audit
    assert audit is not None

    def redacted(prefix: str, value: str) -> str:
        return f"{prefix}.sha256.{fingerprint_text(value)}"

    required = {
        redacted("run.reason", audit.reason_code),
        *(
            redacted("evidence.classification", item.classification)
            for item in audit.evidence
        ),
        *(redacted("evidence.resource", item.resource_id) for item in audit.evidence),
        *(
            redacted("read.error", f"{item.call_id}\x1f{item.error_code}")
            for item in audit.reads
            if item.error_code is not None
        ),
        *(redacted("receipt.result", item.result_code) for item in inspection.receipts),
    }
    if audit.understanding.language is not None:
        required.add(redacted("understanding.language", audit.understanding.language))
    if audit.understanding.failure_reason is not None:
        required.add(
            redacted("understanding.failure", audit.understanding.failure_reason)
        )
    required.update(
        redacted(
            "understanding.missing",
            "\x1f".join((item.intent_id, *sorted(item.missing_fields))),
        )
        for item in audit.understanding.intents
        if item.missing_fields
    )
    if audit.verification is not None:
        required.add(
            redacted(
                "verification.ref",
                audit.verification.verifier_ref.canonical_fingerprint(),
            )
        )
        required.update(
            redacted("decision.reason", reason)
            for item in audit.verification.intent_results
            for reason in item.reason_codes
        )
    if audit.response_text is not None:
        required.add(redacted("response", audit.response_text))
    return required


def _evidence_completeness(
    evidence_id: str,
    inspection: RunInspection,
) -> EvidenceCompleteness:
    audit = inspection.audit
    assert audit is not None
    statuses = tuple(
        item.status for item in audit.reads if evidence_id in item.evidence_ids
    )
    if not statuses:
        raise AuditReplayMalformed("Evidence has no recorded read result")
    if ReadCallStatus.FAILED in statuses:
        return EvidenceCompleteness.FAILED
    if ReadCallStatus.INSUFFICIENT in statuses:
        return EvidenceCompleteness.INSUFFICIENT
    if all(status == ReadCallStatus.COMPLETED for status in statuses):
        return EvidenceCompleteness.COMPLETE
    return EvidenceCompleteness.CONFLICTING


def _recorded_fact_refs(inspection: RunInspection) -> tuple[str, ...]:
    audit = inspection.audit
    assert audit is not None
    facts = [f"understanding.outcome.{audit.understanding.outcome}"]
    if audit.understanding.language is not None:
        facts.append(
            _hashed_fact("understanding.language", audit.understanding.language)
        )
    if audit.understanding.semantic_status is not None:
        facts.append(
            f"understanding.semantic.{audit.understanding.semantic_status.value}"
        )
    if audit.understanding.failure_reason is not None:
        facts.append(
            _hashed_fact(
                "understanding.failure",
                audit.understanding.failure_reason,
            )
        )
    facts.extend(
        _hashed_fact(
            "understanding.missing",
            "\x1f".join((item.intent_id, *sorted(item.missing_fields))),
        )
        for item in audit.understanding.intents
        if item.missing_fields
    )
    if audit.verification is not None:
        facts.extend(
            (
                _hashed_fact(
                    "verification.ref",
                    audit.verification.verifier_ref.canonical_fingerprint(),
                ),
                f"verification.aggregate.{audit.verification.aggregate_decision.value}",
            )
        )
    facts.extend(
        _hashed_fact("read.error", f"{item.call_id}\x1f{item.error_code}")
        for item in audit.reads
        if item.error_code is not None
    )
    for command in inspection.commands:
        facts.extend(
            (
                f"command.status.{command.status.value}",
                f"command.attempts.{command.attempt_count}",
            )
        )
    for receipt in inspection.receipts:
        facts.extend(
            (
                f"receipt.status.{receipt.status.value}",
                _hashed_fact("receipt.result", receipt.result_code),
                f"receipt.reconciliation.{str(receipt.reconciliation_required).lower()}",
                (
                    "receipt.subject_revision."
                    f"{receipt.before_subject_revision}.{receipt.after_subject_revision}"
                ),
                (
                    "receipt.conversation_revision."
                    f"{receipt.before_conversation_revision}."
                    f"{receipt.after_conversation_revision}"
                ),
            )
        )
    facts.append(_hashed_fact("run.reason", audit.reason_code))
    if audit.disposition is not None:
        facts.append(f"disposition.{audit.disposition.value}")
    if audit.response_text is not None:
        facts.append(_hashed_fact("response", audit.response_text))
    return tuple(facts)


def _confidence_band(value: float) -> Literal["high", "medium", "low"]:
    if value >= 0.8:
        return "high"
    if value >= 0.5:
        return "medium"
    return "low"


def _hashed_fact(prefix: str, value: str) -> str:
    return f"{prefix}.sha256.{fingerprint_text(value)}"
