from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from typing import Any

from intent_platform.application.default_action_policies import (
    default_action_dependency_lock,
)
from intent_platform.application.evidence_tool_handlers import EvidenceReadToolHandler
from intent_platform.application.model_gateway import (
    StructuredModelRequest,
    StructuredModelResponse,
)
from intent_platform.application.outbox import OutboxPermanentError
from intent_platform.application.run_launch_worker import RunLaunchWorker
from intent_platform.application.run_timing import (
    ACTION_RUN_DEADLINE,
    MIN_ACTION_RUN_LEASE,
)
from intent_platform.application.turn_run_launcher import RunLaunchError
from intent_platform.domain.context import ActionBindingLock
from intent_platform.domain.enums import ActionName
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.worker.action_path import (
    EMERGENCY_DENY_EPOCH,
    ActingRuntimeFactory,
    RoutingActionExecutor,
    build_outbox_worker,
    build_run_launch_worker,
)

from tests.unit.factories import ACTION_BINDING_LOCK, EXECUTOR, ref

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
    def invoke(self, request: StructuredModelRequest) -> StructuredModelResponse:
        del request
        raise AssertionError("composition must not call the model")


class _Executor:
    def __init__(self, binding: ActionBindingLock) -> None:
        self._binding = binding
        self.calls = 0

    @property
    def binding(self) -> ActionBindingLock:
        return self._binding

    def execute(self, command: ActionCommand, *, now: Any) -> ExecutionReceipt:
        self.calls += 1
        raise AssertionError("test executor should not build a receipt")


def _binding(action: ActionName) -> ActionBindingLock:
    slug = action.value.replace("_", "-")
    return ActionBindingLock(
        action=action,
        action_ref=ref("action", slug),
        binding_ref=ref("action-binding", f"local-{slug}"),
        executor_ref=EXECUTOR,
    )


class RoutingExecutorTests(unittest.TestCase):
    def test_a_command_reaches_only_the_executor_bound_to_its_action(self) -> None:
        from tests.unit.test_invariants import chain

        bonus = _Executor(ACTION_BINDING_LOCK)
        reply_binding = _binding(ActionName.STORE_REPLY)
        reply = _Executor(reply_binding)
        router = RoutingActionExecutor(
            {
                ACTION_BINDING_LOCK.binding_ref: bonus,
                reply_binding.binding_ref: reply,
            }
        )

        with self.assertRaises(AssertionError):
            router.execute(chain().command, now=NOW)

        self.assertEqual(1, bonus.calls)
        self.assertEqual(0, reply.calls)

    def test_an_unbound_action_is_refused_permanently(self) -> None:
        from tests.unit.test_invariants import chain

        reply_binding = _binding(ActionName.STORE_REPLY)
        router = RoutingActionExecutor(
            {reply_binding.binding_ref: _Executor(reply_binding)}
        )

        with self.assertRaises(OutboxPermanentError):
            router.execute(chain().command, now=NOW)

    def test_an_old_binding_cannot_reach_the_current_executor_for_the_same_action(self) -> None:
        from tests.unit.test_invariants import chain

        current = _Executor(ACTION_BINDING_LOCK)
        router = RoutingActionExecutor(
            {ACTION_BINDING_LOCK.binding_ref: current}
        )
        old_binding_ref = ACTION_BINDING_LOCK.binding_ref.model_copy(
            update={"version": "0.9.0"}
        )
        old_command = chain().command.model_copy(
            update={"action_binding_ref": old_binding_ref}
        )

        with self.assertRaisesRegex(OutboxPermanentError, "exact action binding"):
            router.execute(old_command, now=NOW)

        self.assertEqual(0, current.calls)

    def test_an_old_binding_is_drained_only_when_it_is_registered_explicitly(self) -> None:
        from tests.unit.test_invariants import chain

        old_binding = ACTION_BINDING_LOCK.model_copy(
            update={
                "binding_ref": ACTION_BINDING_LOCK.binding_ref.model_copy(
                    update={"version": "0.9.0"}
                ),
                "executor_ref": EXECUTOR.model_copy(update={"version": "0.9.0"}),
            }
        )
        current = _Executor(ACTION_BINDING_LOCK)
        old = _Executor(old_binding)
        router = RoutingActionExecutor(
            {
                ACTION_BINDING_LOCK.binding_ref: current,
                old_binding.binding_ref: old,
            }
        )
        old_command = chain().command.model_copy(
            update={"action_binding_ref": old_binding.binding_ref}
        )

        with self.assertRaisesRegex(AssertionError, "should not build a receipt"):
            router.execute(old_command, now=NOW)

        self.assertEqual(0, current.calls)
        self.assertEqual(1, old.calls)

    def test_a_registry_key_cannot_relabel_an_executor_binding(self) -> None:
        with self.assertRaisesRegex(ValueError, "registry key"):
            RoutingActionExecutor(
                {
                    ACTION_BINDING_LOCK.binding_ref.model_copy(
                        update={"version": "2.0.0"}
                    ): _Executor(ACTION_BINDING_LOCK)
                }
            )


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
        expected = {
            binding.binding_ref
            for binding in default_action_dependency_lock().action_bindings
        }
        self.assertEqual(expected, set(bound))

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
            binding.binding_ref: binding
            for binding in default_action_dependency_lock().action_bindings
        }

        for binding_ref, executor in router._executors.items():  # noqa: SLF001
            with self.subTest(binding_ref=binding_ref):
                self.assertEqual(bindings[binding_ref], executor.binding)

    def test_the_run_launch_worker_composes_without_touching_the_model(self) -> None:
        worker = build_run_launch_worker(
            database=_Database(),
            shared_client=_Client(),
            gateway=_Gateway(),
            tenant_id="tenant-a",
            worker_id="worker-1",
            model_name="gpt-5.6-luna",
            lease_duration=MIN_ACTION_RUN_LEASE,
            retry_delay=timedelta(seconds=5),
        )

        self.assertIsInstance(worker, RunLaunchWorker)
        self.assertEqual(
            ACTION_RUN_DEADLINE,
            worker._launcher._deadline,  # noqa: SLF001 - production timing contract
        )

    def test_the_run_launch_builder_rejects_a_short_commit_lease(self) -> None:
        with self.assertRaisesRegex(ValueError, "at least 65 seconds"):
            build_run_launch_worker(
                database=_Database(),
                shared_client=_Client(),
                gateway=_Gateway(),
                tenant_id="tenant-a",
                worker_id="worker-1",
                model_name="gpt-5.6-luna",
                lease_duration=MIN_ACTION_RUN_LEASE - timedelta(microseconds=1),
                retry_delay=timedelta(seconds=5),
            )

    def test_one_injected_clock_reaches_every_live_decision_component(self) -> None:
        def clock() -> datetime:
            return NOW

        worker = build_run_launch_worker(
            database=_Database(),
            shared_client=_Client(),
            gateway=_Gateway(),
            tenant_id="tenant-a",
            worker_id="worker-1",
            model_name="gpt-5.6-luna",
            lease_duration=MIN_ACTION_RUN_LEASE,
            retry_delay=timedelta(seconds=5),
            clock=clock,
        )

        self.assertIs(worker._clock, clock)  # noqa: SLF001 - composition contract
        runtimes = worker._launcher._runtimes  # noqa: SLF001 - composition contract
        self.assertIsInstance(runtimes, ActingRuntimeFactory)
        assert isinstance(runtimes, ActingRuntimeFactory)
        self.assertIs(runtimes._clock, clock)  # noqa: SLF001 - composition contract

        runtime = runtimes.create(tenant_id="tenant-a", language="pl")

        self.assertIs(runtime._clock, clock)  # noqa: SLF001 - composition contract
        self.assertIs(
            runtime._understanding._clock,  # noqa: SLF001 - composition contract
            clock,
        )
        registry = runtime._executor._registry  # noqa: SLF001 - composition contract
        handlers = tuple(
            registration.handler
            for registration in registry._by_ref.values()  # noqa: SLF001
        )
        self.assertEqual(len(handlers), 5)
        for handler in handlers:
            self.assertIsInstance(handler, EvidenceReadToolHandler)
            assert isinstance(handler, EvidenceReadToolHandler)
            self.assertIs(handler._clock, clock)  # noqa: SLF001

    def test_the_run_launch_worker_has_no_in_memory_scenario_fallback(self) -> None:
        worker = build_run_launch_worker(
            database=_Database(),
            shared_client=_Client(),
            gateway=_Gateway(),
            tenant_id="tenant-a",
            worker_id="worker-1",
            model_name="gpt-5.6-luna",
            lease_duration=MIN_ACTION_RUN_LEASE,
            retry_delay=timedelta(seconds=5),
        )

        with self.assertRaisesRegex(RunLaunchError, "assignment"):
            worker._launcher._dependency_lock_factory(  # noqa: SLF001
                tenant_id="tenant-a"
            )

    def test_the_engine_and_the_boundary_agree_on_the_deny_epoch(self) -> None:
        from intent_platform.application.policy_engine import StaticEmergencyDeny

        # A disagreement here would refuse every commit, so the constant the
        # boundary reads must equal the epoch the engine authorizes with.
        engine_epoch = StaticEmergencyDeny().current(tenant_id="tenant-a").epoch

        self.assertEqual(engine_epoch, EMERGENCY_DENY_EPOCH)


if __name__ == "__main__":
    unittest.main()
