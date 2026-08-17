from __future__ import annotations

import unittest
from datetime import UTC, datetime
from decimal import Decimal

from intent_platform.application.admin_users import (
    AdminUserEmailConflict,
    AdminUserIdConflict,
    AdminUsersApplicationService,
    AdminUsersRejected,
    AdminUsersUnavailable,
    NewTestUser,
)
from intent_platform.storage.errors import (
    DuplicateUserEmail,
    DuplicateUserId,
    InvalidLookupKey,
)
from intent_platform.storage.identity import UserRecord, UserRecordPage

NOW = datetime(2026, 8, 17, 18, 0, tzinfo=UTC)


def _draft(**updates: object) -> NewTestUser:
    values: dict[str, object] = {
        "email": "Customer@Example.test",
        "country": "pl",
        "roles": ("vip",),
        "turnover": Decimal("1250.50"),
        "total_deposit": Decimal("300.00"),
        "is_active": True,
    }
    values.update(updates)
    return NewTestUser.model_validate(values)


class _Repository:
    def __init__(self, tenant_id: str = "tenant-a") -> None:
        self.tenant_id = tenant_id
        self.created: list[UserRecord] = []
        self.create_error: Exception | None = None
        self.list_error: Exception | None = None
        self.list_calls: list[tuple[str | None, int]] = []
        self.page = UserRecordPage(tenant_id=tenant_id, items=())

    def create(self, user: UserRecord) -> UserRecord:
        if self.create_error is not None:
            raise self.create_error
        self.created.append(user)
        return user

    def list_page(
        self,
        *,
        after_user_id: str | None,
        limit: int,
    ) -> UserRecordPage:
        self.list_calls.append((after_user_id, limit))
        if self.list_error is not None:
            raise self.list_error
        return self.page


class AdminUsersApplicationServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repository = _Repository()
        self.requested_tenants: list[str] = []

        def repository_factory(tenant_id: str) -> _Repository:
            self.requested_tenants.append(tenant_id)
            return self.repository

        self.service = AdminUsersApplicationService(
            repository_factory=repository_factory,
            user_id_factory=lambda: "user-generated-1",
        )

    def test_create_owns_id_tenant_revision_and_timestamps(self) -> None:
        created = self.service.create_user(
            tenant_id="tenant-a",
            draft=_draft(),
            now=NOW,
        )

        self.assertEqual(["tenant-a"], self.requested_tenants)
        self.assertEqual("tenant-a", created.tenant_id)
        self.assertEqual("user-generated-1", created.user_id)
        self.assertEqual("customer@example.test", created.email)
        self.assertEqual("PL", created.country)
        self.assertEqual(Decimal("1250.50"), created.turnover)
        self.assertEqual(1, created.revision)
        self.assertEqual(NOW, created.created_at)
        self.assertEqual(NOW, created.updated_at)
        self.assertEqual([created], self.repository.created)

    def test_list_preserves_bounded_keyset_contract(self) -> None:
        page = self.service.list_users(
            tenant_id="tenant-a",
            after_user_id="user-20",
            limit=25,
        )

        self.assertIs(page, self.repository.page)
        self.assertEqual([("user-20", 25)], self.repository.list_calls)

    def test_duplicate_email_and_id_remain_distinct_typed_conflicts(self) -> None:
        cases = (
            (
                DuplicateUserEmail("tenant-a", "customer@example.test"),
                AdminUserEmailConflict,
            ),
            (DuplicateUserId("tenant-a", "user-generated-1"), AdminUserIdConflict),
        )
        for storage_error, expected_error in cases:
            with self.subTest(error=type(storage_error).__name__):
                self.repository.create_error = storage_error
                with self.assertRaises(expected_error):
                    self.service.create_user(
                        tenant_id="tenant-a",
                        draft=_draft(),
                        now=NOW,
                    )

    def test_invalid_cursor_is_rejected_and_provider_failure_is_unavailable(self) -> None:
        self.repository.list_error = InvalidLookupKey("after_user_id")
        with self.assertRaises(AdminUsersRejected):
            self.service.list_users(
                tenant_id="tenant-a",
                after_user_id="invalid",
                limit=50,
            )

        self.repository.list_error = OSError("mongo secret provider detail")
        with self.assertRaises(AdminUsersUnavailable) as caught:
            self.service.list_users(
                tenant_id="tenant-a",
                after_user_id=None,
                limit=50,
            )
        self.assertNotIn("mongo secret", str(caught.exception))

    def test_repository_scope_mismatch_and_contradictory_create_fail_closed(self) -> None:
        wrong_scope = _Repository("tenant-b")
        service = AdminUsersApplicationService(
            repository_factory=lambda tenant_id: wrong_scope,
            user_id_factory=lambda: "user-generated-1",
        )
        with self.assertRaises(AdminUsersUnavailable):
            service.list_users(
                tenant_id="tenant-a",
                after_user_id=None,
                limit=50,
            )

        class ContradictoryRepository(_Repository):
            def create(self, user: UserRecord) -> UserRecord:
                return user.model_copy(update={"revision": 2})

        contradictory = ContradictoryRepository()
        service = AdminUsersApplicationService(
            repository_factory=lambda tenant_id: contradictory,
            user_id_factory=lambda: "user-generated-1",
        )
        with self.assertRaises(AdminUsersUnavailable):
            service.create_user(tenant_id="tenant-a", draft=_draft(), now=NOW)


if __name__ == "__main__":
    unittest.main()
