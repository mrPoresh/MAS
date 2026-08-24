from __future__ import annotations

import unittest
from itertools import pairwise

from intent_platform.domain.enums import RunStatus
from intent_platform.domain.state_machine import InvalidRunTransition, assert_run_transition


class RunStateMachineTests(unittest.TestCase):
    def test_happy_path_transitions_are_explicit(self) -> None:
        path = (
            RunStatus.CREATED,
            RunStatus.INFERRED,
            RunStatus.RETRIEVING,
            RunStatus.EVIDENCE_READY,
            RunStatus.VERIFIED,
            RunStatus.PROPOSED,
            RunStatus.AUTHORIZED,
            RunStatus.COMMAND_READY,
            RunStatus.EXECUTING,
            RunStatus.COMPLETED,
        )
        for current, target in pairwise(path):
            assert_run_transition(current, target)

    def test_command_before_authorization_is_rejected(self) -> None:
        with self.assertRaises(InvalidRunTransition):
            assert_run_transition(RunStatus.PROPOSED, RunStatus.COMMAND_READY)

    def test_terminal_run_cannot_restart(self) -> None:
        with self.assertRaises(InvalidRunTransition):
            assert_run_transition(RunStatus.SUPERSEDED, RunStatus.RETRIEVING)

    def test_executor_cancellation_can_settle_an_executing_run(self) -> None:
        assert_run_transition(RunStatus.EXECUTING, RunStatus.CANCELLED)


if __name__ == "__main__":
    unittest.main()
