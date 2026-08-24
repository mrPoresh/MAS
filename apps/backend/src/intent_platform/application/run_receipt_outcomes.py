from __future__ import annotations

from intent_platform.domain.assembly import ActionCommitBoundary, ActiveRunFence
from intent_platform.domain.base import fingerprint_text
from intent_platform.domain.enums import ActionName, ReceiptStatus, RunStatus
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.domain.state_machine import (
    TERMINAL_STATUSES,
    assert_run_transition,
)


class RunReceiptOutcomeError(ValueError):
    """A receipt or command cannot safely advance its committed run fence."""


_RECEIPT_TARGETS: dict[ReceiptStatus, RunStatus] = {
    ReceiptStatus.COMPLETED: RunStatus.COMPLETED,
    ReceiptStatus.AMBIGUOUS: RunStatus.RECONCILING,
    ReceiptStatus.FAILED: RunStatus.FAILED,
    ReceiptStatus.REJECTED_STALE: RunStatus.FAILED,
    ReceiptStatus.CANCELLED: RunStatus.CANCELLED,
}


def mark_run_executing(
    fence: ActiveRunFence,
    command: ActionCommand,
) -> ActiveRunFence:
    """Claim a command-ready run once; reclaiming the same execution is a no-op."""

    _require_non_terminal(fence)
    if fence.status not in {RunStatus.COMMAND_READY, RunStatus.EXECUTING}:
        raise RunReceiptOutcomeError("only a command-ready run can begin execution")
    _validate_committed_command(fence, command)
    if fence.status == RunStatus.EXECUTING:
        return fence
    return _advance(fence, RunStatus.EXECUTING)


def settle_run_from_receipt(
    fence: ActiveRunFence,
    command: ActionCommand,
    receipt: ExecutionReceipt,
) -> ActiveRunFence:
    """Map one executor receipt to exactly one durable run-fence transition."""

    _require_non_terminal(fence)
    if fence.status != RunStatus.EXECUTING:
        raise RunReceiptOutcomeError("only an executing run can settle from a receipt")
    _validate_committed_command(fence, command)
    _validate_receipt(command, receipt, fence=fence)
    target = _RECEIPT_TARGETS.get(receipt.status)
    if target is None:
        raise RunReceiptOutcomeError("receipt status has no run settlement mapping")
    return _advance(fence, target)


def dead_letter_run(
    fence: ActiveRunFence,
    command: ActionCommand,
) -> ActiveRunFence:
    """Retire one committed command without pretending it produced a receipt."""

    _require_non_terminal(fence)
    if fence.status not in {
        RunStatus.COMMAND_READY,
        RunStatus.EXECUTING,
        RunStatus.RECONCILING,
    }:
        raise RunReceiptOutcomeError("only a committed action run can be dead-lettered")
    _validate_committed_command(fence, command)
    return _advance(fence, RunStatus.DEAD_LETTERED)


def _validate_committed_command(
    fence: ActiveRunFence,
    command: ActionCommand,
) -> ActionCommitBoundary:
    _revalidate_fence(fence)
    _revalidate_command(command)
    commit = fence.action_commit
    if commit is None:
        raise RunReceiptOutcomeError("run fence has no action commit boundary")
    if command.command_id != command.meta.artifact_id:
        raise RunReceiptOutcomeError("command id differs from its artifact id")
    if (
        command.meta.tenant_id != fence.tenant_id
        or command.meta.run_id != fence.run_id
    ):
        raise RunReceiptOutcomeError("command crossed the committed tenant or run scope")
    revision_fence = command.revision_fence
    if (
        revision_fence.tenant_id != fence.tenant_id
        or revision_fence.conversation_id != fence.conversation_id
        or revision_fence.expected_conversation_revision
        != fence.conversation_revision
        or fence.turn_high_watermark != fence.conversation_revision
    ):
        raise RunReceiptOutcomeError("command crossed the committed conversation revision")
    if (
        commit.tenant_id != fence.tenant_id
        or commit.conversation_id != fence.conversation_id
        or commit.turn_id != fence.turn_id
        or commit.run_id != fence.run_id
        or commit.command_id != command.command_id
        or commit.conversation_revision != fence.conversation_revision
        or commit.turn_high_watermark != fence.turn_high_watermark
    ):
        raise RunReceiptOutcomeError("action commit does not name the exact command fence")
    expected_commit_id = "action-commit-" + fingerprint_text(
        "\x1f".join((fence.tenant_id, fence.run_id, command.command_id))
    )
    if commit.action_commit_id != expected_commit_id:
        raise RunReceiptOutcomeError("action commit id is not deterministic")
    expected_revision_gap = {
        RunStatus.COMMAND_READY: 0,
        RunStatus.EXECUTING: 1,
        RunStatus.RECONCILING: 2,
    }.get(fence.status)
    if (
        expected_revision_gap is None
        or fence.run_revision != commit.run_revision + expected_revision_gap
    ):
        raise RunReceiptOutcomeError("run revision does not match its committed phase")
    if commit.committed_at < command.meta.created_at:
        raise RunReceiptOutcomeError("action commit cannot precede its command")
    if commit.committed_at > command.deadline_at:
        raise RunReceiptOutcomeError("action commit cannot exceed the command deadline")
    return commit


def _validate_receipt(
    command: ActionCommand,
    receipt: ExecutionReceipt,
    *,
    fence: ActiveRunFence,
) -> None:
    _revalidate_receipt(receipt)
    commit = fence.action_commit
    if commit is None:
        raise RunReceiptOutcomeError("receipt settlement requires an action commit")
    if receipt.receipt_id != receipt.meta.artifact_id:
        raise RunReceiptOutcomeError("receipt id differs from its artifact id")
    if (
        receipt.meta.tenant_id != fence.tenant_id
        or receipt.meta.run_id != fence.run_id
    ):
        raise RunReceiptOutcomeError("receipt crossed the committed tenant or run scope")
    if receipt.command_ref != command.to_ref():
        raise RunReceiptOutcomeError("receipt attests another command")
    if receipt.idempotency_key != command.idempotency_key:
        raise RunReceiptOutcomeError("receipt idempotency key differs from the command")
    if receipt.action_binding_ref != command.action_binding_ref:
        raise RunReceiptOutcomeError("receipt action binding differs from the command")
    if receipt.meta.created_at < commit.committed_at:
        raise RunReceiptOutcomeError("receipt cannot precede the action commit")
    if receipt.meta.created_at > command.deadline_at:
        raise RunReceiptOutcomeError("receipt cannot settle after the command deadline")

    revision_fence = command.revision_fence
    if receipt.before_subject_revision != revision_fence.expected_subject_revision:
        raise RunReceiptOutcomeError("receipt starts from another subject revision")
    if command.action == ActionName.STORE_REPLY:
        if (
            receipt.before_conversation_revision
            < revision_fence.expected_conversation_revision
        ):
            raise RunReceiptOutcomeError("reply receipt precedes its conversation fence")
    elif (
        receipt.before_conversation_revision
        != revision_fence.expected_conversation_revision
    ):
        raise RunReceiptOutcomeError("receipt starts from another conversation revision")

    if receipt.status == ReceiptStatus.COMPLETED:
        expected_subject_delta = (
            1 if command.action == ActionName.REQUEST_BONUS else 0
        )
        expected_conversation_delta = (
            0 if command.action == ActionName.REQUEST_BONUS else 1
        )
        if (
            receipt.after_subject_revision
            != receipt.before_subject_revision + expected_subject_delta
            or receipt.after_conversation_revision
            != receipt.before_conversation_revision + expected_conversation_delta
        ):
            raise RunReceiptOutcomeError(
                "completed receipt has invalid action-specific revisions"
            )
    elif receipt.status in {
        ReceiptStatus.FAILED,
        ReceiptStatus.REJECTED_STALE,
        ReceiptStatus.CANCELLED,
    } and (
        receipt.after_subject_revision != receipt.before_subject_revision
        or receipt.after_conversation_revision
        != receipt.before_conversation_revision
    ):
        raise RunReceiptOutcomeError("known no-effect receipt cannot attest a mutation")
    if receipt.status == ReceiptStatus.AMBIGUOUS:
        if not receipt.reconciliation_required:
            raise RunReceiptOutcomeError("ambiguous receipt requires reconciliation")
    elif receipt.reconciliation_required:
        raise RunReceiptOutcomeError("known receipt outcome cannot require reconciliation")


def _advance(fence: ActiveRunFence, target: RunStatus) -> ActiveRunFence:
    assert_run_transition(fence.status, target)
    payload = fence.model_dump(mode="python")
    payload.update(
        {
            "run_revision": fence.run_revision + 1,
            "status": target,
        }
    )
    return ActiveRunFence.model_validate(payload, strict=True)


def _require_non_terminal(fence: ActiveRunFence) -> None:
    _revalidate_fence(fence)
    if fence.status in TERMINAL_STATUSES:
        raise RunReceiptOutcomeError("terminal run receipt replay belongs to persistence")


def _revalidate_fence(fence: ActiveRunFence) -> None:
    if not isinstance(fence, ActiveRunFence):
        raise TypeError("fence must be an ActiveRunFence")
    try:
        ActiveRunFence.model_validate(fence.model_dump(mode="python"), strict=True)
    except ValueError as exc:
        raise RunReceiptOutcomeError("run fence is not a strict valid contract") from exc


def _revalidate_command(command: ActionCommand) -> None:
    if not isinstance(command, ActionCommand):
        raise TypeError("command must be an ActionCommand")
    try:
        ActionCommand.model_validate(command.model_dump(mode="python"), strict=True)
    except ValueError as exc:
        raise RunReceiptOutcomeError("command is not a strict valid contract") from exc


def _revalidate_receipt(receipt: ExecutionReceipt) -> None:
    if not isinstance(receipt, ExecutionReceipt):
        raise TypeError("receipt must be an ExecutionReceipt")
    try:
        ExecutionReceipt.model_validate(receipt.model_dump(mode="python"), strict=True)
    except ValueError as exc:
        raise RunReceiptOutcomeError("receipt is not a strict valid contract") from exc
