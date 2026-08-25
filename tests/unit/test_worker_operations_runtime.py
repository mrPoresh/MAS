from __future__ import annotations

import logging
import unittest
from datetime import UTC, datetime, timedelta

from intent_platform.application.turn_worker import (
    TurnAssemblyTickDisposition,
    TurnAssemblyTickOutcome,
)
from intent_platform.application.worker_operations import (
    WorkerHeartbeatState,
    WorkerRuntimeHeartbeat,
)
from intent_platform.worker.runtime import WorkerRuntime
from intent_platform.worker.settings import WorkerSettings
from pydantic import SecretStr

NOW = datetime(2026, 8, 25, 12, 0, tzinfo=UTC)


class _Client:
    def __init__(self) -> None:
        self.close_calls = 0

    def __getitem__(self, name: str) -> object:
        del name
        return object()

    def close(self) -> None:
        self.close_calls += 1


class _Processor:
    def __init__(self, tenant_id: str, *, failure: Exception | None = None) -> None:
        self.tenant_id = tenant_id
        self.failure = failure
        self.calls = 0

    def process_once(self, now: datetime) -> TurnAssemblyTickOutcome:
        self.calls += 1
        if self.failure is not None:
            raise self.failure
        return TurnAssemblyTickOutcome(
            disposition=TurnAssemblyTickDisposition.IDLE,
            tenant_id=self.tenant_id,
        )


class TurnAssemblyWorker(_Processor):
    pass


class RunLaunchWorker(_Processor):
    pass


class ActionOutboxWorker(_Processor):
    pass


class _AdvancingClock:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> datetime:
        observed_at = NOW + timedelta(milliseconds=self.calls)
        self.calls += 1
        return observed_at


class _Sink:
    def __init__(self, *, failure: Exception | None = None) -> None:
        self.failure = failure
        self.records: list[WorkerRuntimeHeartbeat] = []

    def write(self, heartbeat: WorkerRuntimeHeartbeat) -> None:
        self.records.append(heartbeat)
        if self.failure is not None:
            raise self.failure


def _settings() -> WorkerSettings:
    return WorkerSettings.model_validate(
        {
            "worker_tenants": ("tenant-a",),
            "worker_id": "worker-1",
            "worker_poll_seconds": 0.5,
            "worker_lease_seconds": 30.0,
            "worker_retry_seconds": 1.0,
            "mongo_uri": SecretStr("mongodb://localhost:27018"),
            "mongo_database": "test_database",
        }
    )


def _runtime(
    sink: _Sink,
    *,
    processor: _Processor | None = None,
) -> tuple[WorkerRuntime, _Client, _Processor]:
    client = _Client()
    active_processor = processor or _Processor("tenant-a")
    runtime = WorkerRuntime(
        settings=_settings(),
        client=client,
        processors=(("tenant-a", active_processor),),
        clock=lambda: NOW,
        sleeper=lambda seconds: None,
        logger=logging.getLogger("test.worker.operations.runtime"),
        heartbeat_sink=sink,
        instance_id="a" * 32,
    )
    return runtime, client, active_processor


class WorkerOperationsRuntimeTests(unittest.TestCase):
    def test_one_cycle_records_safe_start_busy_and_finished_states(self) -> None:
        sink = _Sink()
        runtime, _, processor = _runtime(sink)

        outcomes = runtime.process_cycle()

        self.assertEqual(1, processor.calls)
        self.assertEqual(TurnAssemblyTickDisposition.IDLE, outcomes[0].disposition)
        self.assertEqual(3, len(sink.records))
        started, busy, finished = sink.records
        self.assertEqual(WorkerHeartbeatState.RUNNING, started.state)
        self.assertIsNone(started.current_stage)
        self.assertEqual("process", busy.current_stage)
        self.assertIsNone(finished.current_stage)
        self.assertEqual("idle", finished.last_status)
        self.assertEqual("a" * 32, finished.instance_id)
        serialized = finished.model_dump(mode="json")
        for forbidden in ("mongo_uri", "api_key", "email", "raw_input"):
            self.assertNotIn(forbidden, serialized)

    def test_multi_processor_cycle_records_each_stage_without_false_degraded(
        self,
    ) -> None:
        sink = _Sink()
        client = _Client()
        processors = (
            ("tenant-a", TurnAssemblyWorker("tenant-a")),
            ("tenant-a", RunLaunchWorker("tenant-a")),
            ("tenant-a", ActionOutboxWorker("tenant-a")),
        )
        logger = logging.getLogger("test.worker.operations.runtime.multi")
        runtime = WorkerRuntime(
            settings=_settings(),
            client=client,
            processors=processors,
            clock=_AdvancingClock(),
            sleeper=lambda seconds: None,
            logger=logger,
            heartbeat_sink=sink,
            instance_id="b" * 32,
        )

        with self.assertNoLogs(logger, level="WARNING"):
            outcomes = runtime.process_cycle()

        self.assertEqual(3, len(outcomes))
        self.assertEqual(
            ["assemble", "launch", "execute"],
            [
                heartbeat.current_stage
                for heartbeat in sink.records
                if heartbeat.current_stage is not None
            ],
        )
        observed_times = [heartbeat.updated_at for heartbeat in sink.records]
        self.assertEqual(7, len(observed_times))
        self.assertEqual(sorted(observed_times), observed_times)
        self.assertEqual(len(observed_times), len(set(observed_times)))

    def test_heartbeat_storage_failure_is_nonfatal_and_reported_once(self) -> None:
        sink = _Sink(failure=RuntimeError("provider secret must not surface"))
        runtime, _, processor = _runtime(sink)

        with self.assertLogs("test.worker.operations.runtime", level="WARNING") as captured:
            outcomes = runtime.process_cycle()

        self.assertEqual(1, processor.calls)
        self.assertEqual(TurnAssemblyTickDisposition.IDLE, outcomes[0].disposition)
        self.assertEqual(1, len(captured.output))
        self.assertIn("worker_heartbeat_write_failed", captured.output[0])
        self.assertNotIn("provider secret", captured.output[0])

    def test_successful_once_run_records_stopped_before_closing_client(self) -> None:
        sink = _Sink()
        runtime, client, _ = _runtime(sink)

        self.assertEqual(0, runtime.run(once=True))

        self.assertTrue(runtime.closed)
        self.assertEqual(1, client.close_calls)
        self.assertEqual(WorkerHeartbeatState.STOPPED, sink.records[-1].state)
        self.assertEqual("worker_stopped", sink.records[-1].reason_code)

    def test_business_cycle_failure_records_failed_and_is_not_overwritten(self) -> None:
        sink = _Sink()
        processor = _Processor("tenant-a", failure=RuntimeError("provider detail"))
        runtime, client, _ = _runtime(sink, processor=processor)

        with self.assertRaisesRegex(RuntimeError, "worker cycle failed"):
            runtime.run(once=True)

        self.assertEqual(1, client.close_calls)
        self.assertEqual(WorkerHeartbeatState.FAILED, sink.records[-1].state)
        self.assertEqual("worker_cycle_failed", sink.records[-1].reason_code)


if __name__ == "__main__":
    unittest.main()
