from __future__ import annotations

import json
import logging
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from datetime import UTC, datetime, timedelta, timezone
from io import StringIO
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from intent_platform.api.telemetry import FlowTelemetryMiddleware
from intent_platform.observability import (
    REQUIRED_FLOW_STAGES,
    FlowEvent,
    FlowRecorder,
    LoggingSettings,
    Severity,
    activate_trace,
    bind_current_context,
    configure_flow_logging,
    current_trace,
    new_trace,
)
from intent_platform.observability.logging import _NonFatalRotatingFileHandler
from pydantic import ValidationError
from starlette.testclient import TestClient


class _CaptureExporter:
    def __init__(self) -> None:
        self.events: list[FlowEvent] = []

    def export(self, event: FlowEvent) -> None:
        self.events.append(event)


def _event_payload(**overrides: object) -> dict[str, object]:
    return {
        "timestamp": datetime.now(UTC),
        "severity": Severity.INFO,
        "service": "api",
        "environment": "test",
        "event": "request.finished",
        "stage": "ingress",
        "status": "completed",
        "sequence": 1,
        "ordering_epoch": 1,
        "ordering_lane": "3" * 32,
        "lane_sequence": 1,
        "order_key": f"{'1':0>20}/{'3' * 32}/{'1':0>20}",
        "trace_id": "1" * 32,
        "span_id": "2" * 16,
        **overrides,
    }


class ObservabilityTests(unittest.TestCase):
    def tearDown(self) -> None:
        for name in ("intent_platform.api.flow", "intent_platform.worker.flow"):
            logger = logging.getLogger(name)
            for handler in logger.handlers:
                handler.close()
            logger.handlers.clear()

    def test_flow_event_is_a_closed_safe_metadata_allowlist(self) -> None:
        with self.assertRaises(ValidationError):
            FlowEvent.model_validate(
                _event_payload(raw_message="must never be accepted"),
                strict=True,
            )

        unsafe_fields = (
            {"tenant_id": "raw-secret@example.test"},
            {"tenant_id": "uri:shaped"},
            {"policy_refs": ("http://user:password@host/path?token=secret",)},
            {"policy_refs": ("contains whitespace",)},
        )
        for unsafe_field in unsafe_fields:
            with self.subTest(unsafe_field=unsafe_field), self.assertRaises(ValidationError):
                FlowEvent.model_validate(
                    _event_payload(**unsafe_field),
                    strict=True,
                )

        with self.assertRaisesRegex(ValidationError, "order_key contradicts"):
            FlowEvent.model_validate(
                _event_payload(lane_sequence=2),
                strict=True,
            )

    def test_timestamp_is_utc_and_serializes_with_fixed_fraction_and_z(self) -> None:
        event = FlowEvent.model_validate(
            _event_payload(timestamp=datetime(2026, 8, 24, 1, 2, 3, 123, tzinfo=UTC)),
            strict=True,
        )
        self.assertEqual(
            event.model_dump(mode="json")["timestamp"],
            "2026-08-24T01:02:03.000123Z",
        )

        with self.assertRaises(ValidationError):
            FlowEvent.model_validate(
                _event_payload(
                    timestamp=datetime(
                        2026,
                        8,
                        24,
                        1,
                        2,
                        3,
                        tzinfo=timezone(timedelta(hours=1)),
                    )
                ),
                strict=True,
            )

    def test_model_input_telemetry_is_bounded_metadata_without_message_text(self) -> None:
        event = FlowEvent.model_validate(
            _event_payload(
                event="model.input.selected",
                stage="launch",
                status="selected",
                model_input_mode="contextual",
                history_message_count=4,
                current_turn_message_count=1,
                history_character_count=120,
                current_turn_character_count=18,
                current_turn_sequence_from=7,
                current_turn_sequence_to=8,
            ),
            strict=True,
        )

        self.assertEqual("contextual", event.model_input_mode)
        self.assertEqual(7, event.current_turn_sequence_from)
        self.assertEqual(8, event.current_turn_sequence_to)
        self.assertNotIn("message_text", event.model_dump(mode="json"))

        self.assertNotIn("model_input_fingerprint", event.model_dump(mode="json"))

        with self.assertRaises(ValidationError):
            FlowEvent.model_validate(
                _event_payload(model_input_fingerprint="a" * 64),
                strict=True,
            )

        for sequence_from, sequence_to in ((None, 1), (2, None), (3, 2)):
            with self.subTest(
                sequence_from=sequence_from,
                sequence_to=sequence_to,
            ), self.assertRaises(ValidationError):
                FlowEvent.model_validate(
                    _event_payload(
                        current_turn_sequence_from=sequence_from,
                        current_turn_sequence_to=sequence_to,
                    ),
                    strict=True,
                )

    def test_recorder_uses_constant_memory_monotonic_service_sequence(self) -> None:
        trace = new_trace(trace_id="a" * 32)
        recorder = FlowRecorder(service="worker", environment="test")

        first = recorder.emit(
            event="worker.tick",
            stage="assemble",
            status="completed",
            trace=trace,
            tenant_id="tenant-a",
        )
        for index in range(8_500):
            recorder.emit(
                event="worker.tick",
                stage="assemble",
                status="completed",
                trace=new_trace(trace_id=f"{index + 1:032x}"),
            )
        resumed = recorder.emit(
            event="worker.tick",
            stage="launch",
            status="completed",
            trace=trace.child(span_id="b" * 16),
            tenant_id="tenant-a",
        )

        self.assertGreater(resumed.sequence, first.sequence)
        self.assertEqual(first.trace_id, resumed.trace_id)
        self.assertNotIn("_sequences", vars(recorder))

    def test_persisted_reservation_prevents_sequence_rollback_after_restart(self) -> None:
        trace = new_trace(trace_id="f" * 32)
        first_process = FlowRecorder(service="worker", environment="test")

        with activate_trace(trace):
            first = first_process.emit(
                event="worker.tick",
                stage="assemble",
                status="started",
            )
            persisted = current_trace()
            assert persisted is not None
            later = first_process.emit(
                event="worker.tick",
                stage="assemble",
                status="completed",
            )

        self.assertIsNotNone(persisted.sequence_reservation_id)
        self.assertIsNotNone(persisted.sequence_reserved_until)
        self.assertEqual(first.sequence, persisted.sequence)
        self.assertGreater(later.sequence, persisted.sequence)
        self.assertEqual(first.ordering_epoch, later.ordering_epoch)
        self.assertEqual(first.ordering_lane, later.ordering_lane)
        self.assertGreater(later.lane_sequence, first.lane_sequence)

        restarted_process = FlowRecorder(service="worker", environment="test")
        with activate_trace(persisted):
            resumed = restarted_process.emit(
                event="worker.tick",
                stage="launch",
                status="started",
            )

        self.assertGreater(resumed.sequence, later.sequence)
        assert persisted.sequence_reserved_until is not None
        self.assertGreater(resumed.sequence, persisted.sequence_reserved_until)
        self.assertEqual(resumed.ordering_epoch, later.ordering_epoch + 1)
        self.assertNotEqual(resumed.ordering_lane, later.ordering_lane)
        self.assertGreater(resumed.order_key, later.order_key)

    def test_independent_recorders_use_distinct_concurrent_ordering_lanes(self) -> None:
        trace = new_trace(trace_id="e" * 32)
        predecessor = FlowRecorder(service="api", environment="test")
        with activate_trace(trace):
            parent = predecessor.emit(
                event="ingress.persisted",
                stage="persist",
                status="completed",
            )
            persisted = current_trace()
        assert persisted is not None

        first_owner = FlowRecorder(service="worker", environment="test")
        second_owner = FlowRecorder(service="worker", environment="test")
        with activate_trace(persisted):
            first = first_owner.emit(
                event="read.call.started",
                stage="read_execute",
                status="started",
            )
        with activate_trace(persisted):
            second = second_owner.emit(
                event="read.call.started",
                stage="read_execute",
                status="started",
            )

        # Without shared CAS both owners may choose the same compatibility
        # scalar. The composite key keeps the same-epoch lanes distinct and
        # makes their deterministic display order explicit, not chronological.
        self.assertEqual(first.sequence, second.sequence)
        self.assertEqual(first.ordering_epoch, parent.ordering_epoch + 1)
        self.assertEqual(second.ordering_epoch, first.ordering_epoch)
        self.assertNotEqual(first.ordering_lane, second.ordering_lane)
        self.assertNotEqual(first.order_key, second.order_key)
        self.assertEqual(
            sorted((first.order_key, second.order_key)),
            sorted({first.order_key, second.order_key}),
        )

    def test_nested_and_concurrent_same_recorder_events_share_one_ordering_lane(self) -> None:
        capture = _CaptureExporter()
        recorder = FlowRecorder(service="worker", environment="test", exporter=capture)
        trace = new_trace(trace_id="d" * 32)
        with (
            activate_trace(trace),
            recorder.stage(event="run.launch", stage="launch"),
            recorder.stage(event="read.execute", stage="read_execute"),
        ):
            calls = tuple(
                bind_current_context(
                    lambda: recorder.emit(
                        event="read.call.outcome",
                        stage="read_execute",
                        status="completed",
                    )
                )
                for _ in range(4)
            )
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = tuple(pool.submit(call) for call in calls)
                concurrent = tuple(
                    future.result()
                    for future in futures
                )

        events = tuple(capture.events)
        self.assertEqual({event.ordering_epoch for event in events}, {1})
        self.assertEqual(len({event.ordering_lane for event in events}), 1)
        self.assertEqual(len({event.lane_sequence for event in events}), len(events))
        self.assertEqual(len({event.order_key for event in concurrent}), len(concurrent))

    def test_invalid_optional_metadata_is_redacted_and_never_throws(self) -> None:
        capture = _CaptureExporter()
        recorder = FlowRecorder(
            service="worker",
            environment="test",
            exporter=capture,
        )
        trace = new_trace(trace_id="b" * 32)

        emitted = recorder.emit(
            event="worker.execute.tick.finished",
            stage="execute",
            status="completed",
            trace=trace,
            tenant_id="tenant:a",
            policy_refs=("https://user:secret@example.test/path?token=raw",),
        )
        with recorder.stage(
            event="action.execute",
            stage="execute",
            trace=trace,
            fields={"worker_id": "worker:1"},
        ):
            pass

        self.assertEqual(emitted.reason_code, "metadata_rejected")
        self.assertIsNone(emitted.tenant_id)
        self.assertEqual(emitted.policy_refs, ())
        self.assertTrue(all(event.reason_code == "metadata_rejected" for event in capture.events))
        self.assertNotIn("tenant:a", repr(capture.events))
        self.assertNotIn("secret", repr(capture.events))

    def test_context_is_explicitly_copied_into_executor_thread(self) -> None:
        trace = new_trace(trace_id="c" * 32)
        with activate_trace(trace), ThreadPoolExecutor(max_workers=1) as pool:
            observed = pool.submit(bind_current_context(current_trace)).result()
        self.assertEqual(observed, trace)
        self.assertIsNone(current_trace())

    def test_logging_writes_human_and_one_json_object_per_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            recorder = configure_flow_logging(
                LoggingSettings(
                    service="api",
                    environment="test",
                    directory=path,
                    console=False,
                    max_bytes=1_024,
                    backup_count=2,
                )
            )
            recorder.emit(
                event="request.finished",
                stage="ingress",
                status="completed",
                trace=new_trace(trace_id="d" * 32),
                duration_ms=1.25,
                tenant_id="tenant-a",
            )
            self._close_logger("intent_platform.api.flow")

            human = (path / "api.log").read_text(encoding="utf-8")
            lines = (path / "api.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertIn("event=request.finished", human)
            self.assertEqual(len(lines), 1)
            payload = json.loads(lines[0])
            self.assertEqual(payload["schema_version"], "1.1")
            self.assertEqual(payload["tenant_id"], "tenant-a")
            self.assertEqual(payload["duration_ms"], 1.25)
            self.assertRegex(
                payload["order_key"],
                r"^[0-9]{20}/[a-f0-9]{32}/[0-9]{20}$",
            )
            self.assertIn(f"order_key={payload['order_key']}", human)
            self.assertRegex(
                payload["timestamp"],
                r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$",
            )
            self.assertNotIn("raw_message", payload)

    def test_reconfiguration_and_close_release_only_owned_handlers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            settings = LoggingSettings(
                service="api",
                environment="test",
                directory=Path(directory),
                console=False,
            )
            first = configure_flow_logging(settings)
            logger = logging.getLogger("intent_platform.api.flow")
            first_handlers = tuple(logger.handlers)

            second = configure_flow_logging(settings)

            self.assertTrue(first_handlers)
            self.assertTrue(
                all(bool(getattr(handler, "_closed", False)) for handler in first_handlers)
            )
            self.assertTrue(all(handler not in logger.handlers for handler in first_handlers))
            second_handlers = tuple(logger.handlers)
            first.close()
            self.assertEqual(second_handlers, tuple(logger.handlers))

            second.close()
            self.assertEqual((), tuple(logger.handlers))
            self.assertTrue(
                all(bool(getattr(handler, "_closed", False)) for handler in second_handlers)
            )

    def test_generic_log_fallback_drops_message_and_exception_content(self) -> None:
        stream = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            configure_flow_logging(
                LoggingSettings(
                    service="api",
                    environment="test",
                    directory=Path(directory),
                    console=True,
                ),
                stream=stream,
            )
            logger = logging.getLogger("intent_platform.api.flow")
            try:
                raise RuntimeError("raw-secret-exception@example.test")
            except RuntimeError:
                logger.exception("raw-secret-message@example.test")
            self._close_logger("intent_platform.api.flow")

        rendered = stream.getvalue()
        self.assertEqual(rendered, "operational_diagnostic status=degraded\n")
        self.assertNotIn("raw-secret", rendered)

    def test_logging_settings_bound_rotation(self) -> None:
        with self.assertRaisesRegex(ValueError, "max_bytes"):
            LoggingSettings(service="api", environment="test", max_bytes=100)
        with self.assertRaisesRegex(ValueError, "backup"):
            LoggingSettings(service="api", environment="test", backup_count=0)

    def test_api_middleware_preserves_trace_without_request_content(self) -> None:
        exporter = _CaptureExporter()
        recorder = FlowRecorder(service="api", environment="test", exporter=exporter)
        app = FastAPI()
        app.add_middleware(FlowTelemetryMiddleware, recorder=recorder)

        @app.get("/private/{value}")
        def private(value: str) -> dict[str, str]:
            return {"value": value}

        response = TestClient(app).get(
            "/private/raw-personal-value",
            headers={"traceparent": ("00-11111111111111111111111111111111-2222222222222222-01")},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response.headers["traceparent"].startswith("00-11111111111111111111111111111111-")
        )
        self.assertEqual(
            [event.event for event in exporter.events],
            ["http.request.started", "http.request.finished"],
        )
        self.assertNotIn("raw-personal-value", repr(exporter.events))

    def test_log_directory_failure_is_nonfatal_and_sanitized(self) -> None:
        def fail_mkdir(*args: object, **kwargs: object) -> None:
            del args, kwargs
            raise OSError("secret filesystem location")

        stderr = StringIO()
        with patch.object(Path, "mkdir", new=fail_mkdir), redirect_stderr(stderr):
            recorder = configure_flow_logging(
                LoggingSettings(service="api", environment="test", console=False)
            )
            recorder.emit(
                event="request.finished",
                stage="ingress",
                status="completed",
                trace=new_trace(),
            )

        diagnostic = stderr.getvalue()
        self.assertEqual(
            diagnostic,
            "operational_log_sink_failed status=degraded\n",
        )
        self.assertNotIn("secret", diagnostic)

    def test_broken_file_handler_disables_itself_while_console_continues(self) -> None:
        attempts = 0

        def fail_emit(
            handler: RotatingFileHandler,
            record: logging.LogRecord,
        ) -> None:
            nonlocal attempts
            del handler, record
            attempts += 1
            raise OSError("provider path must stay hidden")

        with tempfile.TemporaryDirectory() as directory:
            stream = StringIO()
            logger = logging.getLogger("test.nonfatal-file-handler")
            logger.handlers.clear()
            logger.propagate = False
            console = logging.StreamHandler(stream)
            broken = _NonFatalRotatingFileHandler(
                Path(directory) / "broken.log",
                maxBytes=1_024,
                backupCount=1,
                delay=True,
            )
            logger.addHandler(console)
            logger.addHandler(broken)
            logger.setLevel(logging.INFO)

            with patch.object(RotatingFileHandler, "emit", new=fail_emit):
                logger.info("first-safe-diagnostic")
                logger.info("second-safe-diagnostic")

            self.assertEqual(attempts, 1)
            self.assertEqual(stream.getvalue().count("safe-diagnostic"), 2)
            broken.close()

    def test_rotation_is_bounded_and_services_use_distinct_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            api = configure_flow_logging(
                LoggingSettings(
                    service="api",
                    environment="test",
                    directory=path,
                    console=False,
                    max_bytes=1_024,
                    backup_count=2,
                )
            )
            worker = configure_flow_logging(
                LoggingSettings(
                    service="worker",
                    environment="test",
                    directory=path,
                    console=False,
                    max_bytes=1_024,
                    backup_count=2,
                )
            )
            trace = new_trace(trace_id="8" * 32)
            for index in range(40):
                api.emit(
                    event="request.finished",
                    stage="ingress",
                    status="completed",
                    trace=trace,
                    tenant_id=f"tenant-{index:02d}",
                    duration_ms=float(index),
                )
            worker.emit(
                event="worker.execute.tick.finished",
                stage="execute",
                status="completed",
                trace=trace,
                worker_id="worker-1",
                processor="execute",
            )
            self._close_logger("intent_platform.api.flow")
            self._close_logger("intent_platform.worker.flow")

            self.assertTrue((path / "api.log").exists())
            self.assertTrue((path / "api.jsonl").exists())
            self.assertTrue((path / "worker.log").exists())
            self.assertTrue((path / "worker.jsonl").exists())
            self.assertTrue(list(path.glob("api.jsonl.*")))
            self.assertLessEqual(len(list(path.glob("api.jsonl.*"))), 2)
            self.assertLessEqual(len(list(path.glob("api.log.*"))), 2)

    def test_required_stage_matrix_is_explicit_and_complete(self) -> None:
        self.assertEqual(
            REQUIRED_FLOW_STAGES,
            (
                "ingress",
                "identity",
                "persist",
                "assemble",
                "launch",
                "understand",
                "scenario_resolve",
                "read_plan",
                "read_execute",
                "verify",
                "propose",
                "authorize",
                "enqueue",
                "execute",
                "receipt",
                "reply_store",
                "delivery_projection",
            ),
        )

    @staticmethod
    def _close_logger(logger_name: str) -> None:
        logger = logging.getLogger(logger_name)
        for handler in logger.handlers:
            handler.close()
        logger.handlers.clear()


if __name__ == "__main__":
    unittest.main()
