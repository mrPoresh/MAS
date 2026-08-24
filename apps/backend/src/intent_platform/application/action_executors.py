from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Annotated, Protocol

from pydantic import Field, StringConstraints, model_validator

from intent_platform.application.action_commit import CommandChain
from intent_platform.application.outbox import OutboxExecutionError, OutboxPermanentError
from intent_platform.domain.base import (
    ArtifactMeta,
    ContractModel,
    OpaqueId,
    ReasonCode,
    UtcDateTime,
    fingerprint_text,
)
from intent_platform.domain.context import ActionBindingLock, RunContext
from intent_platform.domain.decisions import (
    MarkOperatorRequiredArgs,
    RequestBonusArgs,
    StoreReplyArgs,
)
from intent_platform.domain.enums import ActionName, ReceiptStatus
from intent_platform.domain.evidence import EvidenceItem
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.domain.invariants import (
    InvariantViolation,
    assert_success_response_allowed,
)
from intent_platform.observability import current_trace, get_flow_recorder, new_trace

BONUS_REQUEST_ROLE = "bonus_req"
BONUS_BLOCKED_ROLE = "bonus_blocked"

LanguageCode = Annotated[str, StringConstraints(pattern=r"^[a-z]{2,3}(?:-[A-Z]{2})?$")]


def subject_role_grant_content_fingerprint(
    *,
    tenant_id: str,
    subject_id: str,
    role: str,
    blocked_by: tuple[str, ...],
    expected_revision: int,
    command_fingerprint: str,
) -> str:
    return _mutation_content_fingerprint(
        {
            "mutation": "subject_role_grant",
            "tenant_id": tenant_id,
            "subject_id": subject_id,
            "role": role,
            "blocked_by": blocked_by,
            "expected_revision": expected_revision,
            "command_fingerprint": command_fingerprint,
        }
    )


def operator_handoff_content_fingerprint(
    *,
    tenant_id: str,
    conversation_id: str,
    reason_code: str,
    expected_revision: int,
    command_fingerprint: str,
) -> str:
    return _mutation_content_fingerprint(
        {
            "mutation": "operator_handoff",
            "tenant_id": tenant_id,
            "conversation_id": conversation_id,
            "reason_code": reason_code,
            "expected_revision": expected_revision,
            "command_fingerprint": command_fingerprint,
        }
    )


def reply_content_fingerprint(
    *,
    language: str,
    text: str,
    command_fingerprint: str,
    deadline_at: datetime,
) -> str:
    """Bind a stored reply to the exact command payload and deadline.

    This public helper is shared by the mutation writer, replay verifier, and
    read projection. Keeping one canonical encoding prevents the inspector from
    accepting provenance that the StoreReply writer itself would reject.
    """

    return fingerprint_text(
        json.dumps(
            {
                "deadline_at": deadline_at.astimezone(UTC).isoformat(),
                "language": language,
                "text": text,
                "command_fingerprint": command_fingerprint,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )


def _mutation_content_fingerprint(payload: dict[str, object]) -> str:
    return fingerprint_text(
        json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    )


class SubjectRoleGrant(ContractModel):
    """Outcome of one conditional, revision-fenced role grant."""

    tenant_id: OpaqueId
    subject_id: OpaqueId
    granted: bool
    before_revision: Annotated[int, Field(ge=0)]
    after_revision: Annotated[int, Field(ge=0)]
    blocking_roles: tuple[OpaqueId, ...] = ()
    committed_at: UtcDateTime | None = None

    @model_validator(mode="after")
    def validate_grant(self) -> SubjectRoleGrant:
        if self.granted:
            if self.blocking_roles:
                raise ValueError("a granted role cannot report a blocking role")
            if self.after_revision != self.before_revision + 1:
                raise ValueError("a granted role must advance the subject revision exactly once")
            if self.committed_at is None:
                raise ValueError("a granted role requires its original commit time")
        else:
            if self.after_revision != self.before_revision:
                raise ValueError("a refused grant cannot move the subject revision")
            if self.committed_at is not None:
                raise ValueError("a refused grant cannot carry a commit time")
        if len(self.blocking_roles) != len(set(self.blocking_roles)):
            raise ValueError("blocking roles cannot repeat")
        return self


class SubjectRoleGrantPort(Protocol):
    def grant_role_if_absent(
        self,
        *,
        tenant_id: str,
        subject_id: str,
        role: str,
        blocked_by: tuple[str, ...],
        expected_revision: int,
        idempotency_key: str,
        command_fingerprint: str,
        deadline_at: datetime,
        now: datetime,
    ) -> SubjectRoleGrant: ...


class ConversationMutation(ContractModel):
    """Outcome of one conditional, revision-fenced conversation write."""

    tenant_id: OpaqueId
    conversation_id: OpaqueId
    applied: bool
    before_revision: Annotated[int, Field(ge=1)]
    after_revision: Annotated[int, Field(ge=1)]
    message_id: OpaqueId | None = None
    sequence: Annotated[int, Field(ge=1)] | None = None
    committed_at: UtcDateTime | None = None

    @model_validator(mode="after")
    def validate_mutation(self) -> ConversationMutation:
        if self.applied:
            if self.after_revision != self.before_revision + 1:
                raise ValueError("an applied write must advance the conversation exactly once")
        elif self.after_revision != self.before_revision:
            raise ValueError("a refused write cannot move the conversation revision")
        if (self.message_id is None) != (self.sequence is None):
            raise ValueError("a stored message needs both an id and a sequence")
        if self.applied != (self.committed_at is not None):
            raise ValueError("an applied mutation requires its original commit time")
        if self.message_id is not None and not self.applied:
            raise ValueError("a refused mutation cannot carry a stored message")
        return self


class MutationReplayConflict(RuntimeError):
    """One tenant-scoped mutation key was rebound to another exact command."""


class MutationDeadlineExpired(RuntimeError):
    """A new state change was attempted after its command deadline."""


class MutationTransientError(RuntimeError):
    """A transaction conflict requires bounded outbox retry."""


class ReplyReplayConflict(MutationReplayConflict):
    """One tenant-scoped delivery key was already bound to another reply."""


class OperatorHandoffPort(Protocol):
    def require_operator(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        reason_code: str,
        expected_revision: int,
        idempotency_key: str,
        command_fingerprint: str,
        deadline_at: datetime,
        now: datetime,
    ) -> ConversationMutation: ...


class ReplyStorePort(Protocol):
    def store_reply(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        idempotency_key: str,
        language: str,
        text: str,
        expected_revision: int,
        command_fingerprint: str,
        deadline_at: datetime,
        now: datetime,
    ) -> ConversationMutation: ...


class _BaseExecutor:
    """Shared receipt construction; the receipt id is stable for one command."""

    action: ActionName

    def __init__(self, *, binding: ActionBindingLock) -> None:
        if not isinstance(binding, ActionBindingLock):
            raise ValueError("action executor requires a strict action binding")
        validated = ActionBindingLock.model_validate(
            binding.model_dump(mode="python"),
            strict=True,
        )
        if validated.action != self.action:
            raise ValueError(
                f"{self.action.value} executor requires its own action binding"
            )
        self._binding = validated

    @property
    def binding(self) -> ActionBindingLock:
        """The exact published binding this executor is allowed to serve."""

        return self._binding

    def _require_command(self, command: ActionCommand) -> None:
        if not isinstance(command, ActionCommand):
            raise OutboxPermanentError("executor requires a strict ActionCommand")
        if command.action != self.action:
            raise OutboxPermanentError(f"{self.action.value} executor received {command.action}")
        if command.action_ref != self._binding.action_ref:
            raise OutboxPermanentError(
                f"{self.action.value} executor received another action version"
            )
        if command.action_binding_ref != self._binding.binding_ref:
            raise OutboxPermanentError(
                f"{self.action.value} executor received another action binding"
            )

    def _receipt(
        self,
        command: ActionCommand,
        *,
        status: ReceiptStatus,
        result_code: ReasonCode,
        now: datetime,
        after_subject_revision: int | None = None,
        before_conversation_revision: int | None = None,
        after_conversation_revision: int | None = None,
    ) -> ExecutionReceipt:
        fence = command.revision_fence
        conversation_before = (
            before_conversation_revision
            if before_conversation_revision is not None
            else fence.expected_conversation_revision
        )
        return ExecutionReceipt(
            meta=ArtifactMeta(
                artifact_id="receipt-"
                + fingerprint_text(
                    "\x1f".join(
                        (
                            command.meta.tenant_id,
                            command.command_id,
                            command.idempotency_key,
                        )
                    )
                ),
                tenant_id=command.meta.tenant_id,
                run_id=command.meta.run_id,
                created_at=now,
            ),
            receipt_id="receipt-"
            + fingerprint_text(
                "\x1f".join((command.meta.tenant_id, command.command_id, command.idempotency_key))
            ),
            command_ref=command.to_ref(),
            executor_ref=self._binding.executor_ref,
            action_binding_ref=self._binding.binding_ref,
            idempotency_key=command.idempotency_key,
            status=status,
            before_subject_revision=fence.expected_subject_revision,
            after_subject_revision=(
                after_subject_revision
                if after_subject_revision is not None
                else fence.expected_subject_revision
            ),
            before_conversation_revision=conversation_before,
            after_conversation_revision=(
                after_conversation_revision
                if after_conversation_revision is not None
                else conversation_before
            ),
            result_code=result_code,
            reconciliation_required=status == ReceiptStatus.AMBIGUOUS,
        )


class RequestBonusExecutor(_BaseExecutor):
    """Add exactly one bonus_req role, and only when nothing already blocks it.

    A blocked or already-requested account is never mutated: the grant is
    conditional in the store itself, so two concurrent runs cannot both add it.
    """

    action = ActionName.REQUEST_BONUS

    def __init__(self, *, roles: SubjectRoleGrantPort, binding: ActionBindingLock) -> None:
        super().__init__(binding=binding)
        self._roles = roles

    def execute(self, command: ActionCommand, *, now: datetime) -> ExecutionReceipt:
        self._require_command(command)
        arguments = command.arguments
        if not isinstance(arguments, RequestBonusArgs):
            raise OutboxPermanentError("request_bonus requires RequestBonusArgs")
        fence = command.revision_fence
        try:
            grant = self._roles.grant_role_if_absent(
                tenant_id=arguments.tenant_id,
                subject_id=arguments.subject_id,
                role=BONUS_REQUEST_ROLE,
                blocked_by=(BONUS_BLOCKED_ROLE, BONUS_REQUEST_ROLE),
                expected_revision=fence.expected_subject_revision,
                idempotency_key=command.idempotency_key,
                command_fingerprint=command.canonical_fingerprint(),
                deadline_at=command.deadline_at,
                now=now,
            )
        except MutationTransientError as exc:
            raise OutboxExecutionError("request_bonus mutation transaction conflicted") from exc
        except MutationDeadlineExpired as exc:
            raise OutboxPermanentError(
                "request_bonus command expired before its mutation was committed"
            ) from exc
        except MutationReplayConflict as exc:
            raise OutboxPermanentError(
                "request_bonus idempotency key conflicts with persisted mutation"
            ) from exc
        if grant.tenant_id != arguments.tenant_id or grant.subject_id != arguments.subject_id:
            raise OutboxPermanentError("role grant crossed the commanded subject")
        if grant.before_revision != fence.expected_subject_revision:
            return self._receipt(
                command,
                status=ReceiptStatus.REJECTED_STALE,
                result_code="subject_revision_is_stale",
                now=now,
            )
        if not grant.granted:
            return self._receipt(
                command,
                status=ReceiptStatus.REJECTED_STALE,
                result_code=_blocked_reason(grant.blocking_roles),
                now=now,
            )
        if grant.committed_at is None or grant.committed_at > command.deadline_at:
            raise OutboxPermanentError(
                "a granted role must return a pre-deadline commit time"
            )
        return self._receipt(
            command,
            status=ReceiptStatus.COMPLETED,
            result_code="bonus_request_added",
            now=grant.committed_at,
            after_subject_revision=grant.after_revision,
        )


class MarkOperatorRequiredExecutor(_BaseExecutor):
    """Flag one conversation for a human operator; never touches the subject."""

    action = ActionName.MARK_OPERATOR_REQUIRED

    def __init__(self, *, handoff: OperatorHandoffPort, binding: ActionBindingLock) -> None:
        super().__init__(binding=binding)
        self._handoff = handoff

    def execute(self, command: ActionCommand, *, now: datetime) -> ExecutionReceipt:
        self._require_command(command)
        arguments = command.arguments
        if not isinstance(arguments, MarkOperatorRequiredArgs):
            raise OutboxPermanentError("mark_operator_required requires its own arguments")
        fence = command.revision_fence
        try:
            mutation = self._handoff.require_operator(
                tenant_id=arguments.tenant_id,
                conversation_id=arguments.conversation_id,
                reason_code=arguments.reason_code,
                expected_revision=fence.expected_conversation_revision,
                idempotency_key=command.idempotency_key,
                command_fingerprint=command.canonical_fingerprint(),
                deadline_at=command.deadline_at,
                now=now,
            )
        except MutationTransientError as exc:
            raise OutboxExecutionError(
                "mark_operator_required mutation transaction conflicted"
            ) from exc
        except MutationDeadlineExpired as exc:
            raise OutboxPermanentError(
                "mark_operator_required command expired before its mutation was committed"
            ) from exc
        except MutationReplayConflict as exc:
            raise OutboxPermanentError(
                "mark_operator_required idempotency key conflicts with persisted mutation"
            ) from exc
        _assert_conversation_scope(mutation, arguments.tenant_id, arguments.conversation_id)
        if mutation.before_revision != fence.expected_conversation_revision:
            return self._receipt(
                command,
                status=ReceiptStatus.REJECTED_STALE,
                result_code="conversation_revision_is_stale",
                now=now,
            )
        if not mutation.applied:
            return self._receipt(
                command,
                status=ReceiptStatus.REJECTED_STALE,
                result_code="operator_already_required",
                now=now,
            )
        if mutation.committed_at is None or mutation.committed_at > command.deadline_at:
            raise OutboxPermanentError(
                "an operator handoff must return a pre-deadline commit time"
            )
        return self._receipt(
            command,
            status=ReceiptStatus.COMPLETED,
            result_code="operator_required",
            now=mutation.committed_at,
            after_conversation_revision=mutation.after_revision,
        )


class StoreReplyExecutor(_BaseExecutor):
    """Append one outbound reply after its committed minimum conversation fence."""

    action = ActionName.STORE_REPLY

    def __init__(self, *, replies: ReplyStorePort, binding: ActionBindingLock) -> None:
        super().__init__(binding=binding)
        self._replies = replies

    def execute(self, command: ActionCommand, *, now: datetime) -> ExecutionReceipt:
        recorder = get_flow_recorder()
        if recorder is None:
            return self._execute(command, now=now)
        trace = current_trace() or new_trace()
        receipt = recorder.observe(
            event="reply.store",
            stage="reply_store",
            operation=lambda: self._execute(command, now=now),
            trace=trace,
            fields={
                "tenant_id": command.meta.tenant_id,
                "run_id": command.meta.run_id,
                "command_id": command.command_id,
                "action_name": command.action.value,
                "dependency_fingerprint": command.dependency_fingerprint,
            },
        )
        recorder.emit(
            event="reply.store.outcome",
            stage="reply_store",
            status=receipt.status.value,
            trace=trace,
            tenant_id=command.meta.tenant_id,
            run_id=command.meta.run_id,
            command_id=command.command_id,
            receipt_id=receipt.receipt_id,
            action_name=command.action.value,
            dependency_fingerprint=command.dependency_fingerprint,
        )
        return receipt

    def _execute(self, command: ActionCommand, *, now: datetime) -> ExecutionReceipt:
        self._require_command(command)
        arguments = command.arguments
        if not isinstance(arguments, StoreReplyArgs):
            raise OutboxPermanentError("store_reply requires StoreReplyArgs")
        fence = command.revision_fence
        try:
            mutation = self._replies.store_reply(
                tenant_id=arguments.tenant_id,
                conversation_id=arguments.conversation_id,
                idempotency_key=command.idempotency_key,
                language=arguments.language,
                text=arguments.text,
                expected_revision=fence.expected_conversation_revision,
                command_fingerprint=command.canonical_fingerprint(),
                deadline_at=command.deadline_at,
                now=now,
            )
        except MutationTransientError as exc:
            raise OutboxExecutionError("store_reply mutation transaction conflicted") from exc
        except MutationDeadlineExpired as exc:
            raise OutboxPermanentError(
                "store_reply command expired before its message was committed"
            ) from exc
        except ReplyReplayConflict as exc:
            raise OutboxPermanentError(
                "store_reply idempotency key conflicts with persisted delivery"
            ) from exc
        _assert_conversation_scope(mutation, arguments.tenant_id, arguments.conversation_id)
        if mutation.before_revision < fence.expected_conversation_revision:
            return self._receipt(
                command,
                status=ReceiptStatus.REJECTED_STALE,
                result_code="conversation_revision_is_stale",
                now=now,
            )
        if not mutation.applied:
            return self._receipt(
                command,
                status=ReceiptStatus.REJECTED_STALE,
                result_code="reply_already_stored",
                now=now,
            )
        if mutation.message_id is None:
            raise OutboxPermanentError("a stored reply must return its message id")
        if mutation.committed_at is None or mutation.committed_at > command.deadline_at:
            raise OutboxPermanentError(
                "a stored reply must return a pre-deadline commit time"
            )
        return self._receipt(
            command,
            status=ReceiptStatus.COMPLETED,
            result_code="reply_stored",
            now=mutation.committed_at,
            before_conversation_revision=mutation.before_revision,
            after_conversation_revision=mutation.after_revision,
        )


class SuccessReplyDecision(ContractModel):
    """Whether a user-visible success claim is backed by a completed business receipt."""

    allowed: bool
    reason_code: ReasonCode
    receipt_status: ReceiptStatus


def decide_success_reply(
    context: RunContext,
    chain: CommandChain,
    receipt: ExecutionReceipt,
    *,
    now: datetime,
    current_conversation_revision: int,
    current_subject_revision: int,
    current_emergency_deny_epoch: int,
    evidence_items: tuple[EvidenceItem, ...] = (),
) -> SuccessReplyDecision:
    """A reply may claim success only after the business receipt says it completed."""

    try:
        assert_success_response_allowed(
            context,
            chain.verification,
            chain.proposal,
            chain.authorization,
            chain.command,
            evidence_items or chain.evidence,
            receipt,
            now,
            current_conversation_revision=current_conversation_revision,
            current_subject_revision=current_subject_revision,
            current_emergency_deny_epoch=current_emergency_deny_epoch,
            approval=chain.approval,
            approver_principal=chain.approver_principal,
        )
    except InvariantViolation:
        return SuccessReplyDecision(
            allowed=False,
            reason_code=(
                "receipt_did_not_complete"
                if receipt.status != ReceiptStatus.COMPLETED
                else "execution_chain_is_invalid"
            ),
            receipt_status=receipt.status,
        )
    return SuccessReplyDecision(
        allowed=True,
        reason_code="completed_business_receipt",
        receipt_status=receipt.status,
    )


def _blocked_reason(blocking_roles: tuple[str, ...]) -> ReasonCode:
    if BONUS_BLOCKED_ROLE in blocking_roles:
        return "bonus_blocked_role_present"
    if BONUS_REQUEST_ROLE in blocking_roles:
        return "bonus_request_already_present"
    return "bonus_request_refused"


def _assert_conversation_scope(
    mutation: ConversationMutation,
    tenant_id: str,
    conversation_id: str,
) -> None:
    if mutation.tenant_id != tenant_id or mutation.conversation_id != conversation_id:
        raise OutboxPermanentError("conversation write crossed the commanded conversation")


class InMemorySubjectRoles:
    """Process-local conditional role store used by tests and local demos."""

    def __init__(self, roles: dict[tuple[str, str], tuple[str, ...]] | None = None) -> None:
        self._roles = dict(roles or {})
        self._revisions: dict[tuple[str, str], int] = {}
        self._grants: dict[tuple[str, str], tuple[str, SubjectRoleGrant]] = {}

    def seed(
        self,
        *,
        tenant_id: str,
        subject_id: str,
        roles: tuple[str, ...],
        revision: int,
    ) -> None:
        key = (tenant_id, subject_id)
        self._roles[key] = roles
        self._revisions[key] = revision

    def roles_of(self, *, tenant_id: str, subject_id: str) -> tuple[str, ...]:
        return self._roles.get((tenant_id, subject_id), ())

    def grant_role_if_absent(
        self,
        *,
        tenant_id: str,
        subject_id: str,
        role: str,
        blocked_by: tuple[str, ...],
        expected_revision: int,
        idempotency_key: str,
        command_fingerprint: str,
        deadline_at: datetime,
        now: datetime,
    ) -> SubjectRoleGrant:
        content_fingerprint = subject_role_grant_content_fingerprint(
            tenant_id=tenant_id,
            subject_id=subject_id,
            role=role,
            blocked_by=blocked_by,
            expected_revision=expected_revision,
            command_fingerprint=command_fingerprint,
        )
        replay = self._grants.get((tenant_id, idempotency_key))
        if replay is not None:
            stored_fingerprint, outcome = replay
            if stored_fingerprint != content_fingerprint:
                raise MutationReplayConflict(
                    "role-grant idempotency key is bound to another mutation"
                )
            return outcome
        if now > deadline_at:
            raise MutationDeadlineExpired(
                "role grant cannot create a mutation after its command deadline"
            )
        key = (tenant_id, subject_id)
        current = self._roles.get(key, ())
        revision = self._revisions.get(key, expected_revision)
        blocking = tuple(item for item in blocked_by if item in current)
        if revision != expected_revision or blocking:
            return SubjectRoleGrant(
                tenant_id=tenant_id,
                subject_id=subject_id,
                granted=False,
                before_revision=revision,
                after_revision=revision,
                blocking_roles=blocking,
            )
        self._roles[key] = current + (role,)
        self._revisions[key] = revision + 1
        outcome = SubjectRoleGrant(
            tenant_id=tenant_id,
            subject_id=subject_id,
            granted=True,
            before_revision=revision,
            after_revision=revision + 1,
            committed_at=now,
        )
        self._grants[(tenant_id, idempotency_key)] = (content_fingerprint, outcome)
        return outcome
