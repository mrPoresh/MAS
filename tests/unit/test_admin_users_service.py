from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from intent_platform.application.admin_users import (
    AdminUserMutationConflict,
    AdminUsersApplicationService,
    AdminUsersForbidden,
    AdminUsersRejected,
    AdminUsersUnavailable,
    NewTestUser,
    UserMutationOutcome,
    deterministic_admin_user_id,
)
from intent_platform.domain.admin_config_mutations import (
    AdminConfigExecution,
    AdminConfigPrincipal,
    AdminConfigReceipt,
    AdminConfigRole,
    expected_admin_config_receipt_id,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.storage.errors import (
    AdminConfigIdempotencyConflict,
    IdentityRepositoryError,
    InvalidLookupKey,
)
from intent_platform.storage.identity import UserRecord, UserRecordPage

NOW = datetime(2026, 8, 17, 18, 0, tzinfo=UTC)
AUTHENTICATOR = VersionedRef(
    kind="authenticator",
    definition_id="local-admin-bearer",
    version="1.0.0",
    fingerprint=fingerprint_text("authenticator:local-admin-bearer:1.0.0"),
)


def _principal(
    *,
    tenant_id: str = "tenant-a",
    role: AdminConfigRole = AdminConfigRole.OWNER,
    authenticated_at: datetime = NOW,
) -> AdminConfigPrincipal:
    return AdminConfigPrincipal(
        tenant_id=tenant_id,
        actor_id="admin-owner",
        role=role,
        authenticator_ref=AUTHENTICATOR,
        authenticated_at=authenticated_at,
    )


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
        self.executions: list[AdminConfigExecution] = []
        self.records: list[UserRecord] = []
        self.mutation_error: Exception | None = None
        self.outcome_override: UserMutationOutcome | None = None
        self.list_error: Exception | None = None
        self.list_calls: list[tuple[str | None, int]] = []
        self.page = UserRecordPage(tenant_id=tenant_id, items=())

    def execute_mutation(
        self,
        execution: AdminConfigExecution,
        *,
        create_record: UserRecord,
        completed_at: datetime,
    ) -> UserMutationOutcome:
        if self.mutation_error is not None:
            raise self.mutation_error
        self.executions.append(execution)
        self.records.append(create_record)
        if self.outcome_override is not None:
            return self.outcome_override
        command = execution.command
        command_ref = command.to_ref()
        return UserMutationOutcome(
            receipt=AdminConfigReceipt(
                receipt_id=expected_admin_config_receipt_id(
                    tenant_id=self.tenant_id,
                    command_ref=command_ref,
                ),
                tenant_id=self.tenant_id,
                command_ref=command_ref,
                operation=command.operation,
                target=command.target,
                idempotency_key=command.idempotency_key,
                status=ReceiptStatus.COMPLETED,
                before_revision=0,
                after_revision=1,
                result_fingerprint=create_record.canonical_fingerprint(),
                result_code="admin_user_create_completed",
                completed_at=completed_at,
            ),
            user=create_record,
        )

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
        )

    def test_create_owns_deterministic_id_and_full_receipt_chain(self) -> None:
        outcome = self.service.create_user(
            principal=_principal(),
            draft=_draft(),
            idempotency_key="create-customer-1",
            now=NOW,
        )

        self.assertEqual(ReceiptStatus.COMPLETED, outcome.receipt.status)
        assert outcome.user is not None
        self.assertEqual(["tenant-a"], self.requested_tenants)
        self.assertEqual(
            deterministic_admin_user_id(
                tenant_id="tenant-a",
                idempotency_key="create-customer-1",
            ),
            outcome.user.user_id,
        )
        self.assertEqual("customer@example.test", outcome.user.email)
        self.assertEqual("PL", outcome.user.country)
        self.assertEqual(1, outcome.user.revision)
        execution = self.repository.executions[0]
        self.assertEqual(0, execution.command.expected_revision)
        self.assertEqual(execution.command.to_ref(), outcome.receipt.command_ref)

    def test_retry_time_is_not_part_of_semantic_execution_identity(self) -> None:
        first = self.service.create_user(
            principal=_principal(),
            draft=_draft(),
            idempotency_key="create-customer-1",
            now=NOW,
        )
        second = self.service.create_user(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=2)),
            draft=_draft(),
            idempotency_key="create-customer-1",
            now=NOW + timedelta(seconds=2),
        )

        first_execution, second_execution = self.repository.executions
        self.assertEqual(
            first_execution.semantic_fingerprint(),
            second_execution.semantic_fingerprint(),
        )
        self.assertEqual(first.receipt.receipt_id, second.receipt.receipt_id)
        assert first.user is not None and second.user is not None
        self.assertEqual(first.user.user_id, second.user.user_id)

    def test_tester_is_denied_before_repository_execution(self) -> None:
        with self.assertRaises(AdminUsersForbidden):
            self.service.create_user(
                principal=_principal(role=AdminConfigRole.TESTER),
                draft=_draft(),
                idempotency_key="forbidden-create",
                now=NOW,
            )
        self.assertEqual([], self.repository.executions)

    def test_idempotency_conflict_and_contradictory_receipt_fail_typed(self) -> None:
        self.repository.mutation_error = AdminConfigIdempotencyConflict("reused")
        with self.assertRaises(AdminUserMutationConflict):
            self.service.create_user(
                principal=_principal(),
                draft=_draft(),
                idempotency_key="reused-key",
                now=NOW,
            )

        self.repository.mutation_error = None
        valid = self.repository.execute_mutation(
            self._execution_for_override(),
            create_record=self._record_for_override(),
            completed_at=NOW,
        )
        self.repository.executions.clear()
        self.repository.records.clear()
        self.repository.outcome_override = valid.model_copy(
            update={
                "receipt": valid.receipt.model_copy(update={"idempotency_key": "different-key"})
            }
        )
        with self.assertRaises(AdminUsersUnavailable):
            self.service.create_user(
                principal=_principal(),
                draft=_draft(),
                idempotency_key="create-customer-1",
                now=NOW,
            )

    def test_list_preserves_bounded_tenant_keyset_contract(self) -> None:
        page = self.service.list_users(
            tenant_id="tenant-a",
            after_user_id="user-20",
            limit=25,
        )
        self.assertIs(page, self.repository.page)
        self.assertEqual([("user-20", 25)], self.repository.list_calls)

        self.repository.list_error = InvalidLookupKey("after_user_id")
        with self.assertRaises(AdminUsersRejected):
            self.service.list_users(
                tenant_id="tenant-a",
                after_user_id="invalid",
                limit=50,
            )

    def test_neutral_repository_failures_are_unavailable(self) -> None:
        self.repository.mutation_error = IdentityRepositoryError("repository is unavailable")
        with self.assertRaises(AdminUsersUnavailable):
            self.service.create_user(
                principal=_principal(),
                draft=_draft(),
                idempotency_key="create-unavailable",
                now=NOW,
            )

        self.repository.list_error = IdentityRepositoryError("repository is unavailable")
        with self.assertRaises(AdminUsersUnavailable):
            self.service.list_users(
                tenant_id="tenant-a",
                after_user_id=None,
                limit=50,
            )

    def _record_for_override(self) -> UserRecord:
        return UserRecord(
            tenant_id="tenant-a",
            user_id=deterministic_admin_user_id(
                tenant_id="tenant-a",
                idempotency_key="create-customer-1",
            ),
            email=_draft().email,
            country=_draft().country,
            roles=_draft().roles,
            turnover=_draft().turnover,
            total_deposit=_draft().total_deposit,
            is_active=True,
            revision=1,
            created_at=NOW,
            updated_at=NOW,
        )

    def _execution_for_override(self) -> AdminConfigExecution:
        temporary = _Repository()
        service = AdminUsersApplicationService(repository_factory=lambda tenant_id: temporary)
        service.create_user(
            principal=_principal(),
            draft=_draft(),
            idempotency_key="create-customer-1",
            now=NOW,
        )
        return temporary.executions[0]


if __name__ == "__main__":
    unittest.main()
