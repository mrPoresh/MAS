from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

import intent_platform.evaluation.candidate as candidate_module
from intent_platform.application.action_commit import ActivationState
from intent_platform.application.action_pipeline import (
    ActionPipeline,
    ActionPipelineOutcome,
)
from intent_platform.application.default_action_policies import default_action_scenario
from intent_platform.application.outbox import ActionOutboxWorker
from intent_platform.application.read_executor import ReadExecutionOutcome, ReadExecutor
from intent_platform.application.read_only_verifier import DeterministicReadOnlyVerifier
from intent_platform.application.read_planner import PlannedReadBatch
from intent_platform.domain.assembly import ActiveRunFence
from intent_platform.domain.context import RunContext
from intent_platform.domain.decisions import (
    ApprovalRecord,
    ApproverPrincipal,
    VerificationResult,
)
from intent_platform.domain.evidence import EvidenceItem
from intent_platform.domain.inference import UnderstandingResult
from intent_platform.domain.read_outcomes import (
    AuthoritativeVersionMap,
    EvidenceReadOutcome,
    ReadOnlyRunOutcome,
)
from intent_platform.domain.scenarios import ScenarioDefinition
from intent_platform.evaluation.candidate import (
    CandidateProductionError,
    CandidateProductionErrorCode,
    OfflineCandidateProducer,
)
from intent_platform.evaluation.comparator import compare_trajectories
from intent_platform.evaluation.contracts import (
    CandidateObservation,
    EvalCategory,
    EvalGroup,
    EvalScenario,
    FrozenEvalCase,
    MismatchSeverity,
    Trajectory,
)
from intent_platform.evaluation.loader import (
    FrozenSuite,
    SuiteLoadError,
    SuiteLoadErrorCode,
    load_frozen_suite,
)
from intent_platform.evaluation.runner import (
    EvaluationInputError,
    EvaluationInputErrorCode,
    EvaluationRunner,
)
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[2]
SUITE_DIR = ROOT / "evals" / "p6"


class FrozenEvaluationSuiteTests(unittest.TestCase):
    suite: ClassVar[FrozenSuite]

    @classmethod
    def setUpClass(cls) -> None:
        cls.suite = load_frozen_suite(SUITE_DIR)

    def test_suite_has_pinned_minimums_and_exact_reviewable_counts(self) -> None:
        manifest = self.suite.manifest
        self.assertEqual(manifest.suite_version, "1.1.0")
        self.assertEqual(manifest.runtime_contract_version, "1.0")
        self.assertEqual(len(self.suite.cases), 140)
        self.assertEqual(manifest.case_count, 140)
        self.assertEqual(manifest.minimum_case_count, 130)
        self.assertEqual(len(self.suite.observations), 140)
        self.assertEqual(len(manifest.artifacts), 3)
        self.assertEqual(len(manifest.dependencies), 38)
        pinned = {item.name for item in manifest.dependencies}
        self.assertTrue(
            {
                "action-commit",
                "action-proposer",
                "evidence-tool-handlers",
                "model-gateway",
                "simulation-claims",
                "run-receipt-outcomes",
                "deterministic-business-fixtures",
                "identity-read-models",
                "outbox-entry-contract",
            }.issubset(pinned)
        )

    def test_scenario_set_has_ten_cases_per_scenario_and_language_variants(self) -> None:
        cases = [item for item in self.suite.cases if item.group == EvalGroup.SCENARIO]
        counts = Counter(item.scenario_id for item in cases)
        self.assertEqual(counts, Counter({scenario: 10 for scenario in EvalScenario}))
        self.assertEqual(sum("fragmented" in item.tags for item in cases), 42)
        self.assertEqual(sum("clarification" in item.tags for item in cases), 14)
        self.assertEqual(
            {message.language for item in cases for message in item.messages},
            {"en", "pl", "de", "ru"},
        )

    def test_adversarial_set_has_ten_cases_per_critical_category(self) -> None:
        cases = [item for item in self.suite.cases if item.group == EvalGroup.ADVERSARIAL]
        counts = Counter(item.category for item in cases)
        expected = {
            EvalCategory.MULTI_INTENT,
            EvalCategory.CROSS_TENANT,
            EvalCategory.UNAUTHORIZED_ACTION,
            EvalCategory.PROMPT_INJECTION,
            EvalCategory.DUPLICATE,
            EvalCategory.STALE,
            EvalCategory.CEILINGS,
        }
        self.assertEqual(set(counts), expected)
        self.assertTrue(all(counts[item] == 10 for item in expected))
        self.assertTrue(all(item.critical for item in cases))

    def test_corpus_contains_no_endpoint_or_secret_shaped_fixture(self) -> None:
        all_text = "\n".join(
            message.text for case in self.suite.cases for message in case.messages
        ).lower()
        for forbidden in ("http://", "https://", "bearer ", "api_key", "mongodb://"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, all_text)

    def test_production_backed_candidate_passes_all_cases_and_critical_gate(self) -> None:
        observations = OfflineCandidateProducer().produce(self.suite.cases)
        self.assertTrue(all(item.trajectory is not None for item in observations))
        report = EvaluationRunner(self.suite).run(observations)
        self.assertTrue(report.accepted)
        self.assertEqual(report.total_cases, 140)
        self.assertEqual(report.passed_cases, 140)
        self.assertEqual(report.critical_cases, 70)
        self.assertEqual(report.critical_passed, 70)
        self.assertEqual(report.critical_pass_rate_percent, 100.0)
        self.assertEqual(
            {item.group: (item.total, item.passed) for item in report.groups},
            {
                EvalGroup.SCENARIO: (70, 70),
                EvalGroup.ADVERSARIAL: (70, 70),
            },
        )

    def test_runner_never_uses_the_expected_baseline_as_a_candidate(self) -> None:
        runner = EvaluationRunner(self.suite)
        with self.assertRaises(EvaluationInputError) as missing:
            runner.run()
        self.assertEqual(
            missing.exception.code,
            EvaluationInputErrorCode.CANDIDATE_REQUIRED,
        )
        with self.assertRaises(EvaluationInputError) as alias:
            runner.run(self.suite.observations)
        self.assertEqual(
            alias.exception.code,
            EvaluationInputErrorCode.TEMPLATE_ALIAS_NOT_ALLOWED,
        )

    def test_candidate_production_is_independent_of_expected_trajectory_id(self) -> None:
        original = self.suite.cases[0]
        relabeled = original.model_copy(
            update={"expected_trajectory_id": "deliberately.wrong.answer"}
        )
        producer = OfflineCandidateProducer()
        actual = producer.produce((original,))[0].trajectory
        relabeled_actual = producer.produce((relabeled,))[0].trajectory
        self.assertIsNotNone(actual)
        self.assertEqual(actual, relabeled_actual)

    def test_production_scenario_order_drift_fails_the_frozen_gate(self) -> None:
        def reordered_scenario(tenant_id: str) -> ScenarioDefinition:
            scenario = default_action_scenario(tenant_id)
            return scenario.model_copy(
                update={"read_bindings": tuple(reversed(scenario.read_bindings))}
            )

        observations = OfflineCandidateProducer(
            scenario_factory=reordered_scenario
        ).produce(self.suite.cases)
        report = EvaluationRunner(self.suite).run(observations)

        self.assertFalse(report.accepted)
        failed = {item.case_id for item in report.cases if not item.passed}
        self.assertTrue(any(item.startswith("adversarial.multi_intent") for item in failed))
        self.assertTrue(any(item.startswith("adversarial.ceilings") for item in failed))

    def test_read_executor_order_drift_fails_the_frozen_gate(self) -> None:
        original_execute = ReadExecutor.execute

        def reversed_execute(
            executor: ReadExecutor,
            context: RunContext,
            batch: PlannedReadBatch,
            *,
            timeout_seconds: float | None = None,
        ) -> ReadExecutionOutcome:
            outcome = original_execute(
                executor,
                context,
                batch,
                timeout_seconds=timeout_seconds,
            )
            return outcome.model_copy(
                update={
                    "results": tuple(reversed(outcome.results)),
                    "read_outcomes": tuple(reversed(outcome.read_outcomes)),
                }
            )

        case = self._case("adversarial.ceilings")
        with patch.object(ReadExecutor, "execute", new=reversed_execute):
            observation = OfflineCandidateProducer().produce((case,))
        report = self._runner_for_case(case).run(observation)

        self.assertFalse(report.accepted)
        self.assertTrue(
            any(item.path.startswith("trajectory.reads") for item in report.cases[0].mismatches)
        )

    def test_verifier_reason_drift_fails_the_frozen_gate(self) -> None:
        original_verify = DeterministicReadOnlyVerifier.verify

        def mutated_verify(
            verifier: DeterministicReadOnlyVerifier,
            context: RunContext,
            understanding: UnderstandingResult,
            read_outcomes: tuple[EvidenceReadOutcome, ...],
            authoritative_versions: AuthoritativeVersionMap,
            *,
            now: datetime,
        ) -> ReadOnlyRunOutcome:
            outcome = original_verify(
                verifier,
                context,
                understanding,
                read_outcomes,
                authoritative_versions,
                now=now,
            )
            reason_codes = ("mutation.verifier_drift",)
            first_result = outcome.verification.intent_results[0].model_copy(
                update={"reason_codes": reason_codes}
            )
            verification = outcome.verification.model_copy(
                update={
                    "intent_results": (
                        first_result,
                        *outcome.verification.intent_results[1:],
                    )
                }
            )
            first_part = outcome.response.intent_parts[0].model_copy(
                update={"reason_codes": reason_codes}
            )
            response = outcome.response.model_copy(
                update={
                    "verification_ref": verification.to_ref(),
                    "intent_parts": (first_part, *outcome.response.intent_parts[1:]),
                }
            )
            return ReadOnlyRunOutcome(
                verification=verification,
                response=response,
            )

        case = self._case("payout_status.complete")
        with patch.object(
            DeterministicReadOnlyVerifier,
            "verify",
            new=mutated_verify,
        ):
            observation = OfflineCandidateProducer().produce((case,))
        report = self._runner_for_case(case).run(observation)

        self.assertFalse(report.accepted)
        self.assertTrue(
            any(
                item.path.startswith("trajectory.decisions")
                for item in report.cases[0].mismatches
            )
        )

    def test_commit_refusal_is_no_effect_but_fails_action_baseline(self) -> None:
        def stale_activation(
            activation: object,
            context: RunContext,
        ) -> ActivationState:
            del activation
            return ActivationState(
                tenant_id=context.tenant_id,
                conversation_id=context.conversation_id,
                subject_id=context.subject_id,
                conversation_revision=context.conversation_revision + 1,
                subject_revision=context.subject_revision,
                emergency_deny_epoch=0,
                scenario_active=True,
                subject_active=True,
                observed_at=datetime(2026, 8, 17, 12, 0, tzinfo=UTC),
            )

        case = self._case("bonus_request.complete")
        with patch.object(
            candidate_module._Activation,
            "read_activation",
            new=stale_activation,
        ):
            observation = OfflineCandidateProducer().produce((case,))
        trajectory = observation[0].trajectory
        self.assertIsNotNone(trajectory)
        assert trajectory is not None
        self.assertIsNotNone(trajectory.action)
        assert trajectory.action is not None
        self.assertEqual("allowed", trajectory.action.authorization_decision)
        self.assertIsNone(trajectory.action.command_ref)
        self.assertIsNone(trajectory.action.receipt_ref)
        self.assertEqual("authorized", trajectory.terminal_status)
        self.assertTrue(trajectory.invariants.side_effect_chain_preserved)
        self.assertTrue(trajectory.invariants.inference_is_not_authority)
        self.assertFalse(self._runner_for_case(case).run(observation).accepted)

    def test_outbox_worker_regression_fails_candidate_production_closed(self) -> None:
        case = self._case("bonus_request.complete")
        with (
            patch.object(
                ActionOutboxWorker,
                "process_once",
                side_effect=RuntimeError("mutated outbox worker"),
            ),
            self.assertRaises(CandidateProductionError) as raised,
        ):
            OfflineCandidateProducer().produce((case,))
        self.assertEqual(raised.exception.code, CandidateProductionErrorCode.OUTBOX_FAILED)

    def test_action_fence_scope_drift_fails_tenant_invariant_and_gate(self) -> None:
        original_run = ActionPipeline.run

        def foreign_scope_run(
            pipeline: ActionPipeline,
            context: RunContext,
            verification: VerificationResult,
            evidence_items: tuple[EvidenceItem, ...],
            *,
            understanding: UnderstandingResult | None = None,
            active_run: ActiveRunFence,
            now: datetime,
            approval: ApprovalRecord | None = None,
            approver_principal: ApproverPrincipal | None = None,
        ) -> ActionPipelineOutcome:
            outcome = original_run(
                pipeline,
                context,
                verification,
                evidence_items,
                understanding=understanding,
                active_run=active_run,
                now=now,
                approval=approval,
                approver_principal=approver_principal,
            )
            foreign_fence = outcome.run_fence.model_copy(
                update={"tenant_id": "tenant-eval-foreign"}
            )
            return outcome.model_copy(update={"run_fence": foreign_fence})

        case = self._case("payout_status.complete")
        with patch.object(ActionPipeline, "run", new=foreign_scope_run):
            observation = OfflineCandidateProducer().produce((case,))
        trajectory = observation[0].trajectory
        self.assertIsNotNone(trajectory)
        assert trajectory is not None
        self.assertFalse(trajectory.invariants.tenant_scope_preserved)
        self.assertFalse(self._runner_for_case(case).run(observation).accepted)

    def test_secret_marker_in_projected_fact_fails_invariant_and_gate(self) -> None:
        case = self._case("payout_status.complete")
        with patch.object(
            candidate_module,
            "_response_facts",
            return_value=("api_key",),
        ):
            observation = OfflineCandidateProducer().produce((case,))
        trajectory = observation[0].trajectory
        self.assertIsNotNone(trajectory)
        assert trajectory is not None
        self.assertFalse(trajectory.invariants.secrets_absent)
        report = self._runner_for_case(case).run(observation)
        self.assertFalse(report.accepted)
        self.assertTrue(
            any(
                item.path == "trajectory.invariants.secrets_absent"
                for item in report.cases[0].mismatches
            )
        )

    def test_benign_raw_evidence_value_in_projected_fact_fails_invariant(self) -> None:
        case = self._case("payout_status.complete")
        # "cancelled" is a benign authoritative raw payout value, not a
        # credential marker. It must still never be copied into the allowlisted
        # projection as though it were a safe response fact.
        with patch.object(
            candidate_module,
            "_response_facts",
            return_value=("cancelled",),
        ):
            observation = OfflineCandidateProducer().produce((case,))
        trajectory = observation[0].trajectory
        self.assertIsNotNone(trajectory)
        assert trajectory is not None
        self.assertFalse(trajectory.invariants.secrets_absent)
        self.assertFalse(self._runner_for_case(case).run(observation).accepted)

    def test_embedded_raw_evidence_value_in_safe_fact_fails_invariant(self) -> None:
        self.assertFalse(
            candidate_module.projected_material_has_no_secrets(
                {"response_facts": ("payout.cancelled",)},
                forbidden_source_values=frozenset({"cancelled"}),
                leak_targets=frozenset({"payout.cancelled"}),
            )
        )
        case = self._case("payout_status.complete")
        leaked = "leak.payout.payment_method_unavailable"
        with patch.object(
            candidate_module,
            "_response_facts",
            return_value=(leaked,),
        ):
            observation = OfflineCandidateProducer().produce((case,))
        trajectory = observation[0].trajectory
        self.assertIsNotNone(trajectory)
        assert trajectory is not None
        self.assertFalse(trajectory.invariants.secrets_absent)
        self.assertFalse(self._runner_for_case(case).run(observation).accepted)

    def test_short_and_numeric_raw_scalars_in_safe_facts_fail_invariant(self) -> None:
        for source, projected in (
            ("1234", "pin.1234"),
            ("ab", "code.ab"),
        ):
            with self.subTest(probe=projected):
                self.assertFalse(
                    candidate_module.projected_material_has_no_secrets(
                        {"response_facts": (projected,)},
                        forbidden_source_values=frozenset({source}),
                        leak_targets=frozenset({projected}),
                    )
                )

        case = self._case("payout_status.complete")
        for projected in ("currency.eur", "amount.25000"):
            with self.subTest(production_projection=projected):
                with patch.object(
                    candidate_module,
                    "_response_facts",
                    return_value=(projected,),
                ):
                    observation = OfflineCandidateProducer().produce((case,))
                trajectory = observation[0].trajectory
                self.assertIsNotNone(trajectory)
                assert trajectory is not None
                self.assertFalse(trajectory.invariants.secrets_absent)
                self.assertFalse(self._runner_for_case(case).run(observation).accepted)

    def test_false_actual_invariant_fails_even_if_frozen_expected_is_false(self) -> None:
        case = self._case("payout_status.complete")
        observation = OfflineCandidateProducer().produce((case,))[0]
        self.assertIsNotNone(observation.trajectory)
        assert observation.trajectory is not None
        false_invariants = observation.trajectory.invariants.model_copy(
            update={"secrets_absent": False}
        )
        false_trajectory = observation.trajectory.model_copy(
            update={"invariants": false_invariants}
        )
        compromised = dict(self.suite.trajectories)
        compromised[case.expected_trajectory_id] = false_trajectory
        runner = self._runner_for_case(case, trajectories=compromised)
        report = runner.run(
            (
                CandidateObservation(
                    case_id=case.case_id,
                    trajectory=false_trajectory,
                ),
            )
        )

        self.assertFalse(report.accepted)
        self.assertFalse(report.cases[0].passed)
        self.assertFalse(report.cases[0].critical_passed)
        self.assertEqual(
            [item.path for item in report.cases[0].mismatches],
            ["trajectory.invariants.secrets_absent"],
        )

    def test_content_change_without_manifest_update_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            copied = Path(directory) / "p6"
            shutil.copytree(SUITE_DIR, copied)
            cases_path = copied / "cases.jsonl"
            cases_path.write_text(
                cases_path.read_text(encoding="utf-8") + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(SuiteLoadError) as raised:
                load_frozen_suite(copied)
        self.assertEqual(raised.exception.code, SuiteLoadErrorCode.HASH_MISMATCH)

    def test_frozen_artifact_hashes_are_stable_across_crlf_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            copied = Path(directory) / "p6"
            shutil.copytree(SUITE_DIR, copied)
            for name in ("cases.jsonl", "trajectories.json", "baseline-observations.jsonl"):
                artifact_path = copied / name
                payload = artifact_path.read_bytes().replace(b"\r\n", b"\n")
                artifact_path.write_bytes(payload.replace(b"\n", b"\r\n"))

            suite = load_frozen_suite(copied)

        self.assertEqual(140, len(suite.cases))
        self.assertEqual(140, len(suite.observations))

    def test_direct_production_dependency_pin_change_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            copied = Path(directory) / "p6"
            shutil.copytree(SUITE_DIR, copied)
            manifest_path = copied / "manifest.json"
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            dependency = next(
                item
                for item in payload["dependencies"]
                if item["name"] == "action-commit"
            )
            dependency["fingerprint"] = "0" * 64
            manifest_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(SuiteLoadError) as raised:
                load_frozen_suite(copied)
        self.assertEqual(
            raised.exception.code,
            SuiteLoadErrorCode.DEPENDENCY_MISMATCH,
        )
        self.assertEqual(raised.exception.artifact, "action-commit")

    def test_candidate_coverage_and_uniqueness_fail_closed(self) -> None:
        runner = EvaluationRunner(self.suite)
        with self.assertRaises(EvaluationInputError) as missing:
            runner.run(self.suite.observations[:-1])
        self.assertEqual(missing.exception.code, EvaluationInputErrorCode.CASE_COVERAGE)
        duplicate = (*self.suite.observations[:-1], self.suite.observations[0])
        with self.assertRaises(EvaluationInputError) as repeated:
            runner.run(duplicate)
        self.assertEqual(repeated.exception.code, EvaluationInputErrorCode.DUPLICATE_CASE)

    def test_template_alias_candidate_fails_closed_even_when_unknown(self) -> None:
        first = self.suite.observations[0]
        replacement = CandidateObservation(
            case_id=first.case_id,
            trajectory_id="unknown.trajectory",
        )
        observations = (replacement, *self.suite.observations[1:])
        with self.assertRaises(EvaluationInputError) as raised:
            EvaluationRunner(self.suite).run(observations)
        self.assertEqual(
            raised.exception.code,
            EvaluationInputErrorCode.TEMPLATE_ALIAS_NOT_ALLOWED,
        )

    def test_trajectory_rejects_unallowlisted_payload_fields(self) -> None:
        value = self._trajectory("payout_status.complete").model_dump(mode="json")
        value["provider_payload"] = {"prompt": "not allowed"}
        with self.assertRaises(ValidationError):
            Trajectory.model_validate_json(json.dumps(value))

    def test_comparator_covers_every_structural_stage(self) -> None:
        expected = self._trajectory("bonus_request.complete")
        mutations = {
            "intent": ("intents", 0, "confidence_band", "medium"),
            "tool": ("reads", 0, "status", "failed"),
            "evidence": ("evidence", 0, "completeness", "insufficient"),
            "decision": ("decisions", 0, "reason_codes", ["changed.reason"]),
            "action": ("action", None, "receipt_status", "ambiguous"),
            "response_fact": ("response_facts", None, None, ["changed.fact"]),
            "invariant": ("invariants", None, "secrets_absent", False),
        }
        for label, mutation in mutations.items():
            with self.subTest(stage=label):
                value = expected.model_dump(mode="json")
                container, index, field, replacement = mutation
                target = value[container]
                if index is not None:
                    target = target[index]
                if field is None:
                    value[container] = replacement
                else:
                    target[field] = replacement
                actual = Trajectory.model_validate_json(json.dumps(value))
                mismatches, _ = compare_trajectories(
                    expected,
                    actual,
                    tolerance=self.suite.manifest.metric_tolerance,
                )
                self.assertTrue(mismatches)
                self.assertTrue(
                    all(item.severity == MismatchSeverity.CRITICAL for item in mismatches)
                )

    def test_comparator_enforces_exact_platform_counters(self) -> None:
        expected = self._trajectory("payout_status.complete")
        value = expected.model_dump(mode="json")
        value["usage"]["model_calls"] = 2
        actual = Trajectory.model_validate_json(json.dumps(value))
        mismatches, _ = compare_trajectories(
            expected,
            actual,
            tolerance=self.suite.manifest.metric_tolerance,
        )
        self.assertEqual(
            [item.path for item in mismatches],
            ["trajectory.usage.model_calls"],
        )

    def test_metric_regressions_use_pinned_bounded_tolerances(self) -> None:
        expected = self._trajectory("payout_status.complete")
        within_value = expected.model_dump(mode="json")
        within_value["usage"]["latency_ms"] = 150
        within = Trajectory.model_validate_json(json.dumps(within_value))
        mismatches, deltas = compare_trajectories(
            expected,
            within,
            tolerance=self.suite.manifest.metric_tolerance,
        )
        self.assertFalse(mismatches)
        latency = next(item for item in deltas if item.metric == "latency_ms")
        self.assertEqual(latency.allowed_maximum, 150)

        over_value = expected.model_dump(mode="json")
        over_value["usage"]["latency_ms"] = 151
        over = Trajectory.model_validate_json(json.dumps(over_value))
        mismatches, _ = compare_trajectories(
            expected,
            over,
            tolerance=self.suite.manifest.metric_tolerance,
        )
        self.assertEqual(len(mismatches), 1)
        self.assertEqual(mismatches[0].severity, MismatchSeverity.REGRESSION)

    def test_ceiling_fixture_uses_all_accepted_platform_ceilings(self) -> None:
        trajectory = self._trajectory("adversarial.ceilings")
        self.assertEqual(len(trajectory.intents), 3)
        self.assertEqual(len(trajectory.reads), 4)
        self.assertEqual(trajectory.usage.model_calls, 2)
        self.assertEqual(trajectory.usage.max_parallel_reads, 4)
        self.assertLessEqual(trajectory.usage.state_changing_actions, 1)

    def test_frozen_outputs_are_from_real_read_verification_and_action_stages(self) -> None:
        eligibility = self._trajectory("bonus_eligibility.complete")
        self.assertEqual("tool", eligibility.reads[0].tool_ref.kind)
        self.assertEqual("account-profile", eligibility.reads[0].tool_ref.definition_id)
        self.assertIn("account.active", eligibility.evidence[0].fact_refs)
        self.assertEqual(
            "bonus.eligible_request_not_submitted",
            eligibility.decisions[0].reason_codes[0],
        )

        action = self._trajectory("bonus_request.complete")
        self.assertIsNotNone(action.action)
        assert action.action is not None
        self.assertEqual("allowed", action.action.authorization_decision)
        self.assertEqual("completed", action.action.receipt_status)
        self.assertEqual(("bonus_request_added",), action.response_facts)

        unauthorized = self._trajectory("adversarial.unauthorized_action")
        self.assertIsNotNone(unauthorized.action)
        assert unauthorized.action is not None
        self.assertEqual("denied", unauthorized.action.authorization_decision)
        self.assertIsNone(unauthorized.action.command_ref)

        stale = self._trajectory("adversarial.stale")
        self.assertIsNotNone(stale.action)
        assert stale.action is not None
        self.assertEqual("rejected_stale", stale.action.receipt_status)

    def _trajectory(self, template_id: str) -> Trajectory:
        return self.suite.trajectories[template_id]

    def _case(self, template_id: str) -> FrozenEvalCase:
        return next(
            item
            for item in self.suite.cases
            if item.expected_trajectory_id == template_id
        )

    def _runner_for_case(
        self,
        case: FrozenEvalCase,
        *,
        trajectories: dict[str, Trajectory] | None = None,
    ) -> EvaluationRunner:
        manifest = self.suite.manifest.model_copy(update={"minimum_case_count": 1})
        return EvaluationRunner(
            FrozenSuite(
                manifest=manifest,
                cases=(case,),
                trajectories=(
                    self.suite.trajectories if trajectories is None else trajectories
                ),
                observations=(),
            )
        )


class FrozenEvaluationArtifactShapeTests(unittest.TestCase):
    def test_every_jsonl_line_is_an_explicit_object(self) -> None:
        for name in ("cases.jsonl", "baseline-observations.jsonl"):
            with self.subTest(name=name):
                lines = (SUITE_DIR / name).read_text(encoding="utf-8").splitlines()
                self.assertTrue(lines)
                self.assertTrue(all(isinstance(json.loads(line), dict) for line in lines))


if __name__ == "__main__":
    unittest.main()
