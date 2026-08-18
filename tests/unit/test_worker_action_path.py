from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from typing import Any

from intent_platform.application.default_action_policies import (
    default_action_dependency_lock,
)
from intent_platform.application.outbox import OutboxPermanentError
from intent_platform.application.run_launch_worker import RunLaunchWorker
from intent_platform.domain.enums import ActionName
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.worker.action_path import (
    EMERGENCY_DENY_EPOCH,
    RoutingActionExecutor,
    build_outbox_worker,
    build_run_launch_worker,
)

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


class _Collection:
    def find_one(self, *args: object, **kwargs: object) -> None:
        return None

    def insert_one(self, *args: object, **kwargs: object) -> object:
        return object()

    def find_one_and_update(self, *args: object, **kwargs: object) -> None:
        return None


class _Database:
    def __getitem__(self, name: str) -> _Collection:
        return _Collection()


class _Client:
    def __getitem__(self, name: str) -> _Database:
        return _Database()


class _Gateway:
    def invoke(self, request: object) -> object:
        raise AssertionError("composition must not call the model")


class _Executor:
    def __init__(self, action: ActionName) -> None:
        self.action = action
        self.calls = 0

    def execute(self, command: ActionCommand, *, now: Any) -> ExecutionReceipt:
        self.calls += 1
        raise AssertionError("test executor should not build a receipt")


class RoutingExecutorTests(unittest.TestCase):
    def test_a_command_reaches_only_the_executor_bound_to_its_action(self) -> None:
        from tests.unit.test_invariants import chain

        bonus = _Executor(ActionName.REQUEST_BONUS)
        reply = _Executor(ActionName.STORE_REPLY)
        router = RoutingActionExecutor(
            {ActionName.REQUEST_BONUS: bonus, ActionName.STORE_REPLY: reply}
        )

        with self.assertRaises(AssertionError):
            router.execute(chain().command, now=NOW)

        self.assertEqual(1, bonus.calls)
        self.assertEqual(0, reply.calls)

    def test_an_unbound_action_is_refused_permanently(self) -> None:
        from tests.unit.test_invariants import chain

        router = RoutingActionExecutor({ActionName.STORE_REPLY: _Executor(ActionName.STORE_REPLY)})

        with self.assertRaises(OutboxPermanentError):
            router.execute(chain().command, now=NOW)


class CompositionTests(unittest.TestCase):
    def test_every_published_action_is_bound_to_an_executor(self) -> None:
        worker = build_outbox_worker(
            database=_Database(),
            shared_client=_Client(),
            tenant_id="tenant-a",
            worker_id="worker-1",
            lease_duration=timedelta(seconds=30),
            retry_delay=timedelta(seconds=1),
        )

        router = worker._executor  # noqa: SLF001 - assert the composed binding
        assert isinstance(router, RoutingActionExecutor)
        bound = router._executors  # noqa: SLF001
        self.assertEqual(set(ActionName), set(bound))

    def test_each_executor_uses_the_executor_ref_its_binding_pins(self) -> None:
        worker = build_outbox_worker(
            database=_Database(),
            shared_client=_Client(),
            tenant_id="tenant-a",
            worker_id="worker-1",
            lease_duration=timedelta(seconds=30),
            retry_delay=timedelta(seconds=1),
        )
        router = worker._executor  # noqa: SLF001
        assert isinstance(router, RoutingActionExecutor)
        bindings = {
            binding.action: binding.executor_ref
            for binding in default_action_dependency_lock().action_bindings
        }

        for action, executor in router._executors.items():  # noqa: SLF001
            with self.subTest(action=action):
                self.assertEqual(
                    bindings[action],
                    executor._executor_ref,  # noqa: SLF001
                )

    def test_the_run_launch_worker_composes_without_touching_the_model(self) -> None:
        worker = build_run_launch_worker(
            database=_Database(),
            shared_client=_Client(),
            gateway=_Gateway(),
            tenant_id="tenant-a",
            worker_id="worker-1",
            model_name="gpt-5.6-luna",
            language="ru",
            lease_duration=timedelta(seconds=60),
            retry_delay=timedelta(seconds=5),
        )

        self.assertIsInstance(worker, RunLaunchWorker)

    def test_the_engine_and_the_boundary_agree_on_the_deny_epoch(self) -> None:
        from intent_platform.application.policy_engine import StaticEmergencyDeny

        # A disagreement here would refuse every commit, so the constant the
        # boundary reads must equal the epoch the engine authorizes with.
        engine_epoch = StaticEmergencyDeny().current(tenant_id="tenant-a").epoch

        self.assertEqual(engine_epoch, EMERGENCY_DENY_EPOCH)


if __name__ == "__main__":
    unittest.main()
