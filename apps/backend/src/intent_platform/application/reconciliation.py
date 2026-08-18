from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Protocol

from pydantic import Field, model_validator

from intent_platform.domain.base import ContractModel, OpaqueId, ReasonCode, UtcDateTime
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt


class ReconciliationError(RuntimeError):
    """Reconciliation was asked to resolve something it cannot safely resolve."""


class ObservedEffect(ContractModel):
    """Authoritative post-hoc read of whether the commanded effect actually exists."""

    tenant_id: OpaqueId
    subject_revision: Annotated[int, Field(ge=0)]
    conversation_revision: Annotated[int, Field(ge=1)]
    effect_present: bool
    observed_at: UtcDateTime


class EffectProbePort(Protocol):
    def observe_effect(self, command: ActionCommand, *, now: datetime) -> ObservedEffect: ...


class ReconciliationOutcome(StrEnum):
    MUTATION_CONFIRMED = "mutation_confirmed"
    MUTATION_ABSENT = "mutation_absent"
    STILL_AMBIGUOUS = "still_ambiguous"


class ReconciliationDecision(ContractModel):
    """Reconciliation reports what it found; it never re-runs the action."""

    outcome: ReconciliationOutcome
    reason_code: ReasonCode
    tenant_id: OpaqueId
    command_id: OpaqueId
    receipt_id: OpaqueId
    observed_subject_revision: Annotated[int, Field(ge=0)]
    observed_conversation_revision: Annotated[int, Field(ge=1)]
    success_reply_allowed: bool = False

    @model_validator(mode="after")
    def validate_decision(self) -> ReconciliationDecision:
        if self.success_reply_allowed and self.outcome != ReconciliationOutcome.MUTATION_CONFIRMED:
            raise ValueError("only a confirmed mutation may release a success reply")
        return self


class ActionReconciler:
    """Resolve an ambiguous receipt by reading state, never by acting again.

    An ambiguous receipt means the mutation may or may not have landed. Retrying
    would risk a duplicate, so the only safe move is an authoritative read: the
    effect either exists at exactly the revision the command would have produced,
    or it does not exist at the revision the command started from. Anything else
    stays ambiguous and escalates to a human.
    """

    def __init__(self, *, probe: EffectProbePort) -> None:
        self._probe = probe

    def reconcile(
        self,
        command: ActionCommand,
        receipt: ExecutionReceipt,
        *,
        now: datetime,
    ) -> ReconciliationDecision:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ReconciliationError("reconciliation clock must be timezone-aware")
        if receipt.command_ref != command.to_ref():
            raise ReconciliationError("receipt attests another command")
        if receipt.status != ReceiptStatus.AMBIGUOUS:
            raise ReconciliationError("only an ambiguous receipt needs reconciliation")

        observed = self._probe.observe_effect(command, now=now)
        if observed.tenant_id != command.meta.tenant_id:
            raise ReconciliationError("effect probe crossed the command tenant")

        fence = command.revision_fence
        moved_subject = observed.subject_revision == fence.expected_subject_revision + 1
        intact_subject = observed.subject_revision == fence.expected_subject_revision
        moved_conversation = (
            observed.conversation_revision == fence.expected_conversation_revision + 1
        )
        intact_conversation = (
            observed.conversation_revision == fence.expected_conversation_revision
        )
        moved = moved_subject or moved_conversation
        intact = intact_subject and intact_conversation

        def decide(
            outcome: ReconciliationOutcome,
            reason_code: ReasonCode,
            *,
            success_reply_allowed: bool = False,
        ) -> ReconciliationDecision:
            return ReconciliationDecision(
                outcome=outcome,
                reason_code=reason_code,
                tenant_id=command.meta.tenant_id,
                command_id=command.command_id,
                receipt_id=receipt.receipt_id,
                observed_subject_revision=observed.subject_revision,
                observed_conversation_revision=observed.conversation_revision,
                success_reply_allowed=success_reply_allowed,
            )

        if observed.effect_present and moved:
            return decide(
                ReconciliationOutcome.MUTATION_CONFIRMED,
                "effect_present_at_expected_revision",
                success_reply_allowed=True,
            )
        if not observed.effect_present and intact:
            return decide(
                ReconciliationOutcome.MUTATION_ABSENT,
                "effect_absent_at_unchanged_revision",
            )
        if observed.effect_present:
            # The effect exists but the revision does not match this command, so
            # another writer may own it. Claiming success here could credit this
            # run for someone else's mutation.
            return decide(
                ReconciliationOutcome.STILL_AMBIGUOUS,
                "effect_present_at_unexpected_revision",
            )
        return decide(
            ReconciliationOutcome.STILL_AMBIGUOUS,
            "effect_absent_at_moved_revision",
        )
