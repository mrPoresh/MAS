from __future__ import annotations

import copy
import unittest
from collections.abc import Mapping
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from intent_platform.application.admin_config_mutations import build_admin_config_execution
from intent_platform.application.admin_promotions import (
    AdminPromotionConflict,
    AdminPromotionsApplicationService,
    AdminPromotionsUnavailable,
    NewPromotion,
)
from intent_platform.application.admin_users import (
    AdminUserMutationConflict,
    AdminUsersApplicationService,
    AdminUsersUnavailable,
    NewTestUser,
    deterministic_admin_user_id,
)
from intent_platform.domain.admin_config_mutations import (
    AdminConfigOperation,
    AdminConfigPrincipal,
    AdminConfigResourceKind,
    AdminConfigRole,
    AdminConfigTargetRef,
    admin_promotion_create_payload_fingerprint,
    admin_user_create_payload_fingerprint,
    state_payload_fingerprint,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.storage.business_models import (
    PromotionPresentation,
    PromotionRecord,
)
from intent_platform.storage.errors import RepositoryContractError
from intent_platform.storage.identity import UserProfileReplacement, UserRecord
from intent_platform.storage.mongo_identity import MongoUserIdentityRepository
from intent_platform.storage.mongo_promotions import MongoPromotionCatalogRepository

NOW = datetime(2026, 8, 24, 12, 0, 0, 123456, tzinfo=UTC)
AUTHENTICATOR = VersionedRef(
    kind="authenticator",
    definition_id="local-admin-bearer",
    version="1.0.0",
    fingerprint=fingerprint_text("authenticator:local-admin-bearer:1.0.0"),
)


def _principal(
    *,
    tenant_id: str = "tenant-a",
    authenticated_at: datetime = NOW,
) -> AdminConfigPrincipal:
    return AdminConfigPrincipal(
        tenant_id=tenant_id,
        actor_id="owner-1",
        role=AdminConfigRole.OWNER,
        authenticator_ref=AUTHENTICATOR,
        authenticated_at=authenticated_at,
    )


def _user_draft(*, email: str = "customer@example.test") -> NewTestUser:
    return NewTestUser(
        email=email,
        country="PL",
        roles=("vip",),
    )


def _promotion_draft(
    *,
    promotion_id: str = "promo-welcome",
    enabled: bool = True,
) -> NewPromotion:
    return NewPromotion(
        promotion_id=promotion_id,
        eligible_countries=("PL",),
        presentations=(
            PromotionPresentation(
                language="pl",
                name="Powitanie",
                description="Oferta powitalna.",
            ),
        ),
        enabled=enabled,
        active_from=NOW,
        active_until=NOW + timedelta(days=30),
    )


class _DuplicateKeyError(RuntimeError):
    code = 11000


class _Collection:
    def __init__(self) -> None:
        self.documents: list[dict[str, Any]] = []
        self.fail_insert = False
        self.hide_transactional_idempotency_replay = False

    def create_index(self, keys: object, **kwargs: object) -> object:
        del keys, kwargs
        return object()

    def insert_one(
        self,
        document: Mapping[str, object],
        *,
        session: object | None = None,
    ) -> object:
        del session
        if self.fail_insert:
            raise ConnectionError("ledger unavailable")
        candidate = copy.deepcopy(dict(document))
        if any(existing.get("_id") == candidate.get("_id") for existing in self.documents):
            raise _DuplicateKeyError("duplicate _id")
        if "email_normalized" in candidate and any(
            existing.get("tenant_id") == candidate.get("tenant_id")
            and existing.get("email_normalized") == candidate.get("email_normalized")
            for existing in self.documents
        ):
            raise _DuplicateKeyError("duplicate email")
        if "idempotency_key" in candidate and any(
            existing.get("tenant_id") == candidate.get("tenant_id")
            and existing.get("resource_kind") == candidate.get("resource_kind")
            and existing.get("idempotency_key") == candidate.get("idempotency_key")
            for existing in self.documents
        ):
            raise _DuplicateKeyError("duplicate idempotency")
        self.documents.append(candidate)
        return object()

    def find_one(
        self,
        query: Mapping[str, object],
        *,
        session: object | None = None,
    ) -> dict[str, Any] | None:
        if (
            session is not None
            and self.hide_transactional_idempotency_replay
            and "idempotency_key" in query
        ):
            return None
        match = next(
            (document for document in self.documents if _matches(document, query)),
            None,
        )
        return copy.deepcopy(match) if match is not None else None

    def find(
        self,
        query: Mapping[str, object],
        **kwargs: object,
    ) -> list[dict[str, Any]]:
        matches = [
            copy.deepcopy(document) for document in self.documents if _matches(document, query)
        ]
        sort = kwargs.get("sort")
        if isinstance(sort, list) and sort:
            field = sort[0][0]
            matches.sort(key=lambda item: str(item.get(field)))
        limit = kwargs.get("limit")
        return matches if not isinstance(limit, int) else matches[:limit]

    def find_one_and_update(
        self,
        query: Mapping[str, object],
        update: Mapping[str, object],
        **kwargs: object,
    ) -> dict[str, Any] | None:
        del kwargs
        document = next(
            (item for item in self.documents if _matches(item, query)),
            None,
        )
        if document is None:
            return None
        set_values = update.get("$set", {})
        increment_values = update.get("$inc", {})
        assert isinstance(set_values, Mapping)
        assert isinstance(increment_values, Mapping)
        for field, value in set_values.items():
            document[str(field)] = copy.deepcopy(value)
        for field, value in increment_values.items():
            key = str(field)
            document[key] = int(document.get(key, 0)) + int(value)  # type: ignore[arg-type]
        return copy.deepcopy(document)


class _Transaction(AbstractContextManager[object]):
    def __init__(self, collections: tuple[_Collection, ...]) -> None:
        self._collections = collections
        self._snapshots: tuple[list[dict[str, Any]], ...] = ()

    def __enter__(self) -> object:
        self._snapshots = tuple(
            copy.deepcopy(collection.documents) for collection in self._collections
        )
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        del exc, traceback
        if exc_type is not None:
            for collection, snapshot in zip(
                self._collections,
                self._snapshots,
                strict=True,
            ):
                collection.documents = snapshot
        return False


class _Session(AbstractContextManager["_Session"]):
    def __init__(self, collections: tuple[_Collection, ...]) -> None:
        self._collections = collections

    def __enter__(self) -> _Session:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        del exc_type, exc, traceback
        return False

    def start_transaction(self) -> AbstractContextManager[object]:
        return _Transaction(self._collections)


class _Client:
    def __init__(self, *collections: _Collection) -> None:
        self._collections = tuple(collections)

    def start_session(self) -> _Session:
        return _Session(self._collections)


def _matches(document: Mapping[str, Any], query: Mapping[str, object]) -> bool:
    for field, expected in query.items():
        actual = document.get(field)
        if isinstance(expected, Mapping):
            for operator, boundary in expected.items():
                if operator == "$gt" and not (actual is not None and actual > boundary):
                    return False
        elif actual != expected:
            return False
    return True


class AdminUserMutationStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.users = _Collection()
        self.ledger = _Collection()
        self.client = _Client(self.users, self.ledger)
        self.service = AdminUsersApplicationService(
            repository_factory=lambda tenant_id: MongoUserIdentityRepository(
                self.users,  # type: ignore[arg-type]
                tenant_id=tenant_id,
                client=self.client,
                mutation_collection=self.ledger,  # type: ignore[arg-type]
            )
        )

    def test_exact_retry_uses_one_deterministic_user_and_original_receipt(self) -> None:
        first = self.service.create_user(
            principal=_principal(),
            draft=_user_draft(),
            idempotency_key="create-user-1",
            now=NOW,
        )
        second = self.service.create_user(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=2)),
            draft=_user_draft(),
            idempotency_key="create-user-1",
            now=NOW + timedelta(seconds=2),
        )

        self.assertEqual(first, second)
        self.assertEqual(1, len(self.users.documents))
        self.assertEqual(1, len(self.ledger.documents))
        self.assertEqual("1.0", self.ledger.documents[0]["schema_version"])
        self.assertEqual(ReceiptStatus.COMPLETED, first.receipt.status)

    def test_duplicate_race_recovers_the_exact_durable_user_replay(self) -> None:
        first = self.service.create_user(
            principal=_principal(),
            draft=_user_draft(),
            idempotency_key="racing-user",
            now=NOW,
        )
        self.ledger.hide_transactional_idempotency_replay = True

        replay = self.service.create_user(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=1)),
            draft=_user_draft(),
            idempotency_key="racing-user",
            now=NOW + timedelta(seconds=1),
        )

        self.assertEqual(first, replay)
        self.assertEqual(1, len(self.users.documents))
        self.assertEqual(1, len(self.ledger.documents))

    def test_same_key_different_payload_conflicts_without_second_user(self) -> None:
        self.service.create_user(
            principal=_principal(),
            draft=_user_draft(),
            idempotency_key="create-user-1",
            now=NOW,
        )
        self.ledger.hide_transactional_idempotency_replay = True
        with self.assertRaises(AdminUserMutationConflict):
            self.service.create_user(
                principal=_principal(authenticated_at=NOW + timedelta(seconds=1)),
                draft=_user_draft(email="other@example.test"),
                idempotency_key="create-user-1",
                now=NOW + timedelta(seconds=1),
            )
        self.assertEqual(1, len(self.users.documents))
        self.assertEqual(1, len(self.ledger.documents))

    def test_forged_user_payload_fingerprint_cannot_authorize_another_record(self) -> None:
        key = "forged-user"
        user_id = deterministic_admin_user_id(tenant_id="tenant-a", idempotency_key=key)
        record = UserRecord(
            tenant_id="tenant-a",
            user_id=user_id,
            email="customer@example.test",
            country="PL",
            roles=("vip",),
            created_at=NOW,
            updated_at=NOW,
        )
        execution = build_admin_config_execution(
            principal=_principal(),
            operation=AdminConfigOperation.CREATE,
            target=AdminConfigTargetRef(
                tenant_id="tenant-a",
                resource_kind=AdminConfigResourceKind.USER,
                resource_id=user_id,
            ),
            expected_revision=0,
            desired_state=None,
            payload_fingerprint=admin_user_create_payload_fingerprint(
                record.model_copy(update={"email": "authorized@example.test"})
            ),
            idempotency_key=key,
            now=NOW,
        )
        repository = MongoUserIdentityRepository(
            self.users,  # type: ignore[arg-type]
            tenant_id="tenant-a",
            client=self.client,
            mutation_collection=self.ledger,  # type: ignore[arg-type]
        )

        with self.assertRaises(RepositoryContractError):
            repository.execute_mutation(execution, create_record=record, completed_at=NOW)
        self.assertEqual([], self.users.documents)
        self.assertEqual([], self.ledger.documents)

    def test_user_expiry_uses_exact_clock_and_rejects_predating_completion(self) -> None:
        key = "user-clock-boundary"
        user_id = deterministic_admin_user_id(tenant_id="tenant-a", idempotency_key=key)
        record = UserRecord(
            tenant_id="tenant-a",
            user_id=user_id,
            email="clock@example.test",
            country="PL",
            created_at=NOW,
            updated_at=NOW,
        )
        execution = build_admin_config_execution(
            principal=_principal(),
            operation=AdminConfigOperation.CREATE,
            target=AdminConfigTargetRef(
                tenant_id="tenant-a",
                resource_kind=AdminConfigResourceKind.USER,
                resource_id=user_id,
            ),
            expected_revision=0,
            desired_state=None,
            payload_fingerprint=admin_user_create_payload_fingerprint(record),
            idempotency_key=key,
            now=NOW,
        )
        repository = MongoUserIdentityRepository(
            self.users,  # type: ignore[arg-type]
            tenant_id="tenant-a",
            client=self.client,
            mutation_collection=self.ledger,  # type: ignore[arg-type]
        )

        outcome = repository.execute_mutation(
            execution,
            create_record=record,
            completed_at=execution.command.deadline_at - timedelta(microseconds=1),
        )

        self.assertEqual(ReceiptStatus.COMPLETED, outcome.receipt.status)
        self.assertGreater(outcome.receipt.completed_at, execution.command.deadline_at)
        with self.assertRaises(RepositoryContractError):
            repository.execute_mutation(
                execution,
                create_record=record,
                completed_at=execution.proposal.requested_at - timedelta(microseconds=1),
            )

    def test_duplicate_email_is_a_durable_non_completed_outcome(self) -> None:
        self.service.create_user(
            principal=_principal(),
            draft=_user_draft(),
            idempotency_key="create-user-1",
            now=NOW,
        )
        duplicate = self.service.create_user(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=1)),
            draft=_user_draft(),
            idempotency_key="create-user-2",
            now=NOW + timedelta(seconds=1),
        )

        self.assertEqual(ReceiptStatus.FAILED, duplicate.receipt.status)
        self.assertEqual("admin_user_email_already_exists", duplicate.receipt.result_code)
        self.assertIsNone(duplicate.user)
        self.assertEqual(1, len(self.users.documents))
        self.assertEqual(2, len(self.ledger.documents))

    def test_resource_and_ledger_rollback_together(self) -> None:
        self.ledger.fail_insert = True
        with self.assertRaises(AdminUsersUnavailable):
            self.service.create_user(
                principal=_principal(),
                draft=_user_draft(),
                idempotency_key="atomic-user",
                now=NOW,
            )
        self.assertEqual([], self.users.documents)
        self.assertEqual([], self.ledger.documents)

    def test_idempotency_and_resources_are_tenant_scoped(self) -> None:
        first = self.service.create_user(
            principal=_principal(),
            draft=_user_draft(),
            idempotency_key="tenant-local-key",
            now=NOW,
        )
        second = self.service.create_user(
            principal=_principal(tenant_id="tenant-b"),
            draft=_user_draft(),
            idempotency_key="tenant-local-key",
            now=NOW,
        )
        assert first.user is not None and second.user is not None
        self.assertNotEqual(first.user.user_id, second.user.user_id)
        self.assertEqual(2, len(self.users.documents))
        self.assertEqual(2, len(self.ledger.documents))

    def test_profile_and_active_updates_use_exact_cas_receipts_and_preserve_identity(self) -> None:
        created = self.service.create_user(
            principal=_principal(),
            draft=_user_draft(),
            idempotency_key="create-profile-user",
            now=NOW,
        )
        assert created.user is not None
        immutable = (
            created.user.tenant_id,
            created.user.user_id,
            created.user.email,
            created.user.created_at,
        )
        profile = UserProfileReplacement(
            country="DE",
            roles=("vip", "support.test"),
            turnover=Decimal("2500.25"),
            total_deposit=Decimal("700.50"),
        )
        replaced = self.service.replace_user_profile(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=1)),
            user_id=created.user.user_id,
            profile=profile,
            expected_revision=1,
            idempotency_key="replace-profile-user",
            now=NOW + timedelta(seconds=1),
        )
        replay = self.service.replace_user_profile(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=2)),
            user_id=created.user.user_id,
            profile=profile,
            expected_revision=1,
            idempotency_key="replace-profile-user",
            now=NOW + timedelta(seconds=2),
        )
        deactivated = self.service.set_user_active(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=3)),
            user_id=created.user.user_id,
            active=False,
            expected_revision=2,
            idempotency_key="deactivate-profile-user",
            now=NOW + timedelta(seconds=3),
        )
        stale = self.service.replace_user_profile(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=4)),
            user_id=created.user.user_id,
            profile=UserProfileReplacement(
                country="PL",
                roles=("vip",),
                turnover=Decimal("1"),
                total_deposit=Decimal("1"),
            ),
            expected_revision=2,
            idempotency_key="stale-profile-user",
            now=NOW + timedelta(seconds=4),
        )

        self.assertEqual(replaced, replay)
        self.assertEqual(ReceiptStatus.COMPLETED, replaced.receipt.status)
        self.assertEqual(ReceiptStatus.COMPLETED, deactivated.receipt.status)
        self.assertEqual(ReceiptStatus.REJECTED_STALE, stale.receipt.status)
        assert replaced.user is not None and deactivated.user is not None
        self.assertEqual(immutable, (
            replaced.user.tenant_id,
            replaced.user.user_id,
            replaced.user.email,
            replaced.user.created_at,
        ))
        self.assertEqual(profile.country, replaced.user.country)
        self.assertEqual(profile.roles, replaced.user.roles)
        self.assertTrue(replaced.user.is_active)
        self.assertFalse(deactivated.user.is_active)
        self.assertEqual(3, deactivated.user.revision)
        self.assertEqual(
            deactivated.user.canonical_fingerprint(),
            deactivated.receipt.result_fingerprint,
        )
        self.assertEqual(1, len(self.users.documents))
        self.assertEqual(4, len(self.ledger.documents))

    def test_profile_idempotency_key_cannot_authorize_another_payload(self) -> None:
        created = self.service.create_user(
            principal=_principal(),
            draft=_user_draft(),
            idempotency_key="create-profile-conflict",
            now=NOW,
        )
        assert created.user is not None
        first = UserProfileReplacement(country="DE", roles=("vip",))
        self.service.replace_user_profile(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=1)),
            user_id=created.user.user_id,
            profile=first,
            expected_revision=1,
            idempotency_key="same-profile-key",
            now=NOW + timedelta(seconds=1),
        )
        self.ledger.hide_transactional_idempotency_replay = True

        with self.assertRaises(AdminUserMutationConflict):
            self.service.replace_user_profile(
                principal=_principal(authenticated_at=NOW + timedelta(seconds=2)),
                user_id=created.user.user_id,
                profile=UserProfileReplacement(country="FR", roles=("vip",)),
                expected_revision=1,
                idempotency_key="same-profile-key",
                now=NOW + timedelta(seconds=2),
            )
        self.assertEqual("DE", self.users.documents[0]["country"])
        self.assertEqual(2, len(self.ledger.documents))


class AdminPromotionMutationStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.promotions = _Collection()
        self.ledger = _Collection()
        self.client = _Client(self.promotions, self.ledger)
        self.service = AdminPromotionsApplicationService(
            repository_factory=lambda tenant_id: MongoPromotionCatalogRepository(
                self.promotions,  # type: ignore[arg-type]
                tenant_id=tenant_id,
                client=self.client,
                mutation_collection=self.ledger,  # type: ignore[arg-type]
            )
        )

    def test_create_toggle_exact_replay_and_stale_cas_are_receipt_backed(self) -> None:
        created = self.service.create_promotion(
            principal=_principal(),
            draft=_promotion_draft(),
            idempotency_key="create-promo-1",
            now=NOW,
        )
        toggled = self.service.set_promotion_enabled(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=1)),
            promotion_id="promo-welcome",
            enabled=False,
            expected_revision=1,
            idempotency_key="disable-promo-1",
            now=NOW + timedelta(seconds=1),
        )
        replay = self.service.set_promotion_enabled(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=2)),
            promotion_id="promo-welcome",
            enabled=False,
            expected_revision=1,
            idempotency_key="disable-promo-1",
            now=NOW + timedelta(seconds=2),
        )
        stale = self.service.set_promotion_enabled(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=3)),
            promotion_id="promo-welcome",
            enabled=True,
            expected_revision=1,
            idempotency_key="stale-enable-promo",
            now=NOW + timedelta(seconds=3),
        )

        self.assertEqual(ReceiptStatus.COMPLETED, created.receipt.status)
        self.assertEqual(toggled, replay)
        self.assertEqual(ReceiptStatus.REJECTED_STALE, stale.receipt.status)
        self.assertEqual(2, stale.receipt.before_revision)
        self.assertEqual(1, len(self.promotions.documents))
        self.assertEqual(3, len(self.ledger.documents))

    def test_duplicate_races_recover_exact_create_and_toggle_replays(self) -> None:
        created = self.service.create_promotion(
            principal=_principal(),
            draft=_promotion_draft(),
            idempotency_key="racing-create",
            now=NOW,
        )
        self.ledger.hide_transactional_idempotency_replay = True
        create_replay = self.service.create_promotion(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=1)),
            draft=_promotion_draft(),
            idempotency_key="racing-create",
            now=NOW + timedelta(seconds=1),
        )
        toggled = self.service.set_promotion_enabled(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=2)),
            promotion_id="promo-welcome",
            enabled=False,
            expected_revision=1,
            idempotency_key="racing-toggle",
            now=NOW + timedelta(seconds=2),
        )
        toggle_replay = self.service.set_promotion_enabled(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=3)),
            promotion_id="promo-welcome",
            enabled=False,
            expected_revision=1,
            idempotency_key="racing-toggle",
            now=NOW + timedelta(seconds=3),
        )

        self.assertEqual(created, create_replay)
        self.assertEqual(toggled, toggle_replay)
        self.assertEqual(2, self.promotions.documents[0]["revision"])
        self.assertEqual(2, len(self.ledger.documents))
        self.assertEqual(
            {"1.0"},
            {str(document["schema_version"]) for document in self.ledger.documents},
        )

    def test_missing_and_noop_are_non_completed_receipts(self) -> None:
        missing = self.service.set_promotion_enabled(
            principal=_principal(),
            promotion_id="missing-promo",
            enabled=False,
            expected_revision=1,
            idempotency_key="missing-promo",
            now=NOW,
        )
        self.service.create_promotion(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=1)),
            draft=_promotion_draft(),
            idempotency_key="create-promo",
            now=NOW + timedelta(seconds=1),
        )
        noop = self.service.set_promotion_enabled(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=2)),
            promotion_id="promo-welcome",
            enabled=True,
            expected_revision=1,
            idempotency_key="noop-promo",
            now=NOW + timedelta(seconds=2),
        )

        self.assertEqual(ReceiptStatus.FAILED, missing.receipt.status)
        self.assertIsNone(missing.promotion)
        self.assertEqual(ReceiptStatus.FAILED, noop.receipt.status)
        self.assertEqual(noop.receipt.before_revision, noop.receipt.after_revision)

    def test_same_key_different_state_conflicts(self) -> None:
        self.service.create_promotion(
            principal=_principal(),
            draft=_promotion_draft(),
            idempotency_key="create-promo",
            now=NOW,
        )
        self.service.set_promotion_enabled(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=1)),
            promotion_id="promo-welcome",
            enabled=False,
            expected_revision=1,
            idempotency_key="same-toggle-key",
            now=NOW + timedelta(seconds=1),
        )
        self.ledger.hide_transactional_idempotency_replay = True
        with self.assertRaises(AdminPromotionConflict):
            self.service.set_promotion_enabled(
                principal=_principal(authenticated_at=NOW + timedelta(seconds=2)),
                promotion_id="promo-welcome",
                enabled=True,
                expected_revision=1,
                idempotency_key="same-toggle-key",
                now=NOW + timedelta(seconds=2),
            )

    def test_same_key_different_promotion_create_payload_conflicts_after_race(self) -> None:
        self.service.create_promotion(
            principal=_principal(),
            draft=_promotion_draft(),
            idempotency_key="same-create-key",
            now=NOW,
        )
        self.ledger.hide_transactional_idempotency_replay = True

        with self.assertRaises(AdminPromotionConflict):
            self.service.create_promotion(
                principal=_principal(authenticated_at=NOW + timedelta(seconds=1)),
                draft=_promotion_draft(enabled=False),
                idempotency_key="same-create-key",
                now=NOW + timedelta(seconds=1),
            )
        self.assertEqual(1, len(self.promotions.documents))
        self.assertEqual(1, len(self.ledger.documents))

    def test_forged_promotion_payload_and_state_fingerprints_are_rejected(self) -> None:
        record = PromotionRecord(
            tenant_id="tenant-a",
            promotion_id="forged-promo",
            eligible_countries=("PL",),
            presentations=_promotion_draft().presentations,
            enabled=True,
            active_from=NOW,
            active_until=NOW + timedelta(days=30),
            revision=1,
        )
        repository = MongoPromotionCatalogRepository(
            self.promotions,  # type: ignore[arg-type]
            tenant_id="tenant-a",
            client=self.client,
            mutation_collection=self.ledger,  # type: ignore[arg-type]
        )
        create_execution = build_admin_config_execution(
            principal=_principal(),
            operation=AdminConfigOperation.CREATE,
            target=AdminConfigTargetRef(
                tenant_id="tenant-a",
                resource_kind=AdminConfigResourceKind.PROMOTION,
                resource_id="forged-promo",
            ),
            expected_revision=0,
            desired_state=None,
            payload_fingerprint=admin_promotion_create_payload_fingerprint(
                record.model_copy(update={"eligible_countries": ("DE",)})
            ),
            idempotency_key="forged-create",
            now=NOW,
        )
        state_execution = build_admin_config_execution(
            principal=_principal(),
            operation=AdminConfigOperation.SET_ENABLED,
            target=AdminConfigTargetRef(
                tenant_id="tenant-a",
                resource_kind=AdminConfigResourceKind.PROMOTION,
                resource_id="forged-promo",
            ),
            expected_revision=1,
            desired_state=False,
            payload_fingerprint=state_payload_fingerprint(
                operation=AdminConfigOperation.SET_ENABLED,
                state=True,
            ),
            idempotency_key="forged-toggle",
            now=NOW,
        )

        with self.assertRaises(RepositoryContractError):
            repository.execute_mutation(
                create_execution,
                create_record=record,
                completed_at=NOW,
            )
        with self.assertRaises(RepositoryContractError):
            repository.execute_mutation(
                state_execution,
                create_record=None,
                completed_at=NOW,
            )
        self.assertEqual([], self.promotions.documents)
        self.assertEqual([], self.ledger.documents)

    def test_promotion_expiry_uses_exact_clock_and_rejects_predating_completion(self) -> None:
        persisted_now = NOW.replace(microsecond=124_000)
        record = PromotionRecord(
            tenant_id="tenant-a",
            promotion_id="clock-promo",
            eligible_countries=("PL",),
            presentations=_promotion_draft().presentations,
            active_from=persisted_now,
            active_until=persisted_now + timedelta(days=30),
            revision=1,
        )
        execution = build_admin_config_execution(
            principal=_principal(),
            operation=AdminConfigOperation.CREATE,
            target=AdminConfigTargetRef(
                tenant_id="tenant-a",
                resource_kind=AdminConfigResourceKind.PROMOTION,
                resource_id="clock-promo",
            ),
            expected_revision=0,
            desired_state=None,
            payload_fingerprint=admin_promotion_create_payload_fingerprint(record),
            idempotency_key="promotion-clock-boundary",
            now=NOW,
        )
        repository = MongoPromotionCatalogRepository(
            self.promotions,  # type: ignore[arg-type]
            tenant_id="tenant-a",
            client=self.client,
            mutation_collection=self.ledger,  # type: ignore[arg-type]
        )

        outcome = repository.execute_mutation(
            execution,
            create_record=record,
            completed_at=execution.command.deadline_at - timedelta(microseconds=1),
        )

        self.assertEqual(ReceiptStatus.COMPLETED, outcome.receipt.status)
        self.assertGreater(outcome.receipt.completed_at, execution.command.deadline_at)
        with self.assertRaises(RepositoryContractError):
            repository.execute_mutation(
                execution,
                create_record=record,
                completed_at=execution.proposal.requested_at - timedelta(microseconds=1),
            )

    def test_resource_and_ledger_rollback_together(self) -> None:
        self.service.create_promotion(
            principal=_principal(),
            draft=_promotion_draft(),
            idempotency_key="create-promo",
            now=NOW,
        )
        before = copy.deepcopy(self.promotions.documents)
        self.ledger.fail_insert = True
        with self.assertRaises(AdminPromotionsUnavailable):
            self.service.set_promotion_enabled(
                principal=_principal(authenticated_at=NOW + timedelta(seconds=1)),
                promotion_id="promo-welcome",
                enabled=False,
                expected_revision=1,
                idempotency_key="atomic-toggle",
                now=NOW + timedelta(seconds=1),
            )
        self.assertEqual(before, self.promotions.documents)


class SharedAdminConfigLedgerTests(unittest.TestCase):
    def test_one_ledger_fences_idempotency_by_tenant_and_resource_kind(self) -> None:
        users = _Collection()
        promotions = _Collection()
        ledger = _Collection()
        client = _Client(users, promotions, ledger)
        user_service = AdminUsersApplicationService(
            repository_factory=lambda tenant_id: MongoUserIdentityRepository(
                users,  # type: ignore[arg-type]
                tenant_id=tenant_id,
                client=client,
                mutation_collection=ledger,  # type: ignore[arg-type]
            )
        )
        promotion_service = AdminPromotionsApplicationService(
            repository_factory=lambda tenant_id: MongoPromotionCatalogRepository(
                promotions,  # type: ignore[arg-type]
                tenant_id=tenant_id,
                client=client,
                mutation_collection=ledger,  # type: ignore[arg-type]
            )
        )
        user_service.create_user(
            principal=_principal(),
            draft=_user_draft(),
            idempotency_key="shared-key",
            now=NOW,
        )

        promotion = promotion_service.create_promotion(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=1)),
            draft=_promotion_draft(),
            idempotency_key="shared-key",
            now=NOW + timedelta(seconds=1),
        )
        self.assertEqual(ReceiptStatus.COMPLETED, promotion.receipt.status)
        self.assertEqual(1, len(promotions.documents))
        self.assertEqual(2, len(ledger.documents))


if __name__ == "__main__":
    unittest.main()
