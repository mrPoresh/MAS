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
    VerificationResult,
)
from intent_platform.domain.delivery import (
    ReplyPlan,
    VerifiedResponseDeliveryProposal,
    expected_reply_plan_id,
    expected_verified_delivery_command_id,
    expected_verified_delivery_idempotency_key,
    expected_verified_delivery_idempotency_scope,
    expected_verified_delivery_proposal_id,
)
from intent_platform.domain.enums import (
    ActionName,
    AuthorizationDecision,
    IntentId,
    RiskLevel,
    RunStatus,
    VerificationDecision,
)
from intent_platform.domain.execution import ActionCommand
from intent_platform.domain.policies import ActionPolicy
from intent_platform.domain.read_outcomes import (
    CombinedReadOnlyResponse,
    ReadOnlyRunOutcome,
    ResponseIntentPart,
)
from intent_platform.domain.state_machine import InvalidRunTransition, assert_run_transition

VERIFIED_REPLY_AUTHORIZATION_REASON = "verified_informational_response"
SAFE_CLARIFICATION_AUTHORIZATION_REASON = "verified_safe_clarification"
VERIFIED_REPLY_PLANNER_VERSION = "1.0.0"

_SUPPORTED_LANGUAGES = frozenset({"en", "pl", "de", "ru"})
_ACTION_OWNED_INTENTS = frozenset(
    {IntentId.BONUS_REQUEST, IntentId.TECHNICAL_ISSUE, IntentId.HUMAN_OPERATOR}
)
_BONUS_ELIGIBLE_REASON = "bonus.eligible_request_not_submitted"
_BONUS_SAFE_APPROVED_REASONS = frozenset({"bonus.blocked", "bonus.request_in_review"})

# These messages explicitly assert that no side effect has happened. They are
# intentionally owned by the delivery planner rather than copied from model or
# verifier output that could later become optimistic business-success text.
_SAFE_ACTION_TEXT: dict[str, dict[IntentId, str]] = {
    "en": {
        IntentId.BONUS_REQUEST: (
            "You are eligible to request the loyalty bonus, but no request has been "
            "recorded yet."
        ),
        IntentId.TECHNICAL_ISSUE: (
            "This technical issue requires a support operator, but it has not been "
            "routed yet."
        ),
        IntentId.HUMAN_OPERATOR: (
            "A support operator is required, but this request has not been routed yet."
        ),
    },
    "pl": {
        IntentId.BONUS_REQUEST: (
            "Możesz złożyć wniosek o bonus lojalnościowy, ale żaden wniosek nie został "
            "jeszcze zapisany."
        ),
        IntentId.TECHNICAL_ISSUE: (
            "Ten problem techniczny wymaga operatora pomocy, ale nie został jeszcze "
            "przekazany."
        ),
        IntentId.HUMAN_OPERATOR: (
            "Potrzebny jest operator pomocy, ale ta prośba nie została jeszcze przekazana."
        ),
    },
    "de": {
        IntentId.BONUS_REQUEST: (
            "Du kannst den Treuebonus beantragen, aber es wurde noch keine Anfrage erfasst."
        ),
        IntentId.TECHNICAL_ISSUE: (
            "Dieses technische Problem benötigt einen Support-Mitarbeiter, wurde aber "
            "noch nicht weitergeleitet."
        ),
        IntentId.HUMAN_OPERATOR: (
            "Ein Support-Mitarbeiter ist erforderlich, aber die Anfrage wurde noch nicht "
            "weitergeleitet."
        ),
    },
    "ru": {
        IntentId.BONUS_REQUEST: (
            "Вы можете подать запрос на бонус за лояльность, но запрос ещё не был "
            "зарегистрирован."
        ),
        IntentId.TECHNICAL_ISSUE: (
            "Для этой технической проблемы нужен оператор поддержки, но обращение ещё "
            "не было передано."
        ),
        IntentId.HUMAN_OPERATOR: (
            "Нужен оператор поддержки, но запрос ещё не был ему передан."
        ),
    },
}

_SAFE_CLARIFICATION_TEXT: dict[str, str] = {
    "en": "Please clarify what you need help with.",
    "pl": "Proszę doprecyzować, w czym potrzebujesz pomocy.",
    "de": "Bitte beschreibe genauer, wobei du Hilfe benötigst.",
    "ru": "Пожалуйста, уточните, с чем вам нужна помощь.",
}


class UnsafeVerifiedResponse(ValueError):
    """The verified response cannot safely authorize direct StoreReply."""


class PreparedVerifiedResponseDelivery(ContractModel):
    """One command-ready StoreReply sourced directly from a safe verified response."""

    delivery_origin: Literal["verified_response"] = "verified_response"
    context: RunContext
    verified_fence: ActiveRunFence
    verification: VerificationResult
    response: CombinedReadOnlyResponse
    reply_plan: ReplyPlan
    proposal: VerifiedResponseDeliveryProposal
    authorization: AuthorizationRecord
    commit: ActionCommitBoundary
    fence: ActiveRunFence
    commands: Annotated[tuple[ActionCommand, ...], Field(min_length=1, max_length=1)]
    model_calls: Literal[0] = 0
    read_calls: Literal[0] = 0
    state_changes_planned: Literal[1] = 1

    @property
    def command(self) -> ActionCommand:
        return self.commands[0]

    @model_validator(mode="after")
    def validate_preparation(self) -> PreparedVerifiedResponseDelivery:
        self._validate_source()
        self._validate_plan_and_proposal()
        self._validate_authorization_and_command()
        self._validate_commit()
        return self

    def _validate_source(self) -> None:
        context = self.context
        source_fence = self.verified_fence
        if (
            source_fence.tenant_id != context.tenant_id
            or source_fence.conversation_id != context.conversation_id
            or source_fence.turn_id != context.turn_id
            or source_fence.run_id != context.run_id
            or source_fence.conversation_revision != context.conversation_revision
            or source_fence.turn_high_watermark != context.conversation_revision
            or source_fence.status != RunStatus.VERIFIED
            or source_fence.action_commit is not None
        ):
            raise ValueError("verified delivery source fence contradicts its context")
        ReadOnlyRunOutcome(
            verification=self.verification,
            response=self.response,
        )
        if (
            self.verification.meta.tenant_id != context.tenant_id
            or self.verification.meta.run_id != context.run_id
            or self.response.meta.tenant_id != context.tenant_id
            or self.response.meta.run_id != context.run_id
        ):
            raise ValueError("verified delivery source crossed its run scope")

    def _validate_plan_and_proposal(self) -> None:
        context = self.context
        expected_text = safe_verified_response_text(self.response)
        expected_template = safe_verified_reply_template_ref(self.response.language)
        if (
            self.reply_plan.meta.tenant_id != context.tenant_id
            or self.reply_plan.meta.run_id != context.run_id
            or self.reply_plan.conversation_id != context.conversation_id
            or self.reply_plan.source_response_ref != self.response.to_ref()
            or self.reply_plan.template_ref != expected_template
            or self.reply_plan.language != self.response.language
            or self.reply_plan.text != expected_text
            or self.reply_plan.meta.created_at < self.response.meta.created_at
            or self.reply_plan.meta.created_at > context.deadline_at
        ):
            raise ValueError("verified reply plan contradicts its safe source response")
        proposal = self.proposal
        arguments = StoreReplyArgs(
            tenant_id=context.tenant_id,
            conversation_id=context.conversation_id,
            language=self.reply_plan.language,
            text=self.reply_plan.text,
        )
        if (
            proposal.meta.tenant_id != context.tenant_id
            or proposal.meta.run_id != context.run_id
            or proposal.meta.created_at != self.reply_plan.meta.created_at
            or proposal.action_ref != STORE_REPLY_ACTION_REF
            or proposal.arguments != arguments
            or proposal.verification_ref != self.verification.to_ref()
            or proposal.response_ref != self.response.to_ref()
            or proposal.reply_plan_ref != self.reply_plan.to_ref()
            or proposal.revision_fence != _revision_fence(context)
            or proposal.idempotency_scope
            != expected_verified_delivery_idempotency_scope(
                context,
                self.response.to_ref(),
            )
        ):
            raise ValueError("verified delivery proposal contradicts its exact source chain")

    def _validate_authorization_and_command(self) -> None:
        context = self.context
        proposal = self.proposal
        policy = _verified_delivery_policy(context, self.response)
        authorization = self.authorization
        expected_valid_until = min(
            authorization.meta.created_at
            + timedelta(seconds=policy.authorization_ttl_seconds),
            context.deadline_at,
        )
        if (
            authorization.meta.tenant_id != context.tenant_id
            or authorization.meta.run_id != context.run_id
            or authorization.meta.created_at != proposal.meta.created_at
            or authorization.proposal_ref != proposal.to_ref()
            or authorization.proposal_fingerprint != proposal.canonical_fingerprint()
            or authorization.decision != AuthorizationDecision.ALLOWED
            or authorization.policy_refs
            != (DENY_BY_DEFAULT_POLICY_REF, STORE_REPLY_POLICY_REF)
            or authorization.checked_scope != TenantScope(tenant_id=context.tenant_id)
            or authorization.checked_subject_id != context.subject_id
            or authorization.checked_revision_fence != proposal.revision_fence
            or authorization.risk_level != policy.risk_level
            or authorization.reason_codes
            != (_verified_delivery_authorization_reason(self.response),)
            or authorization.valid_until <= authorization.meta.created_at
            or authorization.valid_until != expected_valid_until
            or authorization.emergency_deny_epoch != 0
        ):
            raise ValueError("verified delivery authorization contradicts its policy")
        binding = _verified_delivery_binding(context)
        command = self.command
        if (
            command.meta.tenant_id != context.tenant_id
            or command.meta.run_id != context.run_id
            or command.meta.created_at != proposal.meta.created_at
            or command.command_id
            != expected_verified_delivery_command_id(context, proposal)
            or command.action != ActionName.STORE_REPLY
            or command.action_ref != STORE_REPLY_ACTION_REF
            or command.arguments != proposal.arguments
            or command.proposal_ref != proposal.to_ref()
            or command.authorization_ref != authorization.to_ref()
            or command.action_binding_ref != binding.binding_ref
            or command.revision_fence != proposal.revision_fence
            or command.idempotency_key
            != expected_verified_delivery_idempotency_key(context, proposal)
            or command.deadline_at != authorization.valid_until
            or command.dependency_fingerprint
            != context.dependency_lock.canonical_fingerprint()
        ):
            raise ValueError("verified StoreReply command contradicts its authority chain")

    def _validate_commit(self) -> None:
        context = self.context
        command = self.command
        expected_revision = self.verified_fence.run_revision + 3
        commit = self.commit
        if (
            commit.tenant_id != context.tenant_id
            or commit.conversation_id != context.conversation_id
            or commit.turn_id != context.turn_id
            or commit.run_id != context.run_id
            or commit.action_commit_id != _expected_commit_id(context, command)
            or commit.command_id != command.command_id
            or commit.run_revision != expected_revision
            or commit.conversation_revision != context.conversation_revision
            or commit.turn_high_watermark != context.conversation_revision
            or commit.committed_at != command.meta.created_at
        ):
            raise ValueError("verified delivery commit boundary is inconsistent")
        fence = self.fence
        if (
            fence.tenant_id != context.tenant_id
            or fence.conversation_id != context.conversation_id
            or fence.turn_id != context.turn_id
            or fence.run_id != context.run_id
            or fence.run_revision != expected_revision
            or fence.conversation_revision != context.conversation_revision
            or fence.turn_high_watermark != context.conversation_revision
            or fence.status != RunStatus.COMMAND_READY
            or fence.action_commit != commit
        ):
            raise ValueError("verified delivery fence is not command-ready")


def supports_verified_response_delivery(context: RunContext) -> bool:
    """Return false only when the scenario intentionally has no StoreReply action."""

    if STORE_REPLY_ACTION_REF not in context.dependency_lock.actions:
        return False
    _verified_delivery_binding(context)
    if (
        STORE_REPLY_POLICY_REF not in context.dependency_lock.policies
        or DENY_BY_DEFAULT_POLICY_REF not in context.dependency_lock.policies
    ):
        raise ValueError("StoreReply action is pinned without both delivery policies")
    return True


def safe_verified_response_text(response: CombinedReadOnlyResponse) -> str:
    """Return a deterministic no-success-claim projection or fail closed."""

    if response.language not in _SUPPORTED_LANGUAGES:
        raise UnsafeVerifiedResponse("verified reply language is not allowlisted")
    if _is_safe_clarification(response):
        return _SAFE_CLARIFICATION_TEXT[response.language]
    parts = tuple(_safe_part_text(response.language, part) for part in response.intent_parts)
    return "\n\n".join(parts)


def _safe_part_text(language: str, part: ResponseIntentPart) -> str:
    if part.action_executed is not False:
        raise UnsafeVerifiedResponse("read-only response claims an executed action")
    if part.intent_id == IntentId.UNKNOWN:
        raise UnsafeVerifiedResponse("unknown intent cannot authorize StoreReply")
    if part.intent_id not in _ACTION_OWNED_INTENTS:
        return part.text
    if part.intent_id in {IntentId.TECHNICAL_ISSUE, IntentId.HUMAN_OPERATOR}:
        return _SAFE_ACTION_TEXT[language][part.intent_id]
    reasons = frozenset(part.reason_codes)
    if _BONUS_ELIGIBLE_REASON in reasons:
        return _SAFE_ACTION_TEXT[language][IntentId.BONUS_REQUEST]
    if part.decision != VerificationDecision.APPROVED:
        return part.text
    if reasons.intersection(_BONUS_SAFE_APPROVED_REASONS):
        return part.text
    raise UnsafeVerifiedResponse("approved bonus response is not a known safe no-effect state")


def safe_verified_reply_template_ref(language: str) -> VersionedRef:
    if language not in _SUPPORTED_LANGUAGES:
        raise UnsafeVerifiedResponse("verified reply language is not allowlisted")
    material = "\x1f".join(
        (
            "verified-response-safe-reply",
            VERIFIED_REPLY_PLANNER_VERSION,
            language,
            *(
                _SAFE_ACTION_TEXT[language][intent]
                for intent in (
                    IntentId.BONUS_REQUEST,
                    IntentId.TECHNICAL_ISSUE,
                    IntentId.HUMAN_OPERATOR,
                )
            ),
            _SAFE_CLARIFICATION_TEXT[language],
        )
    )
    return VersionedRef(
        kind="reply-template",
        definition_id=f"verified-response-safe-{language}",
        version=VERIFIED_REPLY_PLANNER_VERSION,
        fingerprint=fingerprint_text(material),
    )


def prepare_verified_response_delivery(
    context: RunContext,
    verified_fence: ActiveRunFence,
    verification: VerificationResult,
    response: CombinedReadOnlyResponse,
    now: datetime,
) -> PreparedVerifiedResponseDelivery | None:
    """Prepare one direct informational StoreReply without I/O or model calls."""

    if not supports_verified_response_delivery(context):
        return None
    try:
        text = safe_verified_response_text(response)
    except UnsafeVerifiedResponse:
        return None
    prepared_at = _as_utc(now, label="verified delivery clock")
    if prepared_at > context.deadline_at:
        raise ValueError("verified delivery cannot be prepared after the run deadline")
    ReadOnlyRunOutcome(verification=verification, response=response)
    policy = _verified_delivery_policy(context, response)
    binding = _verified_delivery_binding(context)
    source_ref = response.to_ref()
    template_ref = safe_verified_reply_template_ref(response.language)
    plan_id = expected_reply_plan_id(
        tenant_id=context.tenant_id,
        parent_run_id=context.run_id,
        conversation_id=context.conversation_id,
        source_response_ref=source_ref,
        template_ref=template_ref,
        language=response.language,
        text=text,
    )
    reply_plan = ReplyPlan(
        meta=ArtifactMeta(
            artifact_id=plan_id,
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            created_at=prepared_at,
        ),
        plan_id=plan_id,
        conversation_id=context.conversation_id,
        source_response_ref=source_ref,
        template_ref=template_ref,
        language=response.language,
        text=text,
        text_fingerprint=fingerprint_text(text),
    )
    revision_fence = _revision_fence(context)
    arguments = StoreReplyArgs(
        tenant_id=context.tenant_id,
        conversation_id=context.conversation_id,
        language=reply_plan.language,
        text=reply_plan.text,
    )
    proposal_id = expected_verified_delivery_proposal_id(
        tenant_id=context.tenant_id,
        run_id=context.run_id,
        verification_ref=verification.to_ref(),
        response_ref=response.to_ref(),
        reply_plan_ref=reply_plan.to_ref(),
        arguments_fingerprint=arguments.canonical_fingerprint(),
    )
    proposal = VerifiedResponseDeliveryProposal(
        meta=ArtifactMeta(
            artifact_id=proposal_id,
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            created_at=prepared_at,
        ),
        proposal_id=proposal_id,
        action_ref=STORE_REPLY_ACTION_REF,
        arguments=arguments,
        verification_ref=verification.to_ref(),
        response_ref=response.to_ref(),
        reply_plan_ref=reply_plan.to_ref(),
        revision_fence=revision_fence,
        idempotency_scope=expected_verified_delivery_idempotency_scope(
            context,
            response.to_ref(),
        ),
        arguments_fingerprint=arguments.canonical_fingerprint(),
    )
    authorization = AuthorizationRecord(
        meta=ArtifactMeta(
            artifact_id=_expected_authorization_id(context, proposal),
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            created_at=prepared_at,
        ),
        authorization_id=_expected_authorization_id(context, proposal),
        proposal_ref=proposal.to_ref(),
        proposal_fingerprint=proposal.canonical_fingerprint(),
        decision=AuthorizationDecision.ALLOWED,
        policy_refs=(DENY_BY_DEFAULT_POLICY_REF, STORE_REPLY_POLICY_REF),
        checked_scope=TenantScope(tenant_id=context.tenant_id),
        checked_subject_id=context.subject_id,
        checked_revision_fence=revision_fence,
        risk_level=policy.risk_level,
        reason_codes=(_verified_delivery_authorization_reason(response),),
        valid_until=min(
            prepared_at + timedelta(seconds=policy.authorization_ttl_seconds),
            context.deadline_at,
        ),
        emergency_deny_epoch=0,
    )
    command = ActionCommand(
        meta=ArtifactMeta(
            artifact_id=expected_verified_delivery_command_id(context, proposal),
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            created_at=prepared_at,
        ),
        command_id=expected_verified_delivery_command_id(context, proposal),
        action=ActionName.STORE_REPLY,
        action_ref=STORE_REPLY_ACTION_REF,
        arguments=arguments,
        proposal_ref=proposal.to_ref(),
        authorization_ref=authorization.to_ref(),
        action_binding_ref=binding.binding_ref,
        revision_fence=revision_fence,
        idempotency_key=expected_verified_delivery_idempotency_key(context, proposal),
        deadline_at=authorization.valid_until,
        dependency_fingerprint=context.dependency_lock.canonical_fingerprint(),
    )
    proposed = _advance(verified_fence, RunStatus.PROPOSED)
    authorized = _advance(proposed, RunStatus.AUTHORIZED)
    commit_revision = authorized.run_revision + 1
    commit = ActionCommitBoundary(
        tenant_id=context.tenant_id,
        conversation_id=context.conversation_id,
        turn_id=context.turn_id,
        run_id=context.run_id,
        action_commit_id=_expected_commit_id(context, command),
        command_id=command.command_id,
        run_revision=commit_revision,
        conversation_revision=context.conversation_revision,
        turn_high_watermark=context.conversation_revision,
        committed_at=prepared_at,
    )
    fence = authorized.model_copy(
        update={
            "run_revision": commit_revision,
            "status": RunStatus.COMMAND_READY,
            "action_commit": commit,
        }
    )
    return PreparedVerifiedResponseDelivery(
        context=context,
        verified_fence=verified_fence,
        verification=verification,
        response=response,
        reply_plan=reply_plan,
        proposal=proposal,
        authorization=authorization,
        commit=commit,
        fence=fence,
        commands=(command,),
    )


def _verified_delivery_policy(
    context: RunContext,
    response: CombinedReadOnlyResponse,
) -> ActionPolicy:
    if (
        DENY_BY_DEFAULT_POLICY_REF not in context.dependency_lock.policies
        or STORE_REPLY_POLICY_REF not in context.dependency_lock.policies
        or STORE_REPLY_ACTION_REF not in context.dependency_lock.actions
    ):
        raise ValueError("default StoreReply policy and action must be pinned")
    policy = default_action_policy_catalog(context.tenant_id).policy_for(ActionName.STORE_REPLY)
    if (
        policy is None
        or policy.policy_ref != STORE_REPLY_POLICY_REF
        or policy.action_ref != STORE_REPLY_ACTION_REF
        or policy.risk_level != RiskLevel.LOW
        or policy.approval_roles
        or (
            not _is_safe_clarification(response)
            and any(
                not policy.grants_action(
                    tenant_id=context.tenant_id,
                    intent_id=part.intent_id,
                )
                for part in response.intent_parts
            )
        )
    ):
        raise ValueError("StoreReply policy does not grant the verified response intents")
    return policy


def _is_safe_clarification(response: CombinedReadOnlyResponse) -> bool:
    """Recognize only a non-handoff clarification and replace all source text."""

    return (
        response.aggregate_decision == VerificationDecision.NEEDS_CLARIFICATION
        and response.clarification_required
        and not response.handoff_required
    )


def _verified_delivery_authorization_reason(
    response: CombinedReadOnlyResponse,
) -> str:
    return (
        SAFE_CLARIFICATION_AUTHORIZATION_REASON
        if _is_safe_clarification(response)
        else VERIFIED_REPLY_AUTHORIZATION_REASON
    )


def _verified_delivery_binding(context: RunContext) -> ActionBindingLock:
    matches = tuple(
        binding
        for binding in context.dependency_lock.action_bindings
        if binding.action == ActionName.STORE_REPLY
        and binding.action_ref == STORE_REPLY_ACTION_REF
    )
    if len(matches) != 1:
        raise ValueError("exactly one pinned StoreReply binding is required")
    return matches[0]


def _revision_fence(context: RunContext) -> RevisionFence:
    return RevisionFence(
        tenant_id=context.tenant_id,
        conversation_id=context.conversation_id,
        expected_conversation_revision=context.conversation_revision,
        subject_id=context.subject_id,
        expected_subject_revision=context.subject_revision,
    )


def _expected_authorization_id(
    context: RunContext,
    proposal: VerifiedResponseDeliveryProposal,
) -> str:
    return "verified-delivery-authorization-" + fingerprint_text(
        "\x1f".join(
            (
                context.tenant_id,
                context.run_id,
                proposal.proposal_id,
                proposal.canonical_fingerprint(),
            )
        )
    )


def _expected_commit_id(context: RunContext, command: ActionCommand) -> str:
    return "action-commit-" + fingerprint_text(
        "\x1f".join((context.tenant_id, context.run_id, command.command_id))
    )


def _advance(fence: ActiveRunFence, target: RunStatus) -> ActiveRunFence:
    try:
        assert_run_transition(fence.status, target)
    except InvalidRunTransition as exc:
        raise ValueError(str(exc)) from exc
    return fence.model_copy(
        update={"status": target, "run_revision": fence.run_revision + 1}
    )


def _as_utc(value: datetime, *, label: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{label} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return value.astimezone(UTC)
