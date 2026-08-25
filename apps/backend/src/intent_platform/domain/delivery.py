from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from .assembly import ActionCommitBoundary, ActiveRunFence
from .base import (
    ArtifactModel,
    ArtifactRef,
    ContractModel,
    Fingerprint,
    OpaqueId,
    VersionedRef,
    fingerprint_text,
)
from .context import ActionBindingLock, RunContext
from .decisions import (
    AuthorizationRecord,
    RevisionFence,
    StoreReplyArgs,
    arguments_match_fence,
)
from .enums import ActionName, AuthorizationDecision, ReceiptStatus, RunStatus
from .execution import ActionCommand, ExecutionReceipt

LanguageCode = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z]{2,3}(?:-[A-Z]{2})?$"),
]
ReplyText = Annotated[str, StringConstraints(min_length=1, max_length=8_000)]


def expected_reply_plan_id(
    *,
    tenant_id: str,
    parent_run_id: str,
    conversation_id: str,
    source_response_ref: ArtifactRef,
    template_ref: VersionedRef,
    language: str,
    text: str,
) -> str:
    """Return the stable id of one versioned, deterministic reply plan."""

    return "reply-plan-" + fingerprint_text(
        "\x1f".join(
            (
                tenant_id,
                parent_run_id,
                conversation_id,
                source_response_ref.canonical_fingerprint(),
                template_ref.canonical_fingerprint(),
                language,
                fingerprint_text(text),
            )
        )
    )


class ReplyPlan(ArtifactModel):
    """A deterministic message fixed before StoreReply can persist it.

    The versioned template identifies the deterministic transformer that
    produced ``text``. Business-success plans still require a completed
    business receipt; informational plans may be authorized directly only by
    the separate verified-response delivery contract.
    """

    plan_id: OpaqueId
    conversation_id: OpaqueId
    source_response_ref: ArtifactRef
    template_ref: VersionedRef
    language: LanguageCode
    text: ReplyText
    text_fingerprint: Fingerprint

    @model_validator(mode="after")
    def validate_plan(self) -> ReplyPlan:
        if self.plan_id != self.meta.artifact_id:
            raise ValueError("reply plan id must match its artifact id")
        if self.template_ref.kind != "reply-template":
            raise ValueError("reply plan requires a versioned reply-template ref")
        if self.source_response_ref.artifact_kind != "combined_read_only_response":
            raise ValueError("reply plan source must be a combined read-only response")
        if (
            self.source_response_ref.tenant_id != self.meta.tenant_id
            or self.source_response_ref.run_id != self.meta.run_id
        ):
            raise ValueError("reply plan source is outside the parent run scope")
        if self.text_fingerprint != fingerprint_text(self.text):
            raise ValueError("reply plan text fingerprint does not match its text")
        expected_id = expected_reply_plan_id(
            tenant_id=self.meta.tenant_id,
            parent_run_id=self.meta.run_id,
            conversation_id=self.conversation_id,
            source_response_ref=self.source_response_ref,
            template_ref=self.template_ref,
            language=self.language,
            text=self.text,
        )
        if self.plan_id != expected_id:
            raise ValueError("reply plan id is not deterministic")
        return self


def expected_delivery_child_run_id(
    *,
    tenant_id: str,
    parent_run_id: str,
    parent_turn_id: str,
    parent_command_ref: ArtifactRef,
    source_receipt_ref: ArtifactRef,
) -> str:
    """Derive the only child run allowed for one completed business receipt."""

    return "delivery-run-" + fingerprint_text(
        "\x1f".join(
            (
                tenant_id,
                parent_run_id,
                parent_turn_id,
                parent_command_ref.canonical_fingerprint(),
                source_receipt_ref.canonical_fingerprint(),
            )
        )
    )


def expected_delivery_child_turn_id(
    *,
    tenant_id: str,
    parent_run_id: str,
    parent_turn_id: str,
    parent_command_ref: ArtifactRef,
    source_receipt_ref: ArtifactRef,
) -> str:
    """Derive a synthetic turn id without reusing the inbound parent turn."""

    return "delivery-turn-" + fingerprint_text(
        "\x1f".join(
            (
                tenant_id,
                parent_run_id,
                parent_turn_id,
                parent_command_ref.canonical_fingerprint(),
                source_receipt_ref.canonical_fingerprint(),
            )
        )
    )


class DeliveryLineage(ContractModel):
    """Immutable depth-one parentage for a receipt-triggered delivery run."""

    tenant_id: OpaqueId
    parent_run_id: OpaqueId
    parent_turn_id: OpaqueId
    parent_command_ref: ArtifactRef
    source_receipt_ref: ArtifactRef
    child_run_id: OpaqueId
    child_turn_id: OpaqueId
    depth: Literal[1] = 1

    @model_validator(mode="after")
    def validate_lineage(self) -> DeliveryLineage:
        if self.parent_command_ref.artifact_kind != "action_command":
            raise ValueError("delivery parent must be an action command")
        if self.source_receipt_ref.artifact_kind != "execution_receipt":
            raise ValueError("delivery source must be an execution receipt")
        for ref in (self.parent_command_ref, self.source_receipt_ref):
            if ref.tenant_id != self.tenant_id or ref.run_id != self.parent_run_id:
                raise ValueError("delivery lineage crossed the parent run scope")
        if self.child_run_id == self.parent_run_id:
            raise ValueError("delivery child must use another run id")
        if self.child_turn_id == self.parent_turn_id:
            raise ValueError("delivery child must use another turn id")
        if self.child_run_id != expected_delivery_child_run_id(
            tenant_id=self.tenant_id,
            parent_run_id=self.parent_run_id,
            parent_turn_id=self.parent_turn_id,
            parent_command_ref=self.parent_command_ref,
            source_receipt_ref=self.source_receipt_ref,
        ):
            raise ValueError("delivery child run id is not deterministic")
        if self.child_turn_id != expected_delivery_child_turn_id(
            tenant_id=self.tenant_id,
            parent_run_id=self.parent_run_id,
            parent_turn_id=self.parent_turn_id,
            parent_command_ref=self.parent_command_ref,
            source_receipt_ref=self.source_receipt_ref,
        ):
            raise ValueError("delivery child turn id is not deterministic")
        return self


def expected_delivery_turn_fingerprint(
    lineage: DeliveryLineage,
    reply_plan: ReplyPlan,
) -> str:
    """Bind the synthetic child turn to its one parent receipt and reply plan."""

    return fingerprint_text(
        "\x1f".join(
            (
                lineage.tenant_id,
                lineage.child_run_id,
                lineage.child_turn_id,
                lineage.source_receipt_ref.canonical_fingerprint(),
                reply_plan.canonical_fingerprint(),
            )
        )
    )


def expected_delivery_proposal_id(
    *,
    tenant_id: str,
    child_run_id: str,
    source_receipt_ref: ArtifactRef,
    reply_plan_ref: ArtifactRef,
    arguments_fingerprint: str,
) -> str:
    return "delivery-proposal-" + fingerprint_text(
        "\x1f".join(
            (
                tenant_id,
                child_run_id,
                source_receipt_ref.canonical_fingerprint(),
                reply_plan_ref.canonical_fingerprint(),
                arguments_fingerprint,
            )
        )
    )


class ReceiptBackedDeliveryProposal(ArtifactModel):
    """Propose only StoreReply, supported by one completed parent receipt."""

    proposal_id: OpaqueId
    action: Literal[ActionName.STORE_REPLY] = ActionName.STORE_REPLY
    action_ref: VersionedRef
    arguments: StoreReplyArgs
    reply_plan_ref: ArtifactRef
    source_receipt_ref: ArtifactRef
    source_receipt_fingerprint: Fingerprint
    revision_fence: RevisionFence
    idempotency_scope: OpaqueId
    arguments_fingerprint: Fingerprint

    @model_validator(mode="after")
    def validate_proposal(self) -> ReceiptBackedDeliveryProposal:
        if self.proposal_id != self.meta.artifact_id:
            raise ValueError("delivery proposal id must match its artifact id")
        if self.action_ref.kind != "action":
            raise ValueError("delivery proposal must reference a published action")
        if self.reply_plan_ref.artifact_kind != "reply_plan":
            raise ValueError("delivery proposal requires a reply plan")
        if self.source_receipt_ref.artifact_kind != "execution_receipt":
            raise ValueError("delivery proposal requires an execution receipt")
        if self.reply_plan_ref.tenant_id != self.meta.tenant_id:
            raise ValueError("delivery reply plan crossed tenant scope")
        if self.source_receipt_ref.tenant_id != self.meta.tenant_id:
            raise ValueError("delivery receipt crossed tenant scope")
        if self.reply_plan_ref.run_id != self.source_receipt_ref.run_id:
            raise ValueError("delivery plan and receipt must belong to one parent run")
        if self.source_receipt_ref.run_id == self.meta.run_id:
            raise ValueError("delivery proposal must run in a child run")
        if self.source_receipt_fingerprint != self.source_receipt_ref.fingerprint:
            raise ValueError("delivery source receipt fingerprint mismatch")
        if self.arguments.canonical_fingerprint() != self.arguments_fingerprint:
            raise ValueError("delivery arguments fingerprint mismatch")
        if not arguments_match_fence(self.action, self.arguments, self.revision_fence):
            raise ValueError("delivery arguments do not match the revision-fenced scope")
        expected_id = expected_delivery_proposal_id(
            tenant_id=self.meta.tenant_id,
            child_run_id=self.meta.run_id,
            source_receipt_ref=self.source_receipt_ref,
            reply_plan_ref=self.reply_plan_ref,
            arguments_fingerprint=self.arguments_fingerprint,
        )
        if self.proposal_id != expected_id:
            raise ValueError("delivery proposal id is not deterministic")
        return self


def expected_verified_delivery_proposal_id(
    *,
    tenant_id: str,
    run_id: str,
    verification_ref: ArtifactRef,
    response_ref: ArtifactRef,
    reply_plan_ref: ArtifactRef,
    arguments_fingerprint: str,
) -> str:
    """Derive one direct StoreReply proposal from its exact verified response."""

    return "verified-delivery-proposal-" + fingerprint_text(
        "\x1f".join(
            (
                tenant_id,
                run_id,
                verification_ref.canonical_fingerprint(),
                response_ref.canonical_fingerprint(),
                reply_plan_ref.canonical_fingerprint(),
                arguments_fingerprint,
            )
        )
    )


class VerifiedResponseDeliveryProposal(ArtifactModel):
    """Propose StoreReply directly from one deterministic safe verified response."""

    proposal_id: OpaqueId
    action: Literal[ActionName.STORE_REPLY] = ActionName.STORE_REPLY
    action_ref: VersionedRef
    arguments: StoreReplyArgs
    verification_ref: ArtifactRef
    response_ref: ArtifactRef
    reply_plan_ref: ArtifactRef
    revision_fence: RevisionFence
    idempotency_scope: OpaqueId
    arguments_fingerprint: Fingerprint

    @model_validator(mode="after")
    def validate_proposal(self) -> VerifiedResponseDeliveryProposal:
        if self.proposal_id != self.meta.artifact_id:
            raise ValueError("verified delivery proposal id must match its artifact id")
        if self.action_ref.kind != "action":
            raise ValueError("verified delivery proposal requires a published action")
        if self.verification_ref.artifact_kind != "verification_result":
            raise ValueError("verified delivery proposal requires a verification result")
        if self.response_ref.artifact_kind != "combined_read_only_response":
            raise ValueError("verified delivery proposal requires a combined response")
        if self.reply_plan_ref.artifact_kind != "reply_plan":
            raise ValueError("verified delivery proposal requires a reply plan")
        refs = (self.verification_ref, self.response_ref, self.reply_plan_ref)
        if any(
            ref.tenant_id != self.meta.tenant_id or ref.run_id != self.meta.run_id
            for ref in refs
        ):
            raise ValueError("verified delivery proposal crossed its run scope")
        if self.arguments.canonical_fingerprint() != self.arguments_fingerprint:
            raise ValueError("verified delivery arguments fingerprint mismatch")
        if not arguments_match_fence(self.action, self.arguments, self.revision_fence):
            raise ValueError("verified delivery arguments do not match their revision fence")
        expected_id = expected_verified_delivery_proposal_id(
            tenant_id=self.meta.tenant_id,
            run_id=self.meta.run_id,
            verification_ref=self.verification_ref,
            response_ref=self.response_ref,
            reply_plan_ref=self.reply_plan_ref,
            arguments_fingerprint=self.arguments_fingerprint,
        )
        if self.proposal_id != expected_id:
            raise ValueError("verified delivery proposal id is not deterministic")
        return self


def expected_verified_delivery_idempotency_scope(
    context: RunContext,
    response_ref: ArtifactRef,
) -> str:
    return fingerprint_text(
        "\x1f".join(
            (
                context.tenant_id,
                context.turn_id,
                ActionName.STORE_REPLY.value,
                response_ref.fingerprint,
            )
        )
    )


def expected_verified_delivery_idempotency_key(
    context: RunContext,
    proposal: VerifiedResponseDeliveryProposal,
) -> str:
    return fingerprint_text(
        "\x1f".join(
            (
                context.tenant_id,
                proposal.action.value,
                proposal.action_ref.canonical_fingerprint(),
                proposal.idempotency_scope,
                proposal.arguments_fingerprint,
                proposal.verification_ref.fingerprint,
                proposal.response_ref.fingerprint,
                proposal.reply_plan_ref.fingerprint,
            )
        )
    )


def expected_verified_delivery_command_id(
    context: RunContext,
    proposal: VerifiedResponseDeliveryProposal,
) -> str:
    return "verified-delivery-command-" + fingerprint_text(
        "\x1f".join(
            (
                context.tenant_id,
                context.run_id,
                proposal.proposal_id,
                proposal.canonical_fingerprint(),
            )
        )
    )


def expected_delivery_idempotency_scope(
    child_context: RunContext,
    lineage: DeliveryLineage,
) -> str:
    return fingerprint_text(
        "\x1f".join(
            (
                child_context.tenant_id,
                child_context.turn_id,
                ActionName.STORE_REPLY.value,
                lineage.source_receipt_ref.fingerprint,
            )
        )
    )


def expected_delivery_idempotency_key(
    child_context: RunContext,
    proposal: ReceiptBackedDeliveryProposal,
) -> str:
    return fingerprint_text(
        "\x1f".join(
            (
                child_context.tenant_id,
                proposal.action.value,
                proposal.action_ref.canonical_fingerprint(),
                proposal.idempotency_scope,
                proposal.arguments_fingerprint,
                proposal.source_receipt_fingerprint,
                proposal.reply_plan_ref.fingerprint,
            )
        )
    )


def expected_delivery_command_id(
    child_context: RunContext,
    proposal: ReceiptBackedDeliveryProposal,
) -> str:
    return "delivery-command-" + fingerprint_text(
        "\x1f".join(
            (
                child_context.tenant_id,
                child_context.run_id,
                proposal.proposal_id,
                proposal.canonical_fingerprint(),
            )
        )
    )


class DeliveryRunBundle(ContractModel):
    """One completed, receipt-backed child run and its single delivery command."""

    parent_context: RunContext
    child_context: RunContext
    lineage: DeliveryLineage
    reply_plan: ReplyPlan
    source_command: ActionCommand
    source_receipt: ExecutionReceipt
    proposal: ReceiptBackedDeliveryProposal
    authorization: AuthorizationRecord
    commit: ActionCommitBoundary
    child_fence: ActiveRunFence
    commands: Annotated[tuple[ActionCommand, ...], Field(min_length=1, max_length=1)]
    receipt: ExecutionReceipt

    @property
    def command(self) -> ActionCommand:
        return self.commands[0]

    @model_validator(mode="after")
    def validate_bundle(self) -> DeliveryRunBundle:
        self._validate_parent_chain()
        self._validate_child_scope()
        self._validate_plan_and_proposal()
        self._validate_authorized_command()
        self._validate_commit_and_receipt()
        return self

    def _validate_parent_chain(self) -> None:
        parent = self.parent_context
        command = self.source_command
        receipt = self.source_receipt
        if command.action == ActionName.STORE_REPLY:
            raise ValueError("a StoreReply command cannot spawn another delivery run")
        if (
            command.meta.tenant_id != parent.tenant_id
            or command.meta.run_id != parent.run_id
        ):
            raise ValueError("source command is outside the parent run scope")
        if receipt.meta.tenant_id != parent.tenant_id or receipt.meta.run_id != parent.run_id:
            raise ValueError("source receipt is outside the parent run scope")
        if receipt.status != ReceiptStatus.COMPLETED:
            raise ValueError("delivery child requires a completed source receipt")
        if receipt.command_ref != command.to_ref():
            raise ValueError("source receipt attests another parent command")
        if receipt.idempotency_key != command.idempotency_key:
            raise ValueError("source receipt idempotency key mismatch")
        if receipt.action_binding_ref != command.action_binding_ref:
            raise ValueError("source receipt action binding mismatch")
        fence = command.revision_fence
        if (
            fence.tenant_id != parent.tenant_id
            or fence.conversation_id != parent.conversation_id
            or fence.subject_id != parent.subject_id
            or fence.expected_conversation_revision != parent.conversation_revision
            or fence.expected_subject_revision != parent.subject_revision
        ):
            raise ValueError("source command fence differs from the parent context")
        if (
            receipt.before_conversation_revision != parent.conversation_revision
            or receipt.before_subject_revision != parent.subject_revision
        ):
            raise ValueError("source receipt does not start at the parent revisions")
        if command.action == ActionName.REQUEST_BONUS:
            if (
                receipt.after_subject_revision != receipt.before_subject_revision + 1
                or receipt.after_conversation_revision
                != receipt.before_conversation_revision
            ):
                raise ValueError("completed RequestBonus receipt has invalid revisions")
        elif command.action == ActionName.MARK_OPERATOR_REQUIRED and (
            receipt.after_subject_revision != receipt.before_subject_revision
            or receipt.after_conversation_revision
            != receipt.before_conversation_revision + 1
        ):
            raise ValueError("completed MarkOperatorRequired receipt has invalid revisions")
        if command.dependency_fingerprint != parent.dependency_lock.canonical_fingerprint():
            raise ValueError("source command dependency fingerprint mismatch")
        if command.meta.created_at > receipt.meta.created_at:
            raise ValueError("source receipt cannot precede its command")
        self._require_binding(parent, command, receipt)

    def _validate_child_scope(self) -> None:
        parent = self.parent_context
        child = self.child_context
        lineage = self.lineage
        if child.tenant_id != parent.tenant_id:
            raise ValueError("delivery child crossed tenant scope")
        if child.subject_id != parent.subject_id:
            raise ValueError("delivery child changed the subject")
        if child.conversation_id != parent.conversation_id:
            raise ValueError("delivery child changed the conversation")
        if child.run_id == parent.run_id or child.turn_id == parent.turn_id:
            raise ValueError("delivery child must use another run and turn")
        if child.run_id != lineage.child_run_id or child.turn_id != lineage.child_turn_id:
            raise ValueError("delivery child context contradicts its lineage")
        if (
            lineage.tenant_id != parent.tenant_id
            or lineage.parent_run_id != parent.run_id
            or lineage.parent_turn_id != parent.turn_id
            or lineage.parent_command_ref != self.source_command.to_ref()
            or lineage.source_receipt_ref != self.source_receipt.to_ref()
        ):
            raise ValueError("delivery lineage contradicts the parent artifacts")
        if child.conversation_revision != self.source_receipt.after_conversation_revision:
            raise ValueError("delivery child must start after the business receipt")
        if child.subject_revision != self.source_receipt.after_subject_revision:
            raise ValueError("delivery child subject revision must follow the receipt")
        if child.dependency_lock != parent.dependency_lock:
            raise ValueError("delivery child must retain the parent's dependency lock")
        if child.limits.max_state_changing_actions != 1:
            raise ValueError("delivery child must allow exactly one state-changing action")
        if child.turn_fingerprint != expected_delivery_turn_fingerprint(lineage, self.reply_plan):
            raise ValueError("delivery child turn fingerprint is not deterministic")
        if child.deadline_at <= self.source_receipt.meta.created_at:
            raise ValueError("delivery child deadline must follow the source receipt")

    def _validate_plan_and_proposal(self) -> None:
        parent = self.parent_context
        child = self.child_context
        plan = self.reply_plan
        proposal = self.proposal
        if (
            plan.meta.tenant_id != parent.tenant_id
            or plan.meta.run_id != parent.run_id
            or plan.conversation_id != parent.conversation_id
        ):
            raise ValueError("reply plan is outside the parent conversation scope")
        if plan.meta.created_at > self.source_receipt.meta.created_at:
            raise ValueError("reply plan must be fixed before the source receipt")
        if (
            proposal.meta.tenant_id != child.tenant_id
            or proposal.meta.run_id != child.run_id
        ):
            raise ValueError("delivery proposal is outside the child run scope")
        if proposal.reply_plan_ref != plan.to_ref():
            raise ValueError("delivery proposal references another reply plan")
        if proposal.source_receipt_ref != self.source_receipt.to_ref():
            raise ValueError("delivery proposal references another source receipt")
        if proposal.source_receipt_fingerprint != self.source_receipt.canonical_fingerprint():
            raise ValueError("delivery proposal receipt fingerprint mismatch")
        if proposal.idempotency_scope != expected_delivery_idempotency_scope(
            child,
            self.lineage,
        ):
            raise ValueError("delivery proposal idempotency scope is not receipt-backed")
        if proposal.revision_fence != RevisionFence(
            tenant_id=child.tenant_id,
            conversation_id=child.conversation_id,
            expected_conversation_revision=child.conversation_revision,
            subject_id=child.subject_id,
            expected_subject_revision=child.subject_revision,
        ):
            raise ValueError("delivery proposal fence differs from the child context")
        expected_arguments = StoreReplyArgs(
            tenant_id=child.tenant_id,
            conversation_id=child.conversation_id,
            language=plan.language,
            text=plan.text,
        )
        if proposal.arguments != expected_arguments:
            raise ValueError("delivery proposal changed the deterministic reply plan")

    def _validate_authorized_command(self) -> None:
        child = self.child_context
        proposal = self.proposal
        authorization = self.authorization
        command = self.command
        if (
            authorization.meta.tenant_id != child.tenant_id
            or authorization.meta.run_id != child.run_id
        ):
            raise ValueError("delivery authorization is outside the child run scope")
        if authorization.proposal_ref != proposal.to_ref():
            raise ValueError("delivery authorization references another proposal")
        if authorization.proposal_fingerprint != proposal.canonical_fingerprint():
            raise ValueError("delivery authorization proposal fingerprint mismatch")
        if authorization.decision != AuthorizationDecision.ALLOWED:
            raise ValueError("delivery command requires an allowed authorization")
        if authorization.checked_scope.tenant_id != child.tenant_id:
            raise ValueError("delivery authorization checked another tenant")
        if authorization.checked_subject_id != child.subject_id:
            raise ValueError("delivery authorization checked another subject")
        if authorization.checked_revision_fence != proposal.revision_fence:
            raise ValueError("delivery authorization checked another revision fence")
        if authorization.meta.created_at < proposal.meta.created_at:
            raise ValueError("delivery authorization cannot precede its proposal")
        if command.meta.tenant_id != child.tenant_id or command.meta.run_id != child.run_id:
            raise ValueError("delivery command is outside the child run scope")
        if command.action != ActionName.STORE_REPLY:
            raise ValueError("delivery child may command only StoreReply")
        if (
            command.action_ref != proposal.action_ref
            or command.arguments != proposal.arguments
            or command.revision_fence != proposal.revision_fence
        ):
            raise ValueError("delivery command changed its authorized proposal")
        if command.proposal_ref != proposal.to_ref():
            raise ValueError("delivery command references another proposal")
        if command.authorization_ref != authorization.to_ref():
            raise ValueError("delivery command references another authorization")
        if command.idempotency_key != expected_delivery_idempotency_key(child, proposal):
            raise ValueError("delivery command idempotency key is not deterministic")
        if command.command_id != expected_delivery_command_id(child, proposal):
            raise ValueError("delivery command id is not deterministic")
        if command.dependency_fingerprint != child.dependency_lock.canonical_fingerprint():
            raise ValueError("delivery command dependency fingerprint mismatch")
        if command.deadline_at > child.deadline_at:
            raise ValueError("delivery command deadline exceeds the child deadline")
        if command.meta.created_at < authorization.meta.created_at:
            raise ValueError("delivery command cannot precede its authorization")
        self._require_binding(child, command, self.receipt)

    def _validate_commit_and_receipt(self) -> None:
        child = self.child_context
        command = self.command
        commit = self.commit
        fence = self.child_fence
        receipt = self.receipt
        if (
            commit.tenant_id != child.tenant_id
            or commit.conversation_id != child.conversation_id
            or commit.turn_id != child.turn_id
            or commit.run_id != child.run_id
        ):
            raise ValueError("delivery commit is outside the child run scope")
        if commit.command_id != command.command_id:
            raise ValueError("delivery commit names another command")
        expected_commit_id = "action-commit-" + fingerprint_text(
            "\x1f".join((child.tenant_id, child.run_id, command.command_id))
        )
        if commit.action_commit_id != expected_commit_id:
            raise ValueError("delivery commit id is not deterministic")
        if commit.conversation_revision != child.conversation_revision:
            raise ValueError("delivery commit changed the child conversation fence")
        if fence.action_commit != commit:
            raise ValueError("delivery child fence does not carry its commit")
        if (
            fence.tenant_id != child.tenant_id
            or fence.conversation_id != child.conversation_id
            or fence.turn_id != child.turn_id
            or fence.run_id != child.run_id
        ):
            raise ValueError("delivery child fence is outside its run scope")
        if fence.status != RunStatus.COMPLETED:
            raise ValueError("completed delivery bundle requires a completed child run")
        if receipt.meta.tenant_id != child.tenant_id or receipt.meta.run_id != child.run_id:
            raise ValueError("delivery receipt is outside the child run scope")
        if receipt.status != ReceiptStatus.COMPLETED:
            raise ValueError("completed delivery bundle requires a completed receipt")
        if receipt.command_ref != command.to_ref():
            raise ValueError("delivery receipt attests another command")
        if receipt.idempotency_key != command.idempotency_key:
            raise ValueError("delivery receipt idempotency key mismatch")
        if receipt.action_binding_ref != command.action_binding_ref:
            raise ValueError("delivery receipt action binding mismatch")
        if receipt.before_subject_revision != child.subject_revision:
            raise ValueError("StoreReply receipt starts from another subject revision")
        if receipt.after_subject_revision != receipt.before_subject_revision:
            raise ValueError("StoreReply receipt cannot mutate the subject revision")
        if receipt.before_conversation_revision != child.conversation_revision:
            raise ValueError("StoreReply receipt starts from another conversation revision")
        if receipt.after_conversation_revision != receipt.before_conversation_revision + 1:
            raise ValueError("StoreReply receipt must advance the conversation exactly once")
        if commit.committed_at > receipt.meta.created_at:
            raise ValueError("delivery receipt cannot precede its commit")
        if commit.committed_at < command.meta.created_at:
            raise ValueError("delivery commit cannot precede its command")
        if commit.committed_at > self.authorization.valid_until:
            raise ValueError("delivery commit cannot use an expired authorization")
        if receipt.meta.created_at > command.deadline_at:
            raise ValueError("delivery receipt cannot complete after the command deadline")

    @staticmethod
    def _require_binding(
        context: RunContext,
        command: ActionCommand,
        receipt: ExecutionReceipt,
    ) -> ActionBindingLock:
        matches = tuple(
            binding
            for binding in context.dependency_lock.action_bindings
            if binding.binding_ref == command.action_binding_ref
        )
        if len(matches) != 1:
            raise ValueError("command must use exactly one pinned action binding")
        binding = matches[0]
        if binding.action != command.action or binding.action_ref != command.action_ref:
            raise ValueError("command action differs from its pinned binding")
        if receipt.executor_ref != binding.executor_ref:
            raise ValueError("receipt executor differs from its pinned binding")
        return binding
