from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import model_validator

from intent_platform.application.action_commit import (
    ActionCommitDecision,
    ActionCommitDisposition,
    ActionCommitGate,
    CommandChain,
)
from intent_platform.application.action_proposer import (
    ActionProposer,
    ProposalDisposition,
    ProposedAction,
    evidence_refs_of,
)
from intent_platform.application.clarification_handoff import ClarificationHandoffMaterial
from intent_platform.application.policy_engine import DenyByDefaultPolicyEngine
from intent_platform.domain.assembly import ActiveRunFence
from intent_platform.domain.base import (
    ArtifactMeta,
    ArtifactRef,
    ContractModel,
    OpaqueId,
    ReasonCode,
    VersionedRef,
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
from intent_platform.domain.enums import ActionName, AuthorizationDecision, IntentId, RunStatus
from intent_platform.domain.evidence import EvidenceItem
from intent_platform.domain.execution import ActionCommand
from intent_platform.domain.inference import UnderstandingResult
from intent_platform.domain.invariants import (
    InvariantViolation,
    assert_understanding_budget,
    expected_idempotency_key,
)
from intent_platform.domain.state_machine import InvalidRunTransition, assert_run_transition
from intent_platform.observability import (
    TraceContext,
    current_trace,
    get_flow_recorder,
    new_trace,
)


class ActionPipelineError(RuntimeError):
    """The pipeline was given inputs it cannot safely reason about."""


class ActionPipelineDisposition(StrEnum):
    NO_ACTION = "no_action"
    DENIED = "denied"
    APPROVAL_REQUIRED = "approval_required"
    COMMIT_REFUSED = "commit_refused"
    ENQUEUED = "enqueued"


class ActionPreviewDisposition(StrEnum):
    """The action decision visible before any commit boundary is consulted."""

    NO_ACTION = "no_action"
    DENIED = "denied"
    APPROVAL_REQUIRED = "approval_required"
    AUTHORIZED = "authorized"


class ActionSourceKind(StrEnum):
    RUNTIME_VERIFICATION = "runtime_verification"
    CLARIFICATION_HANDOFF = "clarification_handoff"


class ActionPipelinePreview(ContractModel):
    """Typed dry-run result which can never represent execution or persistence."""

    disposition: ActionPreviewDisposition
    reason_code: ReasonCode
    tenant_id: OpaqueId
    run_id: OpaqueId
    run_fence: ActiveRunFence
    proposal: ActionProposal | None = None
    authorization: AuthorizationRecord | None = None
    dry_run: Literal[True] = True
    commit_attempted: Literal[False] = False
    command_prepared: Literal[False] = False
    receipt_created: Literal[False] = False

    @model_validator(mode="after")
    def validate_preview(self) -> ActionPipelinePreview:
        if (
            self.run_fence.tenant_id != self.tenant_id
            or self.run_fence.run_id != self.run_id
        ):
            raise ValueError("action preview fence is outside its declared run")
        if self.disposition == ActionPreviewDisposition.NO_ACTION:
            if self.proposal is not None or self.authorization is not None:
                raise ValueError("a no-action preview cannot carry action artifacts")
            if self.run_fence.status != RunStatus.VERIFIED:
                raise ValueError("a no-action preview must keep the verified fence")
            return self
        if self.proposal is None or self.authorization is None:
            raise ValueError("an action preview requires proposal and authorization")
        decision_matches = (
            self.authorization.decision
            in {
                AuthorizationDecision.DENIED,
                AuthorizationDecision.EXPIRED,
                AuthorizationDecision.REVOKED,
            }
            if self.disposition == ActionPreviewDisposition.DENIED
            else self.authorization.decision
            == (
                AuthorizationDecision.APPROVAL_REQUIRED
                if self.disposition == ActionPreviewDisposition.APPROVAL_REQUIRED
                else AuthorizationDecision.ALLOWED
            )
        )
        if not decision_matches:
            raise ValueError("preview disposition contradicts authorization")
        expected_status = (
            RunStatus.AWAITING_APPROVAL
            if self.disposition == ActionPreviewDisposition.APPROVAL_REQUIRED
            else (
                RunStatus.AUTHORIZED
                if self.disposition == ActionPreviewDisposition.AUTHORIZED
                else RunStatus.PROPOSED
            )
        )
        if self.run_fence.status != expected_status:
            raise ValueError("preview disposition contradicts its run fence")
        return self


class ActionPipelineOutcome(ContractModel):
    """Everything one run produced on the action path, in audit order."""

    disposition: ActionPipelineDisposition
    reason_code: ReasonCode
    tenant_id: OpaqueId
    run_id: OpaqueId
    run_fence: ActiveRunFence
    source_kind: ActionSourceKind | None = None
    source_verification_ref: ArtifactRef | None = None
    proposal: ActionProposal | None = None
    authorization: AuthorizationRecord | None = None
    commit: ActionCommitDecision | None = None
    command: ActionCommand | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> ActionPipelineOutcome:
        if (
            self.run_fence.tenant_id != self.tenant_id
            or self.run_fence.run_id != self.run_id
        ):
            raise ValueError("action outcome fence is outside its declared run")
        if self.disposition == ActionPipelineDisposition.NO_ACTION:
            if self.proposal is not None or self.authorization is not None:
                raise ValueError("a no-action run cannot carry a proposal or authorization")
            if self.source_kind is not None or self.source_verification_ref is not None:
                raise ValueError("a no-action run cannot name an action source")
            return self
        if self.proposal is None:
            raise ValueError("every action disposition requires its proposal")
        if self.authorization is None:
            raise ValueError("every action disposition requires its authorization")
        if self.source_kind is None or self.source_verification_ref is None:
            raise ValueError("every action disposition requires its exact verification source")
        scope = (self.tenant_id, self.run_id)
        if (
            (self.proposal.meta.tenant_id, self.proposal.meta.run_id) != scope
            or (
                self.authorization.meta.tenant_id,
                self.authorization.meta.run_id,
            )
            != scope
            or (
                self.source_verification_ref.tenant_id,
                self.source_verification_ref.run_id,
            )
            != scope
        ):
            raise ValueError("action artifacts are outside the declared run")
        if self.source_kind == ActionSourceKind.CLARIFICATION_HANDOFF and (
            self.proposal.action != ActionName.MARK_OPERATOR_REQUIRED
            or self.proposal.intent_id != IntentId.HUMAN_OPERATOR
        ):
            raise ValueError("clarification handoff source can only mark an operator required")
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


@dataclass(frozen=True, slots=True)
class _PrecommitDecision:
    preview: ActionPipelinePreview
    acting_verification: VerificationResult | None
    supporting_evidence: tuple[EvidenceItem, ...]
    source_kind: ActionSourceKind
    source_verification_ref: ArtifactRef
    telemetry_fields: Mapping[str, object]
    trace: TraceContext


class ActionPipeline:
    """Prepare one verified run for an atomic run-and-command commit.

    Nothing here consults the model. The proposal is derived from Evidence, the
    risk and the grant come from the pinned policy, the commit boundary re-reads
    live state, and only then is a command prepared. Persistence deliberately
    belongs to the run repository: the run, its command, clarification state,
    and sealed-turn stamp must share one transaction so no executable orphan
    command can survive a failed run commit. Every step that stops short of a
    prepared command produces a recorded reason rather than a silent no-op.
    """

    def __init__(
        self,
        *,
        proposer: ActionProposer,
        engine: DenyByDefaultPolicyEngine,
        gate: ActionCommitGate,
    ) -> None:
        self._proposer = proposer
        self._engine = engine
        self._gate = gate

    def run(
        self,
        context: RunContext,
        verification: VerificationResult,
        evidence_items: tuple[EvidenceItem, ...],
        *,
        understanding: UnderstandingResult,
        active_run: ActiveRunFence,
        now: datetime,
        approval: ApprovalRecord | None = None,
        approver_principal: ApproverPrincipal | None = None,
    ) -> ActionPipelineOutcome:
        decision = self._precommit(
            context,
            verification,
            evidence_items,
            understanding=understanding,
            active_run=active_run,
            now=now,
            approval=approval,
            approver_principal=approver_principal,
        )
        return self._run_precommitted(
            context,
            decision,
            now=now,
            approval=approval,
            approver_principal=approver_principal,
        )

    def run_clarification_handoff(
        self,
        context: RunContext,
        material: ClarificationHandoffMaterial,
        *,
        active_run: ActiveRunFence,
        now: datetime,
        approval: ApprovalRecord | None = None,
        approver_principal: ApproverPrincipal | None = None,
    ) -> ActionPipelineOutcome:
        """Commit only an exact deterministic third-strike operator handoff."""

        decision = self._precommit_clarification_handoff(
            context,
            material,
            active_run=active_run,
            now=now,
            approval=approval,
            approver_principal=approver_principal,
        )
        return self._run_precommitted(
            context,
            decision,
            now=now,
            approval=approval,
            approver_principal=approver_principal,
        )

    def _run_precommitted(
        self,
        context: RunContext,
        decision: _PrecommitDecision,
        *,
        now: datetime,
        approval: ApprovalRecord | None,
        approver_principal: ApproverPrincipal | None,
    ) -> ActionPipelineOutcome:
        preview = decision.preview
        if preview.disposition != ActionPreviewDisposition.AUTHORIZED:
            return ActionPipelineOutcome(
                disposition=ActionPipelineDisposition(preview.disposition.value),
                reason_code=preview.reason_code,
                tenant_id=preview.tenant_id,
                run_id=preview.run_id,
                run_fence=preview.run_fence,
                proposal=preview.proposal,
                authorization=preview.authorization,
                source_kind=(
                    None if preview.proposal is None else decision.source_kind
                ),
                source_verification_ref=(
                    None
                    if preview.proposal is None
                    else decision.source_verification_ref
                ),
            )
        proposal = preview.proposal
        authorization = preview.authorization
        acting_verification = decision.acting_verification
        assert (
            proposal is not None
            and authorization is not None
            and acting_verification is not None
        )
        authorized_fence = preview.run_fence

        command = _build_command(
            context,
            proposal,
            authorization,
            now=now,
        )
        chain = CommandChain(
            verification=acting_verification,
            proposal=proposal,
            authorization=authorization,
            command=command,
            evidence=decision.supporting_evidence,
            approval=approval,
            approver_principal=approver_principal,
        )
        recorder = get_flow_recorder()
        common = decision.telemetry_fields
        trace = decision.trace
        commit = (
            recorder.observe(
                event="action.enqueue",
                stage="enqueue",
                operation=lambda: self._gate.commit(
                    context,
                    chain,
                    active_run=authorized_fence,
                    now=now,
                ),
                trace=trace,
                fields={
                    **common,
                    "proposal_id": proposal.proposal_id,
                    "authorization_id": authorization.authorization_id,
                    "command_id": command.command_id,
                    "action_name": command.action.value,
                },
            )
            if recorder is not None
            else self._gate.commit(context, chain, active_run=authorized_fence, now=now)
        )
        if commit.disposition != ActionCommitDisposition.COMMITTED:
            return ActionPipelineOutcome(
                disposition=ActionPipelineDisposition.COMMIT_REFUSED,
                reason_code=commit.reason_code,
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                run_fence=authorized_fence,
                proposal=proposal,
                authorization=authorization,
                source_kind=decision.source_kind,
                source_verification_ref=decision.source_verification_ref,
                commit=commit,
            )
        assert commit.committed_fence is not None

        if recorder is not None:
            recorder.emit_metadata(
                event="action.enqueue.outcome",
                stage="enqueue",
                status="enqueued",
                trace=trace,
                fields={
                    **common,
                    "proposal_id": proposal.proposal_id,
                    "authorization_id": authorization.authorization_id,
                    "command_id": command.command_id,
                    "authorization_decision": authorization.decision.value,
                    "action_name": command.action.value,
                },
            )

        return ActionPipelineOutcome(
            disposition=ActionPipelineDisposition.ENQUEUED,
            reason_code=commit.reason_code,
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            run_fence=commit.committed_fence,
            proposal=proposal,
            authorization=authorization,
            source_kind=decision.source_kind,
            source_verification_ref=decision.source_verification_ref,
            commit=commit,
            command=command,
        )

    def preview(
        self,
        context: RunContext,
        verification: VerificationResult,
        evidence_items: tuple[EvidenceItem, ...],
        *,
        understanding: UnderstandingResult,
        active_run: ActiveRunFence,
        now: datetime,
        approval: ApprovalRecord | None = None,
        approver_principal: ApproverPrincipal | None = None,
    ) -> ActionPipelinePreview:
        """Run the exact proposal and policy path, stopping before commit/command."""

        return self._precommit(
            context,
            verification,
            evidence_items,
            understanding=understanding,
            active_run=active_run,
            now=now,
            approval=approval,
            approver_principal=approver_principal,
        ).preview

    def _precommit(
        self,
        context: RunContext,
        verification: VerificationResult,
        evidence_items: tuple[EvidenceItem, ...],
        *,
        understanding: UnderstandingResult,
        active_run: ActiveRunFence,
        now: datetime,
        approval: ApprovalRecord | None,
        approver_principal: ApproverPrincipal | None,
    ) -> _PrecommitDecision:
        try:
            assert_understanding_budget(context, understanding)
        except InvariantViolation as exc:
            raise ActionPipelineError("understanding is outside the exact run binding") from exc
        return self._precommit_with_proposer(
            context,
            verification,
            evidence_items,
            source_kind=ActionSourceKind.RUNTIME_VERIFICATION,
            propose=lambda: self._proposer.propose(
                context,
                verification,
                evidence_items,
                understanding=understanding,
                now=now,
            ),
            active_run=active_run,
            now=now,
            approval=approval,
            approver_principal=approver_principal,
        )

    def _precommit_clarification_handoff(
        self,
        context: RunContext,
        material: ClarificationHandoffMaterial,
        *,
        active_run: ActiveRunFence,
        now: datetime,
        approval: ApprovalRecord | None,
        approver_principal: ApproverPrincipal | None,
    ) -> _PrecommitDecision:
        return self._precommit_with_proposer(
            context,
            material.verification,
            (material.evidence,),
            source_kind=ActionSourceKind.CLARIFICATION_HANDOFF,
            propose=lambda: self._proposer.propose_clarification_handoff(
                context,
                material,
                now=now,
            ),
            active_run=active_run,
            now=now,
            approval=approval,
            approver_principal=approver_principal,
        )

    def _precommit_with_proposer(
        self,
        context: RunContext,
        verification: VerificationResult,
        evidence_items: tuple[EvidenceItem, ...],
        *,
        source_kind: ActionSourceKind,
        propose: Callable[[], ProposedAction],
        active_run: ActiveRunFence,
        now: datetime,
        approval: ApprovalRecord | None,
        approver_principal: ApproverPrincipal | None,
    ) -> _PrecommitDecision:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ActionPipelineError("action pipeline clock must be timezone-aware")
        if (
            verification.meta.tenant_id != context.tenant_id
            or verification.meta.run_id != context.run_id
        ):
            raise ActionPipelineError("read-only verification belongs to another run")
        if (
            active_run.tenant_id != context.tenant_id
            or active_run.conversation_id != context.conversation_id
            or active_run.turn_id != context.turn_id
            or active_run.run_id != context.run_id
            or active_run.conversation_revision != context.conversation_revision
        ):
            raise ActionPipelineError("action pipeline fence belongs to another run")
        if active_run.status != RunStatus.VERIFIED:
            raise ActionPipelineError("action pipeline requires a verified run")

        recorder = get_flow_recorder()
        trace = current_trace() or new_trace()
        common: dict[str, object] = {
            "tenant_id": context.tenant_id,
            "conversation_id": context.conversation_id,
            "turn_id": context.turn_id,
            "run_id": context.run_id,
            "verification_ref": verification.meta.artifact_id,
            "verdict_refs": tuple(
                item.meta.artifact_id for item in verification.intent_results
            ),
            "evidence_refs": tuple(item.meta.artifact_id for item in evidence_items),
            "policy_refs": tuple(_telemetry_ref(item) for item in verification.policy_refs),
            "verification_decision": verification.aggregate_decision.value,
            "dependency_fingerprint": context.dependency_lock.canonical_fingerprint(),
        }
        proposed = (
            recorder.observe(
                event="action.propose",
                stage="propose",
                operation=propose,
                trace=trace,
                fields=common,
            )
            if recorder is not None
            else propose()
        )
        if proposed.disposition == ProposalDisposition.NO_ACTION:
            if recorder is not None:
                recorder.emit_metadata(
                    event="action.propose.outcome",
                    stage="propose",
                    status="no_action",
                    trace=trace,
                    fields=common,
                )
            preview = ActionPipelinePreview(
                disposition=ActionPreviewDisposition.NO_ACTION,
                reason_code=proposed.reason_code,
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                run_fence=active_run,
            )
            return _PrecommitDecision(
                preview=preview,
                acting_verification=None,
                supporting_evidence=(),
                source_kind=source_kind,
                source_verification_ref=verification.to_ref(),
                telemetry_fields=common,
                trace=trace,
            )
        assert proposed.proposal is not None and proposed.verification is not None
        proposal = proposed.proposal
        acting_evidence_refs = evidence_refs_of(proposed.verification)
        supporting_evidence = tuple(
            item for item in evidence_items if item.to_ref() in acting_evidence_refs
        )
        proposed_fence = _advance(active_run, RunStatus.PROPOSED)

        authorization = (
            recorder.observe(
                event="action.authorize",
                stage="authorize",
                operation=lambda: self._engine.authorize(
                    context,
                    proposal,
                    now=now,
                    approval=approval,
                    approver_principal=approver_principal,
                ),
                trace=trace,
                fields={**common, "proposal_id": proposal.proposal_id},
            )
            if recorder is not None
            else self._engine.authorize(
                context,
                proposal,
                now=now,
                approval=approval,
                approver_principal=approver_principal,
            )
        )
        if recorder is not None:
            recorder.emit_metadata(
                event="action.authorize.outcome",
                stage="authorize",
                status=authorization.decision.value,
                trace=trace,
                fields={
                    **common,
                    "proposal_id": proposal.proposal_id,
                    "authorization_id": authorization.authorization_id,
                    "authorization_decision": authorization.decision.value,
                    "action_name": proposal.action.value,
                    "policy_refs": tuple(
                        _telemetry_ref(item) for item in authorization.policy_refs
                    ),
                },
            )
        if authorization.decision != AuthorizationDecision.ALLOWED:
            approval_required = (
                authorization.decision == AuthorizationDecision.APPROVAL_REQUIRED
            )
            preview = ActionPipelinePreview(
                disposition=(
                    ActionPreviewDisposition.APPROVAL_REQUIRED
                    if approval_required
                    else ActionPreviewDisposition.DENIED
                ),
                reason_code=authorization.reason_codes[0],
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                # A denied run leaves the active fence entirely, so only the
                # waiting case advances; DENIED is terminal and carries no commit.
                run_fence=(
                    _advance(proposed_fence, RunStatus.AWAITING_APPROVAL)
                    if approval_required
                    else proposed_fence
                ),
                proposal=proposal,
                authorization=authorization,
            )
            return _PrecommitDecision(
                preview=preview,
                acting_verification=proposed.verification,
                supporting_evidence=supporting_evidence,
                source_kind=source_kind,
                source_verification_ref=verification.to_ref(),
                telemetry_fields=common,
                trace=trace,
            )
        authorized_fence = _advance(proposed_fence, RunStatus.AUTHORIZED)
        return _PrecommitDecision(
            preview=ActionPipelinePreview(
                disposition=ActionPreviewDisposition.AUTHORIZED,
                reason_code=authorization.reason_codes[0],
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                run_fence=authorized_fence,
                proposal=proposal,
                authorization=authorization,
            ),
            acting_verification=proposed.verification,
            supporting_evidence=supporting_evidence,
            source_kind=source_kind,
            source_verification_ref=verification.to_ref(),
            telemetry_fields=common,
            trace=trace,
        )


def _advance(fence: ActiveRunFence, target: RunStatus) -> ActiveRunFence:
    """Walk the run status machine rather than assuming the caller pre-set it."""

    try:
        assert_run_transition(fence.status, target)
    except InvalidRunTransition as exc:
        raise ActionPipelineError(str(exc)) from exc
    return fence.model_copy(
        update={"status": target, "run_revision": fence.run_revision + 1}
    )


def _telemetry_ref(ref: VersionedRef) -> str:
    # The fingerprint pins the exact version without copying potentially
    # free-form definition/version text into an operational log.
    return f"{ref.kind}.{ref.fingerprint}"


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
