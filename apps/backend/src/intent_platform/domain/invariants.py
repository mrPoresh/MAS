from __future__ import annotations

from datetime import datetime, timedelta
from typing import cast

from .base import fingerprint_artifact_refs, fingerprint_text
from .context import RunContext
from .decisions import (
    ActionProposal,
    ApprovalRecord,
    ApproverPrincipal,
    AuthorizationRecord,
    VerificationResult,
    aggregate_verification_decision,
    arguments_match_fence,
)
from .enums import (
    ActionName,
    ApprovalStatus,
    AuthorizationDecision,
    EvidenceRevisionScope,
    IntentId,
    ReceiptStatus,
    RiskLevel,
    RunStatus,
    VerificationDecision,
)
from .evidence import EvidenceItem
from .execution import ActionCommand, ExecutionReceipt
from .inference import UnderstandingResult
from .policies import RISK_RANK
from .retrieval import ReadPlan
from .run import RunCheckpoint, RunUsage
from .state_machine import assert_run_transition


class InvariantViolation(ValueError):
    pass


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise InvariantViolation(message)


def _required[ValueT](value: ValueT | None, message: str) -> ValueT:
    if value is None:
        raise InvariantViolation(message)
    return value


def expected_idempotency_key(
    context: RunContext,
    proposal: ActionProposal,
) -> str:
    """Derive one retry key for one tenant-scoped logical proposal."""

    payload = "\x1f".join(
        (
            context.tenant_id,
            proposal.action.value,
            proposal.action_ref.canonical_fingerprint(),
            expected_idempotency_scope(context, proposal.action),
            proposal.arguments_fingerprint,
        )
    )
    return fingerprint_text(payload)


def expected_idempotency_scope(
    context: RunContext,
    action: ActionName,
) -> str:
    """Return the one logical action scope allowed for a turn."""

    return fingerprint_text(
        "\x1f".join((context.tenant_id, context.turn_id, action.value))
    )


def assert_artifact_scope(context: RunContext, *artifacts: object) -> None:
    for artifact in artifacts:
        meta = getattr(artifact, "meta", None)
        meta = _required(meta, "artifact is missing metadata")
        _require(meta.tenant_id == context.tenant_id, "cross-tenant artifact reference")
        _require(meta.run_id == context.run_id, "cross-run artifact reference")


def assert_understanding_budget(context: RunContext, result: UnderstandingResult) -> None:
    _require(
        context.model_input_mode is not None
        and context.model_input_fingerprint is not None,
        "understanding requires a bound model input",
    )
    _require(
        getattr(result.meta, "schema_version", None) == "2.0",
        "understanding schema does not carry model input binding",
    )
    assert_artifact_scope(context, result, *result.intents, *result.context_requests)
    _require(
        result.turn_fingerprint == context.turn_fingerprint,
        "understanding uses another turn snapshot",
    )
    _require(
        result.model_profile_ref == context.dependency_lock.model_profile,
        "understanding uses an unpinned model profile",
    )
    _require(
        result.prompt_ref == context.dependency_lock.prompt_bundle,
        "understanding uses an unpinned prompt",
    )
    _require(
        getattr(result, "model_input_fingerprint", None)
        == context.model_input_fingerprint,
        "understanding uses another model input",
    )
    _require(len(result.intents) <= context.limits.max_intents, "intent budget exceeded")
    _require(
        result.model_calls_used <= context.limits.max_model_calls,
        "model-call budget exceeded",
    )


def assert_read_plan_budget(context: RunContext, plan: ReadPlan) -> None:
    assert_artifact_scope(context, plan, *plan.calls)
    _require(len(plan.calls) <= context.limits.max_read_tool_calls, "read-call budget exceeded")
    _require(
        plan.max_parallelism <= context.limits.max_parallel_read_tools,
        "parallel-read budget exceeded",
    )
    for call in plan.calls:
        _require(
            call.tool_ref in context.dependency_lock.tools,
            "read plan uses an unpinned tool",
        )


def assert_evidence_scope(
    context: RunContext,
    evidence: EvidenceItem,
    now: datetime,
) -> None:
    assert_artifact_scope(context, evidence, *evidence.facts)
    _require(evidence.subject_id == context.subject_id, "Evidence belongs to another subject")
    _require(
        evidence.source_ref in context.dependency_lock.tools,
        "Evidence comes from an unpinned source",
    )
    _require(evidence.fresh_until is not None, "Evidence requires a finite freshness window")
    _require(evidence.fresh_until >= now, "Evidence is expired")
    _require(evidence.observed_at <= now, "Evidence observation time is in the future")
    maximum_ttl = {
        EvidenceRevisionScope.SUBJECT: timedelta(seconds=30),
        EvidenceRevisionScope.CONVERSATION: timedelta(seconds=30),
        EvidenceRevisionScope.PAYOUT: timedelta(seconds=30),
        EvidenceRevisionScope.DOCUMENT: timedelta(seconds=60),
        EvidenceRevisionScope.CATALOG: timedelta(minutes=5),
    }[evidence.revision_scope]
    _require(
        evidence.fresh_until <= evidence.observed_at + maximum_ttl,
        "Evidence freshness window exceeds its revision-scope ceiling",
    )
    if evidence.revision_scope == EvidenceRevisionScope.SUBJECT:
        _require(
            evidence.resource_id == context.subject_id,
            "subject Evidence resource mismatch",
        )
        _require(
            evidence.source_revision == context.subject_revision,
            "subject Evidence revision is stale",
        )
    if evidence.revision_scope == EvidenceRevisionScope.CONVERSATION:
        _require(
            evidence.resource_id == context.conversation_id,
            "conversation Evidence resource mismatch",
        )
        _require(
            evidence.source_revision == context.conversation_revision,
            "conversation Evidence revision is stale",
        )


def assert_proposal_supported(
    context: RunContext,
    verification: VerificationResult,
    proposal: ActionProposal,
    evidence_items: tuple[EvidenceItem, ...],
    now: datetime,
) -> None:
    assert_artifact_scope(
        context,
        verification,
        proposal,
        *verification.intent_results,
        *evidence_items,
    )
    for evidence in evidence_items:
        assert_evidence_scope(context, evidence, now)
    _require(
        proposal.verification_ref == verification.to_ref(),
        "proposal uses another verification",
    )
    _require(
        verification.aggregate_decision == VerificationDecision.APPROVED,
        "aggregate verification does not allow an action",
    )
    _require(
        verification.aggregate_decision
        == aggregate_verification_decision(
            tuple(result.decision for result in verification.intent_results)
        ),
        "aggregate verification decision is inconsistent",
    )
    _require(
        verification.verifier_ref in context.dependency_lock.verifiers,
        "verification uses an unpinned verifier",
    )
    verification_evidence_refs = tuple(
        evidence_ref
        for result in verification.intent_results
        for evidence_ref in result.evidence_refs
    )
    _require(
        verification.evidence_bundle_fingerprint
        == fingerprint_artifact_refs(verification_evidence_refs),
        "verification Evidence bundle fingerprint mismatch",
    )
    actual_evidence_refs = tuple(item.to_ref() for item in evidence_items)
    _require(
        len(actual_evidence_refs) == len(verification_evidence_refs)
        and all(ref in actual_evidence_refs for ref in verification_evidence_refs)
        and all(ref in verification_evidence_refs for ref in actual_evidence_refs),
        "supplied Evidence does not exactly match verification Evidence",
    )
    for result in verification.intent_results:
        for evidence_ref in result.evidence_refs:
            matching_items = [
                item for item in evidence_items if item.to_ref() == evidence_ref
            ]
            _require(
                len(matching_items) == 1,
                "verification Evidence is not supplied exactly once",
            )
            _require(
                matching_items[0].intent_id == result.intent_id,
                "verification Evidence belongs to another intent",
            )
    for policy_ref in verification.policy_refs:
        _require(
            policy_ref in context.dependency_lock.policies,
            "verification uses an unpinned policy",
        )
    _require(
        proposal.action_ref in context.dependency_lock.actions,
        "proposal uses an unpinned action",
    )
    _require(
        proposal.idempotency_scope
        == expected_idempotency_scope(context, proposal.action),
        "proposal idempotency scope is not derived from its tenant, turn, and action",
    )
    _require(
        arguments_match_fence(
            proposal.action,
            proposal.arguments,
            proposal.revision_fence,
        ),
        "proposal arguments do not match revision-fenced scope",
    )
    _require(
        proposal.revision_fence.tenant_id == context.tenant_id,
        "proposal fence tenant mismatch",
    )
    _require(
        proposal.revision_fence.conversation_id == context.conversation_id,
        "proposal fence conversation mismatch",
    )
    _require(
        proposal.revision_fence.subject_id == context.subject_id,
        "proposal fence subject mismatch",
    )
    _require(
        proposal.revision_fence.expected_conversation_revision
        == context.conversation_revision,
        "proposal conversation revision mismatch",
    )
    _require(
        proposal.revision_fence.expected_subject_revision == context.subject_revision,
        "proposal subject revision mismatch",
    )
    matching = [
        result
        for result in verification.intent_results
        if result.intent_id == proposal.intent_id
    ]
    _require(len(matching) == 1, "proposal intent is not present exactly once")
    intent_result = matching[0]
    _require(
        intent_result.action_allowed
        and intent_result.decision == VerificationDecision.APPROVED,
        "proposal intent does not allow an action",
    )
    action_intents = {
        ActionName.REQUEST_BONUS: frozenset({IntentId.BONUS_REQUEST}),
        ActionName.MARK_OPERATOR_REQUIRED: frozenset(
            {IntentId.TECHNICAL_ISSUE, IntentId.HUMAN_OPERATOR}
        ),
        ActionName.STORE_REPLY: frozenset(IntentId),
    }
    _require(
        proposal.intent_id in action_intents[proposal.action],
        "intent is not allowed to propose this action",
    )
    _require(bool(proposal.evidence_refs), "proposal requires Evidence")
    _require(
        len(proposal.evidence_refs) == len(intent_result.evidence_refs)
        and all(ref in intent_result.evidence_refs for ref in proposal.evidence_refs)
        and all(ref in proposal.evidence_refs for ref in intent_result.evidence_refs),
        "proposal Evidence does not exactly match its verified intent",
    )
    for evidence_ref in proposal.evidence_refs:
        _require(
            evidence_ref.artifact_kind == "evidence_item",
            "proposal contains a non-Evidence reference",
        )
        _require(
            evidence_ref in intent_result.evidence_refs,
            "proposal Evidence was not used by matching verification",
        )
        _require(
            evidence_ref in actual_evidence_refs,
            "proposal Evidence was not supplied for validation",
        )
        evidence = next(
            item for item in evidence_items if item.to_ref() == evidence_ref
        )
        _require(
            evidence.intent_id == proposal.intent_id,
            "proposal Evidence belongs to another intent",
        )


def assert_authorization_allows(
    context: RunContext,
    proposal: ActionProposal,
    authorization: AuthorizationRecord,
    now: datetime,
    approval: ApprovalRecord | None = None,
    approver_principal: ApproverPrincipal | None = None,
) -> None:
    artifacts: tuple[object, ...] = (
        (proposal, authorization)
        if approval is None
        else (proposal, authorization, approval)
    )
    assert_artifact_scope(context, *artifacts)
    _require(
        authorization.proposal_ref == proposal.to_ref(),
        "authorization uses another proposal",
    )
    _require(
        authorization.proposal_fingerprint == proposal.canonical_fingerprint(),
        "authorization proposal fingerprint mismatch",
    )
    _require(
        authorization.decision == AuthorizationDecision.ALLOWED,
        "authorization does not allow",
    )
    _require(proposal.risk_level != RiskLevel.PROHIBITED, "prohibited action cannot be allowed")
    _require(
        RISK_RANK[authorization.risk_level] >= RISK_RANK[proposal.risk_level],
        "authorization downgraded proposal risk",
    )
    for policy_ref in authorization.policy_refs:
        _require(
            policy_ref in context.dependency_lock.policies,
            "authorization uses an unpinned policy",
        )
    _require(
        authorization.checked_scope.tenant_id == context.tenant_id,
        "authorization tenant mismatch",
    )
    _require(
        authorization.checked_subject_id == context.subject_id,
        "authorization subject mismatch",
    )
    _require(
        authorization.checked_revision_fence == proposal.revision_fence,
        "authorization fence mismatch",
    )
    _require(authorization.valid_until >= now, "authorization expired")
    if authorization.risk_level == RiskLevel.HIGH:
        approval = _required(
            approval,
            "high-risk authorization requires human approval",
        )
        _require(
            approval.authorization_ref == authorization.to_ref(),
            "approval uses another authorization",
        )
        _require(approval.status == ApprovalStatus.APPROVED, "approval is not approved")
        _require(
            approval.decided_at is not None and approval.decided_at <= now,
            "approval decision time is in the future",
        )
        _require(approval.expires_at >= now, "approval expired")
        approver_principal = _required(
            approver_principal,
            "high-risk approval requires an authenticated approver principal",
        )
        _require(
            approver_principal.tenant_id == context.tenant_id,
            "approver principal tenant mismatch",
        )
        _require(
            approver_principal.authenticator_ref
            in context.dependency_lock.authenticators,
            "approver principal uses an unpinned authenticator",
        )
        _require(
            approver_principal.authenticated_at <= now,
            "approver principal authentication time is in the future",
        )
        _require(
            approval.approver_id == approver_principal.principal_id,
            "approval does not match the authenticated principal",
        )
        approval_role = cast(str, approval.approver_role)
        _require(
            approval_role in approver_principal.roles,
            "approval role is not held by the authenticated principal",
        )
        _require(
            approval_role in context.dependency_lock.approval_roles,
            "approval role is not allowed by the pinned dependency lock",
        )


def assert_command_chain(
    context: RunContext,
    verification: VerificationResult,
    proposal: ActionProposal,
    authorization: AuthorizationRecord,
    command: ActionCommand,
    evidence_items: tuple[EvidenceItem, ...],
    now: datetime,
    approval: ApprovalRecord | None = None,
    approver_principal: ApproverPrincipal | None = None,
) -> None:
    assert_proposal_supported(context, verification, proposal, evidence_items, now)
    assert_authorization_allows(
        context,
        proposal,
        authorization,
        now,
        approval,
        approver_principal,
    )
    assert_artifact_scope(context, command)
    _require(command.proposal_ref == proposal.to_ref(), "command uses another proposal")
    _require(
        command.authorization_ref == authorization.to_ref(),
        "command uses another authorization",
    )
    _require(command.action == proposal.action, "command changed the proposed action")
    _require(command.action_ref == proposal.action_ref, "command changed the action version")
    _require(command.arguments == proposal.arguments, "command changed proposed arguments")
    _require(
        command.revision_fence == proposal.revision_fence,
        "command changed revision fence",
    )
    matching_bindings = [
        binding
        for binding in context.dependency_lock.action_bindings
        if binding.binding_ref == command.action_binding_ref
    ]
    _require(len(matching_bindings) == 1, "command uses an unpinned action binding")
    binding = matching_bindings[0]
    _require(binding.action == command.action, "action binding is for another action")
    _require(
        binding.action_ref == command.action_ref,
        "action binding is for another action version",
    )
    _require(
        command.dependency_fingerprint
        == context.dependency_lock.canonical_fingerprint(),
        "command dependency fingerprint does not match the run lock",
    )
    _require(
        command.idempotency_key == expected_idempotency_key(context, proposal),
        "command idempotency key is not the deterministic proposal key",
    )
    _require(command.deadline_at >= now, "command deadline expired")
    _require(
        command.deadline_at <= context.deadline_at,
        "command deadline exceeds the run deadline",
    )


def _assert_execution_fence(
    command: ActionCommand,
    authorization: AuthorizationRecord,
    *,
    current_conversation_revision: int,
    current_subject_revision: int,
    current_emergency_deny_epoch: int,
) -> None:
    fence = command.revision_fence
    _require(
        current_conversation_revision == fence.expected_conversation_revision,
        "conversation revision is stale",
    )
    _require(
        current_subject_revision == fence.expected_subject_revision,
        "subject revision is stale",
    )
    _require(
        current_emergency_deny_epoch == authorization.emergency_deny_epoch,
        "emergency deny epoch changed",
    )


def assert_execution_ready(
    context: RunContext,
    verification: VerificationResult,
    proposal: ActionProposal,
    authorization: AuthorizationRecord,
    command: ActionCommand,
    evidence_items: tuple[EvidenceItem, ...],
    now: datetime,
    *,
    current_conversation_revision: int,
    current_subject_revision: int,
    current_emergency_deny_epoch: int,
    approval: ApprovalRecord | None = None,
    approver_principal: ApproverPrincipal | None = None,
) -> None:
    assert_command_chain(
        context,
        verification,
        proposal,
        authorization,
        command,
        evidence_items,
        now,
        approval,
        approver_principal,
    )
    _assert_execution_fence(
        command,
        authorization,
        current_conversation_revision=current_conversation_revision,
        current_subject_revision=current_subject_revision,
        current_emergency_deny_epoch=current_emergency_deny_epoch,
    )


def assert_receipt_chain(
    context: RunContext,
    command: ActionCommand,
    receipt: ExecutionReceipt,
) -> None:
    assert_artifact_scope(context, command, receipt)
    _require(receipt.command_ref == command.to_ref(), "receipt uses another command")
    _require(
        receipt.idempotency_key == command.idempotency_key,
        "receipt idempotency key mismatch",
    )
    _require(
        receipt.action_binding_ref == command.action_binding_ref,
        "receipt action binding mismatch",
    )
    matching_bindings = [
        binding
        for binding in context.dependency_lock.action_bindings
        if binding.binding_ref == command.action_binding_ref
    ]
    _require(len(matching_bindings) == 1, "receipt uses an unpinned action binding")
    _require(
        receipt.executor_ref == matching_bindings[0].executor_ref,
        "receipt executor does not match the pinned action binding",
    )
    _require(
        receipt.before_subject_revision
        == command.revision_fence.expected_subject_revision,
        "receipt starts from an unexpected subject revision",
    )
    if command.action == ActionName.STORE_REPLY:
        _require(
            receipt.before_conversation_revision
            >= command.revision_fence.expected_conversation_revision,
            "reply receipt precedes its minimum conversation revision",
        )
    else:
        _require(
            receipt.before_conversation_revision
            == command.revision_fence.expected_conversation_revision,
            "receipt starts from an unexpected conversation revision",
        )
    if receipt.status == ReceiptStatus.COMPLETED:
        expected_subject_delta = (
            1 if command.action == ActionName.REQUEST_BONUS else 0
        )
        expected_conversation_delta = (
            0 if command.action == ActionName.REQUEST_BONUS else 1
        )
        _require(
            receipt.after_subject_revision
            == receipt.before_subject_revision + expected_subject_delta,
            "completed receipt has invalid action-specific revision semantics",
        )
        _require(
            receipt.after_conversation_revision
            == receipt.before_conversation_revision + expected_conversation_delta,
            "completed receipt has invalid conversation revision semantics",
        )
    if receipt.status == ReceiptStatus.REJECTED_STALE:
        _require(
            receipt.after_subject_revision == receipt.before_subject_revision,
            "stale rejection cannot mutate subject revision",
        )
        _require(
            receipt.after_conversation_revision
            == receipt.before_conversation_revision,
            "stale rejection cannot mutate conversation revision",
        )
    if receipt.status in {
        ReceiptStatus.FAILED,
        ReceiptStatus.CANCELLED,
        ReceiptStatus.REJECTED_STALE,
    }:
        _require(
            receipt.after_subject_revision == receipt.before_subject_revision
            and receipt.after_conversation_revision
            == receipt.before_conversation_revision,
            "known no-effect receipt cannot attest a mutation",
        )
        _require(
            not receipt.reconciliation_required,
            "known no-effect receipt cannot require reconciliation",
        )
    if receipt.status == ReceiptStatus.AMBIGUOUS:
        _require(
            receipt.reconciliation_required,
            "ambiguous receipt requires reconciliation",
        )


def assert_success_response_allowed(
    context: RunContext,
    verification: VerificationResult,
    proposal: ActionProposal,
    authorization: AuthorizationRecord,
    command: ActionCommand,
    evidence_items: tuple[EvidenceItem, ...],
    receipt: ExecutionReceipt,
    now: datetime,
    *,
    current_conversation_revision: int,
    current_subject_revision: int,
    current_emergency_deny_epoch: int,
    approval: ApprovalRecord | None = None,
    approver_principal: ApproverPrincipal | None = None,
) -> None:
    assert_execution_ready(
        context,
        verification,
        proposal,
        authorization,
        command,
        evidence_items,
        now,
        current_conversation_revision=current_conversation_revision,
        current_subject_revision=current_subject_revision,
        current_emergency_deny_epoch=current_emergency_deny_epoch,
        approval=approval,
        approver_principal=approver_principal,
    )
    assert_receipt_chain(context, command, receipt)
    _require(
        receipt.status == ReceiptStatus.COMPLETED,
        "success requires a completed receipt",
    )


def assert_run_usage(context: RunContext, usage: RunUsage) -> None:
    _require(usage.model_calls <= context.limits.max_model_calls, "model-call budget exceeded")
    _require(
        usage.read_tool_calls <= context.limits.max_read_tool_calls,
        "read-call budget exceeded",
    )
    _require(
        usage.max_parallel_reads_observed <= context.limits.max_parallel_read_tools,
        "parallel-read budget exceeded",
    )
    _require(
        usage.state_changing_actions <= context.limits.max_state_changing_actions,
        "state-changing action budget exceeded",
    )
    _require(usage.input_messages <= context.limits.max_messages, "message budget exceeded")
    _require(
        usage.input_characters <= context.limits.max_characters,
        "character budget exceeded",
    )


def reserve_run_usage(
    context: RunContext,
    current: RunUsage,
    *,
    model_calls: int = 0,
    read_tool_calls: int = 0,
    state_changing_actions: int = 0,
    parallel_reads_observed: int = 0,
) -> RunUsage:
    _require(
        min(
            model_calls,
            read_tool_calls,
            state_changing_actions,
            parallel_reads_observed,
        )
        >= 0,
        "usage reservation cannot be negative",
    )
    updated = current.model_copy(
        update={
            "model_calls": current.model_calls + model_calls,
            "read_tool_calls": current.read_tool_calls + read_tool_calls,
            "state_changing_actions": (
                current.state_changing_actions + state_changing_actions
            ),
            "max_parallel_reads_observed": max(
                current.max_parallel_reads_observed,
                parallel_reads_observed,
            ),
        }
    )
    assert_run_usage(context, updated)
    return updated


def assert_checkpoint_transition(
    context: RunContext,
    previous: RunCheckpoint,
    target: RunCheckpoint,
    *,
    understanding: UnderstandingResult | None = None,
    read_plan: ReadPlan | None = None,
    verification: VerificationResult | None = None,
    proposal: ActionProposal | None = None,
    authorization: AuthorizationRecord | None = None,
    approval: ApprovalRecord | None = None,
    approver_principal: ApproverPrincipal | None = None,
    evidence_items: tuple[EvidenceItem, ...] = (),
    now: datetime | None = None,
    command: ActionCommand | None = None,
    receipt: ExecutionReceipt | None = None,
) -> None:
    assert_artifact_scope(context, previous, target)
    _require(
        target.run_revision == previous.run_revision + 1,
        "checkpoint revision must increment exactly once",
    )
    assert_run_transition(previous.status, target.status)
    reference_fields = (
        "understanding_ref",
        "read_plan_ref",
        "verification_ref",
        "proposal_ref",
        "authorization_ref",
        "approval_ref",
        "command_ref",
    )
    for field_name in reference_fields:
        previous_ref = getattr(previous, field_name)
        target_ref = getattr(target, field_name)
        if previous_ref is not None:
            _require(
                target_ref == previous_ref,
                f"checkpoint cannot drop or replace {field_name}",
            )
    for evidence_ref in previous.evidence_refs:
        _require(
            evidence_ref in target.evidence_refs,
            "checkpoint cannot drop previously recorded Evidence",
        )
    _require(
        target.receipt_refs[: len(previous.receipt_refs)] == previous.receipt_refs,
        "checkpoint receipt history must remain an append-only ordered prefix",
    )
    artifact_inputs = {
        "verification_ref": verification,
        "proposal_ref": proposal,
        "authorization_ref": authorization,
        "approval_ref": approval,
    }
    for field_name, artifact in artifact_inputs.items():
        previous_ref = getattr(previous, field_name)
        target_ref = getattr(target, field_name)
        if target_ref != previous_ref:
            present_artifact = _required(
                artifact,
                f"new {field_name} requires its artifact",
            )
            assert_artifact_scope(context, present_artifact)
            _require(
                target_ref == present_artifact.to_ref(),
                f"checkpoint {field_name} does not match its artifact",
            )

    if target.understanding_ref != previous.understanding_ref:
        understanding = _required(
            understanding,
            "new understanding ref requires its artifact",
        )
        assert_understanding_budget(context, understanding)
        _require(
            target.understanding_ref == understanding.to_ref(),
            "checkpoint understanding ref mismatch",
        )
        _require(
            target.usage.model_calls
            == previous.usage.model_calls + understanding.model_calls_used,
            "checkpoint model-call usage does not match understanding artifact",
        )
    else:
        _require(
            target.usage.model_calls == previous.usage.model_calls,
            "checkpoint model-call usage changed without an understanding artifact",
        )
    if target.read_plan_ref != previous.read_plan_ref:
        read_plan = _required(read_plan, "new read-plan ref requires its artifact")
        assert_read_plan_budget(context, read_plan)
        _require(
            target.read_plan_ref == read_plan.to_ref(),
            "checkpoint read-plan ref mismatch",
        )
        _require(
            target.usage.read_tool_calls
            == previous.usage.read_tool_calls + len(read_plan.calls),
            "checkpoint read-call usage does not match new read plan",
        )
        _require(
            target.usage.max_parallel_reads_observed
            == max(
                previous.usage.max_parallel_reads_observed,
                read_plan.max_parallelism,
            ),
            "checkpoint parallel-read usage does not match new read plan",
        )
    else:
        _require(
            target.usage.read_tool_calls == previous.usage.read_tool_calls,
            "checkpoint read-call usage changed without a read plan",
        )
        _require(
            target.usage.max_parallel_reads_observed
            == previous.usage.max_parallel_reads_observed,
            "checkpoint parallel-read usage changed without a read plan",
        )
    if target.command_ref != previous.command_ref:
        command = _required(command, "new command ref requires its artifact")
        assert_artifact_scope(context, command)
        _require(target.command_ref == command.to_ref(), "checkpoint command ref mismatch")
        _require(
            target.usage.state_changing_actions
            == previous.usage.state_changing_actions + 1,
            "checkpoint action usage does not match new command",
        )
    else:
        _require(
            target.usage.state_changing_actions
            == previous.usage.state_changing_actions,
            "checkpoint action usage changed without a command",
        )

    proposal_statuses = {
        RunStatus.PROPOSED,
        RunStatus.AWAITING_APPROVAL,
        RunStatus.AUTHORIZED,
        RunStatus.COMMAND_READY,
        RunStatus.EXECUTING,
    }
    if target.status in proposal_statuses:
        now = _required(now, "semantic checkpoint transition requires current time")
        verification = _required(
            verification,
            "checkpoint status requires VerificationResult",
        )
        proposal = _required(proposal, "checkpoint status requires ActionProposal")
        _require(
            target.verification_ref == verification.to_ref(),
            "checkpoint verification ref does not match semantic input",
        )
        _require(
            target.proposal_ref == proposal.to_ref(),
            "checkpoint proposal ref does not match semantic input",
        )
        assert_proposal_supported(
            context,
            verification,
            proposal,
            evidence_items,
            now,
        )
    if target.status == RunStatus.AWAITING_APPROVAL:
        authorization = _required(
            authorization,
            "awaiting-approval checkpoint requires AuthorizationRecord",
        )
        _require(
            target.authorization_ref == authorization.to_ref(),
            "awaiting-approval checkpoint authorization ref mismatch",
        )
        _require(
            authorization.decision == AuthorizationDecision.APPROVAL_REQUIRED,
            "awaiting-approval checkpoint requires approval-required authorization",
        )
    authorized_statuses = {
        RunStatus.AUTHORIZED,
        RunStatus.COMMAND_READY,
        RunStatus.EXECUTING,
    }
    if target.status in authorized_statuses:
        now = _required(now, "authorized checkpoint transition requires current time")
        proposal = _required(proposal, "authorized checkpoint requires ActionProposal")
        authorization = _required(
            authorization,
            "authorized checkpoint requires AuthorizationRecord",
        )
        _require(
            target.authorization_ref == authorization.to_ref(),
            "checkpoint authorization ref does not match semantic input",
        )
        assert_authorization_allows(
            context,
            proposal,
            authorization,
            now,
            approval,
            approver_principal,
        )
    if target.status in {RunStatus.COMMAND_READY, RunStatus.EXECUTING}:
        command = _required(command, "command checkpoint requires ActionCommand")
        _require(
            verification is not None
            and proposal is not None
            and authorization is not None
            and now is not None,
            "command checkpoint requires the full validated artifact chain",
        )
        verification = cast(VerificationResult, verification)
        proposal = cast(ActionProposal, proposal)
        authorization = cast(AuthorizationRecord, authorization)
        now = cast(datetime, now)
        _require(
            target.command_ref == command.to_ref(),
            "checkpoint command ref does not match semantic input",
        )
        assert_command_chain(
            context,
            verification,
            proposal,
            authorization,
            command,
            evidence_items,
            now,
            approval,
            approver_principal,
        )
    new_receipt_refs = target.receipt_refs[len(previous.receipt_refs) :]
    if new_receipt_refs:
        receipt = _required(receipt, "new receipt ref requires its artifact")
        command = _required(command, "new receipt ref requires its command artifact")
        _require(
            len(new_receipt_refs) == 1,
            "checkpoint transition can append only one receipt",
        )
        _require(
            target.command_ref == command.to_ref(),
            "checkpoint receipt command does not match the recorded command",
        )
        assert_receipt_chain(context, command, receipt)
        _require(
            new_receipt_refs[0] == receipt.to_ref(),
            "checkpoint receipt ref mismatch",
        )
    if (
        previous.status in {RunStatus.EXECUTING, RunStatus.RECONCILING}
        and target.status == RunStatus.COMPLETED
    ):
        receipt = _required(receipt, "executing action requires a receipt artifact")
        command = _required(command, "executing action requires its command artifact")
        _require(
            target.command_ref == command.to_ref(),
            "completed checkpoint command does not match the recorded command",
        )
        _require(
            receipt.to_ref() in target.receipt_refs,
            "completed checkpoint receipt does not match the recorded receipt",
        )
        assert_receipt_chain(context, command, receipt)
        _require(
            receipt.status == ReceiptStatus.COMPLETED,
            "executing action can complete only with a completed receipt",
        )
    previous_usage = previous.usage
    target_usage = target.usage
    _require(
        target_usage.model_calls >= previous_usage.model_calls
        and target_usage.read_tool_calls >= previous_usage.read_tool_calls
        and target_usage.state_changing_actions
        >= previous_usage.state_changing_actions
        and target_usage.max_parallel_reads_observed
        >= previous_usage.max_parallel_reads_observed
        and target_usage.input_messages >= previous_usage.input_messages
        and target_usage.input_characters >= previous_usage.input_characters,
        "cumulative run usage cannot move backwards",
    )
    assert_run_usage(context, target_usage)
