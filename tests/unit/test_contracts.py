from __future__ import annotations

import unittest
from datetime import datetime, timezone

from pydantic import ValidationError

from intent_platform.domain.base import ArtifactRef, fingerprint_text
from intent_platform.domain.context import TurnSnapshot
from intent_platform.domain.decisions import RequestBonusArgs
from intent_platform.domain.enums import TurnCloseReason
from intent_platform.domain.limits import ExecutionLimits


class ExecutionLimitsTests(unittest.TestCase):
    def test_accepted_defaults_are_frozen(self) -> None:
        limits = ExecutionLimits()
        self.assertEqual(3, limits.max_intents)
        self.assertEqual(4, limits.max_parallel_read_tools)
        self.assertEqual(2, limits.max_model_calls)
        self.assertEqual(10, limits.max_messages)
        self.assertEqual(12_000, limits.max_characters)

    def test_platform_ceiling_cannot_be_overridden(self) -> None:
        with self.assertRaises(ValidationError):
            ExecutionLimits(max_intents=4)
        with self.assertRaises(ValidationError):
            ExecutionLimits(max_parallel_read_tools=5)
        with self.assertRaises(ValidationError):
            ExecutionLimits(max_model_calls=3)

    def test_quiet_window_must_precede_hard_window(self) -> None:
        with self.assertRaises(ValidationError):
            ExecutionLimits(quiet_window_seconds=2.0, hard_window_seconds=2.0)


class StrictContractTests(unittest.TestCase):
    def test_extra_fields_are_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            RequestBonusArgs(tenant_id="tenant-a", subject_id="user-1", role="vip")

    def test_contracts_are_immutable(self) -> None:
        args = RequestBonusArgs(tenant_id="tenant-a", subject_id="user-1")
        with self.assertRaises(ValidationError):
            args.subject_id = "user-2"  # type: ignore[misc]

    def test_naive_datetime_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            TurnSnapshot(
                tenant_id="tenant-a",
                conversation_id="c-1",
                turn_id="t-1",
                conversation_revision=1,
                high_watermark=1,
                message_ids=("m-1",),
                text="hello",
                closed_at=datetime(2026, 8, 17, 12, 0),
                close_reason=TurnCloseReason.MANUAL_SUBMIT,
            )

    def test_turn_rejects_duplicate_messages(self) -> None:
        with self.assertRaises(ValidationError):
            TurnSnapshot(
                tenant_id="tenant-a",
                conversation_id="c-1",
                turn_id="t-1",
                conversation_revision=2,
                high_watermark=2,
                message_ids=("m-1", "m-1"),
                text="hello again",
                closed_at=datetime(2026, 8, 17, 12, 0, tzinfo=timezone.utc),
                close_reason=TurnCloseReason.QUIET_WINDOW,
            )

    def test_fingerprint_is_canonical(self) -> None:
        left = ArtifactRef(
            artifact_id="a",
            artifact_kind="evidence_item",
            tenant_id="tenant-a",
            run_id="run-1",
            fingerprint=fingerprint_text("x"),
        )
        right = ArtifactRef(
            artifact_id="a",
            artifact_kind="evidence_item",
            tenant_id="tenant-a",
            run_id="run-1",
            fingerprint=fingerprint_text("x"),
        )
        self.assertEqual(
            left.canonical_fingerprint(),
            right.canonical_fingerprint(),
        )

    def test_artifact_reference_is_scoped_by_tenant_and_run(self) -> None:
        left = ArtifactRef(
            artifact_id="same-id",
            artifact_kind="evidence_item",
            tenant_id="tenant-a",
            run_id="run-1",
            fingerprint=fingerprint_text("same-content"),
        )
        right = ArtifactRef(
            artifact_id="same-id",
            artifact_kind="evidence_item",
            tenant_id="tenant-b",
            run_id="run-1",
            fingerprint=fingerprint_text("same-content"),
        )
        self.assertNotEqual(left, right)


if __name__ == "__main__":
    unittest.main()
