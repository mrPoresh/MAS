from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Protocol

from pydantic import Field, model_validator

from intent_platform.domain.assembly import ActionCommitBoundary, ActiveRunFence
from intent_platform.domain.base import (
    ContractModel,
    OpaqueId,
    ReasonCode,
    UtcDateTime,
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
from intent_platform.domain.enums import RunStatus
from intent_platform.domain.evidence import EvidenceItem
from intent_platform.domain.execution import ActionCommand
from intent_platform.domain.invariants import InvariantViolation, assert_execution_ready
from intent_platform.domain.state_machine import InvalidRunTransition, assert_run_transition


class ActionCommitError(RuntimeError):
    """The commit boundary was called with contradictory inputs, so nothing was decided."""


class ActivationState(ContractModel):
    """Live server-read state at the logical commit boundary, never model output."""

    tenant_id: OpaqueId
    conversation_id: OpaqueId
    subject_id: OpaqueId
    conversation_revision: Annotated[int, Field(ge=1)]
    subject_revision: Annotated[int, Field(ge=0)]
    emergency_deny_epoch: Annotated[int, Field(ge=0)]
    scenario_active: bool
    subject_active: bool
    observed_at: UtcDateTime


class ActivationPort(Protocol):
    def read_activation(self, context: RunContext) -> ActivationState: ...


class CommandChain(ContractModel):
    """One run's complete Proposal -> Authorization -> Command chain."""

    verification: VerificationResult
    proposal: ActionProposal
    authorization: AuthorizationRecord
    command: ActionCommand
    evidence: tuple[EvidenceItem, ...] = ()
    approval: ApprovalRecord | None = None
    approver_principal: ApproverPrincipal | None = None


class ActionCommitDisposition(StrEnum):
    COMMITTED = "committed"
    REFUSED = "refused"


COMMIT_BEARING_STATUSES = frozenset(
    {RunStatus.COMMAND_READY, RunStatus.EXECUTING, RunStatus.RECONCILING}
)


class ActionCommitDecision(ContractModel):
    """A refused decision carries no boundary, so nothing downstream can mutate."""

    disposition: ActionCommitDisposition
    reason_code: ReasonCode
    tenant_id: OpaqueId
    conversation_id: OpaqueId
    turn_id: OpaqueId
    run_id: OpaqueId
    commit: ActionCommitBoundary | None = None
    committed_fence: ActiveRunFence | None = None

    @model_validator(mode="after")
    def validate_decision(self) -> ActionCommitDecision:
        if self.disposition == ActionCommitDisposition.REFUSED:
            if self.commit is not None or self.committed_fence is not None:
                raise ValueError("a refused commit cannot produce an action commit boundary")
            return self
        if self.commit is None or self.committed_fence is None:
            raise ValueError("a committed decision requires its boundary and run fence")
        if self.committed_fence.action_commit != self.commit:
            raise ValueError("committed run fence does not carry its own boundary")
        if self.committed_fence.status not in COMMIT_BEARING_STATUSES:
            raise ValueError("a committed run must be command-ready or already executing")
        if (
            self.commit.tenant_id != self.tenant_id
            or self.commit.conversation_id != self.conversation_id
            or self.commit.turn_id != self.turn_id
            or self.commit.run_id != self.run_id
        ):
            raise ValueError("action commit boundary is outside its own decision scope")
        return self


class ActionCommitGate:
    """The logical commit boundary: the last point a stale run can still be stopped.

    Everything before this gate is reversible inference. The gate re-reads the
    live conversation revision, subject revision, activation, and emergency deny
    epoch, and only then does it mint an ActionCommitBoundary. A run that fails
    any check gets no boundary at all, so it can never reach an executor.
    """

    def __init__(self, *, activation: ActivationPort) -> None:
        self._activation = activation

    def commit(
        self,
        context: RunContext,
        chain: CommandChain,
        *,
        active_run: ActiveRunFence,
        now: datetime,
    ) -> ActionCommitDecision:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ActionCommitError("commit boundary clock must be timezone-aware")
        self._assert_run_scope(context, chain, active_run)

        def refuse(reason_code: ReasonCode) -> ActionCommitDecision:
            return ActionCommitDecision(
                disposition=ActionCommitDisposition.REFUSED,
                reason_code=reason_code,
                tenant_id=context.tenant_id,
                conversation_id=context.conversation_id,
                turn_id=context.turn_id,
                run_id=context.run_id,
            )

        existing = active_run.action_commit
        if existing is not None:
            # At-least-once delivery may replay the same command; replaying the
            # boundary is safe, committing a different one is not.
            if existing.command_id != chain.command.command_id:
                return refuse("run_already_committed_another_action")
            return ActionCommitDecision(
                disposition=ActionCommitDisposition.COMMITTED,
                reason_code="action_commit_replayed",
                tenant_id=context.tenant_id,
                conversation_id=context.conversation_id,
                turn_id=context.turn_id,
                run_id=context.run_id,
                commit=existing,
                committed_fence=(
                    active_run
                    if active_run.status in COMMIT_BEARING_STATUSES
                    else active_run.model_copy(
                        update={"status": RunStatus.COMMAND_READY}
                    )
                ),
            )

        try:
            assert_run_transition(active_run.status, RunStatus.COMMAND_READY)
        except InvalidRunTransition:
            return refuse("run_is_not_authorized_to_commit")

        activation = self._activation.read_activation(context)
        self._assert_activation_scope(context, activation)

        if not activation.scenario_active:
            return refuse("scenario_is_no_longer_active")
        if not activation.subject_active:
            return refuse("subject_is_no_longer_active")
        if activation.conversation_revision != active_run.turn_high_watermark:
            return refuse("conversation_moved_past_the_turn")

        fence = chain.command.revision_fence
        if activation.conversation_revision != fence.expected_conversation_revision:
            return refuse("conversation_revision_is_stale")
        if activation.subject_revision != fence.expected_subject_revision:
            return refuse("subject_revision_is_stale")
        if activation.emergency_deny_epoch != chain.authorization.emergency_deny_epoch:
            return refuse("emergency_deny_epoch_changed")

        try:
            assert_execution_ready(
                context,
                chain.verification,
                chain.proposal,
                chain.authorization,
                chain.command,
                chain.evidence,
                now,
                current_conversation_revision=activation.conversation_revision,
                current_subject_revision=activation.subject_revision,
                current_emergency_deny_epoch=activation.emergency_deny_epoch,
                approval=chain.approval,
                approver_principal=chain.approver_principal,
            )
        except InvariantViolation:
            return refuse("execution_chain_is_invalid")

        run_revision = active_run.run_revision + 1
        boundary = ActionCommitBoundary(
            tenant_id=context.tenant_id,
            conversation_id=context.conversation_id,
            turn_id=context.turn_id,
            run_id=context.run_id,
            action_commit_id="action-commit-"
            + fingerprint_text(
                "\x1f".join(
                    (context.tenant_id, context.run_id, chain.command.command_id)
                )
            ),
            command_id=chain.command.command_id,
            run_revision=run_revision,
            conversation_revision=activation.conversation_revision,
            turn_high_watermark=active_run.turn_high_watermark,
            committed_at=now,
        )
        return ActionCommitDecision(
            disposition=ActionCommitDisposition.COMMITTED,
            reason_code="commit_fence_intact",
            tenant_id=context.tenant_id,
            conversation_id=context.conversation_id,
            turn_id=context.turn_id,
            run_id=context.run_id,
            commit=boundary,
            committed_fence=active_run.model_copy(
                update={
                    "run_revision": run_revision,
                    "status": RunStatus.COMMAND_READY,
                    "action_commit": boundary,
                }
            ),
        )

    def _assert_run_scope(
        self,
        context: RunContext,
        chain: CommandChain,
        active_run: ActiveRunFence,
    ) -> None:
        if (
            active_run.tenant_id != context.tenant_id
            or active_run.conversation_id != context.conversation_id
            or active_run.turn_id != context.turn_id
            or active_run.run_id != context.run_id
        ):
            raise ActionCommitError("active run fence is outside its own run context")
        if active_run.conversation_revision != context.conversation_revision:
            raise ActionCommitError("active run fence and run context pin different revisions")
        if (
            chain.command.meta.tenant_id != context.tenant_id
            or chain.command.meta.run_id != context.run_id
        ):
            raise ActionCommitError("command is outside its own run context")

    def _assert_activation_scope(
        self,
        context: RunContext,
        activation: ActivationState,
    ) -> None:
        if (
            activation.tenant_id != context.tenant_id
            or activation.conversation_id != context.conversation_id
            or activation.subject_id != context.subject_id
        ):
            raise ActionCommitError("activation state crossed the run scope")
