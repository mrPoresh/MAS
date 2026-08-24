from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from intent_platform.application.model_gateway import InMemoryModelCallReservations
from intent_platform.application.read_planner import ReadPlanner
from intent_platform.domain.assembly import MessageAssemblyResult, append_message
from intent_platform.domain.enums import MessageAssemblyDisposition
from intent_platform.domain.limits import ExecutionLimits
from intent_platform.operations.load_suite import (
    DEFAULT_LOAD_SUITE_CONFIG,
    LoadSuiteConfig,
    LoadSuiteMutation,
    main,
    run_recovery_load_suite,
)
from pydantic import ValidationError


class RecoveryLoadSuiteTests(unittest.TestCase):
    def test_default_suite_drains_without_loss_and_recovers_both_crash_windows(
        self,
    ) -> None:
        report = run_recovery_load_suite()

        self.assertTrue(report.passed)
        self.assertEqual(
            DEFAULT_LOAD_SUITE_CONFIG.unique_message_count,
            report.metrics.accepted_messages,
        )
        self.assertEqual(
            report.metrics.accepted_messages,
            report.metrics.completed_messages,
        )
        self.assertEqual(0, report.metrics.outstanding_messages)
        self.assertGreater(report.metrics.duplicate_submissions, 0)
        self.assertGreater(report.metrics.recovered_messages, 0)
        self.assertEqual(
            report.metrics.worker_restarts,
            report.metrics.expired_lease_recoveries,
        )
        self.assertEqual(
            report.crash_boundaries.after_effect_before_ack_expected,
            report.metrics.duplicate_effect_suppressions,
        )
        self.assertEqual(
            report.metrics.accepted_messages,
            report.metrics.effect_records,
        )

    def test_report_exposes_backlog_latency_and_every_platform_ceiling(self) -> None:
        report = run_recovery_load_suite()

        self.assertGreater(report.metrics.backlog_high_watermark, 0)
        self.assertGreater(report.metrics.due_backlog_high_watermark, 0)
        self.assertGreater(report.metrics.latency.p50_ms, 0)
        self.assertGreaterEqual(
            report.metrics.latency.p95_ms,
            report.metrics.latency.p50_ms,
        )
        self.assertGreaterEqual(
            report.metrics.latency.p99_ms,
            report.metrics.latency.p95_ms,
        )
        self.assertGreaterEqual(
            report.metrics.latency.max_ms,
            report.metrics.latency.p99_ms,
        )
        ceiling_assertions = {
            assertion.name
            for assertion in report.assertions
            if assertion.name.startswith("ceiling.")
        }
        self.assertEqual(
            {
                "ceiling.max_intents",
                "ceiling.max_read_calls",
                "ceiling.max_parallel_reads",
                "ceiling.max_model_calls",
                "ceiling.max_state_changing_actions",
                "ceiling.quiet_window_seconds",
                "ceiling.hard_window_seconds",
                "ceiling.max_messages",
                "ceiling.max_characters",
            },
            ceiling_assertions,
        )
        self.assertTrue(
            all(
                assertion.passed
                for assertion in report.assertions
                if assertion.name.startswith("ceiling.")
            )
        )
        self.assertTrue(all(report.ceiling_guard_coverage.model_dump().values()))
        guard_assertions = {
            assertion.name for assertion in report.assertions if assertion.name.startswith("guard.")
        }
        self.assertEqual(
            {f"guard.{field_name}" for field_name in report.ceiling_guard_coverage.model_dump()},
            guard_assertions,
        )
        self.assertTrue(
            all(
                assertion.passed
                for assertion in report.assertions
                if assertion.name.startswith("guard.")
            )
        )

    def test_removed_understanding_runtime_guard_makes_the_gate_fail(self) -> None:
        with patch(
            "intent_platform.operations.load_suite.assert_understanding_budget",
            return_value=None,
        ):
            report = run_recovery_load_suite()

        self.assertFalse(report.passed)
        self.assertFalse(report.ceiling_guard_coverage.understanding_run_budget_rejected)
        failed = {item.name for item in report.assertions if not item.passed}
        self.assertIn("guard.understanding_run_budget_rejected", failed)

    def test_removed_planner_budget_guard_makes_the_gate_fail(self) -> None:
        guarded_plan = ReadPlanner.plan

        def plan_without_run_limits(
            planner: ReadPlanner,
            context: Any,
            understanding: Any,
            scenario: Any,
            *,
            created_at: Any,
            arguments_by_binding: Any = None,
        ) -> Any:
            widened = context.model_copy(update={"limits": ExecutionLimits()})
            return guarded_plan(
                planner,
                widened,
                understanding,
                scenario,
                created_at=created_at,
                arguments_by_binding=arguments_by_binding,
            )

        with patch.object(ReadPlanner, "plan", plan_without_run_limits):
            report = run_recovery_load_suite()

        self.assertFalse(report.passed)
        self.assertFalse(report.ceiling_guard_coverage.planner_run_read_budget_rejected)
        self.assertFalse(report.ceiling_guard_coverage.planner_parallelism_capped)

    def test_removed_usage_reservation_guards_make_the_gate_fail(self) -> None:
        def reserve_without_guards(
            context: Any,
            current: Any,
            *,
            model_calls: int = 0,
            read_tool_calls: int = 0,
            state_changing_actions: int = 0,
            parallel_reads_observed: int = 0,
        ) -> Any:
            del context
            return current.model_copy(
                update={
                    "model_calls": current.model_calls + model_calls,
                    "read_tool_calls": current.read_tool_calls + read_tool_calls,
                    "state_changing_actions": (
                        current.state_changing_actions + state_changing_actions
                    ),
                    "max_parallel_reads_observed": max(
                        current.max_parallel_reads_observed,
                        parallel_reads_observed,
                    ),
                }
            )

        with patch(
            "intent_platform.operations.load_suite.reserve_run_usage",
            side_effect=reserve_without_guards,
        ):
            report = run_recovery_load_suite()

        self.assertFalse(report.passed)
        coverage = report.ceiling_guard_coverage
        self.assertFalse(coverage.usage_model_budget_rejected)
        self.assertFalse(coverage.usage_read_budget_rejected)
        self.assertFalse(coverage.usage_parallel_budget_rejected)
        self.assertFalse(coverage.usage_action_budget_rejected)

    def test_removed_model_platform_guard_makes_the_gate_fail(self) -> None:
        guarded_reserve_call = InMemoryModelCallReservations.reserve_call

        def reserve_without_platform_guard(
            reservations: InMemoryModelCallReservations,
            *,
            tenant_id: Any,
            run_id: Any,
            attempt_id: Any,
            max_calls: int,
            reserved_at: Any,
        ) -> Any:
            return guarded_reserve_call(
                reservations,
                tenant_id=tenant_id,
                run_id=run_id,
                attempt_id=attempt_id,
                max_calls=min(max_calls, 2),
                reserved_at=reserved_at,
            )

        with patch.object(
            InMemoryModelCallReservations,
            "reserve_call",
            reserve_without_platform_guard,
        ):
            report = run_recovery_load_suite()

        self.assertFalse(report.passed)
        self.assertFalse(report.ceiling_guard_coverage.model_reservation_platform_limit_rejected)

    def test_removed_assembler_rollover_guard_makes_the_gate_fail(self) -> None:
        def append_without_closed_rollover(
            candidate: Any,
            message: Any,
            *,
            observed_at: Any,
        ) -> MessageAssemblyResult:
            if message.sequence == 11:
                return MessageAssemblyResult(
                    disposition=MessageAssemblyDisposition.ACCEPTED,
                    candidate=candidate,
                )
            return append_message(candidate, message, observed_at=observed_at)

        with patch(
            "intent_platform.operations.load_suite.append_message",
            side_effect=append_without_closed_rollover,
        ):
            report = run_recovery_load_suite()

        self.assertFalse(report.passed)
        self.assertFalse(report.ceiling_guard_coverage.assembler_message_rollover_enforced)

    def test_same_idempotency_keys_are_independent_across_tenants(self) -> None:
        report = run_recovery_load_suite()

        self.assertGreater(report.metrics.unscoped_idempotency_collisions, 0)
        assertion = next(
            item for item in report.assertions if item.name == "idempotency_is_tenant_scoped"
        )
        self.assertTrue(assertion.passed)

    def test_report_is_byte_reproducible_for_the_same_load_plan(self) -> None:
        first = run_recovery_load_suite()
        second = run_recovery_load_suite()

        self.assertEqual(first, second)
        self.assertEqual(first.canonical_fingerprint(), second.canonical_fingerprint())

    def test_tight_thresholds_fail_in_the_machine_report(self) -> None:
        report = run_recovery_load_suite(LoadSuiteConfig(max_backlog_items=1, max_p95_latency_ms=1))

        self.assertFalse(report.passed)
        failed = {item.name for item in report.assertions if not item.passed}
        self.assertIn("backlog_high_watermark_is_bounded", failed)
        self.assertIn("p95_latency_is_bounded", failed)

    def test_dropped_repository_ack_is_caught_by_the_real_worker_contract(self) -> None:
        report = run_recovery_load_suite(mutation=LoadSuiteMutation.DROP_ACK)

        self.assertFalse(report.passed)
        self.assertEqual(1, report.metrics.repository_contract_violations)
        failed = {item.name for item in report.assertions if not item.passed}
        self.assertIn("worker_repository_contracts_hold", failed)
        self.assertIn("accepted_messages_are_not_lost", failed)

    def test_disabling_expired_lease_recovery_fails_the_drain_gate(self) -> None:
        report = run_recovery_load_suite(mutation=LoadSuiteMutation.DISABLE_LEASE_RECOVERY)

        self.assertFalse(report.passed)
        self.assertGreater(report.metrics.worker_restarts, 0)
        self.assertEqual(0, report.metrics.expired_lease_recoveries)
        failed = {item.name for item in report.assertions if not item.passed}
        self.assertIn("expired_leases_are_recovered", failed)
        self.assertIn("accepted_messages_are_not_lost", failed)

    def test_disabling_business_idempotency_fails_exactly_once_assertions(self) -> None:
        report = run_recovery_load_suite(mutation=LoadSuiteMutation.DISABLE_IDEMPOTENCY)

        self.assertFalse(report.passed)
        self.assertGreater(
            report.metrics.effect_records,
            report.metrics.accepted_messages,
        )
        failed = {item.name for item in report.assertions if not item.passed}
        self.assertIn("crash_after_effect_is_deduplicated", failed)
        self.assertIn("effects_are_exactly_once", failed)

    def test_unbounded_or_invalid_shapes_are_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            LoadSuiteConfig(
                tenant_count=8,
                conversations_per_tenant=64,
                messages_per_conversation=10,
            )
        with self.assertRaises(ValidationError):
            LoadSuiteConfig(messages_per_conversation=11)
        with self.assertRaises(ValidationError):
            LoadSuiteConfig(max_ticks=20, lease_ticks=15, delay_ticks=10)

    def test_cli_writes_a_machine_readable_passing_report(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            output_path = Path(temporary_directory) / "p6-report.json"

            exit_code = main(("--output", str(output_path)))
            payload = json.loads(output_path.read_text(encoding="utf-8"))

        self.assertEqual(0, exit_code)
        self.assertTrue(payload["passed"])
        self.assertEqual("1.0", payload["schema_version"])
        self.assertEqual(
            payload["metrics"]["accepted_messages"],
            payload["metrics"]["completed_messages"],
        )


if __name__ == "__main__":
    unittest.main()
