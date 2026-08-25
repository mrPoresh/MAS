from __future__ import annotations

import unittest
from datetime import UTC, datetime
from unittest.mock import patch

from intent_platform.application.action_pipeline import ActionPipelineDisposition
from intent_platform.application.audit_replay import (
    AuditReplayApplicationService,
    AuditReplayIncomplete,
    AuditReplayMalformed,
    AuditReplayMissing,
    AuditReplayRejected,
    AuditReplayUnavailable,
    ReplaySource,
)
from intent_platform.application.outbox import OutboxEntryStatus
from intent_platform.application.run_audit import (
    AuthorizationAudit,
    EvidenceAudit,
    IntentVerificationAudit,
    ReadCallAudit,
    RunAudit,
    RunUsageAudit,
    UnderstandingAudit,
    UnderstoodIntentAudit,
    VerificationAudit,
)
from intent_platform.application.run_inspection import (
    CommandSummary,
    ConversationDetail,
    ConversationListSpec,
    ConversationPage,
    ReceiptSummary,
    RunInspection,
    RunInspectionLost,
    RunInspectionMissing,
    RunInspectionRejected,
    RunInspectionServiceError,
    RunInspectionUnavailable,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.enums import (
    ActionName,
    AuthorizationDecision,
    IntentId,
    ReadCallStatus,
    ReceiptStatus,
    RiskLevel,
    RunStatus,
    VerificationDecision,
)

NOW = datetime(2026, 8, 24, 18, 0, tzinfo=UTC)
TENANT = "tenant-a"
RAW_INPUT = "RAW-INPUT-DO-NOT-LEAK"
RAW_RESPONSE = "RAW-RESPONSE-DO-NOT-LEAK"
RAW_CLASSIFICATION = "PRIVATE CLASSIFICATION DO NOT LEAK"
RAW_RESOURCE = "private-customer-reference"
RAW_REASON = "policy reason with private detail"


def _ref(kind: str, definition_id: str) -> VersionedRef:
    return VersionedRef(
        kind=kind,
        definition_id=definition_id,
        version="1.0.0",
        fingerprint=fingerprint_text(f"{kind}:{definition_id}:1.0.0"),
    )


def _inspection(
    *,
    tenant_id: str = TENANT,
    run_id: str = "run-baseline",
    response_text: str = RAW_RESPONSE,
    decision_reason: str = RAW_REASON,
    model_latency_ms: int = 100,
    include_receipt: bool = True,
) -> RunInspection:
    evidence_id = "evidence-1"
    command_id = "command-1"
    audit = RunAudit(
        disposition=ActionPipelineDisposition.ENQUEUED,
        reason_code="run completed with private operator note",
        raw_input=RAW_INPUT,
        model_input_mode="contextual",
        model_input_fingerprint=fingerprint_text("model-input"),
        understanding=UnderstandingAudit(
            outcome="succeeded",
            language="en",
            intents=(
                UnderstoodIntentAudit(
                    intent_id=IntentId.BONUS_REQUEST,
                    confidence=0.94,
                    explicit_action_requested=True,
                ),
            ),
            model_calls_used=1,
            usage=RunUsageAudit(
                input_tokens=90,
                output_tokens=30,
                total_tokens=120,
                latency_ms=model_latency_ms,
                cost_microunits=80,
                max_parallel_reads_observed=1,
                parallel_reads_observation_recorded=True,
            ),
        ),
        reads=(
            ReadCallAudit(
                call_id="call-1",
                intent_id=IntentId.BONUS_REQUEST,
                tool_ref=_ref("read-tool", "bonus-eligibility"),
                status=ReadCallStatus.COMPLETED,
                evidence_ids=(evidence_id,),
                duration_ms=20,
            ),
        ),
        evidence=(
            EvidenceAudit(
                evidence_id=evidence_id,
                intent_id=IntentId.BONUS_REQUEST,
                source_ref=_ref("repository", "bonus-catalog"),
                classification=RAW_CLASSIFICATION,
                resource_id=RAW_RESOURCE,
                source_revision=7,
                fact_count=3,
            ),
        ),
        verification=VerificationAudit(
            verifier_ref=_ref("verifier", "bonus-policy"),
            aggregate_decision=VerificationDecision.APPROVED,
            intent_results=(
                IntentVerificationAudit(
                    intent_id=IntentId.BONUS_REQUEST,
                    decision=VerificationDecision.APPROVED,
                    reason_codes=(decision_reason,),
                    evidence_ids=(evidence_id,),
                    action_allowed=True,
                ),
            ),
        ),
        authorization=AuthorizationAudit(
            proposal_id="proposal-1",
            intent_id=IntentId.BONUS_REQUEST,
            action=ActionName.REQUEST_BONUS,
            risk_level=RiskLevel.MEDIUM,
            decision=AuthorizationDecision.ALLOWED,
            reason_codes=("authorization private reason",),
            policy_refs=(_ref("policy", "deny-by-default"),),
            emergency_deny_epoch=2,
            command_id=command_id,
        ),
        response_text=response_text,
    )
    command = CommandSummary(
        command_id=command_id,
        action=ActionName.REQUEST_BONUS,
        status=OutboxEntryStatus.COMPLETED,
        attempt_count=1,
        idempotency_key="idempotency-1",
        last_reason_code="command private result",
    )
    receipts = (
        (
            ReceiptSummary(
                receipt_id="receipt-1",
                command_id=command_id,
                status=ReceiptStatus.COMPLETED,
                result_code="receipt private result",
                reconciliation_required=False,
                before_subject_revision=7,
                after_subject_revision=8,
                before_conversation_revision=4,
                after_conversation_revision=4,
            ),
        )
        if include_receipt
        else ()
    )
    return RunInspection(
        tenant_id=tenant_id,
        run_id=run_id,
        conversation_id="conversation-1",
        turn_id="turn-1",
        status=RunStatus.COMPLETED if include_receipt else RunStatus.EXECUTING,
        reason_code="stored private run reason",
        created_at=NOW,
        audit=audit,
        commands=(command,),
        receipts=receipts,
    )


class _InspectionReader:
    def __init__(self, *inspections: RunInspection) -> None:
        self.inspections = {item.run_id: item for item in inspections}
        self.calls: list[tuple[str, str]] = []
        self.error: Exception | None = None

    def list_conversations(
        self,
        *,
        tenant_id: str,
        spec: ConversationListSpec,
        cursor: str | None,
        limit: int,
    ) -> ConversationPage:
        del tenant_id, spec, cursor, limit
        raise AssertionError("audit replay cannot list business conversations")

    def get_conversation(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
    ) -> ConversationDetail:
        del tenant_id, conversation_id
        raise AssertionError("audit replay cannot read business conversation content")

    def get_run(self, *, tenant_id: str, run_id: str) -> RunInspection:
        self.calls.append((tenant_id, run_id))
        if self.error is not None:
            raise self.error
        try:
            return self.inspections[run_id]
        except KeyError as exc:
            raise RunInspectionMissing("private missing detail") from exc


class AuditReplayTests(unittest.TestCase):
    def test_audit_contracts_reject_contradictory_verification_semantics(self) -> None:
        approved = IntentVerificationAudit(
            intent_id=IntentId.BONUS_REQUEST,
            decision=VerificationDecision.APPROVED,
            reason_codes=("verified",),
            evidence_ids=("evidence-1",),
            action_allowed=True,
        )

        with self.assertRaisesRegex(ValueError, "aggregate verification"):
            VerificationAudit(
                verifier_ref=_ref("verifier", "bonus-policy"),
                aggregate_decision=VerificationDecision.NEEDS_CONTEXT,
                intent_results=(approved,),
            )
        with self.assertRaisesRegex(ValueError, "only by an approved"):
            IntentVerificationAudit(
                intent_id=IntentId.BONUS_REQUEST,
                decision=VerificationDecision.NEEDS_CONTEXT,
                reason_codes=("needs context",),
                evidence_ids=("evidence-1",),
                action_allowed=True,
            )
        with self.assertRaisesRegex(ValueError, "requires recorded Evidence"):
            IntentVerificationAudit(
                intent_id=IntentId.BONUS_REQUEST,
                decision=VerificationDecision.APPROVED,
                reason_codes=("verified",),
                action_allowed=True,
            )
        with self.assertRaisesRegex(ValueError, "cannot contain an error"):
            ReadCallAudit(
                call_id="call-corrupt-completed",
                intent_id=IntentId.BONUS_REQUEST,
                tool_ref=_ref("read-tool", "bonus-eligibility"),
                status=ReadCallStatus.COMPLETED,
                error_code="impossible_error",
                evidence_ids=("evidence-1",),
                duration_ms=1,
            )
        with self.assertRaisesRegex(ValueError, "cannot supply Evidence"):
            ReadCallAudit(
                call_id="call-corrupt-failed",
                intent_id=IntentId.BONUS_REQUEST,
                tool_ref=_ref("read-tool", "bonus-eligibility"),
                status=ReadCallStatus.FAILED,
                error_code="tool_failed",
                evidence_ids=("evidence-1",),
                duration_ms=1,
            )

    def test_replay_projects_only_recorded_allowlisted_structure(self) -> None:
        reader = _InspectionReader(_inspection())
        replay = AuditReplayApplicationService(inspection_service=reader).replay(
            tenant_id=TENANT,
            run_id="run-baseline",
        )

        self.assertEqual(ReplaySource.RECORDED_OUTPUTS, replay.source)
        self.assertTrue(replay.read_only)
        self.assertEqual(TENANT, replay.trajectory.tenant_id)
        self.assertEqual(1, len(replay.trajectory.intents))
        self.assertEqual(1, len(replay.trajectory.reads))
        self.assertEqual(1, len(replay.trajectory.evidence))
        self.assertEqual(1, len(replay.trajectory.decisions))
        assert replay.trajectory.action is not None
        self.assertEqual("command-1", replay.trajectory.action.command_ref)
        self.assertEqual("receipt-1", replay.trajectory.action.receipt_ref)
        self.assertEqual(120, replay.trajectory.usage.latency_ms)
        self.assertEqual(120, replay.trajectory.usage.total_tokens)
        self.assertEqual(1, replay.trajectory.usage.max_parallel_reads)
        self.assertEqual(1, replay.trajectory.usage.state_changing_actions)
        self.assertTrue(
            all(replay.trajectory.invariants.model_dump(mode="python").values())
        )
        self.assertEqual([(TENANT, "run-baseline")], reader.calls)

        serialized = replay.model_dump_json()
        for forbidden in (
            RAW_INPUT,
            RAW_RESPONSE,
            RAW_CLASSIFICATION,
            RAW_RESOURCE,
            RAW_REASON,
            "authorization private reason",
            "command private result",
            "receipt private result",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, serialized)
        self.assertIn(fingerprint_text(RAW_RESPONSE), serialized)

    def test_replay_rejects_legacy_aggregate_and_action_flag_corruption(self) -> None:
        inspection = _inspection(run_id="run-corrupt-verification")
        assert inspection.audit is not None
        assert inspection.audit.verification is not None
        verification = inspection.audit.verification

        aggregate_corruption = inspection.model_copy(
            update={
                "audit": inspection.audit.model_copy(
                    update={
                        "verification": verification.model_copy(
                            update={
                                "aggregate_decision": VerificationDecision.NEEDS_CONTEXT
                            }
                        )
                    }
                )
            }
        )
        with self.assertRaisesRegex(AuditReplayMalformed, "aggregate verification"):
            AuditReplayApplicationService(
                inspection_service=_InspectionReader(aggregate_corruption)
            ).replay(tenant_id=TENANT, run_id=aggregate_corruption.run_id)

        nonapproved_action = verification.intent_results[0].model_copy(
            update={
                "decision": VerificationDecision.NEEDS_CONTEXT,
                "action_allowed": True,
            }
        )
        flag_corruption = inspection.model_copy(
            update={
                "audit": inspection.audit.model_copy(
                    update={
                        "verification": verification.model_copy(
                            update={
                                "aggregate_decision": VerificationDecision.NEEDS_CONTEXT,
                                "intent_results": (nonapproved_action,),
                            }
                        )
                    }
                )
            }
        )
        with self.assertRaisesRegex(AuditReplayMalformed, "non-approved"):
            AuditReplayApplicationService(
                inspection_service=_InspectionReader(flag_corruption)
            ).replay(tenant_id=TENANT, run_id=flag_corruption.run_id)

        missing_evidence = verification.intent_results[0].model_copy(
            update={"evidence_ids": (), "action_allowed": True}
        )
        evidence_corruption = inspection.model_copy(
            update={
                "audit": inspection.audit.model_copy(
                    update={
                        "verification": verification.model_copy(
                            update={"intent_results": (missing_evidence,)}
                        )
                    }
                )
            }
        )
        with self.assertRaisesRegex(AuditReplayMalformed, "no recorded Evidence"):
            AuditReplayApplicationService(
                inspection_service=_InspectionReader(evidence_corruption)
            ).replay(tenant_id=TENANT, run_id=evidence_corruption.run_id)

    def test_aggregate_needs_context_cannot_authorize_an_approved_sibling(self) -> None:
        inspection = _inspection(run_id="run-partial-action")
        assert inspection.audit is not None
        assert inspection.audit.verification is not None
        first_intent = inspection.audit.understanding.intents[0]
        first_decision = inspection.audit.verification.intent_results[0]
        second_intent = first_intent.model_copy(
            update={
                "intent_id": IntentId.PROMOTIONS,
                "explicit_action_requested": False,
            }
        )
        second_decision = first_decision.model_copy(
            update={
                "intent_id": IntentId.PROMOTIONS,
                "decision": VerificationDecision.NEEDS_CONTEXT,
                "reason_codes": ("missing promotions context",),
                "evidence_ids": (),
                "action_allowed": False,
            }
        )
        corrupt_audit = inspection.audit.model_copy(
            update={
                "understanding": inspection.audit.understanding.model_copy(
                    update={"intents": (first_intent, second_intent)}
                ),
                "verification": inspection.audit.verification.model_copy(
                    update={
                        "aggregate_decision": VerificationDecision.NEEDS_CONTEXT,
                        "intent_results": (first_decision, second_decision),
                    }
                ),
            }
        )
        corrupt = inspection.model_copy(update={"audit": corrupt_audit})

        with self.assertRaisesRegex(
            AuditReplayMalformed,
            "authorization requires approved aggregate",
        ):
            AuditReplayApplicationService(
                inspection_service=_InspectionReader(corrupt)
            ).replay(tenant_id=TENANT, run_id=corrupt.run_id)

    def test_needs_context_without_an_action_replays_fail_closed(self) -> None:
        inspection = _inspection(run_id="run-needs-context")
        assert inspection.audit is not None
        assert inspection.audit.verification is not None
        needs_context = inspection.audit.verification.intent_results[0].model_copy(
            update={
                "decision": VerificationDecision.NEEDS_CONTEXT,
                "reason_codes": ("needs current context",),
                "action_allowed": False,
            }
        )
        audit = inspection.audit.model_copy(
            update={
                "disposition": None,
                "verification": inspection.audit.verification.model_copy(
                    update={
                        "aggregate_decision": VerificationDecision.NEEDS_CONTEXT,
                        "intent_results": (needs_context,),
                    }
                ),
                "authorization": None,
            }
        )
        recorded = inspection.model_copy(
            update={
                "status": RunStatus.VERIFIED,
                "audit": audit,
                "commands": (),
                "receipts": (),
            }
        )

        replay = AuditReplayApplicationService(
            inspection_service=_InspectionReader(recorded)
        ).replay(tenant_id=TENANT, run_id=recorded.run_id)

        self.assertIsNone(replay.trajectory.action)
        self.assertEqual(
            VerificationDecision.NEEDS_CONTEXT,
            replay.trajectory.decisions[0].verdict,
        )
        self.assertTrue(
            all(replay.trajectory.invariants.model_dump(mode="python").values())
        )

    def test_critical_invariants_are_derived_from_recorded_outputs(self) -> None:
        inspection = _inspection(run_id="run-derived-invariants")
        assert inspection.audit is not None
        over_budget = inspection.model_copy(
            update={
                "audit": inspection.audit.model_copy(
                    update={
                        "understanding": inspection.audit.understanding.model_copy(
                            update={"model_calls_used": 3}
                        )
                    }
                )
            }
        )
        with self.assertRaisesRegex(AuditReplayMalformed, "critical invariant"):
            AuditReplayApplicationService(
                inspection_service=_InspectionReader(over_budget)
            ).replay(tenant_id=TENANT, run_id=over_budget.run_id)

        with (
            patch(
                "intent_platform.application.audit_replay._hashed_fact",
                side_effect=lambda prefix, value: f"{prefix}.redacted",
            ),
            self.assertRaisesRegex(AuditReplayMalformed, "critical invariant"),
        ):
            AuditReplayApplicationService(
                inspection_service=_InspectionReader(inspection)
            ).replay(tenant_id=TENANT, run_id=inspection.run_id)

    def test_action_state_matrix_rejects_contradictory_persisted_states(self) -> None:
        inspection = _inspection(run_id="run-state-matrix-corrupt")
        assert inspection.audit is not None
        assert inspection.audit.authorization is not None

        denied_with_allowed_chain = inspection.model_copy(
            update={
                "audit": inspection.audit.model_copy(
                    update={"disposition": ActionPipelineDisposition.DENIED}
                )
            }
        )
        denied_terminal_for_completed_chain = inspection.model_copy(
            update={"status": RunStatus.DENIED}
        )
        pending_with_receipt = inspection.model_copy(
            update={
                "commands": (
                    inspection.commands[0].model_copy(
                        update={"status": OutboxEntryStatus.PENDING}
                    ),
                )
            }
        )
        reconciled_completed_receipt = inspection.model_copy(
            update={
                "receipts": (
                    inspection.receipts[0].model_copy(
                        update={"reconciliation_required": True}
                    ),
                )
            }
        )
        denied_authorization = inspection.audit.authorization.model_copy(
            update={
                "decision": AuthorizationDecision.DENIED,
                "command_id": None,
            }
        )
        enqueued_denial = inspection.model_copy(
            update={
                "status": RunStatus.PROPOSED,
                "audit": inspection.audit.model_copy(
                    update={"authorization": denied_authorization}
                ),
                "commands": (),
                "receipts": (),
            }
        )
        cases = (
            (
                "denied disposition with allowed completed chain",
                denied_with_allowed_chain,
                "denied disposition contradicts authorization",
            ),
            (
                "denied run status with completed allowed chain",
                denied_terminal_for_completed_chain,
                "receipt status contradicts durable run status",
            ),
            (
                "pending command with terminal receipt",
                pending_with_receipt,
                "terminal receipt requires a completed outbox command",
            ),
            (
                "completed receipt requiring reconciliation",
                reconciled_completed_receipt,
                "reconciliation flag contradicts",
            ),
            (
                "enqueued disposition with denied authorization",
                enqueued_denial,
                "enqueued disposition lacks allowed authorization",
            ),
        )
        for label, corrupt, pattern in cases:
            with self.subTest(label=label), self.assertRaisesRegex(
                AuditReplayMalformed,
                pattern,
            ):
                AuditReplayApplicationService(
                    inspection_service=_InspectionReader(corrupt)
                ).replay(tenant_id=TENANT, run_id=corrupt.run_id)

    def test_no_action_status_matrix_rejects_action_only_and_arbitrary_states(
        self,
    ) -> None:
        explicit = _inspection(run_id="run-explicit-no-action")
        assert explicit.audit is not None
        assert explicit.audit.verification is not None
        non_actionable = explicit.audit.verification.intent_results[0].model_copy(
            update={"action_allowed": False}
        )
        explicit_audit_copy = explicit.audit.model_copy(
            update={
                "disposition": ActionPipelineDisposition.NO_ACTION,
                "verification": explicit.audit.verification.model_copy(
                    update={"intent_results": (non_actionable,)}
                ),
                "authorization": None,
            }
        )
        explicit_audit = RunAudit.model_validate(
            explicit_audit_copy.model_dump(mode="python"),
            strict=True,
        )
        explicit = explicit.model_copy(
            update={
                "status": RunStatus.VERIFIED,
                "audit": explicit_audit,
                "commands": (),
                "receipts": (),
            }
        )
        replay = AuditReplayApplicationService(
            inspection_service=_InspectionReader(explicit)
        ).replay(tenant_id=TENANT, run_id=explicit.run_id)
        self.assertIsNone(replay.trajectory.action)
        self.assertTrue(replay.trajectory.invariants.side_effect_chain_preserved)

        failed_closed_audit = RunAudit(
            reason_code="read_only_runtime_failed_closed",
            raw_input=RAW_INPUT,
            model_input_mode="contextual",
            model_input_fingerprint=fingerprint_text("model-input"),
            understanding=UnderstandingAudit(
                outcome="failed_closed",
                failure_reason="runtime_failed_closed",
            ),
        )
        failed_closed = _inspection(run_id="run-failed-closed").model_copy(
            update={
                "status": RunStatus.CREATED,
                "audit": failed_closed_audit,
                "commands": (),
                "receipts": (),
            }
        )
        failed_replay = AuditReplayApplicationService(
            inspection_service=_InspectionReader(failed_closed)
        ).replay(tenant_id=TENANT, run_id=failed_closed.run_id)
        self.assertIsNone(failed_replay.trajectory.action)
        self.assertTrue(failed_replay.trajectory.invariants.side_effect_chain_preserved)

        invalid_statuses = (
            RunStatus.AUTHORIZED,
            RunStatus.DEAD_LETTERED,
            RunStatus.COMPLETED,
        )
        for source in (explicit, failed_closed):
            for status in invalid_statuses:
                corrupt = source.model_copy(update={"status": status})
                with self.subTest(
                    disposition=(
                        corrupt.audit.disposition if corrupt.audit is not None else None
                    ),
                    status=status,
                ), self.assertRaisesRegex(
                    AuditReplayMalformed,
                    "no-action audit contradicts durable run status",
                ):
                    AuditReplayApplicationService(
                        inspection_service=_InspectionReader(corrupt)
                    ).replay(tenant_id=TENANT, run_id=corrupt.run_id)

    def test_refused_commit_replays_allowed_authorization_without_effect_proof(
        self,
    ) -> None:
        inspection = _inspection(run_id="run-commit-refused")
        assert inspection.audit is not None
        assert inspection.audit.authorization is not None
        refused_authorization = inspection.audit.authorization.model_copy(
            update={"command_id": None}
        )
        refused_copy = inspection.audit.model_copy(
            update={
                "disposition": ActionPipelineDisposition.COMMIT_REFUSED,
                "authorization": refused_authorization,
            }
        )
        refused_audit = RunAudit.model_validate(
            refused_copy.model_dump(mode="python"),
            strict=True,
        )
        refused = inspection.model_copy(
            update={
                "status": RunStatus.AUTHORIZED,
                "audit": refused_audit,
                "commands": (),
                "receipts": (),
            }
        )

        replay = AuditReplayApplicationService(
            inspection_service=_InspectionReader(refused)
        ).replay(tenant_id=TENANT, run_id=refused.run_id)

        assert replay.trajectory.action is not None
        self.assertEqual(
            AuthorizationDecision.ALLOWED,
            replay.trajectory.action.authorization_decision,
        )
        self.assertIsNone(replay.trajectory.action.command_ref)
        self.assertIsNone(replay.trajectory.action.receipt_ref)
        self.assertEqual(0, replay.trajectory.usage.state_changing_actions)
        self.assertIn("disposition.commit_refused", replay.trajectory.response_facts)

    def test_dead_letter_and_ambiguous_execution_keep_truthful_terminal_shapes(
        self,
    ) -> None:
        dead_letter = _inspection(run_id="run-dead-letter")
        dead_letter = dead_letter.model_copy(
            update={
                "status": RunStatus.DEAD_LETTERED,
                "commands": (
                    dead_letter.commands[0].model_copy(
                        update={"status": OutboxEntryStatus.DEAD_LETTER}
                    ),
                ),
                "receipts": (),
            }
        )
        dead_letter_replay = AuditReplayApplicationService(
            inspection_service=_InspectionReader(dead_letter)
        ).replay(tenant_id=TENANT, run_id=dead_letter.run_id)
        assert dead_letter_replay.trajectory.action is not None
        self.assertEqual(
            "command-1",
            dead_letter_replay.trajectory.action.command_ref,
        )
        self.assertIsNone(dead_letter_replay.trajectory.action.receipt_ref)

        ambiguous = _inspection(run_id="run-ambiguous")
        ambiguous_receipt = ambiguous.receipts[0].model_copy(
            update={
                "status": ReceiptStatus.AMBIGUOUS,
                "reconciliation_required": True,
            }
        )
        ambiguous = ambiguous.model_copy(
            update={
                "status": RunStatus.RECONCILING,
                "receipts": (ambiguous_receipt,),
            }
        )
        ambiguous_replay = AuditReplayApplicationService(
            inspection_service=_InspectionReader(ambiguous)
        ).replay(tenant_id=TENANT, run_id=ambiguous.run_id)
        assert ambiguous_replay.trajectory.action is not None
        self.assertEqual(
            ReceiptStatus.AMBIGUOUS,
            ambiguous_replay.trajectory.action.receipt_status,
        )

    def test_replay_rejects_impossible_recorded_read_status_semantics(self) -> None:
        inspection = _inspection(run_id="run-impossible-read")
        assert inspection.audit is not None
        source_read = inspection.audit.reads[0]
        corrupt_reads = (
            source_read.model_copy(
                update={
                    "status": ReadCallStatus.FAILED,
                    "error_code": "tool_failed",
                }
            ),
            source_read.model_copy(
                update={
                    "status": ReadCallStatus.CANCELLED,
                    "error_code": "tool_cancelled",
                }
            ),
            source_read.model_copy(update={"error_code": "impossible_completed_error"}),
        )
        for corrupt_read in corrupt_reads:
            corrupt = inspection.model_copy(
                update={
                    "audit": inspection.audit.model_copy(
                        update={"reads": (corrupt_read,)}
                    )
                }
            )
            with self.subTest(status=corrupt_read.status), self.assertRaisesRegex(
                AuditReplayMalformed,
                "impossible status semantics",
            ):
                AuditReplayApplicationService(
                    inspection_service=_InspectionReader(corrupt)
                ).replay(tenant_id=TENANT, run_id=corrupt.run_id)

    def test_same_recording_is_structurally_equivalent(self) -> None:
        baseline = _inspection(run_id="run-baseline")
        candidate = _inspection(run_id="run-candidate")
        service = AuditReplayApplicationService(
            inspection_service=_InspectionReader(baseline, candidate)
        )

        comparison = service.compare(
            tenant_id=TENANT,
            baseline_run_id=baseline.run_id,
            candidate_run_id=candidate.run_id,
        )

        self.assertTrue(comparison.equivalent)
        self.assertTrue(comparison.critical_equivalent)
        self.assertEqual((), comparison.mismatches)
        self.assertEqual(5, len(comparison.metric_deltas))

    def test_comparative_replay_reports_safe_structural_and_metric_diff(self) -> None:
        baseline = _inspection(run_id="run-baseline")
        candidate = _inspection(
            run_id="run-candidate",
            response_text="DIFFERENT RAW RESPONSE",
            decision_reason="DIFFERENT PRIVATE DECISION",
            model_latency_ms=200,
        )
        service = AuditReplayApplicationService(
            inspection_service=_InspectionReader(baseline, candidate)
        )

        comparison = service.compare(
            tenant_id=TENANT,
            baseline_run_id=baseline.run_id,
            candidate_run_id=candidate.run_id,
        )

        self.assertFalse(comparison.equivalent)
        self.assertFalse(comparison.critical_equivalent)
        paths = {item.path for item in comparison.mismatches}
        self.assertTrue(any("decisions" in item for item in paths))
        self.assertTrue(any("response_facts" in item for item in paths))
        self.assertIn("trajectory.usage.latency_ms", paths)
        rendered = comparison.model_dump_json()
        self.assertNotIn("DIFFERENT RAW RESPONSE", rendered)
        self.assertNotIn("DIFFERENT PRIVATE DECISION", rendered)

    def test_missing_audit_and_unsettled_action_fail_closed(self) -> None:
        missing_audit = _inspection().model_copy(
            update={"audit": None, "commands": (), "receipts": ()}
        )
        with self.assertRaises(AuditReplayIncomplete):
            AuditReplayApplicationService(
                inspection_service=_InspectionReader(missing_audit)
            ).replay(tenant_id=TENANT, run_id=missing_audit.run_id)

        pending = _inspection(run_id="run-pending", include_receipt=False)
        with self.assertRaises(AuditReplayIncomplete):
            AuditReplayApplicationService(
                inspection_service=_InspectionReader(pending)
            ).replay(tenant_id=TENANT, run_id=pending.run_id)

    def test_legacy_read_audit_without_observed_parallelism_is_incomplete(self) -> None:
        inspection = _inspection(run_id="run-legacy")
        assert inspection.audit is not None
        legacy_usage = inspection.audit.understanding.usage.model_copy(
            update={
                "max_parallel_reads_observed": 0,
                "parallel_reads_observation_recorded": False,
            }
        )
        legacy_audit = inspection.audit.model_copy(
            update={
                "understanding": inspection.audit.understanding.model_copy(
                    update={"usage": legacy_usage}
                )
            }
        )
        legacy = inspection.model_copy(update={"audit": legacy_audit})

        with self.assertRaises(AuditReplayIncomplete):
            AuditReplayApplicationService(
                inspection_service=_InspectionReader(legacy)
            ).replay(tenant_id=TENANT, run_id=legacy.run_id)

    def test_command_without_recorded_authorization_fails_closed(self) -> None:
        inspection = _inspection()
        assert inspection.audit is not None
        malformed = inspection.model_copy(
            update={
                "audit": inspection.audit.model_copy(update={"authorization": None})
            }
        )
        with self.assertRaises(AuditReplayMalformed):
            AuditReplayApplicationService(
                inspection_service=_InspectionReader(malformed)
            ).replay(tenant_id=TENANT, run_id=malformed.run_id)

    def test_evidence_cannot_cross_recorded_intent_scope(self) -> None:
        inspection = _inspection(run_id="run-cross-intent-evidence")
        assert inspection.audit is not None
        assert inspection.audit.verification is not None
        first_intent = inspection.audit.understanding.intents[0]
        first_decision = inspection.audit.verification.intent_results[0]
        second_intent = first_intent.model_copy(
            update={
                "intent_id": IntentId.PROMOTIONS,
                "explicit_action_requested": False,
            }
        )
        second_decision = first_decision.model_copy(
            update={
                "intent_id": IntentId.PROMOTIONS,
                "decision": VerificationDecision.NEEDS_CONTEXT,
                "reason_codes": ("missing context",),
                "evidence_ids": (),
                "action_allowed": False,
            }
        )
        malformed_audit = inspection.audit.model_copy(
            update={
                "understanding": inspection.audit.understanding.model_copy(
                    update={"intents": (first_intent, second_intent)}
                ),
                "evidence": (
                    inspection.audit.evidence[0].model_copy(
                        update={"intent_id": IntentId.PROMOTIONS}
                    ),
                ),
                "verification": inspection.audit.verification.model_copy(
                    update={"intent_results": (first_decision, second_decision)}
                ),
            }
        )
        malformed = inspection.model_copy(update={"audit": malformed_audit})

        with self.assertRaisesRegex(AuditReplayMalformed, "crosses Evidence"):
            AuditReplayApplicationService(
                inspection_service=_InspectionReader(malformed)
            ).replay(tenant_id=TENANT, run_id=malformed.run_id)

    def test_authorization_requires_explicit_request_and_approved_verdict(self) -> None:
        inspection = _inspection(run_id="run-invalid-action-source")
        assert inspection.audit is not None
        assert inspection.audit.verification is not None
        implicit_audit = inspection.audit.model_copy(
            update={
                "understanding": inspection.audit.understanding.model_copy(
                    update={
                        "intents": (
                            inspection.audit.understanding.intents[0].model_copy(
                                update={"explicit_action_requested": False}
                            ),
                        )
                    }
                )
            }
        )
        implicit = inspection.model_copy(update={"audit": implicit_audit})

        with self.assertRaisesRegex(AuditReplayMalformed, "explicit recorded request"):
            AuditReplayApplicationService(
                inspection_service=_InspectionReader(implicit)
            ).replay(tenant_id=TENANT, run_id=implicit.run_id)

        unapproved_audit = inspection.audit.model_copy(
            update={
                "verification": inspection.audit.verification.model_copy(
                    update={
                        "aggregate_decision": VerificationDecision.INELIGIBLE,
                        "intent_results": (
                            inspection.audit.verification.intent_results[0].model_copy(
                                update={
                                    "decision": VerificationDecision.INELIGIBLE,
                                    "action_allowed": True,
                                }
                            ),
                        )
                    }
                )
            }
        )
        unapproved = inspection.model_copy(update={"audit": unapproved_audit})
        with self.assertRaisesRegex(AuditReplayMalformed, "non-approved verification"):
            AuditReplayApplicationService(
                inspection_service=_InspectionReader(unapproved)
            ).replay(tenant_id=TENANT, run_id=unapproved.run_id)

    def test_denied_authorization_replays_without_a_command_or_side_effect(self) -> None:
        inspection = _inspection(run_id="run-denied")
        assert inspection.audit is not None
        assert inspection.audit.authorization is not None
        denied_audit = inspection.audit.model_copy(
            update={
                "disposition": ActionPipelineDisposition.DENIED,
                "authorization": inspection.audit.authorization.model_copy(
                    update={
                        "decision": AuthorizationDecision.DENIED,
                        "command_id": None,
                    }
                ),
            }
        )
        denied = inspection.model_copy(
            update={
                "status": RunStatus.PROPOSED,
                "audit": denied_audit,
                "commands": (),
                "receipts": (),
            }
        )

        replay = AuditReplayApplicationService(
            inspection_service=_InspectionReader(denied)
        ).replay(tenant_id=TENANT, run_id=denied.run_id)

        assert replay.trajectory.action is not None
        self.assertEqual(
            AuthorizationDecision.DENIED,
            replay.trajectory.action.authorization_decision,
        )
        self.assertIsNone(replay.trajectory.action.command_ref)
        self.assertIsNone(replay.trajectory.action.receipt_ref)
        self.assertEqual(0, replay.trajectory.usage.state_changing_actions)

    def test_contradictory_tenant_scope_is_unavailable(self) -> None:
        reader = _InspectionReader(_inspection(tenant_id="tenant-b"))
        with self.assertRaises(AuditReplayUnavailable):
            AuditReplayApplicationService(inspection_service=reader).replay(
                tenant_id=TENANT,
                run_id="run-baseline",
            )

    def test_inspection_cannot_substitute_another_run_in_the_same_tenant(self) -> None:
        substituted = _inspection(run_id="different-run")
        reader = _InspectionReader()
        reader.inspections["requested-run"] = substituted

        with self.assertRaisesRegex(AuditReplayUnavailable, "run identity"):
            AuditReplayApplicationService(inspection_service=reader).replay(
                tenant_id=TENANT,
                run_id="requested-run",
            )
        self.assertEqual([(TENANT, "requested-run")], reader.calls)

    def test_inspection_failures_are_translated_without_provider_detail(self) -> None:
        reader = _InspectionReader(_inspection())
        service = AuditReplayApplicationService(inspection_service=reader)
        cases = (
            (RunInspectionLost("private"), AuditReplayIncomplete),
            (RunInspectionMissing("private"), AuditReplayMissing),
            (RunInspectionRejected("private"), AuditReplayRejected),
            (RunInspectionUnavailable("private"), AuditReplayUnavailable),
            (RunInspectionServiceError("private"), AuditReplayUnavailable),
            (RuntimeError("private"), AuditReplayUnavailable),
        )
        for source, expected in cases:
            with self.subTest(source=type(source).__name__):
                reader.error = source
                with self.assertRaises(expected) as raised:
                    service.replay(tenant_id=TENANT, run_id="run-baseline")
                self.assertNotIn("private", str(raised.exception))

    def test_comparator_failure_is_typed_and_sanitized(self) -> None:
        baseline = _inspection(run_id="run-baseline")
        candidate = _inspection(run_id="run-candidate")
        service = AuditReplayApplicationService(
            inspection_service=_InspectionReader(baseline, candidate)
        )

        with (
            patch(
                "intent_platform.application.audit_replay.compare_trajectories",
                side_effect=RuntimeError("private comparator detail"),
            ),
            self.assertRaises(AuditReplayUnavailable) as raised,
        ):
            service.compare(
                tenant_id=TENANT,
                baseline_run_id=baseline.run_id,
                candidate_run_id=candidate.run_id,
            )
        self.assertNotIn("private", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
