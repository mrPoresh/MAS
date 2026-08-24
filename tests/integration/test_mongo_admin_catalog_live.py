from __future__ import annotations

import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import uuid4

from intent_platform.application.admin_promotions import (
    AdminPromotionsApplicationService,
    NewPromotion,
)
from intent_platform.application.admin_users import (
    AdminUsersApplicationService,
    NewTestUser,
)
from intent_platform.domain.admin_config_mutations import (
    AdminConfigPrincipal,
    AdminConfigRole,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.storage.business_models import PromotionPresentation
from intent_platform.storage.mongo_identity import MongoUserIdentityRepository
from intent_platform.storage.mongo_promotions import MongoPromotionCatalogRepository
from pymongo import ASCENDING, MongoClient

LIVE_TEST_ENV = "MAS_RUN_LIVE_MONGO_TESTS"
DEFAULT_URI = "mongodb://localhost:27018/?replicaSet=rs0&directConnection=true"
NOW = datetime(2026, 8, 24, 12, tzinfo=UTC)
AUTHENTICATOR = VersionedRef(
    kind="authenticator",
    definition_id="local-admin-owner",
    version="1.0.0",
    fingerprint=fingerprint_text("authenticator:local-admin-owner:1.0.0"),
)


def _principal(*, authenticated_at: datetime = NOW) -> AdminConfigPrincipal:
    return AdminConfigPrincipal(
        tenant_id="tenant-a",
        actor_id="owner-1",
        role=AdminConfigRole.OWNER,
        authenticator_ref=AUTHENTICATOR,
        authenticated_at=authenticated_at,
    )


@unittest.skipUnless(
    os.environ.get(LIVE_TEST_ENV) == "1",
    f"set {LIVE_TEST_ENV}=1 to run against the local replica set",
)
class MongoAdminCatalogConcurrencyLiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.database_name = f"intent_platform_p501_{uuid4().hex}"
        self.client: MongoClient[dict[str, Any]] = MongoClient(
            os.environ.get("MAS_MONGO_URI", DEFAULT_URI),
            tz_aware=True,
            serverSelectionTimeoutMS=5_000,
        )
        self.database = self.client[self.database_name]
        self.database["users"].create_index(
            [("tenant_id", ASCENDING), ("user_id", ASCENDING)],
            name="uq_users_tenant_user",
            unique=True,
        )
        self.database["users"].create_index(
            [("tenant_id", ASCENDING), ("email_normalized", ASCENDING)],
            name="uq_users_tenant_email",
            unique=True,
        )
        self.database["promotions"].create_index(
            [("tenant_id", ASCENDING), ("promotion_id", ASCENDING)],
            name="uq_promotions_tenant_promotion_id",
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

    def tearDown(self) -> None:
        self.client.drop_database(self.database_name)
        self.client.close()

    def _users(self) -> AdminUsersApplicationService:
        return AdminUsersApplicationService(
            repository_factory=lambda tenant_id: MongoUserIdentityRepository(
                cast(Any, self.database["users"]),
                tenant_id=tenant_id,
                client=cast(Any, self.client),
                mutation_collection=cast(
                    Any,
                    self.database["admin_config_mutation_receipts"],
                ),
            )
        )

    def _promotions(self) -> AdminPromotionsApplicationService:
        return AdminPromotionsApplicationService(
            repository_factory=lambda tenant_id: MongoPromotionCatalogRepository(
                cast(Any, self.database["promotions"]),
                tenant_id=tenant_id,
                client=cast(Any, self.client),
                mutation_collection=cast(
                    Any,
                    self.database["admin_config_mutation_receipts"],
                ),
            )
        )

    def test_concurrent_exact_user_create_returns_one_original_outcome(self) -> None:
        start = threading.Barrier(2)

        def create() -> object:
            start.wait(timeout=5)
            return self._users().create_user(
                principal=_principal(),
                draft=NewTestUser(email="race@example.test", country="PL"),
                idempotency_key="race-user",
                now=NOW,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = tuple(pool.map(lambda _: create(), range(2)))

        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(1, self.database["users"].count_documents({}))
        self.assertEqual(
            1,
            self.database["admin_config_mutation_receipts"].count_documents(
                {"resource_kind": "user"}
            ),
        )

    def test_concurrent_exact_promotion_create_and_toggle_each_replay(self) -> None:
        draft = NewPromotion(
            promotion_id="race-promotion",
            eligible_countries=("PL",),
            presentations=(
                PromotionPresentation(
                    language="pl",
                    name="Race",
                    description="Concurrency contract.",
                ),
            ),
            active_from=NOW,
            active_until=NOW + timedelta(days=1),
        )
        create_start = threading.Barrier(2)

        def create() -> object:
            create_start.wait(timeout=5)
            return self._promotions().create_promotion(
                principal=_principal(),
                draft=draft,
                idempotency_key="race-promotion-create",
                now=NOW,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            create_outcomes = tuple(pool.map(lambda _: create(), range(2)))

        self.assertEqual(create_outcomes[0], create_outcomes[1])
        toggle_start = threading.Barrier(2)

        def toggle() -> object:
            toggle_start.wait(timeout=5)
            return self._promotions().set_promotion_enabled(
                principal=_principal(authenticated_at=NOW + timedelta(seconds=1)),
                promotion_id="race-promotion",
                enabled=False,
                expected_revision=1,
                idempotency_key="race-promotion-toggle",
                now=NOW + timedelta(seconds=1),
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            toggle_outcomes = tuple(pool.map(lambda _: toggle(), range(2)))

        self.assertEqual(toggle_outcomes[0], toggle_outcomes[1])
        promotion = self.database["promotions"].find_one(
            {"tenant_id": "tenant-a", "promotion_id": "race-promotion"}
        )
        assert promotion is not None
        self.assertFalse(promotion["enabled"])
        self.assertEqual(2, promotion["revision"])
        self.assertEqual(
            2,
            self.database["admin_config_mutation_receipts"].count_documents(
                {"resource_kind": "promotion"}
            ),
        )


if __name__ == "__main__":
    unittest.main()
