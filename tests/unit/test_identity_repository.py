from __future__ import annotations

import sys
import unittest
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import patch

from intent_platform.domain.context import InboundEnvelope
from intent_platform.storage.errors import (
    DuplicateUserEmail,
    DuplicateUserId,
    IdentityRepositoryError,
    InactiveUser,
    InvalidLookupKey,
    MongoDriverUnavailable,
    RepositoryContractError,
    TenantScopeMismatch,
    TenantScopeRequired,
    TrustedLookupEmailMissing,
    UserNotFound,
)
from intent_platform.storage.identity import (
    TrustedEmailIdentityResolver,
    UserRecord,
    normalize_email,
    user_document_payload,
)
from intent_platform.storage.mongo_identity import MongoUserIdentityRepository
from intent_platform.storage.tenant import tenant_filter
from pydantic import ValidationError

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


class DuplicateKeyErrorForTest(RuntimeError):
    code = 11000


class FakeCollection:
    def __init__(self) -> None:
        self.documents: list[dict[str, object]] = []
        self.indexes: list[tuple[list[tuple[str, int]], dict[str, object]]] = []
        self.find_calls = 0
        self.find_queries: list[dict[str, object]] = []

    def create_index(self, keys: list[tuple[str, int]], **kwargs: object) -> str:
        self.indexes.append((keys, kwargs))
        return str(kwargs.get("name"))

    def insert_one(self, document: dict[str, object]) -> object:
        for current in self.documents:
            same_user = (
                current["tenant_id"] == document["tenant_id"]
                and current["user_id"] == document["user_id"]
            )
            same_email = (
                current["tenant_id"] == document["tenant_id"]
                and current["email_normalized"] == document["email_normalized"]
            )
            if same_user or same_email:
                raise DuplicateKeyErrorForTest()
        self.documents.append(deepcopy(document))
        return object()

    def find(
        self,
        query: dict[str, object],
        **kwargs: object,
    ) -> list[dict[str, object]]:
        self.find_calls += 1
        self.find_queries.append(deepcopy(query))
        raw_limit = kwargs.get("limit", 0)
        limit = raw_limit if isinstance(raw_limit, int) else 0
        matches = [
            deepcopy(document)
            for document in self.documents
            if all(_matches_query_value(document.get(key), value) for key, value in query.items())
        ]
        sort = kwargs.get("sort")
        if sort is not None:
            if sort not in (
                [("user_id", 1)],
                [("email_normalized", 1), ("user_id", 1)],
            ):
                raise AssertionError(f"unexpected sort contract: {sort!r}")
            fields = tuple(str(item[0]) for item in sort)
            matches.sort(
                key=lambda document: tuple(str(document[field]) for field in fields)
            )
        return matches[:limit] if limit else matches


def _matches_query_value(actual: object, expected: object) -> bool:
    if isinstance(expected, dict):
        if not isinstance(actual, str):
            return False
        return all(
            (operator == "$gt" and actual > boundary)
            or (operator == "$gte" and actual >= boundary)
            or (operator == "$lt" and actual < boundary)
            for operator, boundary in expected.items()
            if isinstance(boundary, str)
        ) and all(operator in {"$gt", "$gte", "$lt"} for operator in expected)
    return actual == expected


def user(
    *,
    tenant_id: str = "tenant-a",
    user_id: str = "user-1",
    email: str = "Customer@Example.COM",
    is_active: bool = True,
) -> UserRecord:
    return UserRecord(
        tenant_id=tenant_id,
        user_id=user_id,
        email=email,
        country="pl",
        roles=("vip",),
        turnover=Decimal("1250.50"),
        total_deposit=Decimal("300.00"),
        is_active=is_active,
        created_at=NOW,
        updated_at=NOW,
    )


def seed_user(collection: FakeCollection, record: UserRecord) -> None:
    """Test-only setup that cannot become a production mutation bypass."""

    document = user_document_payload(record)
    document["_id"] = {
        "tenant_id": record.tenant_id,
        "user_id": record.user_id,
    }
    collection.insert_one(document)


def envelope(
    *,
    tenant_id: str = "tenant-a",
    trusted_lookup_email: str | None = "customer@example.com",
    message_text: str = "I need help",
) -> InboundEnvelope:
    return InboundEnvelope(
        tenant_id=tenant_id,
        source="web-chat",
        source_event_id="event-1",
        conversation_key="conversation-1",
        trusted_lookup_email=trusted_lookup_email,
        source_language="en",
        message_text=message_text,
        received_at=NOW,
        idempotency_key="event-1",
    )


class EmailNormalizationTests(unittest.TestCase):
    def test_normalizes_case_whitespace_and_idna_domain(self) -> None:
        self.assertEqual(
            normalize_email("  Some.User@b\N{LATIN SMALL LETTER U WITH DIAERESIS}cher.example  "),
            "some.user@xn--bcher-kva.example",
        )

    def test_rejects_ambiguous_email_shapes(self) -> None:
        for invalid in ("missing-at", "a@@example.com", ".a@example.com", "a@-bad.test"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_email(invalid)


class UserContractTests(unittest.TestCase):
    def test_record_is_normalized_strict_and_immutable(self) -> None:
        record = user()
        self.assertEqual(record.email, "customer@example.com")
        self.assertEqual(record.country, "PL")
        with self.assertRaises(ValidationError):
            record.roles = ("operator",)  # type: ignore[misc]

    def test_rejects_duplicate_roles_and_negative_amounts(self) -> None:
        with self.assertRaises(ValidationError):
            UserRecord(
                tenant_id="tenant-a",
                user_id="user-1",
                email="user@example.com",
                country="PL",
                roles=("vip", "vip"),
                turnover=Decimal("-1"),
                created_at=NOW,
                updated_at=NOW,
            )


class MongoUserIdentityRepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.collection = FakeCollection()
        self.repository = MongoUserIdentityRepository(
            self.collection,
            tenant_id="tenant-a",
        )

    def test_creates_indexes_and_resolves_email_case_insensitively(self) -> None:
        self.repository.ensure_indexes()
        seed_user(self.collection, user())

        resolved = self.repository.get_active_by_email(
            " CUSTOMER@example.com "
        )

        self.assertEqual(resolved.user_id, "user-1")
        names = {str(options["name"]) for _, options in self.collection.indexes}
        self.assertEqual(
            names,
            {
                "uq_users_tenant_user",
                "uq_users_tenant_email",
                "ix_users_tenant_active",
                "ix_users_tenant_roles",
            },
        )
        self.assertIn("email_normalized", self.collection.documents[0])
        self.assertNotIn("email", self.collection.documents[0])

    def test_same_email_isolated_between_tenants(self) -> None:
        seed_user(self.collection, user())
        tenant_b_repository = MongoUserIdentityRepository(
            self.collection,
            tenant_id="tenant-b",
        )
        seed_user(
            self.collection,
            user(tenant_id="tenant-b", user_id="user-2", email="customer@example.com")
        )

        self.assertEqual(
            self.repository.get_active_by_email("customer@example.com").user_id,
            "user-1",
        )
        self.assertEqual(
            tenant_b_repository.get_active_by_email("customer@example.com").user_id,
            "user-2",
        )

    def test_maps_no_match_and_inactive_to_typed_failures(self) -> None:
        with self.assertRaises(UserNotFound):
            self.repository.get_active_by_email("nobody@example.com")

        inactive_collection = FakeCollection()
        inactive_repository = MongoUserIdentityRepository(
            inactive_collection,
            tenant_id="tenant-a",
        )
        seed_user(inactive_collection, user(is_active=False))
        with self.assertRaises(InactiveUser):
            inactive_repository.get_active_by_id("user-1")
        self.assertFalse(inactive_repository.get_by_id("user-1").is_active)

    def test_searches_one_bounded_tenant_email_prefix_with_stable_order(self) -> None:
        seed_user(self.collection, user(user_id="user-2", email="beta@example.com"))
        seed_user(self.collection, user(user_id="user-1", email="Alpha@example.com"))
        seed_user(
            self.collection,
            user(
                tenant_id="tenant-b",
                user_id="user-3",
                email="alpine@example.com",
            ),
        )

        result = self.repository.search_by_email_prefix(email_prefix=" ALP ", limit=25)

        self.assertEqual("alp", result.email_prefix)
        self.assertEqual(["user-1"], [item.user_id for item in result.items])
        self.assertEqual(
            {
                "tenant_id": "tenant-a",
                "email_normalized": {"$gte": "alp", "$lt": "alp\uffff"},
            },
            self.collection.find_queries[-1],
        )
        for invalid in ("", {"$ne": ""}, "a" * 129):
            with self.subTest(invalid=invalid), self.assertRaises(InvalidLookupKey):
                self.repository.search_by_email_prefix(
                    email_prefix=invalid,  # type: ignore[arg-type]
                    limit=25,
                )
        with self.assertRaises(InvalidLookupKey):
            self.repository.search_by_email_prefix(email_prefix="a", limit=26)

    def test_fails_closed_if_storage_contains_duplicate_email(self) -> None:
        first = user_document_payload(user())
        second = user_document_payload(user(user_id="user-2"))
        self.collection.documents.extend((first, second))

        with self.assertRaises(DuplicateUserEmail):
            self.repository.get_active_by_email("customer@example.com")

    def test_fails_closed_if_storage_contains_duplicate_user_id(self) -> None:
        first = user_document_payload(user())
        second = user_document_payload(user(email="another@example.com"))
        self.collection.documents.extend((first, second))

        with self.assertRaises(DuplicateUserId):
            self.repository.get_active_by_id("user-1")

    def test_rejects_mongo_operator_lookup_before_querying_collection(self) -> None:
        with self.assertRaises(InvalidLookupKey):
            self.repository.get_active_by_id({"$ne": ""})  # type: ignore[arg-type]
        self.assertEqual(self.collection.find_calls, 0)

        with self.assertRaises(InvalidLookupKey):
            self.repository.get_active_by_email({"$ne": ""})  # type: ignore[arg-type]
        self.assertEqual(self.collection.find_calls, 0)

    def test_rejects_malformed_persisted_contract(self) -> None:
        malformed = user_document_payload(user())
        malformed["tenant_id"] = "tenant-a"
        malformed["turnover"] = "not-a-decimal"
        self.collection.documents.append(malformed)

        with self.assertRaises(RepositoryContractError):
            self.repository.get_active_by_id("user-1")

    def test_by_id_rejects_noncanonical_persisted_email_key(self) -> None:
        malformed = user_document_payload(user())
        malformed["email_normalized"] = "Customer@Example.COM"
        self.collection.documents.append(malformed)

        with self.assertRaises(RepositoryContractError):
            self.repository.get_active_by_id("user-1")

    def test_lists_stable_tenant_scoped_pages_including_inactive_users(self) -> None:
        seed_user(self.collection, user(user_id="user-2", email="two@example.com"))
        seed_user(
            self.collection,
            user(user_id="user-1", email="one@example.com", is_active=False)
        )
        seed_user(
            self.collection,
            user(
                tenant_id="tenant-b",
                user_id="user-0",
                email="zero@example.com",
            )
        )

        first = self.repository.list_page(after_user_id=None, limit=1)
        second = self.repository.list_page(
            after_user_id=first.next_after_user_id,
            limit=1,
        )

        self.assertEqual(["user-1"], [item.user_id for item in first.items])
        self.assertFalse(first.items[0].is_active)
        self.assertEqual("user-1", first.next_after_user_id)
        self.assertEqual(["user-2"], [item.user_id for item in second.items])
        self.assertIsNone(second.next_after_user_id)
        self.assertEqual(
            {"tenant_id": "tenant-a", "user_id": {"$gt": "user-1"}},
            self.collection.find_queries[-1],
        )

    def test_list_rejects_unbounded_or_operator_pagination_before_query(self) -> None:
        invalid_cases = (
            {"after_user_id": None, "limit": 0},
            {"after_user_id": None, "limit": 101},
            {"after_user_id": None, "limit": True},
            {"after_user_id": {"$gt": ""}, "limit": 50},
        )
        for values in invalid_cases:
            with self.subTest(values=values), self.assertRaises(InvalidLookupKey):
                self.repository.list_page(**values)
        self.assertEqual(0, self.collection.find_calls)

    def test_list_fails_closed_when_provider_leaks_cross_tenant_document(self) -> None:
        class LeakyCollection(FakeCollection):
            def find(
                self,
                query: dict[str, object],
                **kwargs: object,
            ) -> list[dict[str, object]]:
                del query, kwargs
                return [
                    user_document_payload(
                        user(
                            tenant_id="tenant-b",
                            user_id="user-leaked",
                            email="leaked@example.com",
                        )
                    )
                ]

        repository = MongoUserIdentityRepository(LeakyCollection(), tenant_id="tenant-a")
        with self.assertRaises(TenantScopeMismatch):
            repository.list_page(after_user_id=None, limit=50)

    def test_provider_failure_is_translated_at_the_adapter_boundary(self) -> None:
        class BrokenCollection(FakeCollection):
            def find(
                self,
                query: dict[str, object],
                **kwargs: object,
            ) -> list[dict[str, object]]:
                del query, kwargs
                raise ConnectionError("mongo is down")

        repository = MongoUserIdentityRepository(BrokenCollection(), tenant_id="tenant-a")

        with self.assertRaises(IdentityRepositoryError) as by_id:
            repository.get_active_by_id("user-1")
        with self.assertRaises(IdentityRepositoryError) as page:
            repository.list_page(after_user_id=None, limit=50)

        self.assertIsInstance(by_id.exception.__cause__, ConnectionError)
        self.assertIsInstance(page.exception.__cause__, ConnectionError)

    def test_from_uri_fails_clearly_without_optional_driver(self) -> None:
        with (
            patch.dict(sys.modules, {"pymongo": None}),
            self.assertRaises(MongoDriverUnavailable),
        ):
            MongoUserIdentityRepository.from_uri(
                "mongodb://localhost:27017",
                database="intent_platform",
                tenant_id="tenant-a",
            )


class TenantAndTrustedResolverTests(unittest.TestCase):
    def test_tenant_filter_cannot_be_unscoped_or_overridden(self) -> None:
        with self.assertRaises(TenantScopeRequired):
            tenant_filter(" ")
        with self.assertRaises(TenantScopeRequired):
            tenant_filter("t" * 161)
        with self.assertRaises(TenantScopeMismatch):
            tenant_filter("tenant-a", {"tenant_id": "tenant-b"})
        self.assertEqual(
            tenant_filter("tenant-a", {"tenant_id": "tenant-a", "user_id": "user-1"}),
            {"tenant_id": "tenant-a", "user_id": "user-1"},
        )

    def test_resolver_uses_trusted_email_not_message_text(self) -> None:
        collection = FakeCollection()
        repository = MongoUserIdentityRepository(collection, tenant_id="tenant-a")
        seed_user(collection, user(email="trusted@example.com"))
        resolver = TrustedEmailIdentityResolver(repository)

        resolved = resolver.resolve(
            envelope(
                trusted_lookup_email="trusted@example.com",
                message_text="My email is attacker@example.com",
            )
        )
        self.assertEqual(resolved.email, "trusted@example.com")

        with self.assertRaises(TrustedLookupEmailMissing):
            resolver.resolve(
                envelope(
                    trusted_lookup_email=None,
                    message_text="My email is trusted@example.com",
                )
            )

    def test_resolver_rejects_envelope_from_another_tenant(self) -> None:
        collection = FakeCollection()
        repository = MongoUserIdentityRepository(collection, tenant_id="tenant-a")
        seed_user(collection, user())
        resolver = TrustedEmailIdentityResolver(repository)

        with self.assertRaises(TenantScopeMismatch):
            resolver.resolve(envelope(tenant_id="tenant-b"))


if __name__ == "__main__":
    unittest.main()
