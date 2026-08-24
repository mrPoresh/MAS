from __future__ import annotations

import copy
import inspect
import unittest
from datetime import UTC, datetime, timedelta
from typing import Any

from intent_platform.application.admin_bonuses import (
    AdminBonusConflict,
    AdminBonusesApplicationService,
    AdminBonusesForbidden,
    AdminBonusesRejected,
    AdminBonusesUnavailable,
    NewBonus,
)
from intent_platform.application.admin_config_mutations import (
    build_admin_config_execution,
)
from intent_platform.domain.admin_config_mutations import (
    AdminConfigExecution,
    AdminConfigOperation,
    AdminConfigPrincipal,
    AdminConfigResourceKind,
    AdminConfigRole,
    AdminConfigTargetRef,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.storage.admin_config_codec import (
    bonus_mutation_ledger_from_document,
)
from intent_platform.storage.business_codec import business_document_payload
from intent_platform.storage.business_models import BonusRecord, BonusRecordPage
from intent_platform.storage.errors import (
    InvalidLookupKey,
    RepositoryContractError,
    TenantScopeMismatch,
)
from intent_platform.storage.mongo_bonuses import MongoBonusCatalogRepository
from intent_platform.storage.mongo_business_reads import MongoBusinessReadRepository
from pydantic import ValidationError

TENANT = "tenant-a"
NOW = datetime(2026, 8, 24, 12, tzinfo=UTC)
AUTHENTICATOR = VersionedRef(
    kind="authenticator",
    definition_id="local-admin-owner",
    version="1.0.0",
    fingerprint=fingerprint_text("authenticator:local-admin-owner:1.0.0"),
)


class _DuplicateKeyError(RuntimeError):
    code = 11000


def _principal(
    *,
    tenant_id: str = TENANT,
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


def _draft(**updates: object) -> NewBonus:
    values: dict[str, object] = {
        "bonus_id": "bonus-welcome",
        "country": "PL",
        "required_roles": ("vip",),
        "active": True,
    }
    values.update(updates)
    return NewBonus.model_validate(values)


def _record(
    *,
    bonus_id: str = "bonus-welcome",
    tenant_id: str = TENANT,
    country: str = "PL",
    required_roles: tuple[str, ...] = ("vip",),
    active: bool = True,
    revision: int = 1,
) -> BonusRecord:
    return BonusRecord(
        tenant_id=tenant_id,
        bonus_id=bonus_id,
        country=country,
        required_roles=required_roles,
        active=active,
        revision=revision,
    )


def _matches(document: dict[str, object], query: dict[str, object]) -> bool:
    for field, expected in query.items():
        actual = document.get(field)
        if isinstance(expected, dict):
            for operator, boundary in expected.items():
                if operator == "$gt" and not (
                    actual is not None and actual > boundary
                ):
                    return False
        elif actual != expected:
            return False
    return True


class _Collection:
    def __init__(self, name: str, database: _Database) -> None:
        self.name = name
        self.database = database
        self.documents: list[dict[str, object]] = []

    def insert_one(
        self,
        document: dict[str, object],
        **kwargs: object,
    ) -> object:
        del kwargs
        if self.name == "admin_config_mutation_receipts" and self.database.fail_ledger:
            raise ConnectionError("ledger unavailable")
        key_fields = {
            "bonuses": ("tenant_id", "bonus_id"),
            "admin_config_mutation_receipts": (
                "tenant_id",
                "resource_kind",
                "idempotency_key",
            ),
        }.get(self.name)
        if key_fields is not None:
            key = tuple(document.get(field) for field in key_fields)
            if any(
                tuple(item.get(field) for field in key_fields) == key
                for item in self.documents
            ):
                raise _DuplicateKeyError("duplicate")
        self.documents.append(copy.deepcopy(document))
        return object()

    def find_one(
        self,
        query: dict[str, object],
        **kwargs: object,
    ) -> dict[str, Any] | None:
        del kwargs
        match = next((item for item in self.documents if _matches(item, query)), None)
        return copy.deepcopy(match) if match is not None else None

    def find(
        self,
        query: dict[str, object],
        **kwargs: object,
    ) -> list[dict[str, object]]:
        sort = kwargs.get("sort")
        limit = kwargs.get("limit")
        matches = [copy.deepcopy(item) for item in self.documents if _matches(item, query)]
        if sort:
            field, direction = sort[0]  # type: ignore[index]
            matches.sort(key=lambda item: str(item.get(field)), reverse=direction < 0)
        return matches if limit is None else matches[: int(limit)]

    def find_one_and_update(
        self,
        query: dict[str, object],
        update: dict[str, object],
        **kwargs: object,
    ) -> dict[str, Any] | None:
        del kwargs
        document = next((item for item in self.documents if _matches(item, query)), None)
        if document is None:
            return None
        for field, value in update.get("$set", {}).items():  # type: ignore[union-attr]
            document[field] = value
        for field, value in update.get("$inc", {}).items():  # type: ignore[union-attr]
            document[field] = int(document.get(field, 0)) + int(value)
        return copy.deepcopy(document)


class _Database:
    def __init__(self) -> None:
        self.fail_ledger = False
        self.collections: dict[str, _Collection] = {}

    def __getitem__(self, name: str) -> _Collection:
        if name not in self.collections:
            self.collections[name] = _Collection(name, self)
        return self.collections[name]

    def snapshot(self) -> dict[str, list[dict[str, object]]]:
        return {
            name: copy.deepcopy(collection.documents)
            for name, collection in self.collections.items()
        }

    def restore(self, snapshot: dict[str, list[dict[str, object]]]) -> None:
        for name in set(self.collections) | set(snapshot):
            self[name].documents = copy.deepcopy(snapshot.get(name, []))


class _Transaction:
    def __init__(self, database: _Database) -> None:
        self.database = database
        self.snapshot: dict[str, list[dict[str, object]]] = {}

    def __enter__(self) -> _Transaction:
        self.snapshot = self.database.snapshot()
        return self

    def __exit__(
        self,
        exc_type: object,
        exc: object,
        traceback: object,
    ) -> None:
        del exc, traceback
        if exc_type is not None:
            self.database.restore(self.snapshot)


class _Session:
    def __init__(self, database: _Database) -> None:
        self.database = database

    def __enter__(self) -> _Session:
        return self

    def __exit__(self, *args: object) -> None:
        del args

    def start_transaction(self) -> _Transaction:
        return _Transaction(self.database)


class _Client:
    def __init__(self, database: _Database) -> None:
        self.database = database

    def start_session(self) -> _Session:
        return _Session(self.database)


def _seed(database: _Database, *records: BonusRecord) -> None:
    for record in records:
        database["bonuses"].documents.append(business_document_payload(record))


def _service(database: _Database) -> AdminBonusesApplicationService:
    client = _Client(database)
    return AdminBonusesApplicationService(
        repository_factory=lambda tenant_id: MongoBonusCatalogRepository(
            database,  # type: ignore[arg-type]
            client,  # type: ignore[arg-type]
            tenant_id=tenant_id,
        )
    )


class BonusContractTests(unittest.TestCase):
    def test_required_roles_are_unique_and_bounded(self) -> None:
        with self.assertRaises(ValidationError):
            _record(required_roles=("vip", "vip"))
        with self.assertRaises(ValidationError):
            _record(required_roles=tuple(f"role-{index}" for index in range(33)))

    def test_page_rejects_cross_tenant_and_unordered_records(self) -> None:
        with self.assertRaises(ValidationError):
            BonusRecordPage(tenant_id=TENANT, items=(_record(tenant_id="tenant-b"),))
        with self.assertRaises(ValidationError):
            BonusRecordPage(
                tenant_id=TENANT,
                items=(_record(bonus_id="bonus-b"), _record(bonus_id="bonus-a")),
            )


class BonusCatalogMutationTests(unittest.TestCase):
    @staticmethod
    def _create_execution(
        *,
        requested_at: datetime,
        idempotency_key: str,
    ) -> tuple[AdminConfigExecution, BonusRecord]:
        record = _record()
        execution = build_admin_config_execution(
            principal=_principal(authenticated_at=requested_at),
            operation=AdminConfigOperation.CREATE,
            target=AdminConfigTargetRef(
                tenant_id=TENANT,
                resource_kind=AdminConfigResourceKind.BONUS,
                resource_id=record.bonus_id,
            ),
            expected_revision=0,
            desired_state=None,
            payload_fingerprint=record.canonical_fingerprint(),
            idempotency_key=idempotency_key,
            now=requested_at,
        )
        return execution, record

    def test_create_persists_exact_chain_result_and_receipt_atomically(self) -> None:
        database = _Database()
        outcome = _service(database).create_bonus(
            principal=_principal(),
            draft=_draft(),
            idempotency_key="create-bonus-1",
            now=NOW,
        )

        self.assertEqual(ReceiptStatus.COMPLETED, outcome.receipt.status)
        self.assertEqual((0, 1), (outcome.receipt.before_revision, outcome.receipt.after_revision))
        self.assertEqual(1, outcome.bonus.revision if outcome.bonus else None)
        self.assertEqual(1, len(database["bonuses"].documents))
        self.assertEqual(
            "1.0",
            database["admin_config_mutation_receipts"].documents[0][
                "schema_version"
            ],
        )
        stored = bonus_mutation_ledger_from_document(
            database["admin_config_mutation_receipts"].documents[0]
        )
        self.assertEqual(outcome, stored.outcome)
        self.assertEqual("admin_config_proposal", stored.execution.proposal.to_ref().artifact_kind)
        self.assertEqual(
            "admin_config_authorization",
            stored.execution.authorization.to_ref().artifact_kind,
        )
        self.assertEqual("admin_config_command", stored.execution.command.to_ref().artifact_kind)

    def test_ledger_codec_rejects_noncanonical_identity(self) -> None:
        database = _Database()
        _service(database).create_bonus(
            principal=_principal(),
            draft=_draft(),
            idempotency_key="create-bonus-noncanonical-id",
            now=NOW,
        )
        forged = copy.deepcopy(
            database["admin_config_mutation_receipts"].documents[0]
        )
        forged["_id"] = {
            "tenant_id": TENANT,
            "resource_kind": "bonus",
            "idempotency_key": "another-key",
        }

        with self.assertRaises(RepositoryContractError):
            bonus_mutation_ledger_from_document(forged)

    def test_ledger_codec_rejects_unknown_envelope_version(self) -> None:
        database = _Database()
        _service(database).create_bonus(
            principal=_principal(),
            draft=_draft(),
            idempotency_key="create-bonus-unknown-schema",
            now=NOW,
        )
        forged = copy.deepcopy(
            database["admin_config_mutation_receipts"].documents[0]
        )
        forged["schema_version"] = "2.0"

        with self.assertRaises(RepositoryContractError):
            bonus_mutation_ledger_from_document(forged)

    def test_time_shifted_exact_retry_replays_without_advancing_revision(self) -> None:
        database = _Database()
        service = _service(database)
        first = service.create_bonus(
            principal=_principal(),
            draft=_draft(),
            idempotency_key="create-replay",
            now=NOW,
        )
        later = NOW + timedelta(minutes=5)
        replay = service.create_bonus(
            principal=_principal(authenticated_at=later),
            draft=_draft(),
            idempotency_key="create-replay",
            now=later,
        )

        self.assertEqual(first, replay)
        self.assertEqual(1, len(database["bonuses"].documents))
        self.assertEqual(1, len(database["admin_config_mutation_receipts"].documents))

    def test_completion_before_proposal_is_rejected_before_storage(self) -> None:
        database = _Database()
        requested_at = NOW + timedelta(microseconds=123_456)
        execution, record = self._create_execution(
            requested_at=requested_at,
            idempotency_key="completion-before-proposal",
        )
        repository = MongoBonusCatalogRepository(
            database,  # type: ignore[arg-type]
            _Client(database),  # type: ignore[arg-type]
            tenant_id=TENANT,
        )

        with self.assertRaises(RepositoryContractError):
            repository.execute_mutation(
                execution,
                create_record=record,
                completed_at=requested_at - timedelta(microseconds=1),
            )

        self.assertEqual([], database["bonuses"].documents)
        self.assertEqual([], database["admin_config_mutation_receipts"].documents)

    def test_sub_millisecond_deadline_expiry_is_cancelled_and_replays_stably(self) -> None:
        database = _Database()
        requested_at = NOW + timedelta(microseconds=123_456)
        execution, record = self._create_execution(
            requested_at=requested_at,
            idempotency_key="sub-millisecond-expiry",
        )
        repository = MongoBonusCatalogRepository(
            database,  # type: ignore[arg-type]
            _Client(database),  # type: ignore[arg-type]
            tenant_id=TENANT,
        )
        completed_at = execution.command.deadline_at + timedelta(microseconds=1)

        first = repository.execute_mutation(
            execution,
            create_record=record,
            completed_at=completed_at,
        )
        replay = repository.execute_mutation(
            execution,
            create_record=record,
            completed_at=completed_at + timedelta(microseconds=1),
        )

        self.assertEqual(ReceiptStatus.CANCELLED, first.receipt.status)
        self.assertEqual(first, replay)
        remainder = completed_at.microsecond % 1_000
        expected_persisted_at = (
            completed_at
            if remainder == 0
            else completed_at + timedelta(microseconds=1_000 - remainder)
        )
        self.assertEqual(
            expected_persisted_at,
            first.receipt.completed_at,
        )
        self.assertGreaterEqual(first.receipt.completed_at, requested_at)
        self.assertEqual([], database["bonuses"].documents)
        self.assertEqual(1, len(database["admin_config_mutation_receipts"].documents))

    def test_same_key_different_payload_conflicts_but_other_tenant_is_independent(self) -> None:
        database = _Database()
        service = _service(database)
        service.create_bonus(
            principal=_principal(),
            draft=_draft(),
            idempotency_key="shared-key",
            now=NOW,
        )
        with self.assertRaises(AdminBonusConflict):
            service.create_bonus(
                principal=_principal(),
                draft=_draft(country="DE"),
                idempotency_key="shared-key",
                now=NOW,
            )
        other = service.create_bonus(
            principal=_principal(tenant_id="tenant-b"),
            draft=_draft(country="DE"),
            idempotency_key="shared-key",
            now=NOW,
        )
        self.assertEqual("tenant-b", other.receipt.tenant_id)

    def test_toggle_uses_cas_and_exact_retry_is_one_state_change(self) -> None:
        database = _Database()
        _seed(database, _record())
        service = _service(database)
        first = service.set_bonus_active(
            principal=_principal(),
            bonus_id="bonus-welcome",
            active=False,
            expected_revision=1,
            idempotency_key="toggle-1",
            now=NOW,
        )
        replay = service.set_bonus_active(
            principal=_principal(authenticated_at=NOW + timedelta(seconds=5)),
            bonus_id="bonus-welcome",
            active=False,
            expected_revision=1,
            idempotency_key="toggle-1",
            now=NOW + timedelta(seconds=5),
        )

        self.assertEqual(first, replay)
        self.assertEqual(ReceiptStatus.COMPLETED, first.receipt.status)
        self.assertEqual(2, first.bonus.revision if first.bonus else None)
        self.assertEqual(2, database["bonuses"].documents[0]["revision"])

    def test_stale_missing_unchanged_and_duplicate_are_durable_non_success(self) -> None:
        database = _Database()
        _seed(database, _record(revision=2, active=False))
        service = _service(database)
        outcomes = (
            service.set_bonus_active(
                principal=_principal(),
                bonus_id="bonus-welcome",
                active=True,
                expected_revision=1,
                idempotency_key="stale",
                now=NOW,
            ),
            service.set_bonus_active(
                principal=_principal(),
                bonus_id="missing",
                active=False,
                expected_revision=1,
                idempotency_key="missing",
                now=NOW,
            ),
            service.set_bonus_active(
                principal=_principal(),
                bonus_id="bonus-welcome",
                active=False,
                expected_revision=2,
                idempotency_key="unchanged",
                now=NOW,
            ),
            service.create_bonus(
                principal=_principal(),
                draft=_draft(),
                idempotency_key="duplicate",
                now=NOW,
            ),
        )

        self.assertEqual(ReceiptStatus.REJECTED_STALE, outcomes[0].receipt.status)
        self.assertTrue(all(item.receipt.status != ReceiptStatus.COMPLETED for item in outcomes))
        self.assertEqual(4, len(database["admin_config_mutation_receipts"].documents))
        self.assertEqual(2, database["bonuses"].documents[0]["revision"])

    def test_tester_is_forbidden_before_storage_and_ledger_failure_rolls_back(self) -> None:
        database = _Database()
        service = _service(database)
        with self.assertRaises(AdminBonusesForbidden):
            service.create_bonus(
                principal=_principal(role=AdminConfigRole.TESTER),
                draft=_draft(),
                idempotency_key="forbidden",
                now=NOW,
            )
        self.assertEqual([], database["bonuses"].documents)
        self.assertEqual([], database["admin_config_mutation_receipts"].documents)

        database.fail_ledger = True
        with self.assertRaises(AdminBonusesUnavailable):
            service.create_bonus(
                principal=_principal(),
                draft=_draft(),
                idempotency_key="atomic-failure",
                now=NOW,
            )
        self.assertEqual([], database["bonuses"].documents)

    def test_cross_tenant_create_material_and_repository_scope_fail_closed(self) -> None:
        database = _Database()
        repository = MongoBonusCatalogRepository(
            database,  # type: ignore[arg-type]
            _Client(database),  # type: ignore[arg-type]
            tenant_id=TENANT,
        )
        other_service = AdminBonusesApplicationService(
            repository_factory=lambda tenant_id: repository
        )
        with self.assertRaises(AdminBonusesUnavailable):
            other_service.create_bonus(
                principal=_principal(tenant_id="tenant-b"),
                draft=_draft(),
                idempotency_key="scope-mismatch",
                now=NOW,
            )

    def test_list_is_tenant_scoped_keyset_ordered_and_bounded(self) -> None:
        database = _Database()
        _seed(
            database,
            _record(bonus_id="bonus-c"),
            _record(bonus_id="bonus-a"),
            _record(bonus_id="bonus-b"),
            _record(bonus_id="bonus-a", tenant_id="tenant-b"),
        )
        repository = MongoBonusCatalogRepository(
            database,  # type: ignore[arg-type]
            _Client(database),  # type: ignore[arg-type]
            tenant_id=TENANT,
        )
        first = repository.list_page(after_bonus_id=None, limit=2)
        second = repository.list_page(
            after_bonus_id=first.next_after_bonus_id,
            limit=2,
        )
        self.assertEqual(("bonus-a", "bonus-b"), tuple(i.bonus_id for i in first.items))
        self.assertEqual(("bonus-c",), tuple(i.bonus_id for i in second.items))
        with self.assertRaises(InvalidLookupKey):
            repository.list_page(after_bonus_id=None, limit=0)


class BonusCatalogReaderTests(unittest.TestCase):
    def test_active_reader_fences_tenant_country_and_limit(self) -> None:
        database = _Database()
        _seed(
            database,
            _record(bonus_id="bonus-b"),
            _record(bonus_id="bonus-a", required_roles=()),
            _record(bonus_id="bonus-inactive", active=False),
            _record(bonus_id="bonus-de", country="DE"),
            _record(bonus_id="bonus-other-tenant", tenant_id="tenant-b"),
        )
        reader = MongoBusinessReadRepository(database, tenant_id=TENANT)  # type: ignore[arg-type]
        records = reader.active_bonus_catalog(country="PL", limit=2)
        self.assertEqual(("bonus-a", "bonus-b"), tuple(item.bonus_id for item in records))

    def test_reader_has_no_subject_or_roles_input_that_could_grant_eligibility(self) -> None:
        parameters = inspect.signature(
            MongoBusinessReadRepository.active_bonus_catalog
        ).parameters
        self.assertEqual({"self", "country", "limit"}, set(parameters))

    def test_reader_rejects_invalid_input_and_contradictory_storage(self) -> None:
        database = _Database()
        reader = MongoBusinessReadRepository(database, tenant_id=TENANT)  # type: ignore[arg-type]
        for country, limit in (("pl", 1), ("PL", 0), ("PL", 21)):
            with self.subTest(country=country, limit=limit), self.assertRaises(
                InvalidLookupKey
            ):
                reader.active_bonus_catalog(country=country, limit=limit)

        class _LeakyCollection(_Collection):
            def find(
                self,
                query: dict[str, object],
                **kwargs: object,
            ) -> list[dict[str, object]]:
                del query, kwargs
                return [business_document_payload(_record(country="DE"))]

        database.collections["bonuses"] = _LeakyCollection("bonuses", database)
        leaky = MongoBusinessReadRepository(database, tenant_id=TENANT)  # type: ignore[arg-type]
        with self.assertRaises(RepositoryContractError):
            leaky.active_bonus_catalog(country="PL", limit=1)


class BonusStrictInputTests(unittest.TestCase):
    def test_non_draft_and_cross_tenant_records_are_rejected(self) -> None:
        with self.assertRaises(AdminBonusesRejected):
            _service(_Database()).create_bonus(
                principal=_principal(),
                draft={"bonus_id": "forged"},  # type: ignore[arg-type]
                idempotency_key="invalid",
                now=NOW,
            )
        database = _Database()
        repository = MongoBonusCatalogRepository(
            database,  # type: ignore[arg-type]
            _Client(database),  # type: ignore[arg-type]
            tenant_id=TENANT,
        )
        with self.assertRaises(TenantScopeMismatch):
            repository._record(  # noqa: SLF001
                business_document_payload(_record(tenant_id="tenant-b"))
            )


if __name__ == "__main__":
    unittest.main()
