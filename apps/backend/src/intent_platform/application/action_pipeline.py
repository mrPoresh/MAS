from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import model_validator

from intent_platform.application.action_commit import (
    ActionCommitDecision,
    ActionCommitDisposition,
    ActionCommitGate,
    CommandChain,
)
from intent_platform.application.action_proposer import (
    ActionProposer,
    ProposalDisposition,
    evidence_refs_of,
)
from intent_platform.application.policy_engine import DenyByDefaultPolicyEngine
from intent_platform.domain.assembly import ActiveRunFence
from intent_platform.domain.base import (
    ArtifactMeta,
    ContractModel,
    OpaqueId,
    ReasonCode,
    VersionedRef,
    fingerprint_text,
)
from intent_platform.domain.context import RunContext
from intent_platform.domain.decisions import (
    ActionProposal,
    ApprovalRecord,
    ApproverPrincipal,
    AuthorizationRecord,
    VerificationResult,
)
from intent_platform.domain.enums import AuthorizationDecision, RunStatus
from intent_platform.domain.evidence import EvidenceItem
from intent_platform.domain.execution import ActionCommand
from intent_platform.domain.invariants import expected_idempotency_key
from intent_platform.domain.state_machine import InvalidRunTransition, assert_run_transition
from intent_platform.observability import current_trace, get_flow_recorder, new_trace


class ActionPipelineError(RuntimeError):
    """The pipeline was given inputs it cannot safely reason about."""


class ActionPipelineDisposition(StrEnum):
    NO_ACTION = "no_action"
    DENIED = "denied"
    APPROVAL_REQUIRED = "approval_required"
    COMMIT_REFUSED = "commit_refused"
    ENQUEUED = "enqueued"


class ActionPipelineOutcome(ContractModel):
    """Everything one run produced on the action path, in audit order."""

    disposition: ActionPipelineDisposition
    reason_code: ReasonCode
    tenant_id: OpaqueId
    run_id: OpaqueId
    run_fence: ActiveRunFence
    proposal: ActionProposal | None = None
    authorization: AuthorizationRecord | None = None
    commit: ActionCommitDecision | None = None
    command: ActionCommand | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> ActionPipelineOutcome:
        if self.disposition == ActionPipelineDisposition.NO_ACTION:
            if self.proposal is not None or self.authorization is not None:
                raise ValueError("a no-action run cannot carry a proposal or authorization")
            return self
        if self.proposal is None:
            raise ValueError("every action disposition requires its proposal")
        if self.authorization is None:
            raise ValueError("every action disposition requires its authorization")
        if self.disposition == ActionPipelineDisposition.ENQUEUED:
            if self.command is None or self.commit is None:
                raise ValueError("an enqueued action requires its commit boundary and command")
            if self.commit.disposition != ActionCommitDisposition.COMMITTED:
                raise ValueError("an enqueued action requires a committed boundary")
            return self
        if self.command is not None:
            raise ValueError("only an enqueued action may carry a command")
        if (self.disposition == ActionPipelineDisposition.COMMIT_REFUSED) != (
            self.commit is not None
        ):
            raise ValueError("exactly a refused commit carries a commit decision")
        return self


class ActionPipeline:
    """Prepare one verified run for an atomic run-and-command commit.

    Nothing here consults the model. The proposal is derived from Evidence, the
    risk and the grant come from the pinned policy, the commit boundary re-reads
    live state, and only then is a command prepared. Persistence deliberately
    belongs to the run repository: the run, its command, clarification state,
    and sealed-turn stamp must share one transaction so no executable orphan
    command can survive a failed run commit. Every step that stops short of a
    prepared command produces a recorded reason rather than a silent no-op.
    """

    def __init__(
        self,
        *,
        proposer: ActionProposer,
        engine: DenyByDefaultPolicyEngine,
        gate: ActionCommitGate,
    ) -> None:
        self._proposer = proposer
        self._engine = engine
        self._gate = gate

    def run(
        self,
        context: RunContext,
        verification: VerificationResult,
        evidence_items: tuple[EvidenceItem, ...],
        *,
        active_run: ActiveRunFence,
        now: datetime,
        approval: ApprovalRecord | None = None,
        approver_principal: ApproverPrincipal | None = None,
    ) -> ActionPipelineOutcome:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ActionPipelineError("action pipeline clock must be timezone-aware")
        if verification.meta.run_id != context.run_id:
            raise ActionPipelineError("read-only verification belongs to another run")
        if active_run.status != RunStatus.VERIFIED:
            raise ActionPipelineError("action pipeline requires a verified run")

        recorder = get_flow_recorder()
        trace = current_trace() or new_trace()
        common = {
            "tenant_id": context.tenant_id,
            "conversation_id": context.conversation_id,
            "turn_id": context.turn_id,
            "run_id": context.run_id,
            "verification_ref": verification.meta.artifact_id,
            "verdict_refs": tuple(
                item.meta.artifact_id for item in verification.intent_results
            ),
            "evidence_refs": tuple(item.meta.artifact_id for item in evidence_items),
            "policy_refs": tuple(_telemetry_ref(item) for item in verification.policy_refs),
            "verification_decision": verification.aggregate_decision.value,
            "dependency_fingerprint": context.dependency_lock.canonical_fingerprint(),
        }
        proposed = (
            recorder.observe(
                event="action.propose",
                stage="propose",
                operation=lambda: self._proposer.propose(
                    context,
                    verification,
                    evidence_items,
                    now=now,
                ),
                trace=trace,
                fields=common,
            )
            if recorder is not None
            else self._proposer.propose(
                context,
                verification,
                evidence_items,
                now=now,
            )
        )
        if proposed.disposition == ProposalDisposition.NO_ACTION:
            if recorder is not None:
                recorder.emit_metadata(
                    event="action.propose.outcome",
                    stage="propose",
                    status="no_action",
                    trace=trace,
                    fields=common,
                )
            return ActionPipelineOutcome(
                disposition=ActionPipelineDisposition.NO_ACTION,
                reason_code=proposed.reason_code,
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                run_fence=active_run,
            )
        assert proposed.proposal is not None and proposed.verification is not None
        proposal = proposed.proposal
        acting_evidence_refs = evidence_refs_of(proposed.verification)
        supporting_evidence = tuple(
            item for item in evidence_items if item.to_ref() in acting_evidence_refs
        )
        proposed_fence = _advance(active_run, RunStatus.PROPOSED)

        authorization = (
            recorder.observe(
                event="action.authorize",
                stage="authorize",
                operation=lambda: self._engine.authorize(
                    context,
                    proposal,
                    now=now,
                    approval=approval,
                    approver_principal=approver_principal,
                ),
                trace=trace,
                fields={**common, "proposal_id": proposal.proposal_id},
            )
            if recorder is not None
            else self._engine.authorize(
                context,
                proposal,
                now=now,
                approval=approval,
                approver_principal=approver_principal,
            )
        )
        if recorder is not None:
            recorder.emit_metadata(
                event="action.authorize.outcome",
                stage="authorize",
                status=authorization.decision.value,
                trace=trace,
                fields={
                    **common,
                    "proposal_id": proposal.proposal_id,
                    "authorization_id": authorization.authorization_id,
                    "authorization_decision": authorization.decision.value,
                    "action_name": proposal.action.value,
                    "policy_refs": tuple(
                        _telemetry_ref(item) for item in authorization.policy_refs
                    ),
                },
            )
        if authorization.decision != AuthorizationDecision.ALLOWED:
            approval_required = (
                authorization.decision == AuthorizationDecision.APPROVAL_REQUIRED
            )
            return ActionPipelineOutcome(
                disposition=(
                    ActionPipelineDisposition.APPROVAL_REQUIRED
                    if approval_required
                    else ActionPipelineDisposition.DENIED
                ),
                reason_code=authorization.reason_codes[0],
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                # A denied run leaves the active fence entirely, so only the
                # waiting case advances; DENIED is terminal and carries no commit.
                run_fence=(
                    _advance(proposed_fence, RunStatus.AWAITING_APPROVAL)
                    if approval_required
                    else proposed_fence
                ),
                proposal=proposal,
                authorization=authorization,
            )
        authorized_fence = _advance(proposed_fence, RunStatus.AUTHORIZED)

        command = _build_command(
            context,
            proposal,
            authorization,
            now=now,
        )
        chain = CommandChain(
            verification=proposed.verification,
            proposal=proposal,
            authorization=authorization,
            command=command,
            evidence=supporting_evidence,
            approval=approval,
            approver_principal=approver_principal,
        )
        commit = (
            recorder.observe(
                event="action.enqueue",
                stage="enqueue",
                operation=lambda: self._gate.commit(
                    context,
                    chain,
                    active_run=authorized_fence,
                    now=now,
                ),
                trace=trace,
                fields={
                    **common,
                    "proposal_id": proposal.proposal_id,
                    "authorization_id": authorization.authorization_id,
                    "command_id": command.command_id,
                    "action_name": command.action.value,
                },
            )
            if recorder is not None
            else self._gate.commit(context, chain, active_run=authorized_fence, now=now)
        )
        if commit.disposition != ActionCommitDisposition.COMMITTED:
            return ActionPipelineOutcome(
                disposition=ActionPipelineDisposition.COMMIT_REFUSED,
                reason_code=commit.reason_code,
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                run_fence=authorized_fence,
                proposal=proposal,
                authorization=authorization,
                commit=commit,
            )
        assert commit.committed_fence is not None

        if recorder is not None:
            recorder.emit_metadata(
                event="action.enqueue.outcome",
                stage="enqueue",
                status="enqueued",
                trace=trace,
                fields={
                    **common,
                    "proposal_id": proposal.proposal_id,
                    "authorization_id": authorization.authorization_id,
                    "command_id": command.command_id,
                    "authorization_decision": authorization.decision.value,
                    "action_name": command.action.value,
                },
            )

        return ActionPipelineOutcome(
            disposition=ActionPipelineDisposition.ENQUEUED,
            reason_code=commit.reason_code,
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            run_fence=commit.committed_fence,
            proposal=proposal,
            authorization=authorization,
            commit=commit,
            command=command,
        )


def _advance(fence: ActiveRunFence, target: RunStatus) -> ActiveRunFence:
    """Walk the run status machine rather than assuming the caller pre-set it."""

    try:
        assert_run_transition(fence.status, target)
    except InvalidRunTransition as exc:
        raise ActionPipelineError(str(exc)) from exc
    return fence.model_copy(
        update={"status": target, "run_revision": fence.run_revision + 1}
    )


def _telemetry_ref(ref: VersionedRef) -> str:
    # The fingerprint pins the exact version without copying potentially
    # free-form definition/version text into an operational log.
    return f"{ref.kind}.{ref.fingerprint}"


def _build_command(
    context: RunContext,
    proposal: ActionProposal,
    authorization: AuthorizationRecord,
    *,
    now: datetime,
) -> ActionCommand:
    binding = next(
        (
            item
            for item in context.dependency_lock.action_bindings
            if item.action == proposal.action and item.action_ref == proposal.action_ref
        ),
        None,
    )
    if binding is None:
        raise ActionPipelineError("authorized action has no pinned executor binding")
    command_id = "command-" + fingerprint_text(
        "\x1f".join((context.tenant_id, context.run_id, proposal.proposal_id))
    )
    return ActionCommand(
        meta=ArtifactMeta(
            artifact_id=command_id,
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            created_at=now,
        ),
        command_id=command_id,
        action=proposal.action,
        action_ref=proposal.action_ref,
        arguments=proposal.arguments,
        proposal_ref=proposal.to_ref(),
        authorization_ref=authorization.to_ref(),
        action_binding_ref=binding.binding_ref,
        revision_fence=proposal.revision_fence,
        idempotency_key=expected_idempotency_key(context, proposal),
        deadline_at=min(authorization.valid_until, context.deadline_at),
        dependency_fingerprint=context.dependency_lock.canonical_fingerprint(),
    )
