from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Protocol

from pydantic import model_validator

from intent_platform.application.action_commit import (
    ActionCommitDecision,
    ActionCommitDisposition,
    ActionCommitGate,
    CommandChain,
)
from intent_platform.application.action_proposer import ActionProposer, ProposalDisposition
from intent_platform.application.outbox import OutboxEntryStatus
from intent_platform.application.policy_engine import DenyByDefaultPolicyEngine
from intent_platform.domain.assembly import ActiveRunFence
from intent_platform.domain.base import (
    ArtifactMeta,
    ContractModel,
    OpaqueId,
    ReasonCode,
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
from intent_platform.domain.enums import AuthorizationDecision
from intent_platform.domain.evidence import EvidenceItem
from intent_platform.domain.execution import ActionCommand
from intent_platform.domain.invariants import expected_idempotency_key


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


class OutboxEnqueuePort(Protocol):
    def enqueue(
        self,
        command: ActionCommand,
        *,
        run_id: str,
        available_at: datetime,
        created_at: datetime,
    ) -> object: ...


class ActionPipeline:
    """Drive one run from a verified read-only outcome to a durable command.

    Nothing here consults the model. The proposal is derived from Evidence, the
    risk and the grant come from the pinned policy, the commit boundary re-reads
    live state, and only then does a command become durable. Every step that
    stops short of enqueueing produces a recorded reason rather than a silent
    no-op, so the run inspector can show exactly where the action stopped.
    """

    def __init__(
        self,
        *,
        proposer: ActionProposer,
        engine: DenyByDefaultPolicyEngine,
        gate: ActionCommitGate,
        outbox: OutboxEnqueuePort,
    ) -> None:
        self._proposer = proposer
        self._engine = engine
        self._gate = gate
        self._outbox = outbox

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

        proposed = self._proposer.propose(
            context,
            verification,
            evidence_items,
            now=now,
        )
        if proposed.disposition == ProposalDisposition.NO_ACTION:
            return ActionPipelineOutcome(
                disposition=ActionPipelineDisposition.NO_ACTION,
                reason_code=proposed.reason_code,
                tenant_id=context.tenant_id,
                run_id=context.run_id,
            )
        assert proposed.proposal is not None and proposed.verification is not None
        proposal = proposed.proposal

        authorization = self._engine.authorize(
            context,
            proposal,
            now=now,
            approval=approval,
            approver_principal=approver_principal,
        )
        if authorization.decision != AuthorizationDecision.ALLOWED:
            return ActionPipelineOutcome(
                disposition=(
                    ActionPipelineDisposition.APPROVAL_REQUIRED
                    if authorization.decision == AuthorizationDecision.APPROVAL_REQUIRED
                    else ActionPipelineDisposition.DENIED
                ),
                reason_code=authorization.reason_codes[0],
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                proposal=proposal,
                authorization=authorization,
            )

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
            evidence=evidence_items,
            approval=approval,
            approver_principal=approver_principal,
        )
        commit = self._gate.commit(context, chain, active_run=active_run, now=now)
        if commit.disposition != ActionCommitDisposition.COMMITTED:
            return ActionPipelineOutcome(
                disposition=ActionPipelineDisposition.COMMIT_REFUSED,
                reason_code=commit.reason_code,
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                proposal=proposal,
                authorization=authorization,
                commit=commit,
            )

        entry = self._outbox.enqueue(
            command,
            run_id=context.run_id,
            available_at=now,
            created_at=now,
        )
        status = getattr(entry, "status", None)
        if status is not None and status not in {
            OutboxEntryStatus.PENDING,
            OutboxEntryStatus.LEASED,
            OutboxEntryStatus.COMPLETED,
            OutboxEntryStatus.DEAD_LETTER,
        }:
            raise ActionPipelineError("outbox returned an unknown dispatch status")
        return ActionPipelineOutcome(
            disposition=ActionPipelineDisposition.ENQUEUED,
            reason_code=commit.reason_code,
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            proposal=proposal,
            authorization=authorization,
            commit=commit,
            command=command,
        )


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
