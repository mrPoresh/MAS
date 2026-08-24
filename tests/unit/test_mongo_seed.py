from __future__ import annotations

import os
import sys
import unittest
from collections.abc import Mapping
from contextlib import AbstractContextManager
from typing import Self, cast
from unittest.mock import patch

from bson.decimal128 import Decimal128
from intent_platform.storage.business_codec import business_document_payload
from intent_platform.storage.fixtures import deterministic_business_seed
from intent_platform.storage.mongo_seed import (
    DEFAULT_MONGO_DATABASE,
    DEFAULT_MONGO_URI,
    MongoSeedDriverUnavailable,
    _argument_parser,
    _load_client_factory,
    seed_business_catalog,
    seed_mongo,
)

IDENTITY_FIELDS = {
    "users": "user_id",
    "promotions": "promotion_id",
    "bonuses": "bonus_id",
    "payouts": "payout_id",
    "document_statuses": "document_id",
    "conversations": "conversation_id",
    "messages": "message_id",
}


class _FakeCollection:
    def __init__(self, identity_field: str) -> None:
        self.identity_field = identity_field
        self.documents: dict[tuple[str, str], dict[str, object]] = {}
        self.replace_calls = 0
        self.sessions: list[object | None] = []

    def replace_one(
        self,
        selector: Mapping[str, object],
        replacement: Mapping[str, object],
        *,
        upsert: bool,
        session: object | None,
    ) -> object:
        if not upsert:
            raise AssertionError("seed writes must be upserts")
        if set(selector) != {"tenant_id", self.identity_field}:
            raise AssertionError("seed selector must be the compound tenant/entity key")
        tenant_id = selector["tenant_id"]
        identity = selector[self.identity_field]
        if not isinstance(tenant_id, str) or not isinstance(identity, str):
            raise AssertionError("seed selector values must be strings")
        self.documents[(tenant_id, identity)] = dict(replacement)
        self.replace_calls += 1
        self.sessions.append(session)
        return object()


class _FakeDatabase:
    def __init__(self) -> None:
        self.collections = {
            name: _FakeCollection(identity_field)
            for name, identity_field in IDENTITY_FIELDS.items()
        }

    def __getitem__(self, name: str) -> _FakeCollection:
        return self.collections[name]


class _FakeTransaction(AbstractContextManager[object]):
    def __init__(self, session: _FakeSession) -> None:
        self.session = session

    def __enter__(self) -> object:
        self.session.transaction_enters += 1
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> None:
        self.session.transaction_exits += 1


class _FakeSession(AbstractContextManager["_FakeSession"]):
    def __init__(self) -> None:
        self.session_enters = 0
        self.session_exits = 0
        self.transactions_started = 0
        self.transaction_enters = 0
        self.transaction_exits = 0

    def __enter__(self) -> Self:
        self.session_enters += 1
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> None:
        self.session_exits += 1

    def start_transaction(self) -> _FakeTransaction:
        self.transactions_started += 1
        return _FakeTransaction(self)


class _FakeClient:
    def __init__(self, database: _FakeDatabase) -> None:
        self.database = database
        self.session = _FakeSession()
        self.selected_databases: list[str] = []
        self.closed = False

    def __getitem__(self, name: str) -> _FakeDatabase:
        self.selected_databases.append(name)
        return self.database

    def start_session(self) -> _FakeSession:
        return self.session

    def close(self) -> None:
        self.closed = True


class MongoSeedTests(unittest.TestCase):
    def test_seed_is_tenant_scoped_and_bson_safe(self) -> None:
        database = _FakeDatabase()

        summary = seed_business_catalog(database)

        self.assertEqual(2, summary.tenants)
        self.assertEqual(14, summary.documents)
        self.assertEqual(
            (
                ("users", 2),
                ("promotions", 2),
                ("bonuses", 2),
                ("payouts", 2),
                ("document_statuses", 2),
                ("conversations", 2),
                ("messages", 2),
            ),
            tuple((item.collection, item.documents) for item in summary.collections),
        )

        for collection_name, collection in database.collections.items():
            self.assertEqual(2, len(collection.documents), collection_name)
            local_id = next(iter(collection.documents))[1]
            self.assertEqual(
                {("tenant-a", local_id), ("tenant-b", local_id)},
                set(collection.documents),
            )

        tenant_a_user = database["users"].documents[("tenant-a", "user-shared")]
        tenant_b_user = database["users"].documents[("tenant-b", "user-shared")]
        self.assertEqual("shared@example.test", tenant_a_user["email_normalized"])
        self.assertNotIn("email", tenant_a_user)
        self.assertEqual(["vip"], tenant_a_user["roles"])
        self.assertEqual(["bonus_blocked"], tenant_b_user["roles"])
        self.assertIsInstance(tenant_a_user["turnover"], Decimal128)
        self.assertEqual("2500.00", str(tenant_a_user["turnover"]))

        promotion = database["promotions"].documents[("tenant-a", "welcome")]
        self.assertIsInstance(promotion["eligible_countries"], list)
        self.assertIsInstance(promotion["presentations"], list)
        presentations = cast(list[dict[str, object]], promotion["presentations"])
        self.assertEqual("pl", presentations[0]["language"])
        bonus = database["bonuses"].documents[("tenant-a", "welcome-bonus")]
        self.assertEqual("PL", bonus["country"])
        self.assertEqual(["vip"], bonus["required_roles"])
        self.assertTrue(bonus["active"])
        payout = database["payouts"].documents[("tenant-a", "payout-shared")]
        self.assertEqual("cancelled", payout["normalized_category"])

    def test_business_seed_documents_use_the_authoritative_codec_shape(self) -> None:
        database = _FakeDatabase()
        catalog = deterministic_business_seed()

        seed_business_catalog(database, catalog=catalog)

        tenant = catalog.tenants[0]
        samples = (
            ("promotions", "welcome", tenant.promotions[0]),
            ("bonuses", "welcome-bonus", tenant.bonuses[0]),
            ("payouts", "payout-shared", tenant.payouts[0]),
            ("document_statuses", "document-shared", tenant.documents[0]),
            ("conversations", "conversation-shared", tenant.conversations[0]),
            ("messages", "message-shared", tenant.messages[0]),
        )
        for collection_name, identity, record in samples:
            actual = dict(database[collection_name].documents[("tenant-a", identity)])
            actual.pop("_id")
            self.assertEqual(business_document_payload(record), actual)

    def test_second_seed_replaces_changed_record_without_duplicates(self) -> None:
        database = _FakeDatabase()
        catalog = deterministic_business_seed()
        seed_business_catalog(database, catalog=catalog)

        tenant_a = catalog.tenants[0]
        changed_user = tenant_a.users[0].model_copy(
            update={"roles": ("vip", "bonus_req"), "revision": 8}
        )
        changed_tenant = tenant_a.model_copy(update={"users": (changed_user,)})
        changed_catalog = catalog.model_copy(
            update={"tenants": (changed_tenant, catalog.tenants[1])}
        )

        second_summary = seed_business_catalog(database, catalog=changed_catalog)

        self.assertEqual(14, second_summary.documents)
        self.assertEqual(2, len(database["users"].documents))
        replaced = database["users"].documents[("tenant-a", "user-shared")]
        untouched = database["users"].documents[("tenant-b", "user-shared")]
        self.assertEqual(["vip", "bonus_req"], replaced["roles"])
        self.assertEqual(8, replaced["revision"])
        self.assertEqual(["bonus_blocked"], untouched["roles"])
        self.assertEqual(4, database["users"].replace_calls)

    def test_live_helper_uses_one_transaction_for_the_whole_catalog(self) -> None:
        database = _FakeDatabase()
        client = _FakeClient(database)
        factory_calls: list[tuple[str, object]] = []

        def client_factory(uri: str, *, tz_aware: object) -> _FakeClient:
            factory_calls.append((uri, tz_aware))
            return client

        summary = seed_mongo(
            uri="mongodb://seed.test:27017/",
            database_name="seed_database",
            client_factory=client_factory,
        )

        self.assertEqual("seed_database", summary.database)
        self.assertEqual([("mongodb://seed.test:27017/", True)], factory_calls)
        self.assertEqual(["seed_database"], client.selected_databases)
        self.assertEqual(1, client.session.session_enters)
        self.assertEqual(1, client.session.transactions_started)
        self.assertEqual(1, client.session.transaction_enters)
        self.assertEqual(1, client.session.transaction_exits)
        self.assertEqual(1, client.session.session_exits)
        self.assertTrue(client.closed)
        for collection in database.collections.values():
            self.assertTrue(all(item is client.session for item in collection.sessions))

    def test_summary_rendering_is_deterministic(self) -> None:
        catalog = deterministic_business_seed()
        first = seed_business_catalog(_FakeDatabase(), catalog=catalog)
        second = seed_business_catalog(_FakeDatabase(), catalog=catalog)

        self.assertEqual(first, second)
        self.assertEqual(catalog.canonical_fingerprint(), first.catalog_fingerprint)
        self.assertEqual(first.render(), second.render())
        self.assertIn("users=2, promotions=2, bonuses=2", first.render())

    def test_cli_defaults_and_environment_overrides(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            defaults = _argument_parser().parse_args([])
        self.assertEqual(DEFAULT_MONGO_URI, defaults.uri)
        self.assertEqual(DEFAULT_MONGO_DATABASE, defaults.database)

        with patch.dict(
            os.environ,
            {
                "MAS_MONGO_URI": "mongodb://override.test:27019/",
                "MAS_MONGO_DATABASE": "override_database",
            },
            clear=True,
        ):
            overridden = _argument_parser().parse_args([])
        self.assertEqual("mongodb://override.test:27019/", overridden.uri)
        self.assertEqual("override_database", overridden.database)

    def test_missing_optional_provider_fails_clearly(self) -> None:
        with (
            patch.dict(sys.modules, {"pymongo": None}),
            self.assertRaisesRegex(MongoSeedDriverUnavailable, "mongo.*extra"),
        ):
            _load_client_factory()


if __name__ == "__main__":
    unittest.main()
