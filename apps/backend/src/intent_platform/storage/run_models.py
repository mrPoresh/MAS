from __future__ import annotations

from typing import Annotated

from pydantic import Field, model_validator

from intent_platform.application.reply_delivery import PreparedDeliveryRun
from intent_platform.application.run_audit import RunAudit
from intent_platform.application.run_launch_worker import RunLaunchRetryableError
from intent_platform.application.verified_reply_delivery import (
    PreparedVerifiedResponseDelivery,
)
from intent_platform.domain.assembly import ActiveRunFence
from intent_platform.domain.base import (
    ContractModel,
    OpaqueId,
    ReasonCode,
    SchemaVersion,
    UtcDateTime,
)
from intent_platform.domain.context import RunContext, TurnSnapshot
from intent_platform.domain.delivery import ReplyPlan
from intent_platform.domain.enums import ActionName, ReceiptStatus, RunStatus
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.observability.context import TraceContext


class SealedTurnRecord(ContractModel):
    """Storage envelope for one sealed turn and its run-launch lease.

    A freshly sealed turn carries no dispatch state at all: the assembly worker
    writes only the snapshot. Dispatch fields appear the first time a launcher
    claims it, which is why every one of them is optional here.
    """

    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    conversation_id: OpaqueId
    turn_id: OpaqueId
    snapshot: TurnSnapshot
    run_id: OpaqueId | None = None
    attempt_count: Annotated[int, Field(ge=0)] = 0
    available_at: UtcDateTime | None = None
    lease_owner: OpaqueId | None = None
    lease_until: UtcDateTime | None = None
    dead_lettered_at: UtcDateTime | None = None
    last_reason_code: ReasonCode | None = None
    trace_context: TraceContext | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def validate_envelope(self) -> SealedTurnRecord:
        if (
            self.snapshot.tenant_id != self.tenant_id
            or self.snapshot.conversation_id != self.conversation_id
            or self.snapshot.turn_id != self.turn_id
        ):
            raise ValueError("sealed turn envelope scope must match its snapshot")
        if (self.lease_owner is None) != (self.lease_until is None):
            raise ValueError("sealed turn lease owner and expiry must move together")
        if self.lease_owner is not None and self.attempt_count < 1:
            raise ValueError("a leased sealed turn must record its attempt")
        if self.run_id is not None and self.lease_owner is not None:
            raise ValueError("a launched sealed turn cannot retain a lease")
        if self.dead_lettered_at is not None and (
            self.lease_owner is not None or self.run_id is not None
        ):
            # Dead lettering is terminal and only ever reached from the retry
            # path, so the turn has neither a live lease nor a launched run.
            raise ValueError("a dead-lettered sealed turn holds no lease and no run")
        return self


class RunRecord(ContractModel):
    """Durable record of one launched run, the fence it reached, and its trace.

    The audit projection is written here rather than re-derived on read: an
    inspector must show what the run actually decided, not what replaying it
    today would decide.
    """

    schema_version: SchemaVersion = "3.0"
    tenant_id: OpaqueId
    run_id: OpaqueId
    conversation_id: OpaqueId
    turn_id: OpaqueId
    context: RunContext
    fence: ActiveRunFence
    reason_code: ReasonCode
    command: ActionCommand | None = None
    reply_plan: ReplyPlan | None = None
    prepared_delivery: PreparedDeliveryRun | None = None
    verified_delivery: PreparedVerifiedResponseDelivery | None = None
    receipt: ExecutionReceipt | None = None
    receipt_visible_from_sequence: Annotated[int, Field(ge=1)] | None = None
    audit: RunAudit | None = None
    created_at: UtcDateTime
    trace_context: TraceContext | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def validate_record(self) -> RunRecord:
        if self.schema_version not in {"1.0", "2.0", "3.0"}:
            raise ValueError("run record schema version is unsupported")
        if (
            self.context.tenant_id != self.tenant_id
            or self.context.run_id != self.run_id
            or self.context.conversation_id != self.conversation_id
            or self.context.turn_id != self.turn_id
        ):
            raise ValueError("run record scope must match its run context")
        if (
            self.fence.tenant_id != self.tenant_id
            or self.fence.run_id != self.run_id
            or self.fence.conversation_id != self.conversation_id
            or self.fence.turn_id != self.turn_id
        ):
            raise ValueError("run record scope must match its run fence")
        if self.audit is not None and (
            self.audit.model_input_mode != self.context.model_input_mode
            or self.audit.model_input_fingerprint
            != self.context.model_input_fingerprint
        ):
            raise ValueError("run audit contradicts the bound model input")
        self._validate_launch_bundle()
        self._validate_receipt_outcome()
        return self

    def _validate_launch_bundle(self) -> None:
        command = self.command
        plan = self.reply_plan
        delivery = self.prepared_delivery
        verified_delivery = self.verified_delivery
        commit = self.fence.action_commit
        if (command is None) != (plan is None):
            raise ValueError("action command and reply plan must be persisted together")
        if command is None:
            if delivery is not None or verified_delivery is not None:
                raise ValueError("a delivery bundle requires its StoreReply command")
            if self.schema_version == "1.0":
                # Version 1 persisted ActionCommitBoundary without the command
                # and reply plan.  It is intentionally decodable for inspection
                # and queue quarantine, but all newly written records are v3.
                return
            if commit is not None:
                raise ValueError("an action commit requires its business launch bundle")
            return
        assert plan is not None
        if commit is None or commit.command_id != command.command_id:
            raise ValueError("business command must match the run action commit")
        if (
            command.meta.tenant_id != self.tenant_id
            or command.meta.run_id != self.run_id
            or command.revision_fence.tenant_id != self.tenant_id
            or command.revision_fence.conversation_id != self.conversation_id
            or command.revision_fence.subject_id != self.context.subject_id
            or command.revision_fence.expected_conversation_revision
            != self.context.conversation_revision
            or command.revision_fence.expected_subject_revision != self.context.subject_revision
        ):
            raise ValueError("action command is outside the exact run scope")
        if command.meta.created_at != commit.committed_at:
            raise ValueError("action command must be fixed at commit time")

        if command.action == ActionName.STORE_REPLY:
            if (delivery is None) == (verified_delivery is None):
                raise ValueError("StoreReply requires exactly one discriminated delivery bundle")
            if delivery is not None:
                if (
                    delivery.child_context != self.context
                    or delivery.child_fence.action_commit != commit
                    or delivery.command != command
                    or delivery.reply_plan != plan
                    or delivery.child_context.tenant_id != self.tenant_id
                    or delivery.child_context.run_id != self.run_id
                ):
                    raise ValueError("StoreReply record contradicts its receipt-backed delivery")
            else:
                assert verified_delivery is not None
                if (
                    verified_delivery.context != self.context
                    or verified_delivery.fence.action_commit != commit
                    or verified_delivery.commit != commit
                    or verified_delivery.command != command
                    or verified_delivery.reply_plan != plan
                    or verified_delivery.context.tenant_id != self.tenant_id
                    or verified_delivery.context.run_id != self.run_id
                ):
                    raise ValueError("StoreReply record contradicts its verified delivery")
            return

        if delivery is not None or verified_delivery is not None:
            raise ValueError("a business parent cannot carry a delivery bundle")
        if command.action not in {
            ActionName.REQUEST_BONUS,
            ActionName.MARK_OPERATOR_REQUIRED,
        }:
            raise ValueError("unsupported business command in run record")
        if (
            plan.meta.tenant_id != self.tenant_id
            or plan.meta.run_id != self.run_id
            or plan.conversation_id != self.conversation_id
            or plan.source_response_ref.tenant_id != self.tenant_id
            or plan.source_response_ref.run_id != self.run_id
        ):
            raise ValueError("reply plan is outside the exact parent run scope")
        if plan.meta.created_at != commit.committed_at:
            raise ValueError("business reply plan must be fixed at commit time")

    def _validate_receipt_outcome(self) -> None:
        command = self.command
        receipt = self.receipt
        if receipt is None:
            if self.receipt_visible_from_sequence is not None:
                raise ValueError("a receipt visibility fence requires its receipt")
            if command is not None and self.fence.status not in {
                RunStatus.COMMAND_READY,
                RunStatus.EXECUTING,
                RunStatus.DEAD_LETTERED,
            }:
                raise ValueError("an unsettled action run has an invalid fence status")
            return
        if command is None:
            raise ValueError("a receipt cannot exist without its action command")
        if self.receipt_visible_from_sequence is not None and not (
            command.action == ActionName.STORE_REPLY
            and receipt.status == ReceiptStatus.COMPLETED
        ):
            raise ValueError(
                "a receipt visibility fence belongs only to completed StoreReply"
            )
        if (
            self.schema_version == "3.0"
            and command.action == ActionName.STORE_REPLY
            and receipt.status == ReceiptStatus.COMPLETED
            and self.receipt_visible_from_sequence is None
        ):
            raise ValueError(
                "a v3 completed StoreReply requires its visibility fence"
            )
        if (
            receipt.meta.tenant_id != self.tenant_id
            or receipt.meta.run_id != self.run_id
            or receipt.receipt_id != receipt.meta.artifact_id
            or receipt.command_ref != command.to_ref()
            or receipt.idempotency_key != command.idempotency_key
            or receipt.action_binding_ref != command.action_binding_ref
        ):
            raise ValueError("receipt contradicts its exact action command")
        binding = tuple(
            item
            for item in self.context.dependency_lock.action_bindings
            if item.binding_ref == command.action_binding_ref
        )
        if len(binding) != 1 or receipt.executor_ref != binding[0].executor_ref:
            raise ValueError("receipt executor differs from the pinned action binding")
        commit = self.fence.action_commit
        if (
            commit is None
            or receipt.meta.created_at < commit.committed_at
            or receipt.meta.created_at > command.deadline_at
        ):
            raise ValueError("receipt time is outside the committed command window")
        command_fence = command.revision_fence
        if receipt.before_subject_revision != command_fence.expected_subject_revision:
            raise ValueError("receipt starts from another subject revision")
        if command.action == ActionName.STORE_REPLY:
            if receipt.before_conversation_revision < command_fence.expected_conversation_revision:
                raise ValueError("reply receipt precedes its minimum conversation fence")
        elif receipt.before_conversation_revision != command_fence.expected_conversation_revision:
            raise ValueError("business receipt starts from another conversation revision")
        if receipt.status == ReceiptStatus.COMPLETED:
            subject_delta = int(command.action == ActionName.REQUEST_BONUS)
            conversation_delta = int(
                command.action in {ActionName.MARK_OPERATOR_REQUIRED, ActionName.STORE_REPLY}
            )
            if (
                receipt.after_subject_revision != receipt.before_subject_revision + subject_delta
                or receipt.after_conversation_revision
                != receipt.before_conversation_revision + conversation_delta
            ):
                raise ValueError("completed receipt has invalid action revisions")
        elif receipt.status in {
            ReceiptStatus.FAILED,
            ReceiptStatus.REJECTED_STALE,
            ReceiptStatus.CANCELLED,
        } and (
            receipt.after_subject_revision != receipt.before_subject_revision
            or receipt.after_conversation_revision != receipt.before_conversation_revision
        ):
            raise ValueError("known no-effect receipt cannot attest a mutation")
        if receipt.reconciliation_required != (receipt.status == ReceiptStatus.AMBIGUOUS):
            raise ValueError("receipt reconciliation flag contradicts its status")
        expected_status = {
            ReceiptStatus.COMPLETED: RunStatus.COMPLETED,
            ReceiptStatus.AMBIGUOUS: RunStatus.RECONCILING,
            ReceiptStatus.FAILED: RunStatus.FAILED,
            ReceiptStatus.REJECTED_STALE: RunStatus.FAILED,
            ReceiptStatus.CANCELLED: RunStatus.CANCELLED,
        }[receipt.status]
        if self.fence.status != expected_status:
            raise ValueError("receipt status and durable run status disagree")


class RunPersistenceError(RuntimeError):
    """Base failure for the durable sealed-turn and run store."""


class SealedTurnLeaseConflict(RunPersistenceError, RunLaunchRetryableError):
    def __init__(self, tenant_id: str, turn_id: str) -> None:
        self.tenant_id = tenant_id
        self.turn_id = turn_id
        super().__init__(f"sealed turn {turn_id!r} is not leased by this worker in {tenant_id!r}")


class MalformedRunStorage(RunPersistenceError):
    """Stored sealed-turn or run data does not satisfy the BSON contract."""
