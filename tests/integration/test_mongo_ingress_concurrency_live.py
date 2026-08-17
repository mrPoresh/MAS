from __future__ import annotations

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

from intent_platform.application.turn_worker import (
    TurnAssemblyTickDisposition,
    TurnAssemblyWorker,
)
from intent_platform.domain.enums import TurnAssemblyStatus, TurnCloseReason
from intent_platform.storage.ingress_codec import (
    candidate_record_from_document,
    turn_snapshot_from_document,
)
from intent_platform.storage.ingress_models import (
    InboundPersistRequest,
    TrustedIdentityPin,
)
from intent_platform.storage.mongo_ingress import MongoIngressRepository
from pymongo import MongoClient

LIVE_TEST_ENV = "MAS_RUN_LIVE_MONGO_TESTS"
DEFAULT_URI = "mongodb://localhost:27018/?replicaSet=rs0&directConnection=true"
INGRESS_COLLECTIONS = (
    "conversation_bindings",
    "ingress_receipts",
    "assembly_events",
    "turn_candidates",
    "turn_snapshots",
    "messages",
    "conversations",
)


@unittest.skipUnless(
    os.environ.get(LIVE_TEST_ENV) == "1",
    f"set {LIVE_TEST_ENV}=1 to run against the local replica set",
)
class LiveMongoIngressConcurrencyTests(unittest.TestCase):
    def test_restarted_worker_drains_delayed_backlog_before_time_closure(self) -> None:
        uri = os.environ.get("MAS_MONGO_URI", DEFAULT_URI)
        database_name = os.environ.get("MAS_MONGO_DATABASE", "intent_platform")
        tenant_id = f"live-ingress-restart-{uuid4().hex}"
        identity = TrustedIdentityPin.from_trusted_email(
            user_id="live-restart-user",
            email="live-restart@example.test",
        )
        observed_now = datetime.now(UTC)
        base = observed_now.replace(microsecond=observed_now.microsecond // 1_000 * 1_000)
        writer_client: MongoClient[dict[str, object]] = MongoClient(
            uri,
            tz_aware=True,
            serverSelectionTimeoutMS=2_000,
        )
        worker_client: MongoClient[dict[str, object]] | None = None

        def request(sequence: int, offset_seconds: float) -> InboundPersistRequest:
            return InboundPersistRequest(
                source="live_restart",
                source_event_id=f"event-{sequence}",
                conversation_key="delayed-backlog",
                identity=identity,
                source_language="en",
                message_text=f"fragment {sequence}",
                received_at=base + timedelta(seconds=offset_seconds),
                idempotency_key=f"idempotency-{sequence}",
            )

        try:
            writer_repository = MongoIngressRepository(
                writer_client[database_name],
                client=writer_client,
                tenant_id=tenant_id,
            )
            receipts = (
                writer_repository.persist(request(1, 0)),
                writer_repository.persist(request(2, 0.5)),
                writer_repository.persist(request(3, 1)),
            )
            conversation_id = receipts[0].conversation_id
            writer_client.close()

            worker_client = MongoClient(
                uri,
                tz_aware=True,
                serverSelectionTimeoutMS=2_000,
            )
            database = worker_client[database_name]
            restarted_repository = MongoIngressRepository(
                database,
                client=worker_client,
                tenant_id=tenant_id,
            )
            worker = TurnAssemblyWorker(
                restarted_repository,
                worker_id="restarted-worker",
            )
            observed_at = base + timedelta(seconds=10)

            for expected_count in range(1, 4):
                outcome = worker.process_once(observed_at)
                self.assertEqual(
                    TurnAssemblyTickDisposition.EVENT_APPLIED,
                    outcome.disposition,
                )
                candidate_document = database["turn_candidates"].find_one(
                    {
                        "tenant_id": tenant_id,
                        "conversation_id": conversation_id,
                        "snapshot_id": None,
                    }
                )
                self.assertIsNotNone(candidate_document)
                assert candidate_document is not None
                candidate = candidate_record_from_document(candidate_document).candidate
                self.assertEqual(TurnAssemblyStatus.OPEN, candidate.status)
                self.assertEqual(expected_count, len(candidate.messages))

            completion = worker.process_once(observed_at)
            self.assertEqual(
                TurnAssemblyTickDisposition.TURN_COMPLETED,
                completion.disposition,
            )
            snapshot_document = database["turn_snapshots"].find_one(
                {"tenant_id": tenant_id, "conversation_id": conversation_id}
            )
            self.assertIsNotNone(snapshot_document)
            assert snapshot_document is not None
            snapshot = turn_snapshot_from_document(snapshot_document)
            self.assertEqual(
                tuple(receipt.message_id for receipt in receipts),
                snapshot.message_ids,
            )
            self.assertEqual(3, snapshot.high_watermark)
            self.assertEqual(TurnCloseReason.QUIET_WINDOW, snapshot.close_reason)
            self.assertEqual(base + timedelta(seconds=3), snapshot.closed_at)
            self.assertEqual(
                1,
                database["turn_candidates"].count_documents({"tenant_id": tenant_id}),
            )
        finally:
            writer_client.close()
            cleanup_client = worker_client
            if cleanup_client is None:
                cleanup_client = MongoClient(
                    uri,
                    tz_aware=True,
                    serverSelectionTimeoutMS=2_000,
                )
            cleanup_database = cleanup_client[database_name]
            for collection_name in INGRESS_COLLECTIONS:
                cleanup_database[collection_name].delete_many({"tenant_id": tenant_id})
            cleanup_client.close()

    def test_ten_message_burst_commits_contiguous_canonical_records(self) -> None:
        uri = os.environ.get("MAS_MONGO_URI", DEFAULT_URI)
        database_name = os.environ.get("MAS_MONGO_DATABASE", "intent_platform")
        tenant_id = f"live-ingress-contention-{uuid4().hex}"
        client: MongoClient[dict[str, object]] = MongoClient(
            uri,
            tz_aware=True,
            serverSelectionTimeoutMS=2_000,
        )
        database = client[database_name]
        repository = MongoIngressRepository(
            database,
            client=client,
            tenant_id=tenant_id,
        )
        identity = TrustedIdentityPin.from_trusted_email(
            user_id="live-contention-user",
            email="live-contention@example.test",
        )
        base = datetime.now(UTC)

        def request(sequence_hint: int) -> InboundPersistRequest:
            return InboundPersistRequest(
                source="live_test",
                source_event_id=f"event-{sequence_hint}",
                conversation_key="ten-message-burst",
                identity=identity,
                source_language="en",
                message_text=f"fragment {sequence_hint}",
                received_at=base + timedelta(microseconds=sequence_hint),
                idempotency_key=f"idempotency-{sequence_hint}",
            )

        try:
            first = repository.persist(request(1))
            self.assertEqual(first.message_sequence, 1)

            barrier = Barrier(9)

            def persist_fragment(sequence_hint: int) -> int:
                barrier.wait(timeout=10)
                return repository.persist(request(sequence_hint)).message_sequence

            with ThreadPoolExecutor(max_workers=9) as executor:
                futures = [executor.submit(persist_fragment, value) for value in range(2, 11)]
                sequences = [future.result(timeout=30) for future in futures]

            self.assertEqual(sorted(sequences), list(range(2, 11)))

            conversation = database["conversations"].find_one(
                {
                    "tenant_id": tenant_id,
                    "conversation_id": first.conversation_id,
                }
            )
            self.assertIsNotNone(conversation)
            assert conversation is not None
            self.assertEqual(conversation["revision"], 10)
            self.assertEqual(conversation["last_message_sequence"], 10)

            message_sequences = sorted(
                item["sequence"]
                for item in database["messages"].find(
                    {
                        "tenant_id": tenant_id,
                        "conversation_id": first.conversation_id,
                    }
                )
            )
            self.assertEqual(message_sequences, list(range(1, 11)))
            tenant_filter = {"tenant_id": tenant_id}
            self.assertEqual(database["messages"].count_documents(tenant_filter), 10)
            self.assertEqual(database["assembly_events"].count_documents(tenant_filter), 10)
            self.assertEqual(database["ingress_receipts"].count_documents(tenant_filter), 10)
            self.assertEqual(database["conversation_bindings"].count_documents(tenant_filter), 1)
        finally:
            for collection_name in INGRESS_COLLECTIONS:
                database[collection_name].delete_many({"tenant_id": tenant_id})
            client.close()


if __name__ == "__main__":
    unittest.main()
