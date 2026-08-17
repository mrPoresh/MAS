from __future__ import annotations

import unittest

from intent_platform.domain.invariants import InvariantViolation, assert_read_plan_budget
from intent_platform.domain.retrieval import ReadCallSpec, ReadPlan
from pydantic import ValidationError

from tests.unit.factories import TOOL, context, meta, ref


def call(call_id: str, *dependencies: str) -> ReadCallSpec:
    return ReadCallSpec(
        meta=meta(f"artifact-{call_id}"),
        call_id=call_id,
        tool_ref=TOOL,
        purpose=f"read for {call_id}",
        depends_on=dependencies,
    )


class ReadPlanTests(unittest.TestCase):
    def test_independent_calls_can_use_parallelism(self) -> None:
        plan = ReadPlan(
            meta=meta("plan"),
            calls=(call("a"), call("b")),
            max_parallelism=2,
        )
        self.assertEqual(2, plan.max_parallelism)

    def test_cycle_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            ReadPlan(
                meta=meta("plan"),
                calls=(call("a", "b"), call("b", "a")),
                max_parallelism=2,
            )

    def test_more_than_four_calls_is_rejected(self) -> None:
        calls = tuple(call(str(index)) for index in range(5))
        with self.assertRaises(ValidationError):
            ReadPlan(meta=meta("plan"), calls=calls, max_parallelism=4)

    def test_unknown_dependency_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            ReadPlan(
                meta=meta("plan"),
                calls=(call("a", "missing"),),
                max_parallelism=1,
            )

    def test_unpinned_tool_is_rejected(self) -> None:
        unpinned = ReadCallSpec(
            meta=meta("artifact-unpinned"),
            call_id="unpinned",
            tool_ref=ref("tool", "other-tool"),
            purpose="attempt an unpinned read",
        )
        plan = ReadPlan(meta=meta("plan"), calls=(unpinned,), max_parallelism=1)
        with self.assertRaises(InvariantViolation):
            assert_read_plan_budget(context(), plan)


if __name__ == "__main__":
    unittest.main()
