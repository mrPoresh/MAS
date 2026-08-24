from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from intent_platform.application.run_receipt_outcomes import (
    RunReceiptOutcomeError,
    dead_letter_run,
    mark_run_executing,
    settle_run_from_receipt,
)
from intent_platform.domain.assembly import ActionCommitBoundary, ActiveRunFence
from intent_platform.domain.base import (
    ArtifactMeta,
    ArtifactRef,
    VersionedRef,
    fingerprint_text,
)
from intent_platform.domain.decisions import RequestBonusArgs, RevisionFence
from intent_platform.domain.enums import ActionName, ReceiptStatus, RunStatus
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt

NOW = datetime(2026, 8, 24, 12, 0, tzinfo=UTC)
TENANT = "tenant-a"
RUN_ID = "run-1"
TURN_ID = "turn-1"
CONVERSATION = "conversation-1"
SUBJECT = "subject-1"


def _ref(kind: str, definition_id: str) -> VersionedRef:
    return VersionedRef(
        kind=kind,
        definition_id=definition_id,
        version="1.0.0",
        fingerprint=fingerprint_text(f"{kind}:{definition_id}:v1"),
    )


ACTION_REF = _ref("action", "request-bonus")
BINDING_REF = _ref("action-binding", "request-bonus")
EXECUTOR_REF = _ref("executor", "request-bonus")


def _artifact_ref(artifact_id: str, artifact_kind: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=artifact_id,
        artifact_kind=artifact_kind,
        tenant_id=TENANT,
        run_id=RUN_ID,
        fingerprint=fingerprint_text(f"{artifact_kind}:{artifact_id}"),
    )


def _command() -> ActionCommand:
    return ActionCommand(
        meta=ArtifactMeta(
            artifact_id="command-1",
            tenant_id=TENANT,
            run_id=RUN_ID,
            created_at=NOW,
        ),
        command_id="command-1",
        action=ActionName.REQUEST_BONUS,
        action_ref=ACTION_REF,
        arguments=RequestBonusArgs(tenant_id=TENANT, subject_id=SUBJECT),
        proposal_ref=_artifact_ref("proposal-1", "action_proposal"),
        authorization_ref=_artifact_ref("authorization-1", "authorization_record"),
        action_binding_ref=BINDING_REF,
        revision_fence=RevisionFence(
            tenant_id=TENANT,
            conversation_id=CONVERSATION,
            expected_conversation_revision=4,
            subject_id=SUBJECT,
            expected_subject_revision=7,
        ),
        idempotency_key=fingerprint_text("command-idempotency"),
        deadline_at=NOW + timedelta(seconds=10),
        dependency_fingerprint=fingerprint_text("dependency-lock"),
    )


def _command_ready(command: ActionCommand | None = None) -> ActiveRunFence:
    active_command = command or _command()
    commit = ActionCommitBoundary(
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        turn_id=TURN_ID,
        run_id=RUN_ID,
        action_commit_id="action-commit-"
        + fingerprint_text("\x1f".join((TENANT, RUN_ID, active_command.command_id))),
        command_id=active_command.command_id,
        run_revision=4,
        conversation_revision=4,
        turn_high_watermark=4,
        committed_at=NOW + timedelta(seconds=1),
    )
    return ActiveRunFence(
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        turn_id=TURN_ID,
        run_id=RUN_ID,
        run_revision=4,
        conversation_revision=4,
        turn_high_watermark=4,
        status=RunStatus.COMMAND_READY,
        action_commit=commit,
    )


def _receipt(
    command: ActionCommand,
    status: ReceiptStatus,
) -> ExecutionReceipt:
    completed = status == ReceiptStatus.COMPLETED
    receipt_id = f"receipt-{status.value}"
    return ExecutionReceipt(
        meta=ArtifactMeta(
            artifact_id=receipt_id,
            tenant_id=TENANT,
            run_id=RUN_ID,
            created_at=NOW + timedelta(seconds=2),
        ),
        receipt_id=receipt_id,
        command_ref=command.to_ref(),
        executor_ref=EXECUTOR_REF,
        action_binding_ref=BINDING_REF,
        idempotency_key=command.idempotency_key,
        status=status,
        before_subject_revision=7,
        after_subject_revision=8 if completed else 7,
        before_conversation_revision=4,
        after_conversation_revision=4,
        result_code=f"executor_{status.value}",
        reconciliation_required=status == ReceiptStatus.AMBIGUOUS,
    )


class MarkRunExecutingTests(unittest.TestCase):
    def test_command_ready_advances_once_and_reclaim_is_the_exact_same_fence(self) -> None:
        command = _command()
        ready = _command_ready(command)

        executing = mark_run_executing(ready, command)
        reclaimed = mark_run_executing(executing, command)

        self.assertEqual(RunStatus.EXECUTING, executing.status)
        self.assertEqual(ready.run_revision + 1, executing.run_revision)
        self.assertEqual(ready.action_commit, executing.action_commit)
        self.assertIs(executing, reclaimed)

    def test_requires_the_exact_committed_command_and_phase(self) -> None:
        command = _command()
        ready = _command_ready(command)
        other_meta = command.meta.model_copy(update={"artifact_id": "command-2"})
        other = command.model_copy(
            update={"meta": other_meta, "command_id": "command-2"}
        )

        with self.assertRaises(RunReceiptOutcomeError):
            mark_run_executing(ready, other)
        with self.assertRaises(RunReceiptOutcomeError):
            mark_run_executing(
                ready.model_copy(update={"status": RunStatus.AUTHORIZED}),
                command,
            )


class SettleRunFromReceiptTests(unittest.TestCase):
    def test_every_receipt_status_has_one_explicit_run_outcome(self) -> None:
        command = _command()
        executing = mark_run_executing(_command_ready(command), command)
        expected = {
            ReceiptStatus.COMPLETED: RunStatus.COMPLETED,
            ReceiptStatus.AMBIGUOUS: RunStatus.RECONCILING,
            ReceiptStatus.FAILED: RunStatus.FAILED,
            ReceiptStatus.REJECTED_STALE: RunStatus.FAILED,
            ReceiptStatus.CANCELLED: RunStatus.CANCELLED,
        }

        for receipt_status, run_status in expected.items():
            with self.subTest(receipt_status=receipt_status):
                settled = settle_run_from_receipt(
                    executing,
                    command,
                    _receipt(command, receipt_status),
                )
                self.assertEqual(run_status, settled.status)
                self.assertEqual(executing.run_revision + 1, settled.run_revision)
                self.assertEqual(executing.action_commit, settled.action_commit)

    def test_terminal_receipt_replay_is_rejected_for_persistence_to_resolve(self) -> None:
        command = _command()
        receipt = _receipt(command, ReceiptStatus.COMPLETED)
        executing = mark_run_executing(_command_ready(command), command)
        completed = settle_run_from_receipt(executing, command, receipt)

        with self.assertRaises(RunReceiptOutcomeError):
            settle_run_from_receipt(completed, command, receipt)

    def test_receipt_requires_exact_command_scope_refs_and_deadline(self) -> None:
        command = _command()
        executing = mark_run_executing(_command_ready(command), command)
        receipt = _receipt(command, ReceiptStatus.COMPLETED)
        wrong_meta = receipt.meta.model_copy(update={"tenant_id": "tenant-b"})
        wrong_ref = receipt.command_ref.model_copy(update={"artifact_id": "command-2"})
        late_meta = receipt.meta.model_copy(
            update={"created_at": command.deadline_at + timedelta(microseconds=1)}
        )
        mutations = (
            {"meta": wrong_meta},
            {"command_ref": wrong_ref},
            {"idempotency_key": fingerprint_text("another-idempotency-key")},
            {"action_binding_ref": _ref("action-binding", "other-binding")},
            {"meta": late_meta},
            {"before_subject_revision": 8, "after_subject_revision": 9},
            {"before_conversation_revision": 5, "after_conversation_revision": 5},
            {"after_subject_revision": 9},
        )

        for update in mutations:
            with self.subTest(update=update), self.assertRaises(RunReceiptOutcomeError):
                settle_run_from_receipt(
                    executing,
                    command,
                    receipt.model_copy(update=update),
                )

    def test_receipt_cannot_settle_before_execution_or_before_commit(self) -> None:
        command = _command()
        ready = _command_ready(command)
        receipt = _receipt(command, ReceiptStatus.COMPLETED)

        with self.assertRaises(RunReceiptOutcomeError):
            settle_run_from_receipt(ready, command, receipt)

        early_meta = receipt.meta.model_copy(update={"created_at": NOW})
        executing = mark_run_executing(ready, command)
        with self.assertRaises(RunReceiptOutcomeError):
            settle_run_from_receipt(
                executing,
                command,
                receipt.model_copy(update={"meta": early_meta}),
            )

    def test_command_conversation_fence_must_equal_the_committed_fence(self) -> None:
        command = _command()
        ready = _command_ready(command)
        crossed_fence = command.revision_fence.model_copy(
            update={"expected_conversation_revision": 5}
        )
        crossed = command.model_copy(update={"revision_fence": crossed_fence})

        with self.assertRaises(RunReceiptOutcomeError):
            mark_run_executing(ready, crossed)


class DeadLetterRunTests(unittest.TestCase):
    def test_dead_letter_advances_once_from_each_committed_nonterminal_phase(self) -> None:
        command = _command()
        ready = _command_ready(command)
        executing = mark_run_executing(ready, command)
        reconciling = settle_run_from_receipt(
            executing,
            command,
            _receipt(command, ReceiptStatus.AMBIGUOUS),
        )

        for fence in (ready, executing, reconciling):
            with self.subTest(status=fence.status):
                dead = dead_letter_run(fence, command)
                self.assertEqual(RunStatus.DEAD_LETTERED, dead.status)
                self.assertEqual(fence.run_revision + 1, dead.run_revision)
                with self.assertRaises(RunReceiptOutcomeError):
                    dead_letter_run(dead, command)


if __name__ == "__main__":
    unittest.main()
