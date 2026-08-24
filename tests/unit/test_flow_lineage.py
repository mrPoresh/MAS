from __future__ import annotations

import logging
import unittest
from datetime import timedelta

from intent_platform.application.outbox import ActionOutboxWorker
from intent_platform.application.turn_worker import (
    TurnAssemblyTickDisposition,
    TurnAssemblyWorker,
)
from intent_platform.observability import (
    FlowEvent,
    FlowRecorder,
    activate_trace,
    current_trace,
    new_trace,
    set_flow_recorder,
)
from intent_platform.storage.mongo_ingress import MongoIngressRepository
from intent_platform.storage.mongo_runs import MongoSealedTurnRepository
from intent_platform.storage.outbox_codec import receipt_record_from_document

from tests.unit.factories import NOW
from tests.unit.test_mongo_ingress import BASE, _FakeClient, _FakeDatabase, request
from tests.unit.test_mongo_outbox import _enqueued, _Executor, _receipt

_REDACTION_SENTINEL = "raw-message-secret-sentinel@example.test"


class _CaptureExporter:
    def __init__(self) -> None:
        self.events: list[FlowEvent] = []

    def export(self, event: FlowEvent) -> None:
        self.events.append(event)


def _recorder(service: str, exporter: _CaptureExporter) -> FlowRecorder:
    logger = logging.getLogger(f"test.flow-lineage.{service}")
    logger.handlers[:] = [logging.NullHandler()]
    logger.propagate = False
    return FlowRecorder(
        service=service,
        environment="test",
        logger=logger,
        exporter=exporter,
    )


class FlowLineageTests(unittest.TestCase):
    def tearDown(self) -> None:
        set_flow_recorder(None)

    def test_durable_handoffs_keep_trace_and_advance_composite_ordering_epoch(self) -> None:
        database = _FakeDatabase()
        client = _FakeClient(database)
        ingress = MongoIngressRepository(
            database,  # type: ignore[arg-type]
            client=client,
            tenant_id="tenant-a",
            clock=lambda: BASE,
        )
        api_capture = _CaptureExporter()
        api = _recorder("api", api_capture)
        root = new_trace(trace_id="7" * 32)
        with activate_trace(root):
            api.emit(
                event="http.request.started",
                stage="ingress",
                status="started",
                trace=root,
            )
            ingress.persist(
                request(
                    text=_REDACTION_SENTINEL,
                    trace_context=current_trace(),
                )
            )
            api.emit(
                event="http.request.finished",
                stage="ingress",
                status="completed",
                trace=root,
                http_status=202,
            )

        worker_capture = _CaptureExporter()
        worker_recorder = _recorder("worker", worker_capture)
        set_flow_recorder(worker_recorder)
        assembler = TurnAssemblyWorker(
            ingress,
            worker_id="assembly-worker",
            lease_duration=timedelta(seconds=30),
        )
        applied = assembler.process_once(BASE)
        completed = assembler.process_once(BASE + timedelta(seconds=3))
        self.assertEqual(
            applied.disposition,
            TurnAssemblyTickDisposition.EVENT_APPLIED,
        )
        self.assertEqual(
            completed.disposition,
            TurnAssemblyTickDisposition.TURN_COMPLETED,
        )

        database["turn_snapshots"].documents[-1]["attempt_count"] = 0

        sealed_repository = MongoSealedTurnRepository(
            database,  # type: ignore[arg-type]
            client,  # type: ignore[arg-type]
            tenant_id="tenant-a",
        )
        sealed = sealed_repository.claim_sealed_turn(
            worker_id="launch-worker",
            now=BASE + timedelta(seconds=3),
            lease_until=BASE + timedelta(seconds=33),
        )
        self.assertIsNotNone(sealed)
        assert sealed is not None
        self.assertIsNotNone(sealed.trace_context)
        assert sealed.trace_context is not None
        self.assertEqual(sealed.trace_context.trace_id, root.trace_id)

        outbox = _enqueued(database)
        trace_document = sealed.trace_context.model_dump(mode="python")
        database["runs"].documents[-1]["trace_context"] = trace_document
        database["action_commands"].documents[-1]["trace_context"] = trace_document
        dispatcher = ActionOutboxWorker(
            outbox,
            _Executor(_receipt()),
            worker_id="dispatch-worker",
            lease_duration=timedelta(seconds=30),
        )
        dispatcher.process_once(NOW)
        receipt = receipt_record_from_document(
            database["execution_receipts"].documents[-1]
        )

        self.assertIsNotNone(receipt.trace_context)
        assert receipt.trace_context is not None
        self.assertEqual(receipt.trace_context.trace_id, root.trace_id)
        self.assertNotIn("trace_context", receipt.model_dump(mode="python"))
        self.assertGreaterEqual(
            receipt.trace_context.sequence,
            sealed.trace_context.sequence,
        )
        self.assertEqual(
            {event.trace_id for event in api_capture.events + worker_capture.events},
            {root.trace_id},
        )
        api_sequences = [event.sequence for event in api_capture.events]
        worker_sequences = [event.sequence for event in worker_capture.events]
        self.assertEqual(api_sequences, sorted(set(api_sequences)))
        self.assertEqual(worker_sequences, sorted(set(worker_sequences)))
        self.assertEqual({event.ordering_epoch for event in api_capture.events}, {1})
        self.assertEqual({event.ordering_epoch for event in worker_capture.events}, {2})
        self.assertEqual(len({event.ordering_lane for event in api_capture.events}), 1)
        self.assertEqual(len({event.ordering_lane for event in worker_capture.events}), 1)
        self.assertNotEqual(
            api_capture.events[0].ordering_lane,
            worker_capture.events[0].ordering_lane,
        )
        self.assertEqual(
            len({event.order_key for event in api_capture.events + worker_capture.events}),
            len(api_capture.events + worker_capture.events),
        )
        self.assertTrue(
            {"ingress", "assemble", "execute", "receipt"}.issubset(
                {event.stage for event in api_capture.events + worker_capture.events}
            )
        )
        self.assertNotIn(_REDACTION_SENTINEL, repr(api_capture.events))
        self.assertNotIn(_REDACTION_SENTINEL, repr(worker_capture.events))


if __name__ == "__main__":
    unittest.main()
