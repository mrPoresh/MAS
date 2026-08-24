from __future__ import annotations

import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import uuid4

from intent_platform.application.admin_bonuses import (
    AdminBonusConflict,
    AdminBonusesApplicationService,
    NewBonus,
)
from intent_platform.domain.admin_config_mutations import (
    AdminConfigPrincipal,
    AdminConfigRole,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.storage.mongo_bonuses import MongoBonusCatalogRepository
from intent_platform.storage.mongo_business_reads import MongoBusinessReadRepository
from pymongo import ASCENDING, DESCENDING, MongoClient

LIVE_TEST_ENV = "MAS_RUN_LIVE_MONGO_TESTS"
DEFAULT_URI = "mongodb://localhost:27018/?replicaSet=rs0&directConnection=true"
NOW = datetime(2026, 8, 24, 12, tzinfo=UTC)
AUTHENTICATOR = VersionedRef(
    kind="authenticator",
    definition_id="local-admin-owner",
    version="1.0.0",
    fingerprint=fingerprint_text("authenticator:local-admin-owner:1.0.0"),
)


def _principal(
    tenant_id: str,
    *,
    authenticated_at: datetime = NOW,
) -> AdminConfigPrincipal:
    return AdminConfigPrincipal(
        tenant_id=tenant_id,
        actor_id="owner-1",
        role=AdminConfigRole.OWNER,
        authenticator_ref=AUTHENTICATOR,
        authenticated_at=authenticated_at,
    )


@unittest.skipUnless(
    os.environ.get(LIVE_TEST_ENV) == "1",
    f"set {LIVE_TEST_ENV}=1 to run against the local replica set",
)
class MongoBonusCatalogLiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.database_name = f"intent_platform_m01_{uuid4().hex}"
        self.client: MongoClient[dict[str, Any]] = MongoClient(
            os.environ.get("MAS_MONGO_URI", DEFAULT_URI),
            tz_aware=True,
            serverSelectionTimeoutMS=5_000,
        )
        self.database = self.client[self.database_name]
        self.database["bonuses"].create_index(
            [("tenant_id", ASCENDING), ("bonus_id", ASCENDING)],
            name="uq_bonuses_tenant_bonus_id",
            unique=True,
        )
        ledger = self.database["admin_config_mutation_receipts"]
        ledger.create_index(
            [
                ("tenant_id", ASCENDING),
                ("resource_kind", ASCENDING),
                ("idempotency_key", ASCENDING),
            ],
            name="uq_admin_config_tenant_resource_idempotency",
            unique=True,
        )
        ledger.create_index(
            [("tenant_id", ASCENDING), ("command_id", ASCENDING)],
            name="uq_admin_config_tenant_command",
            unique=True,
        )
        ledger.create_index(
            [
                ("tenant_id", ASCENDING),
                ("resource_kind", ASCENDING),
                ("target_resource_id", ASCENDING),
                ("completed_at", DESCENDING),
            ],
            name="ix_admin_config_tenant_resource_target_completed",
        )

    def tearDown(self) -> None:
        self.client.drop_database(self.database_name)
        self.client.close()

    def _service(self) -> AdminBonusesApplicationService:
        return AdminBonusesApplicationService(
            repository_factory=lambda tenant_id: MongoBonusCatalogRepository(
                cast(Any, self.database),
                cast(Any, self.client),
                tenant_id=tenant_id,
            )
        )

    def test_restart_cross_tenant_cas_receipts_and_active_reader(self) -> None:
        service = self._service()
        for tenant_id, country in (("tenant-a", "PL"), ("tenant-b", "DE")):
            created = service.create_bonus(
                principal=_principal(tenant_id),
                draft=NewBonus(
                    bonus_id="welcome-bonus",
                    country=country,
                    required_roles=("vip",) if tenant_id == "tenant-a" else (),
                ),
                idempotency_key="create-welcome",
                now=NOW,
            )
            self.assertEqual(ReceiptStatus.COMPLETED, created.receipt.status)

        toggled = service.set_bonus_active(
            principal=_principal("tenant-a"),
            bonus_id="welcome-bonus",
            active=False,
            expected_revision=1,
            idempotency_key="disable-welcome",
            now=NOW,
        )
        self.assertEqual(ReceiptStatus.COMPLETED, toggled.receipt.status)

        stale = service.set_bonus_active(
            principal=_principal("tenant-a"),
            bonus_id="welcome-bonus",
            active=True,
            expected_revision=1,
            idempotency_key="stale-enable",
            now=NOW,
        )
        self.assertEqual(ReceiptStatus.REJECTED_STALE, stale.receipt.status)

        restarted = self._service()
        tenant_a = restarted.list_bonuses(
            tenant_id="tenant-a",
            after_bonus_id=None,
            limit=10,
        )
        tenant_b = restarted.list_bonuses(
            tenant_id="tenant-b",
            after_bonus_id=None,
            limit=10,
        )
        self.assertFalse(tenant_a.items[0].active)
        self.assertEqual(2, tenant_a.items[0].revision)
        self.assertTrue(tenant_b.items[0].active)
        self.assertEqual(4, self.database["admin_config_mutation_receipts"].count_documents({}))

        reader_a = MongoBusinessReadRepository(
            cast(Any, self.database), tenant_id="tenant-a"
        )
        reader_b = MongoBusinessReadRepository(
            cast(Any, self.database), tenant_id="tenant-b"
        )
        self.assertEqual((), reader_a.active_bonus_catalog(country="PL", limit=10))
        self.assertEqual(
            ("welcome-bonus",),
            tuple(
                item.bonus_id
                for item in reader_b.active_bonus_catalog(country="DE", limit=10)
            ),
        )

    def test_time_shifted_replay_and_same_key_different_payload(self) -> None:
        service = self._service()
        first = service.create_bonus(
            principal=_principal("tenant-a"),
            draft=NewBonus(bonus_id="welcome-bonus", country="PL"),
            idempotency_key="time-shift",
            now=NOW,
        )
        later = NOW + timedelta(minutes=10)
        replay = service.create_bonus(
            principal=_principal("tenant-a", authenticated_at=later),
            draft=NewBonus(bonus_id="welcome-bonus", country="PL"),
            idempotency_key="time-shift",
            now=later,
        )
        self.assertEqual(first, replay)
        self.assertEqual(1, self.database["bonuses"].count_documents({}))
        self.assertEqual(1, self.database["admin_config_mutation_receipts"].count_documents({}))

        with self.assertRaises(AdminBonusConflict):
            service.create_bonus(
                principal=_principal("tenant-a", authenticated_at=later),
                draft=NewBonus(bonus_id="welcome-bonus", country="DE"),
                idempotency_key="time-shift",
                now=later,
            )

    def test_concurrent_exact_duplicate_has_one_winner_and_one_replay(self) -> None:
        start = threading.Barrier(2)

        def create() -> object:
            start.wait(timeout=5)
            return self._service().create_bonus(
                principal=_principal("tenant-a"),
                draft=NewBonus(bonus_id="race-bonus", country="PL"),
                idempotency_key="race-key",
                now=NOW,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = tuple(pool.map(lambda _: create(), range(2)))

        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(1, self.database["bonuses"].count_documents({}))
        self.assertEqual(1, self.database["admin_config_mutation_receipts"].count_documents({}))


if __name__ == "__main__":
    unittest.main()
