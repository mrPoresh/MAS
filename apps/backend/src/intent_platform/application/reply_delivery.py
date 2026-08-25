from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from pydantic import Field, model_validator

from intent_platform.application.default_action_policies import (
    DENY_BY_DEFAULT_POLICY_REF,
    STORE_REPLY_ACTION_REF,
    STORE_REPLY_POLICY_REF,
    default_action_policy_catalog,
)
from intent_platform.domain.assembly import ActionCommitBoundary, ActiveRunFence
from intent_platform.domain.base import (
    ArtifactMeta,
    ContractModel,
    TenantScope,
    VersionedRef,
    fingerprint_text,
)
from intent_platform.domain.context import ActionBindingLock, RunContext
from intent_platform.domain.decisions import (
    AuthorizationRecord,
    RevisionFence,
    StoreReplyArgs,
)
from intent_platform.domain.delivery import (
    DeliveryLineage,
    ReceiptBackedDeliveryProposal,
    ReplyPlan,
    ReplyText,
    expected_delivery_child_run_id,
    expected_delivery_child_turn_id,
    expected_delivery_command_id,
    expected_delivery_idempotency_key,
    expected_delivery_idempotency_scope,
    expected_delivery_proposal_id,
    expected_delivery_turn_fingerprint,
    expected_reply_plan_id,
)
from intent_platform.domain.enums import (
    ActionName,
    AuthorizationDecision,
    IntentId,
    ReceiptStatus,
    RiskLevel,
    RunStatus,
    VerificationDecision,
)
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.domain.policies import ActionPolicy
from intent_platform.domain.read_outcomes import CombinedReadOnlyResponse
from intent_platform.observability import current_trace, get_flow_recorder, new_trace

SupportedReplyLanguage = Literal["en", "pl", "de", "ru"]
SupportedBusinessAction = Literal[
    ActionName.REQUEST_BONUS,
    ActionName.MARK_OPERATOR_REQUIRED,
]

DELIVERY_DEADLINE_SECONDS = 30
DELIVERY_AUTHORIZATION_REASON = "completed_business_receipt_verified"


class DeliveryProjectionNotReadyError(ValueError):
    """The supplied projection clock has not reached its source receipt yet."""


class SuccessReplyTemplate(ContractModel):
    """One immutable, versioned entry in the final-success reply allowlist."""

    action: SupportedBusinessAction
    language: SupportedReplyLanguage
    template_ref: VersionedRef
    text: ReplyText

    @model_validator(mode="after")
    def validate_template(self) -> SuccessReplyTemplate:
        expected = _reply_template_ref(self.action, self.language, self.text)
        if self.template_ref != expected:
            raise ValueError("success reply template ref does not match its versioned text")
        return self


def _reply_template_ref(
    action: SupportedBusinessAction,
    language: SupportedReplyLanguage,
    text: str,
) -> VersionedRef:
    slug = action.value.replace("_", "-")
    return VersionedRef(
        kind="reply-template",
        definition_id=f"{slug}-success-{language}",
        version="1.0.0",
        fingerprint=fingerprint_text(
            "\x1f".join(("success-reply", "1.0.0", action.value, language, text))
        ),
    )


def _template(
    action: SupportedBusinessAction,
    language: SupportedReplyLanguage,
    text: str,
) -> SuccessReplyTemplate:
    return SuccessReplyTemplate(
        action=action,
        language=language,
        template_ref=_reply_template_ref(action, language, text),
        text=text,
    )


SUCCESS_REPLY_TEMPLATES: tuple[SuccessReplyTemplate, ...] = (
    _template(
        ActionName.REQUEST_BONUS,
        "en",
        "Your bonus request has been recorded for review.",
    ),
    _template(
        ActionName.REQUEST_BONUS,
        "pl",
        "Twój wniosek o bonus został zapisany do weryfikacji.",
    ),
    _template(
        ActionName.REQUEST_BONUS,
        "de",
        "Deine Bonusanfrage wurde zur Prüfung erfasst.",
    ),
    _template(
        ActionName.REQUEST_BONUS,
        "ru",
        "Ваш запрос на бонус зарегистрирован для проверки.",
    ),
    _template(
        ActionName.MARK_OPERATOR_REQUIRED,
        "en",
        "Your request for an operator has been recorded.",
    ),
    _template(
        ActionName.MARK_OPERATOR_REQUIRED,
        "pl",
        "Twoja prośba o kontakt z operatorem została zarejestrowana.",
    ),
    _template(
        ActionName.MARK_OPERATOR_REQUIRED,
        "de",
        "Deine Anfrage an einen Mitarbeiter wurde erfasst.",
    ),
    _template(
        ActionName.MARK_OPERATOR_REQUIRED,
        "ru",
        "Ваш запрос на связь с оператором зарегистрирован.",
    ),
)

_ACTION_INTENTS: dict[ActionName, frozenset[IntentId]] = {
    ActionName.REQUEST_BONUS: frozenset({IntentId.BONUS_REQUEST}),
    ActionName.MARK_OPERATOR_REQUIRED: frozenset(
        {IntentId.TECHNICAL_ISSUE, IntentId.HUMAN_OPERATOR}
    ),
}


def build_reply_plan(
    parent_context: RunContext,
    response: CombinedReadOnlyResponse,
    action: ActionName,
    now: datetime,
) -> ReplyPlan:
    """Fix truthful final-success text before the business receipt exists."""

    observed_at = _as_utc(now, label="reply plan clock")
    template = _success_template(action, response.language)
    if (
        response.meta.tenant_id != parent_context.tenant_id
        or response.meta.run_id != parent_context.run_id
    ):
        raise ValueError("read-only response is outside the parent run scope")
    if (
        response.verification_ref.tenant_id != parent_context.tenant_id
        or response.verification_ref.run_id != parent_context.run_id
    ):
        raise ValueError("read-only response verification is outside the parent run scope")
    if response.meta.created_at > observed_at:
        raise ValueError("reply plan cannot precede its read-only response")
    if observed_at > parent_context.deadline_at:
        raise ValueError("reply plan cannot be created after the parent deadline")
    allowed_intents = _ACTION_INTENTS[action]
    has_approved_action_intent = any(
        part.intent_id in allowed_intents
        and part.decision == VerificationDecision.APPROVED
        for part in response.intent_parts
    )
    is_committable_clarification_handoff = (
        action == ActionName.MARK_OPERATOR_REQUIRED
        and response.clarification_required
        and response.aggregate_decision == VerificationDecision.NEEDS_CLARIFICATION
    )
    if not (has_approved_action_intent or is_committable_clarification_handoff):
        raise ValueError("read-only response does not support the requested success action")

    source_ref = response.to_ref()
    plan_id = expected_reply_plan_id(
        tenant_id=parent_context.tenant_id,
        parent_run_id=parent_context.run_id,
        conversation_id=parent_context.conversation_id,
        source_response_ref=source_ref,
        template_ref=template.template_ref,
        language=template.language,
        text=template.text,
    )
    return ReplyPlan(
        meta=ArtifactMeta(
            artifact_id=plan_id,
            tenant_id=parent_context.tenant_id,
            run_id=parent_context.run_id,
            created_at=observed_at,
        ),
        plan_id=plan_id,
        conversation_id=parent_context.conversation_id,
        source_response_ref=source_ref,
        template_ref=template.template_ref,
        language=template.language,
        text=template.text,
        text_fingerprint=fingerprint_text(template.text),
    )


class PreparedDeliveryRun(ContractModel):
    """A complete command-ready child run built without I/O or model inference."""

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
    model_calls: Literal[0] = 0
    read_calls: Literal[0] = 0
    state_changes_planned: Literal[1] = 1

    @property
    def command(self) -> ActionCommand:
        return self.commands[0]

    @model_validator(mode="after")
    def validate_preparation(self) -> PreparedDeliveryRun:
        self._validate_parent_receipt()
        self._validate_child_context()
        self._validate_plan_and_proposal()
        self._validate_authorization_and_command()
        self._validate_commit_fence()
        return self

    def _validate_parent_receipt(self) -> None:
        parent = self.parent_context
        command = self.source_command
        receipt = self.source_receipt
        if command.action not in _ACTION_INTENTS:
            raise ValueError("delivery can follow only a supported business action")
        if command.command_id != command.meta.artifact_id:
            raise ValueError("source command id must match its artifact id")
        if receipt.receipt_id != receipt.meta.artifact_id:
            raise ValueError("source receipt id must match its artifact id")
        if (
            command.meta.tenant_id != parent.tenant_id
            or command.meta.run_id != parent.run_id
            or receipt.meta.tenant_id != parent.tenant_id
            or receipt.meta.run_id != parent.run_id
        ):
            raise ValueError("source command and receipt must remain in the parent run")
        if command.proposal_ref.artifact_kind != "action_proposal":
            raise ValueError("source command must reference a business action proposal")
        if command.authorization_ref.artifact_kind != "authorization_record":
            raise ValueError("source command must reference an authorization record")
        if any(
            ref.tenant_id != parent.tenant_id or ref.run_id != parent.run_id
            for ref in (command.proposal_ref, command.authorization_ref)
        ):
            raise ValueError("source command authority refs crossed the parent run scope")
        if receipt.status != ReceiptStatus.COMPLETED:
            raise ValueError("delivery requires a completed business receipt")
        if receipt.command_ref != command.to_ref():
            raise ValueError("source receipt attests another business command")
        if (
            receipt.idempotency_key != command.idempotency_key
            or receipt.action_binding_ref != command.action_binding_ref
        ):
            raise ValueError("source receipt does not match the business command")
        expected_fence = _revision_fence(parent)
        if command.revision_fence != expected_fence:
            raise ValueError("source command fence differs from the parent context")
        if command.dependency_fingerprint != parent.dependency_lock.canonical_fingerprint():
            raise ValueError("source command dependency fingerprint mismatch")
        if command.deadline_at > parent.deadline_at:
            raise ValueError("source command deadline exceeds the parent deadline")
        if command.meta.created_at > receipt.meta.created_at:
            raise ValueError("source receipt cannot precede its command")
        if receipt.meta.created_at > command.deadline_at:
            raise ValueError("source receipt completed after the business command deadline")
        if (
            receipt.before_subject_revision != parent.subject_revision
            or receipt.before_conversation_revision != parent.conversation_revision
        ):
            raise ValueError("source receipt starts from other parent revisions")
        if command.action == ActionName.REQUEST_BONUS:
            valid_revisions = (
                receipt.after_subject_revision == receipt.before_subject_revision + 1
                and receipt.after_conversation_revision
                == receipt.before_conversation_revision
            )
        else:
            valid_revisions = (
                receipt.after_subject_revision == receipt.before_subject_revision
                and receipt.after_conversation_revision
                == receipt.before_conversation_revision + 1
            )
        if not valid_revisions:
            raise ValueError("completed business receipt has invalid action revisions")
        _require_exact_binding(parent, command, receipt)

    def _validate_child_context(self) -> None:
        parent = self.parent_context
        child = self.child_context
        lineage = self.lineage
        if (
            child.tenant_id != parent.tenant_id
            or child.subject_id != parent.subject_id
            or child.conversation_id != parent.conversation_id
        ):
            raise ValueError("delivery child changed the parent tenant scope")
        if child.run_id == parent.run_id or child.turn_id == parent.turn_id:
            raise ValueError("delivery child cannot reuse parent run or turn identity")
        if (
            lineage.tenant_id != parent.tenant_id
            or lineage.parent_run_id != parent.run_id
            or lineage.parent_turn_id != parent.turn_id
            or lineage.parent_command_ref != self.source_command.to_ref()
            or lineage.source_receipt_ref != self.source_receipt.to_ref()
            or lineage.child_run_id != child.run_id
            or lineage.child_turn_id != child.turn_id
        ):
            raise ValueError("delivery lineage does not match its parent and child")
        if (
            child.conversation_revision
            != self.source_receipt.after_conversation_revision
            or child.subject_revision != self.source_receipt.after_subject_revision
        ):
            raise ValueError("delivery child must start at the receipt revisions")
        if (
            child.scenario_ref != parent.scenario_ref
            or child.dependency_lock != parent.dependency_lock
            or child.limits != parent.limits
        ):
            raise ValueError("delivery child must retain parent pins and ceilings")
        if child.limits.max_state_changing_actions != 1:
            raise ValueError("delivery child must allow exactly one state change")
        if child.turn_fingerprint != expected_delivery_turn_fingerprint(
            lineage, self.reply_plan
        ):
            raise ValueError("delivery child turn fingerprint is not deterministic")

    def _validate_plan_and_proposal(self) -> None:
        parent = self.parent_context
        child = self.child_context
        plan = self.reply_plan
        proposal = self.proposal
        template = _success_template(self.source_command.action, plan.language)
        if (
            plan.meta.tenant_id != parent.tenant_id
            or plan.meta.run_id != parent.run_id
            or plan.conversation_id != parent.conversation_id
            or plan.source_response_ref.tenant_id != parent.tenant_id
            or plan.source_response_ref.run_id != parent.run_id
        ):
            raise ValueError("reply plan is outside the parent conversation")
        if plan.template_ref != template.template_ref or plan.text != template.text:
            raise ValueError("reply plan does not use the allowlisted action template")
        if plan.meta.created_at > self.source_receipt.meta.created_at:
            raise ValueError("reply plan must be fixed before the source receipt")
        prepared_at = proposal.meta.created_at
        if prepared_at < self.source_receipt.meta.created_at:
            raise ValueError("delivery proposal cannot precede its source receipt")
        if child.deadline_at != prepared_at + timedelta(seconds=DELIVERY_DEADLINE_SECONDS):
            raise ValueError("delivery child deadline is not exactly bounded")
        if (
            proposal.meta.tenant_id != child.tenant_id
            or proposal.meta.run_id != child.run_id
        ):
            raise ValueError("delivery proposal is outside the child run")
        if (
            proposal.action_ref != STORE_REPLY_ACTION_REF
            or proposal.reply_plan_ref != plan.to_ref()
            or proposal.source_receipt_ref != self.source_receipt.to_ref()
            or proposal.source_receipt_fingerprint
            != self.source_receipt.canonical_fingerprint()
        ):
            raise ValueError("delivery proposal changed its receipt-backed authority")
        expected_arguments = StoreReplyArgs(
            tenant_id=child.tenant_id,
            conversation_id=child.conversation_id,
            language=plan.language,
            text=plan.text,
        )
        if (
            proposal.arguments != expected_arguments
            or proposal.arguments_fingerprint
            != expected_arguments.canonical_fingerprint()
            or proposal.revision_fence != _revision_fence(child)
        ):
            raise ValueError("delivery proposal changed the fixed reply or revision fence")
        if proposal.idempotency_scope != expected_delivery_idempotency_scope(
            child, self.lineage
        ):
            raise ValueError("delivery proposal idempotency scope is not receipt-backed")

    def _validate_authorization_and_command(self) -> None:
        child = self.child_context
        proposal = self.proposal
        authorization = self.authorization
        command = self.command
        policy = _delivery_policy(child)
        if authorization.authorization_id != authorization.meta.artifact_id:
            raise ValueError("delivery authorization id must match its artifact id")
        if (
            authorization.meta.tenant_id != child.tenant_id
            or authorization.meta.run_id != child.run_id
            or authorization.proposal_ref != proposal.to_ref()
            or authorization.proposal_fingerprint != proposal.canonical_fingerprint()
        ):
            raise ValueError("delivery authorization does not match its proposal")
        if (
            authorization.decision != AuthorizationDecision.ALLOWED
            or authorization.policy_refs
            != (DENY_BY_DEFAULT_POLICY_REF, STORE_REPLY_POLICY_REF)
            or authorization.risk_level != RiskLevel.LOW
            or authorization.reason_codes != (DELIVERY_AUTHORIZATION_REASON,)
            or authorization.emergency_deny_epoch != 0
        ):
            raise ValueError("delivery authorization is not the allowlisted low-risk policy")
        if (
            authorization.checked_scope != TenantScope(tenant_id=child.tenant_id)
            or authorization.checked_subject_id != child.subject_id
            or authorization.checked_revision_fence != proposal.revision_fence
        ):
            raise ValueError("delivery authorization checked another scope or revision")
        prepared_at = proposal.meta.created_at
        if (
            authorization.meta.created_at != prepared_at
            or authorization.valid_until
            != prepared_at + timedelta(seconds=policy.authorization_ttl_seconds)
        ):
            raise ValueError("delivery authorization timing differs from its pinned policy")
        if command.command_id != command.meta.artifact_id:
            raise ValueError("delivery command id must match its artifact id")
        if (
            command.meta.tenant_id != child.tenant_id
            or command.meta.run_id != child.run_id
            or command.meta.created_at != prepared_at
            or command.action != ActionName.STORE_REPLY
            or command.action_ref != STORE_REPLY_ACTION_REF
            or command.arguments != proposal.arguments
            or command.proposal_ref != proposal.to_ref()
            or command.authorization_ref != authorization.to_ref()
            or command.revision_fence != proposal.revision_fence
        ):
            raise ValueError("delivery command changed its authorized proposal")
        binding = _delivery_binding(child)
        if command.action_binding_ref != binding.binding_ref:
            raise ValueError("delivery command uses another pinned binding")
        if command.idempotency_key != expected_delivery_idempotency_key(child, proposal):
            raise ValueError("delivery command idempotency key is not deterministic")
        if command.command_id != expected_delivery_command_id(child, proposal):
            raise ValueError("delivery command id is not deterministic")
        if command.deadline_at != child.deadline_at:
            raise ValueError("delivery command must use the bounded child deadline")
        if command.deadline_at > authorization.valid_until:
            raise ValueError("delivery command outlives its authorization")
        if command.dependency_fingerprint != child.dependency_lock.canonical_fingerprint():
            raise ValueError("delivery command dependency fingerprint mismatch")

    def _validate_commit_fence(self) -> None:
        child = self.child_context
        command = self.command
        commit = self.commit
        fence = self.child_fence
        expected_commit_id = _expected_commit_id(child, command)
        if (
            commit.tenant_id != child.tenant_id
            or commit.conversation_id != child.conversation_id
            or commit.turn_id != child.turn_id
            or commit.run_id != child.run_id
            or commit.action_commit_id != expected_commit_id
            or commit.command_id != command.command_id
            or commit.run_revision != 1
            or commit.conversation_revision != child.conversation_revision
            or commit.turn_high_watermark != child.conversation_revision
            or commit.committed_at != self.proposal.meta.created_at
        ):
            raise ValueError("delivery commit is not the exact deterministic child boundary")
        if (
            fence.tenant_id != child.tenant_id
            or fence.conversation_id != child.conversation_id
            or fence.turn_id != child.turn_id
            or fence.run_id != child.run_id
            or fence.run_revision != commit.run_revision
            or fence.conversation_revision != child.conversation_revision
            or fence.turn_high_watermark != child.conversation_revision
            or fence.status != RunStatus.COMMAND_READY
            or fence.action_commit != commit
        ):
            raise ValueError("prepared delivery child must be exactly command-ready")


def prepare_receipt_backed_delivery(
    parent_context: RunContext,
    reply_plan: ReplyPlan,
    source_command: ActionCommand,
    source_receipt: ExecutionReceipt,
    now: datetime,
) -> PreparedDeliveryRun:
    """Build one deterministic, command-ready delivery child without performing I/O."""

    recorder = get_flow_recorder()
    if recorder is None:
        return _prepare_receipt_backed_delivery(
            parent_context,
            reply_plan,
            source_command,
            source_receipt,
            now,
        )
    trace = current_trace() or new_trace()
    prepared = recorder.observe(
        event="delivery.project",
        stage="delivery_projection",
        operation=lambda: _prepare_receipt_backed_delivery(
            parent_context,
            reply_plan,
            source_command,
            source_receipt,
            now,
        ),
        trace=trace,
        fields={
            "tenant_id": parent_context.tenant_id,
            "conversation_id": parent_context.conversation_id,
            "turn_id": parent_context.turn_id,
            "run_id": parent_context.run_id,
            "command_id": source_command.command_id,
            "receipt_id": source_receipt.receipt_id,
            "response_refs": (reply_plan.meta.artifact_id,),
            "dependency_fingerprint": parent_context.dependency_lock.canonical_fingerprint(),
        },
    )
    recorder.emit(
        event="delivery.project.outcome",
        stage="delivery_projection",
        status="completed",
        trace=trace,
        tenant_id=prepared.child_context.tenant_id,
        conversation_id=prepared.child_context.conversation_id,
        turn_id=prepared.child_context.turn_id,
        run_id=prepared.child_context.run_id,
        proposal_id=prepared.proposal.proposal_id,
        authorization_id=prepared.authorization.authorization_id,
        command_id=prepared.command.command_id,
        receipt_id=source_receipt.receipt_id,
        response_refs=(prepared.reply_plan.meta.artifact_id,),
        authorization_decision=prepared.authorization.decision.value,
        action_name=prepared.command.action.value,
        policy_refs=tuple(
            _telemetry_ref(item) for item in prepared.authorization.policy_refs
        ),
        dependency_fingerprint=prepared.child_context.dependency_lock.canonical_fingerprint(),
    )
    return prepared


def _prepare_receipt_backed_delivery(
    parent_context: RunContext,
    reply_plan: ReplyPlan,
    source_command: ActionCommand,
    source_receipt: ExecutionReceipt,
    now: datetime,
) -> PreparedDeliveryRun:

    prepared_at = _as_utc(now, label="delivery preparation clock")
    if source_command.action not in _ACTION_INTENTS:
        raise ValueError("StoreReply and unsupported actions cannot spawn delivery children")
    if source_receipt.status != ReceiptStatus.COMPLETED:
        raise ValueError("delivery preparation requires a completed source receipt")
    if prepared_at < source_receipt.meta.created_at:
        raise DeliveryProjectionNotReadyError(
            "delivery preparation cannot precede its source receipt"
        )
    binding = _delivery_binding(parent_context)
    policy = _delivery_policy(parent_context)

    parent_command_ref = source_command.to_ref()
    source_receipt_ref = source_receipt.to_ref()
    child_run_id = expected_delivery_child_run_id(
        tenant_id=parent_context.tenant_id,
        parent_run_id=parent_context.run_id,
        parent_turn_id=parent_context.turn_id,
        parent_command_ref=parent_command_ref,
        source_receipt_ref=source_receipt_ref,
    )
    child_turn_id = expected_delivery_child_turn_id(
        tenant_id=parent_context.tenant_id,
        parent_run_id=parent_context.run_id,
        parent_turn_id=parent_context.turn_id,
        parent_command_ref=parent_command_ref,
        source_receipt_ref=source_receipt_ref,
    )
    lineage = DeliveryLineage(
        tenant_id=parent_context.tenant_id,
        parent_run_id=parent_context.run_id,
        parent_turn_id=parent_context.turn_id,
        parent_command_ref=parent_command_ref,
        source_receipt_ref=source_receipt_ref,
        child_run_id=child_run_id,
        child_turn_id=child_turn_id,
    )
    child_context = RunContext(
        tenant_id=parent_context.tenant_id,
        subject_id=parent_context.subject_id,
        conversation_id=parent_context.conversation_id,
        turn_id=child_turn_id,
        turn_fingerprint=expected_delivery_turn_fingerprint(lineage, reply_plan),
        run_id=child_run_id,
        conversation_revision=source_receipt.after_conversation_revision,
        subject_revision=source_receipt.after_subject_revision,
        scenario_ref=parent_context.scenario_ref,
        dependency_lock=parent_context.dependency_lock,
        limits=parent_context.limits,
        deadline_at=prepared_at + timedelta(seconds=DELIVERY_DEADLINE_SECONDS),
    )
    revision_fence = _revision_fence(child_context)
    arguments = StoreReplyArgs(
        tenant_id=child_context.tenant_id,
        conversation_id=child_context.conversation_id,
        language=reply_plan.language,
        text=reply_plan.text,
    )
    arguments_fingerprint = arguments.canonical_fingerprint()
    proposal_id = expected_delivery_proposal_id(
        tenant_id=child_context.tenant_id,
        child_run_id=child_context.run_id,
        source_receipt_ref=source_receipt_ref,
        reply_plan_ref=reply_plan.to_ref(),
        arguments_fingerprint=arguments_fingerprint,
    )
    proposal = ReceiptBackedDeliveryProposal(
        meta=ArtifactMeta(
            artifact_id=proposal_id,
            tenant_id=child_context.tenant_id,
            run_id=child_context.run_id,
            created_at=prepared_at,
        ),
        proposal_id=proposal_id,
        action_ref=STORE_REPLY_ACTION_REF,
        arguments=arguments,
        reply_plan_ref=reply_plan.to_ref(),
        source_receipt_ref=source_receipt_ref,
        source_receipt_fingerprint=source_receipt.canonical_fingerprint(),
        revision_fence=revision_fence,
        idempotency_scope=expected_delivery_idempotency_scope(child_context, lineage),
        arguments_fingerprint=arguments_fingerprint,
    )
    authorization_id = _expected_authorization_id(child_context, proposal)
    authorization = AuthorizationRecord(
        meta=ArtifactMeta(
            artifact_id=authorization_id,
            tenant_id=child_context.tenant_id,
            run_id=child_context.run_id,
            created_at=prepared_at,
        ),
        authorization_id=authorization_id,
        proposal_ref=proposal.to_ref(),
        proposal_fingerprint=proposal.canonical_fingerprint(),
        decision=AuthorizationDecision.ALLOWED,
        policy_refs=(DENY_BY_DEFAULT_POLICY_REF, STORE_REPLY_POLICY_REF),
        checked_scope=TenantScope(tenant_id=child_context.tenant_id),
        checked_subject_id=child_context.subject_id,
        checked_revision_fence=revision_fence,
        risk_level=policy.risk_level,
        reason_codes=(DELIVERY_AUTHORIZATION_REASON,),
        valid_until=prepared_at + timedelta(seconds=policy.authorization_ttl_seconds),
        emergency_deny_epoch=0,
    )
    command_id = expected_delivery_command_id(child_context, proposal)
    command = ActionCommand(
        meta=ArtifactMeta(
            artifact_id=command_id,
            tenant_id=child_context.tenant_id,
            run_id=child_context.run_id,
            created_at=prepared_at,
        ),
        command_id=command_id,
        action=ActionName.STORE_REPLY,
        action_ref=STORE_REPLY_ACTION_REF,
        arguments=arguments,
        proposal_ref=proposal.to_ref(),
        authorization_ref=authorization.to_ref(),
        action_binding_ref=binding.binding_ref,
        revision_fence=revision_fence,
        idempotency_key=expected_delivery_idempotency_key(child_context, proposal),
        deadline_at=child_context.deadline_at,
        dependency_fingerprint=child_context.dependency_lock.canonical_fingerprint(),
    )
    commit = ActionCommitBoundary(
        tenant_id=child_context.tenant_id,
        conversation_id=child_context.conversation_id,
        turn_id=child_context.turn_id,
        run_id=child_context.run_id,
        action_commit_id=_expected_commit_id(child_context, command),
        command_id=command.command_id,
        run_revision=1,
        conversation_revision=child_context.conversation_revision,
        turn_high_watermark=child_context.conversation_revision,
        committed_at=prepared_at,
    )
    child_fence = ActiveRunFence(
        tenant_id=child_context.tenant_id,
        conversation_id=child_context.conversation_id,
        turn_id=child_context.turn_id,
        run_id=child_context.run_id,
        run_revision=1,
        conversation_revision=child_context.conversation_revision,
        turn_high_watermark=child_context.conversation_revision,
        status=RunStatus.COMMAND_READY,
        action_commit=commit,
    )
    return PreparedDeliveryRun(
        parent_context=parent_context,
        child_context=child_context,
        lineage=lineage,
        reply_plan=reply_plan,
        source_command=source_command,
        source_receipt=source_receipt,
        proposal=proposal,
        authorization=authorization,
        commit=commit,
        child_fence=child_fence,
        commands=(command,),
    )


def _success_template(action: ActionName, language: str) -> SuccessReplyTemplate:
    match = next(
        (
            template
            for template in SUCCESS_REPLY_TEMPLATES
            if template.action == action and template.language == language
        ),
        None,
    )
    if match is None:
        if action not in _ACTION_INTENTS:
            raise ValueError("action has no final-success reply template")
        raise ValueError("reply language is not allowlisted")
    return match


def _telemetry_ref(ref: VersionedRef) -> str:
    return f"{ref.kind}.{ref.fingerprint}"


def _delivery_policy(context: RunContext) -> ActionPolicy:
    if (
        DENY_BY_DEFAULT_POLICY_REF not in context.dependency_lock.policies
        or STORE_REPLY_POLICY_REF not in context.dependency_lock.policies
        or STORE_REPLY_ACTION_REF not in context.dependency_lock.actions
    ):
        raise ValueError("default StoreReply policy and action must be pinned")
    policy = default_action_policy_catalog(context.tenant_id).policy_for(
        ActionName.STORE_REPLY
    )
    if (
        policy is None
        or policy.policy_ref != STORE_REPLY_POLICY_REF
        or policy.action_ref != STORE_REPLY_ACTION_REF
        or policy.risk_level != RiskLevel.LOW
        or policy.approval_roles
    ):
        raise ValueError("default StoreReply policy is not low-risk and approval-free")
    return policy


def _delivery_binding(context: RunContext) -> ActionBindingLock:
    matches = tuple(
        binding
        for binding in context.dependency_lock.action_bindings
        if binding.action == ActionName.STORE_REPLY
        and binding.action_ref == STORE_REPLY_ACTION_REF
    )
    if len(matches) != 1:
        raise ValueError("exactly one pinned default StoreReply binding is required")
    return matches[0]


def _require_exact_binding(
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
        raise ValueError("source command requires exactly one pinned action binding")
    binding = matches[0]
    if binding.action != command.action or binding.action_ref != command.action_ref:
        raise ValueError("source command differs from its pinned action binding")
    if receipt.executor_ref != binding.executor_ref:
        raise ValueError("source receipt differs from its pinned executor")
    return binding


def _revision_fence(context: RunContext) -> RevisionFence:
    return RevisionFence(
        tenant_id=context.tenant_id,
        conversation_id=context.conversation_id,
        expected_conversation_revision=context.conversation_revision,
        subject_id=context.subject_id,
        expected_subject_revision=context.subject_revision,
    )


def _expected_authorization_id(
    child_context: RunContext,
    proposal: ReceiptBackedDeliveryProposal,
) -> str:
    return "delivery-authorization-" + fingerprint_text(
        "\x1f".join(
            (
                child_context.tenant_id,
                child_context.run_id,
                proposal.proposal_id,
                proposal.canonical_fingerprint(),
            )
        )
    )


def _expected_commit_id(child_context: RunContext, command: ActionCommand) -> str:
    return "action-commit-" + fingerprint_text(
        "\x1f".join((child_context.tenant_id, child_context.run_id, command.command_id))
    )


def _as_utc(value: datetime, *, label: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{label} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return value.astimezone(UTC)
