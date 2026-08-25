from __future__ import annotations

import unittest
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any, Self
from unittest.mock import patch

from fastapi.testclient import TestClient
from intent_platform.api.runtime import create_runtime_app
from intent_platform.api.settings import AppSettings, RuntimeEnvironment
from intent_platform.application.default_action_policies import default_action_scenario
from intent_platform.application.default_read_only_scenario import (
    DEFAULT_MODEL_NAME,
    DEFAULT_PROMPT_REF,
    DEFAULT_UNDERSTANDING_INSTRUCTIONS,
    default_scenario,
    model_profile_ref,
)
from intent_platform.application.openai_responses_gateway import (
    OpenAIResponsesConfiguration,
)
from intent_platform.application.scenario_lifecycle import (
    ScenarioLifecycleApplicationService,
    ScenarioLifecycleConflict,
    ScenarioLifecycleUnavailable,
)
from intent_platform.application.scenario_versions import (
    ACTION_RUNTIME_ASSIGNMENT,
    READ_RUNTIME_ASSIGNMENT,
    ScenarioRuntimeLane,
    ScenarioStoreContractError,
    ScenarioStoreError,
    ScenarioStoreScopeMismatch,
    ScenarioVersionProvenance,
    ScenarioVersionRecord,
    immutable_scenario_definition,
)
from intent_platform.application.simulator import SimulatorUnavailableError
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.enums import IntentId, ReceiptStatus
from intent_platform.domain.scenario_lifecycle import (
    ScenarioAdminPrincipal,
    ScenarioAdminRole,
    ScenarioLifecycleOperation,
)
from intent_platform.domain.scenarios import (
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
)
from intent_platform.storage.migrate_scenario_storage import migrate
from intent_platform.storage.mongo_scenarios import MongoScenarioVersionRepository
from intent_platform.storage.scenario_codec import (
    scenario_lifecycle_from_document,
    scenario_ref_key,
    scenario_version_document,
    scenario_version_from_document,
)
from intent_platform.storage.scenario_seed import seed_default_scenarios
from pydantic import SecretStr

NOW = datetime(2026, 8, 24, 12, 0, tzinfo=UTC)


class _DuplicateKey(Exception):
    code = 11000


def _matches(document: Mapping[str, Any], query: Mapping[str, Any]) -> bool:
    for key, expected in query.items():
        actual = document.get(key)
        if isinstance(expected, Mapping) and set(expected) == {"$gt"}:
            if actual is None or actual <= expected["$gt"]:
                return False
        elif isinstance(expected, Mapping) and set(expected) == {"$exists"}:
            if (key in document) != expected["$exists"]:
                return False
        elif actual != expected:
            return False
    return True


class _Collection:
    def __init__(self) -> None:
        self.documents: list[dict[str, Any]] = []
        self.hide_next_find = False
        self.fail_next_insert = False

    def find_one(
        self,
        query: Mapping[str, Any],
        *,
        session: object | None = None,
    ) -> dict[str, Any] | None:
        del session
        if self.hide_next_find:
            self.hide_next_find = False
            return None
        for document in self.documents:
            if _matches(document, query):
                return deepcopy(document)
        return None

    def find(self, query: Mapping[str, Any], **kwargs: object) -> Iterator[dict[str, Any]]:
        documents = [
            deepcopy(document)
            for document in self.documents
            if _matches(document, query)
        ]
        sort = kwargs.get("sort")
        if isinstance(sort, list):
            for field, direction in reversed(sort):
                documents.sort(key=lambda document: document[field], reverse=direction < 0)
        limit = kwargs.get("limit")
        if isinstance(limit, int):
            documents = documents[:limit]
        return iter(documents)

    def insert_one(
        self,
        document: Mapping[str, Any],
        *,
        session: object | None = None,
    ) -> object:
        del session
        if self.fail_next_insert:
            self.fail_next_insert = False
            raise OSError("simulated insert failure")
        if any(existing.get("_id") == document.get("_id") for existing in self.documents):
            raise _DuplicateKey
        self.documents.append(deepcopy(dict(document)))
        return object()

    def find_one_and_update(
        self,
        query: Mapping[str, Any],
        update: Mapping[str, Any],
        *,
        return_document: bool = False,
        session: object | None = None,
    ) -> dict[str, Any] | None:
        del return_document, session
        for index, document in enumerate(self.documents):
            if not _matches(document, query):
                continue
            changed = deepcopy(document)
            for key, value in update.get("$set", {}).items():
                changed[key] = deepcopy(value)
            for key, value in update.get("$inc", {}).items():
                changed[key] += value
            self.documents[index] = changed
            return deepcopy(changed)
        return None

    def update_one(
        self,
        query: Mapping[str, Any],
        update: Mapping[str, Any],
    ) -> object:
        for index, document in enumerate(self.documents):
            if not _matches(document, query):
                continue
            changed = deepcopy(document)
            for key, value in update.get("$set", {}).items():
                changed[key] = deepcopy(value)
            for key in update.get("$unset", {}):
                changed.pop(key, None)
            self.documents[index] = changed
            return type("UpdateResult", (), {"matched_count": 1})()
        return type("UpdateResult", (), {"matched_count": 0})()

    def delete_one(
        self,
        query: Mapping[str, Any],
        *,
        session: object | None = None,
    ) -> object:
        del session
        for index, document in enumerate(self.documents):
            if _matches(document, query):
                del self.documents[index]
                return type("DeleteResult", (), {"deleted_count": 1})()
        return type("DeleteResult", (), {"deleted_count": 0})()


class _Database:
    def __init__(self) -> None:
        self.collections: dict[str, _Collection] = {}

    def __getitem__(self, name: str) -> _Collection:
        return self.collections.setdefault(name, _Collection())


class _BrokenDatabase:
    class _BrokenCollection:
        def find_one(self, *args: object, **kwargs: object) -> None:
            raise OSError("provider details must not escape")

    def __getitem__(self, name: str) -> _BrokenCollection:
        del name
        return self._BrokenCollection()


class _Transaction(AbstractContextManager[object]):
    def __init__(self, database: _Database | None) -> None:
        self._database = database
        self._snapshots: dict[str, list[dict[str, Any]]] = {}

    def __enter__(self) -> object:
        if self._database is not None:
            self._snapshots = {
                name: deepcopy(collection.documents)
                for name, collection in self._database.collections.items()
            }
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> None:
        if exc_type is not None and self._database is not None:
            for name in tuple(self._database.collections):
                if name not in self._snapshots:
                    del self._database.collections[name]
            for name, documents in self._snapshots.items():
                self._database[name].documents = deepcopy(documents)
        return None


class _Session(AbstractContextManager["_Session"]):
    def __init__(self, database: _Database | None) -> None:
        self._database = database

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> None:
        return None

    def start_transaction(self) -> _Transaction:
        return _Transaction(self._database)


class _Client:
    def __init__(self, database: _Database | None = None) -> None:
        self._database = database

    def start_session(self) -> _Session:
        return _Session(self._database)


class _RuntimeClient(_Client):
    def __init__(self) -> None:
        self.database = _Database()
        super().__init__(self.database)
        self.closed = False

    def __getitem__(self, name: str) -> _Database:
        del name
        return self.database

    def close(self) -> None:
        self.closed = True


def _draft(tenant_id: str, definition_id: str, version: str) -> ScenarioDefinition:
    source = default_scenario(tenant_id)
    scenario_ref = VersionedRef(
        kind="scenario",
        definition_id=definition_id,
        version=version,
        fingerprint=fingerprint_text(f"scenario:{definition_id}:{version}"),
    )
    payload = source.model_dump(mode="python")
    payload.update(
        {
            "scenario_ref": scenario_ref,
            "dependency_lock": source.dependency_lock.model_copy(
                update={"scenario": scenario_ref}
            ),
            "lifecycle_status": ScenarioLifecycleStatus.INACTIVE,
            "publication_status": ScenarioPublicationStatus.DRAFT,
        }
    )
    return ScenarioDefinition.model_validate(payload)


def _principal(tenant_id: str, role: ScenarioAdminRole) -> ScenarioAdminPrincipal:
    return ScenarioAdminPrincipal(
        tenant_id=tenant_id,
        actor_id=f"actor-{role.value}",
        role=role,
        authenticator_ref=VersionedRef(
            kind="authenticator",
            definition_id="admin-test",
            version="1.0.0",
            fingerprint=fingerprint_text("authenticator:admin-test:1.0.0"),
        ),
        authenticated_at=NOW,
    )


class ScenarioStorageCodecTests(unittest.TestCase):
    def test_version_projection_round_trips_and_rejects_shape_drift(self) -> None:
        definition = _draft("tenant-a", "support", "1.0.0")
        record = ScenarioVersionRecord(
            tenant_id="tenant-a",
            lane=ScenarioRuntimeLane.READ,
            provenance=ScenarioVersionProvenance.AUTHORITY_FREE,
            definition=definition,
            definition_fingerprint=definition.canonical_fingerprint(),
            lifecycle_status=ScenarioLifecycleStatus.INACTIVE,
            publication_status=ScenarioPublicationStatus.DRAFT,
            state_revision=1,
            created_at=NOW,
            updated_at=NOW,
        )
        document = scenario_version_document(record)

        self.assertEqual(record, scenario_version_from_document(document))
        definition_document = document["definition"]
        assert isinstance(definition_document, dict)
        self.assertEqual("inactive", definition_document["lifecycle_status"])
        changed = dict(document)
        changed["unexpected"] = True
        with self.assertRaises(ScenarioStoreContractError):
            scenario_version_from_document(changed)
        wrong_identity = deepcopy(document)
        identity = wrong_identity["_id"]
        assert isinstance(identity, dict)
        identity.pop("lane")
        with self.assertRaisesRegex(ScenarioStoreContractError, "identity"):
            scenario_version_from_document(wrong_identity)

    def test_immutable_content_normalization_never_changes_the_ref_or_lock(self) -> None:
        active = default_scenario("tenant-a")
        immutable = immutable_scenario_definition(active)

        self.assertEqual(active.scenario_ref, immutable.scenario_ref)
        self.assertEqual(active.dependency_lock, immutable.dependency_lock)
        self.assertEqual(ScenarioLifecycleStatus.INACTIVE, immutable.lifecycle_status)
        self.assertEqual(ScenarioPublicationStatus.DRAFT, immutable.publication_status)

    def test_provider_failure_is_a_typed_safe_storage_error(self) -> None:
        definition = _draft("tenant-a", "support", "1.0.0")
        repository = MongoScenarioVersionRepository(
            _BrokenDatabase(),
            _Client(),
            tenant_id="tenant-a",
            assignment_key=READ_RUNTIME_ASSIGNMENT,
        )

        with self.assertRaisesRegex(ScenarioStoreError, "unavailable"):
            repository.get_version(definition.scenario_ref)


class MongoScenarioLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.database = _Database()
        self.client = _Client()
        self.stores: dict[str, MongoScenarioVersionRepository] = {}

        def factory(tenant_id: str) -> MongoScenarioVersionRepository:
            return self._store(tenant_id)

        self.service = ScenarioLifecycleApplicationService(store_factory=factory)
        self.tester = _principal("tenant-a", ScenarioAdminRole.TESTER)
        self.owner = _principal("tenant-a", ScenarioAdminRole.OWNER)

    def _store(self, tenant_id: str) -> MongoScenarioVersionRepository:
        return self.stores.setdefault(
            tenant_id,
            MongoScenarioVersionRepository(
                self.database,
                self.client,
                tenant_id=tenant_id,
                assignment_key=READ_RUNTIME_ASSIGNMENT,
            ),
        )

    def _create_publish_activate(
        self,
        definition: ScenarioDefinition,
        *,
        suffix: str,
        rollback: bool = False,
    ) -> None:
        created = self.service.create_draft(
            principal=self.tester,
            definition=definition,
            idempotency_key=f"create-{suffix}",
            now=NOW,
        )
        self.assertEqual(ReceiptStatus.COMPLETED, created.status)
        published = self.service.publish(
            principal=self.owner,
            scenario_ref=definition.scenario_ref,
            expected_revision=1,
            idempotency_key=f"publish-{suffix}",
            now=NOW,
        )
        self.assertEqual(ReceiptStatus.COMPLETED, published.status)
        transition = self.service.rollback if rollback else self.service.activate
        activated = transition(
            principal=self.owner,
            scenario_ref=definition.scenario_ref,
            expected_revision=2,
            idempotency_key=f"activate-{suffix}",
            now=NOW,
        )
        self.assertEqual(ReceiptStatus.COMPLETED, activated.status)

    def test_create_publish_activate_resolves_after_repository_restart(self) -> None:
        definition = _draft("tenant-a", "support", "1.0.0")
        self._create_publish_activate(definition, suffix="v1")

        restarted = MongoScenarioVersionRepository(
            self.database,
            self.client,
            tenant_id="tenant-a",
            assignment_key=READ_RUNTIME_ASSIGNMENT,
        )
        resolved = restarted.get_pinned(
            tenant_id="tenant-a",
            scenario_ref=definition.scenario_ref,
        )

        self.assertIsNotNone(resolved)
        assert resolved is not None
        self.assertEqual(ScenarioLifecycleStatus.ACTIVE, resolved.lifecycle_status)
        self.assertEqual(ScenarioPublicationStatus.PUBLISHED, resolved.publication_status)
        self.assertEqual(definition.read_bindings, resolved.read_bindings)

    def test_exact_idempotent_replay_returns_one_receipt_and_one_ledger_row(self) -> None:
        definition = _draft("tenant-a", "support", "1.0.0")
        first = self.service.create_draft(
            principal=self.tester,
            definition=definition,
            idempotency_key="create-v1",
            now=NOW,
        )
        second = self.service.create_draft(
            principal=self.tester.model_copy(
                update={"authenticated_at": NOW + timedelta(milliseconds=500)}
            ),
            definition=definition,
            idempotency_key="create-v1",
            now=NOW + timedelta(seconds=1),
        )

        self.assertEqual(first, second)
        self.assertEqual(1, len(self.database["scenario_versions"].documents))
        self.assertEqual(1, len(self.database["scenario_lifecycle_receipts"].documents))
        ledger = self.database["scenario_lifecycle_receipts"].documents[0]
        execution = ledger["execution"]
        assert isinstance(execution, dict)
        proposal = execution["proposal"]
        assert isinstance(proposal, dict)
        self.assertEqual(NOW.isoformat().replace("+00:00", "Z"), proposal["requested_at"])
        wrong_identity = deepcopy(ledger)
        identity = wrong_identity["_id"]
        assert isinstance(identity, dict)
        identity.pop("lane")
        with self.assertRaisesRegex(ScenarioStoreContractError, "identity"):
            scenario_lifecycle_from_document(wrong_identity)

        jumped_revision = deepcopy(ledger)
        jumped_receipt = jumped_revision["receipt"]
        assert isinstance(jumped_receipt, dict)
        jumped_receipt["after_revision"] = 3
        with self.assertRaisesRegex(ScenarioStoreContractError, "invalid"):
            scenario_lifecycle_from_document(jumped_revision)

        forged_non_completed = deepcopy(ledger)
        forged_receipt = forged_non_completed["receipt"]
        assert isinstance(forged_receipt, dict)
        forged_receipt["status"] = ReceiptStatus.CANCELLED.value
        forged_receipt["after_revision"] = forged_receipt["before_revision"]
        with self.assertRaisesRegex(ScenarioStoreContractError, "invalid"):
            scenario_lifecycle_from_document(forged_non_completed)

    def test_exact_deadline_is_allowed_before_storage_time_is_normalized(self) -> None:
        definition = _draft("tenant-a", "deadline-exact", "1.0.0")
        requested_at = NOW + timedelta(microseconds=123)
        execution = self.service._execution(  # noqa: SLF001 - exact adapter clock test
            principal=self.tester,
            operation=ScenarioLifecycleOperation.CREATE_DRAFT,
            scenario_ref=definition.scenario_ref,
            expected_revision=None,
            idempotency_key="deadline-exact",
            now=requested_at,
            definition=definition,
        )

        receipt = self._store("tenant-a").execute_lifecycle(
            execution,
            definition=definition,
            completed_at=execution.command.deadline_at,
        )

        self.assertEqual(ReceiptStatus.COMPLETED, receipt.status)
        self.assertEqual(
            execution.command.deadline_at + timedelta(microseconds=877),
            receipt.completed_at,
        )

    def test_preproposal_time_is_rejected_and_deadline_plus_one_is_cancelled_replay(self) -> None:
        definition = _draft("tenant-a", "deadline-cancelled", "1.0.0")
        requested_at = NOW + timedelta(microseconds=123)
        execution = self.service._execution(  # noqa: SLF001 - exact adapter clock test
            principal=self.tester,
            operation=ScenarioLifecycleOperation.CREATE_DRAFT,
            scenario_ref=definition.scenario_ref,
            expected_revision=None,
            idempotency_key="deadline-cancelled",
            now=requested_at,
            definition=definition,
        )
        store = self._store("tenant-a")

        with self.assertRaisesRegex(ScenarioStoreContractError, "predate"):
            store.execute_lifecycle(
                execution,
                definition=definition,
                completed_at=requested_at - timedelta(microseconds=1),
            )
        self.assertEqual([], self.database["scenario_versions"].documents)
        self.assertEqual([], self.database["scenario_lifecycle_receipts"].documents)

        cancelled = store.execute_lifecycle(
            execution,
            definition=definition,
            completed_at=execution.command.deadline_at + timedelta(microseconds=1),
        )
        replay = store.execute_lifecycle(
            execution,
            definition=definition,
            completed_at=execution.command.deadline_at + timedelta(seconds=5),
        )

        self.assertEqual(ReceiptStatus.CANCELLED, cancelled.status)
        self.assertEqual(cancelled.before_revision, cancelled.after_revision)
        self.assertIsNone(cancelled.result_fingerprint)
        self.assertEqual(cancelled, replay)
        self.assertIsNone(store.get_version(definition.scenario_ref))
        self.assertEqual(1, len(self.database["scenario_lifecycle_receipts"].documents))

    def test_idempotency_identity_binds_actor_role_and_authenticator(self) -> None:
        definition = _draft("tenant-a", "support", "1.0.0")
        self.service.create_draft(
            principal=self.tester,
            definition=definition,
            idempotency_key="authority-key",
            now=NOW,
        )
        changed_principals = (
            self.tester.model_copy(update={"actor_id": "another-tester"}),
            self.tester.model_copy(update={"role": ScenarioAdminRole.OWNER}),
            self.tester.model_copy(
                update={
                    "authenticator_ref": VersionedRef(
                        kind="authenticator",
                        definition_id="another-admin",
                        version="1.0.0",
                        fingerprint=fingerprint_text(
                            "authenticator:another-admin:1.0.0"
                        ),
                    )
                }
            ),
        )

        for changed in changed_principals:
            with self.subTest(changed=changed), self.assertRaises(
                ScenarioLifecycleConflict
            ):
                self.service.create_draft(
                    principal=changed,
                    definition=definition,
                    idempotency_key="authority-key",
                    now=NOW + timedelta(seconds=1),
                )

    def test_idempotency_identity_binds_operation_ref_revision_and_definition(self) -> None:
        definition = _draft("tenant-a", "support", "1.0.0")
        self.service.create_draft(
            principal=self.tester,
            definition=definition,
            idempotency_key="material-create",
            now=NOW,
        )
        changed_definition = definition.model_copy(
            update={"supported_intents": (IntentId.PROMOTIONS,)}
        )

        with self.assertRaises(ScenarioLifecycleConflict):
            self.service.create_draft(
                principal=self.tester,
                definition=changed_definition,
                idempotency_key="material-create",
                now=NOW + timedelta(seconds=1),
            )
        with self.assertRaises(ScenarioLifecycleConflict):
            self.service.create_draft(
                principal=self.tester,
                definition=_draft("tenant-a", "support", "2.0.0"),
                idempotency_key="material-create",
                now=NOW + timedelta(seconds=1),
            )

        self.service.publish(
            principal=self.owner,
            scenario_ref=definition.scenario_ref,
            expected_revision=1,
            idempotency_key="material-transition",
            now=NOW + timedelta(seconds=2),
        )
        with self.assertRaises(ScenarioLifecycleConflict):
            self.service.publish(
                principal=self.owner,
                scenario_ref=definition.scenario_ref,
                expected_revision=2,
                idempotency_key="material-transition",
                now=NOW + timedelta(seconds=3),
            )
        with self.assertRaises(ScenarioLifecycleConflict):
            self.service.activate(
                principal=self.owner,
                scenario_ref=definition.scenario_ref,
                expected_revision=2,
                idempotency_key="material-transition",
                now=NOW + timedelta(seconds=3),
            )

    def test_concurrent_duplicate_winner_is_absorbed_as_exact_replay(self) -> None:
        definition = _draft("tenant-a", "support", "1.0.0")
        first = self.service.create_draft(
            principal=self.tester,
            definition=definition,
            idempotency_key="race-key",
            now=NOW,
        )
        # Model a transaction snapshot that started before the winner's ledger
        # was visible; the duplicate insert then proves the winner committed.
        self.database["scenario_lifecycle_receipts"].hide_next_find = True

        second = self.service.create_draft(
            principal=self.tester,
            definition=definition,
            idempotency_key="race-key",
            now=NOW + timedelta(seconds=1),
        )

        self.assertEqual(first, second)
        self.assertEqual(1, len(self.database["scenario_versions"].documents))
        self.assertEqual(1, len(self.database["scenario_lifecycle_receipts"].documents))

    def test_idempotency_key_cannot_name_different_execution_material(self) -> None:
        first = _draft("tenant-a", "support", "1.0.0")
        second = _draft("tenant-a", "support", "2.0.0")
        self.service.create_draft(
            principal=self.tester,
            definition=first,
            idempotency_key="same-key",
            now=NOW,
        )

        with self.assertRaises(ScenarioLifecycleConflict):
            self.service.create_draft(
                principal=self.tester,
                definition=second,
                idempotency_key="same-key",
                now=NOW,
            )

    def test_equal_time_order_rejects_wrong_direction_and_allows_true_rollback(self) -> None:
        older = _draft("tenant-a", "support", "1.0.0")
        newer = _draft("tenant-a", "support", "2.0.0")
        for suffix, definition in (("older", older), ("newer", newer)):
            self.service.create_draft(
                principal=self.tester,
                definition=definition,
                idempotency_key=f"create-{suffix}",
                now=NOW,
            )
            self.service.publish(
                principal=self.owner,
                scenario_ref=definition.scenario_ref,
                expected_revision=1,
                idempotency_key=f"publish-{suffix}",
                now=NOW,
            )

        first_active = self.service.activate(
            principal=self.owner,
            scenario_ref=older.scenario_ref,
            expected_revision=2,
            idempotency_key="activate-older-first",
            now=NOW,
        )
        wrong_rollback = self.service.rollback(
            principal=self.owner,
            scenario_ref=newer.scenario_ref,
            expected_revision=2,
            idempotency_key="rollback-newer",
            now=NOW,
        )
        upgraded = self.service.activate(
            principal=self.owner,
            scenario_ref=newer.scenario_ref,
            expected_revision=2,
            idempotency_key="activate-newer",
            now=NOW,
        )
        wrong_activation = self.service.activate(
            principal=self.owner,
            scenario_ref=older.scenario_ref,
            expected_revision=4,
            idempotency_key="activate-older",
            now=NOW,
        )
        rolled_back = self.service.rollback(
            principal=self.owner,
            scenario_ref=older.scenario_ref,
            expected_revision=4,
            idempotency_key="rollback-older",
            now=NOW,
        )

        self.assertEqual(ReceiptStatus.COMPLETED, first_active.status)
        self.assertEqual(ReceiptStatus.FAILED, wrong_rollback.status)
        self.assertEqual("scenario_rollback_direction_invalid", wrong_rollback.result_code)
        self.assertEqual(ReceiptStatus.COMPLETED, upgraded.status)
        self.assertEqual(ReceiptStatus.FAILED, wrong_activation.status)
        self.assertEqual(
            "scenario_activation_direction_invalid",
            wrong_activation.result_code,
        )
        self.assertEqual(ReceiptStatus.COMPLETED, rolled_back.status)

        store = self._store("tenant-a")
        self.assertIsNotNone(
            store.get_pinned(tenant_id="tenant-a", scenario_ref=older.scenario_ref)
        )
        self.assertIsNone(
            store.get_pinned(tenant_id="tenant-a", scenario_ref=newer.scenario_ref)
        )
        older_record = store.get_version(older.scenario_ref)
        newer_record = store.get_version(newer.scenario_ref)
        assert older_record is not None and newer_record is not None
        self.assertEqual(ScenarioLifecycleStatus.ACTIVE, older_record.lifecycle_status)
        self.assertEqual(5, older_record.state_revision)
        self.assertEqual(ScenarioLifecycleStatus.INACTIVE, newer_record.lifecycle_status)
        self.assertEqual(4, newer_record.state_revision)

    def test_active_revoke_is_refused_then_old_inactive_version_can_be_revoked(self) -> None:
        first = _draft("tenant-a", "support", "1.0.0")
        second = _draft("tenant-a", "support", "2.0.0")
        self._create_publish_activate(first, suffix="v1")
        refused = self.service.revoke(
            principal=self.owner,
            scenario_ref=first.scenario_ref,
            expected_revision=3,
            idempotency_key="revoke-active",
            now=NOW,
        )
        self.assertEqual(ReceiptStatus.FAILED, refused.status)
        self.assertEqual(refused.before_revision, refused.after_revision)

        self._create_publish_activate(second, suffix="v2")
        revoked = self.service.revoke(
            principal=self.owner,
            scenario_ref=first.scenario_ref,
            expected_revision=4,
            idempotency_key="revoke-old",
            now=NOW,
        )
        self.assertEqual(ReceiptStatus.COMPLETED, revoked.status)
        record = self._store("tenant-a").get_version(first.scenario_ref)
        assert record is not None
        self.assertEqual(ScenarioLifecycleStatus.REVOKED, record.lifecycle_status)

    def test_draft_inactive_revoked_missing_and_cross_tenant_all_fail_closed(self) -> None:
        definition = _draft("tenant-a", "support", "1.0.0")
        self.service.create_draft(
            principal=self.tester,
            definition=definition,
            idempotency_key="create-v1",
            now=NOW,
        )
        store = self._store("tenant-a")

        self.assertIsNone(
            store.get_pinned(tenant_id="tenant-a", scenario_ref=definition.scenario_ref)
        )
        with self.assertRaises(ScenarioStoreScopeMismatch):
            store.get_pinned(
                tenant_id="tenant-b",
                scenario_ref=definition.scenario_ref,
            )
        self.assertIsNone(
            self._store("tenant-b").get_pinned(
                tenant_id="tenant-b",
                scenario_ref=definition.scenario_ref,
            )
        )

    def test_runtime_lanes_reject_incompatible_definition_authority(self) -> None:
        read_definition = _draft("tenant-a", "support", "1.0.0")
        action_definition = immutable_scenario_definition(
            default_action_scenario("tenant-a")
        )
        with self.assertRaises(ScenarioLifecycleUnavailable):
            self.service.create_draft(
                principal=self.tester,
                definition=action_definition,
                idempotency_key="action-in-read",
                now=NOW,
            )

        action_store = MongoScenarioVersionRepository(
            self.database,
            self.client,
            tenant_id="tenant-a",
            assignment_key=ACTION_RUNTIME_ASSIGNMENT,
        )
        action_service = ScenarioLifecycleApplicationService(
            store_factory=lambda tenant_id: action_store
        )
        with self.assertRaises(ScenarioLifecycleUnavailable):
            action_service.create_draft(
                principal=self.tester,
                definition=read_definition,
                idempotency_key="read-in-action",
                now=NOW,
            )

    def test_version_list_is_tenant_scoped_bounded_and_stably_cursor_ordered(self) -> None:
        definitions = tuple(
            _draft("tenant-a", "support", version)
            for version in ("1.0.0", "2.0.0", "3.0.0")
        )
        for index, definition in enumerate(definitions, start=1):
            self.service.create_draft(
                principal=self.tester,
                definition=definition,
                idempotency_key=f"create-{index}",
                now=NOW,
            )
        first = self._store("tenant-a").list_versions(
            after_scenario_ref=None,
            limit=2,
        )
        second = self._store("tenant-a").list_versions(
            after_scenario_ref=first.next_after_scenario_ref,
            limit=2,
        )

        self.assertEqual(2, len(first.items))
        self.assertEqual(1, len(second.items))
        self.assertIsNone(second.next_after_scenario_ref)
        self.assertEqual(
            {definition.scenario_ref for definition in definitions},
            {item.scenario_ref for item in (*first.items, *second.items)},
        )


class RuntimeScenarioCompositionTests(unittest.TestCase):
    def test_simulator_shares_live_action_lane_and_fails_closed(self) -> None:
        runtime_client = _RuntimeClient()
        settings = AppSettings.model_validate(
            {
                "env": RuntimeEnvironment.TEST,
                "tenants": ("tenant-a", "tenant-b"),
                "local_ingress_token": SecretStr("test-token"),
                "openai_api_key": SecretStr("test-openai-key"),
            }
        )
        with patch(
            "intent_platform.api.runtime.create_openai_responses_gateway",
            return_value=object(),
        ):
            application = create_runtime_app(
                settings=settings,
                mongo_client_factory=lambda uri, **kwargs: runtime_client,
            )

        with TestClient(application):
            lifecycle = application.state.admin_scenario_lifecycle_service
            definition = _draft("tenant-a", "composed-read", "1.0.0")
            tester = _principal("tenant-a", ScenarioAdminRole.TESTER)
            owner = _principal("tenant-a", ScenarioAdminRole.OWNER)
            created = lifecycle.create_draft(
                principal=tester,
                definition=definition,
                idempotency_key="composition-create",
                now=NOW,
            )
            published = lifecycle.publish(
                principal=owner,
                scenario_ref=definition.scenario_ref,
                expected_revision=created.after_revision,
                idempotency_key="composition-publish",
                now=NOW,
            )
            lifecycle.activate(
                principal=owner,
                scenario_ref=definition.scenario_ref,
                expected_revision=published.after_revision,
                idempotency_key="composition-activate",
                now=NOW,
            )

            action_store = MongoScenarioVersionRepository(
                runtime_client.database,
                runtime_client,
                tenant_id="tenant-a",
                assignment_key=ACTION_RUNTIME_ASSIGNMENT,
            )
            action_service = ScenarioLifecycleApplicationService(
                store_factory=lambda tenant_id: action_store
            )
            action_definition = immutable_scenario_definition(
                default_action_scenario("tenant-a")
            )
            action_created = action_service.create_draft(
                principal=tester,
                definition=action_definition,
                idempotency_key="composition-action-create",
                now=NOW,
            )
            action_published = action_service.publish(
                principal=owner,
                scenario_ref=action_definition.scenario_ref,
                expected_revision=action_created.after_revision,
                idempotency_key="composition-action-publish",
                now=NOW,
            )
            action_service.activate(
                principal=owner,
                scenario_ref=action_definition.scenario_ref,
                expected_revision=action_published.after_revision,
                idempotency_key="composition-action-activate",
                now=NOW,
            )

            simulator = application.state.simulator_service
            launcher = simulator._launcher  # noqa: SLF001 - composition contract test
            lock_factory = launcher._dependency_lock_factory  # noqa: SLF001
            lock = lock_factory(tenant_id="tenant-a")
            self.assertEqual(action_definition.scenario_ref, lock.scenario)
            with self.assertRaises(SimulatorUnavailableError):
                lock_factory(tenant_id="tenant-b")

            runtime = launcher._runtimes.create(  # noqa: SLF001
                tenant_id="tenant-a",
                language="pl-PL",
            )
            resolver_repository = runtime._resolver._repository  # noqa: SLF001
            self.assertIsNotNone(
                resolver_repository.get_pinned(
                    tenant_id="tenant-a",
                    scenario_ref=action_definition.scenario_ref,
                )
            )
            read_page = lifecycle.list_versions(
                principal=tester,
                after_scenario_ref=None,
                limit=10,
            )
            self.assertEqual(
                (definition.scenario_ref,),
                tuple(item.scenario_ref for item in read_page.items),
            )
            self.assertIsNone(resolver_repository.get_version(definition.scenario_ref))

            assignment = next(
                item
                for item in runtime_client.database["scenario_assignments"].documents
                if item["assignment_key"] == ACTION_RUNTIME_ASSIGNMENT
            )
            assignment["scenario_state_revision"] += 1
            with self.assertRaises(SimulatorUnavailableError):
                lock_factory(tenant_id="tenant-a")

        self.assertTrue(runtime_client.closed)


class ScenarioSeedTests(unittest.TestCase):
    def test_upgrade_seed_activates_gateway_compatible_defaults_in_both_lanes(
        self,
    ) -> None:
        database = _Database()
        client = _Client(database)
        seed_default_scenarios(
            database,
            client,
            tenant_ids=("tenant-a",),
            model_name="pre-context-model",
            clock=lambda: NOW,
        )
        old_refs = {
            assignment_key: MongoScenarioVersionRepository(
                database,
                client,
                tenant_id="tenant-a",
                assignment_key=assignment_key,
            ).get_active_definition().scenario_ref
            for assignment_key in (READ_RUNTIME_ASSIGNMENT, ACTION_RUNTIME_ASSIGNMENT)
        }

        seed_default_scenarios(
            database,
            client,
            tenant_ids=("tenant-a",),
            model_name=DEFAULT_MODEL_NAME,
            clock=lambda: NOW + timedelta(seconds=1),
        )

        expected_model_ref = model_profile_ref(DEFAULT_MODEL_NAME)
        gateway_configuration = OpenAIResponsesConfiguration(
            model_profile_ref=expected_model_ref,
            prompt_ref=DEFAULT_PROMPT_REF,
            model=DEFAULT_MODEL_NAME,
            instructions=DEFAULT_UNDERSTANDING_INSTRUCTIONS,
        )
        for assignment_key in (READ_RUNTIME_ASSIGNMENT, ACTION_RUNTIME_ASSIGNMENT):
            active = MongoScenarioVersionRepository(
                database,
                client,
                tenant_id="tenant-a",
                assignment_key=assignment_key,
            ).get_active_definition()
            self.assertIsNotNone(active)
            assert active is not None
            self.assertNotEqual(old_refs[assignment_key], active.scenario_ref)
            self.assertEqual(
                gateway_configuration.prompt_ref,
                active.dependency_lock.prompt_bundle,
            )
            self.assertEqual(
                gateway_configuration.model_profile_ref,
                active.dependency_lock.model_profile,
            )

    def test_code_owned_read_and_action_lanes_are_durable_and_idempotent(self) -> None:
        database = _Database()
        client = _Client(database)

        first = seed_default_scenarios(
            database,
            client,
            tenant_ids=("tenant-a",),
            model_name="gpt-5.6-luna",
        )
        second = seed_default_scenarios(
            database,
            client,
            tenant_ids=("tenant-a",),
            model_name="gpt-5.6-luna",
        )

        self.assertEqual(first, second)
        self.assertEqual((1, 2, 6), (first.tenants, first.versions, first.receipts))
        self.assertEqual(2, len(database["scenario_versions"].documents))
        self.assertEqual(2, len(database["scenario_assignments"].documents))
        self.assertEqual(6, len(database["scenario_lifecycle_receipts"].documents))
        records_by_lane: dict[ScenarioRuntimeLane, ScenarioVersionRecord] = {}
        for assignment_key in (READ_RUNTIME_ASSIGNMENT, ACTION_RUNTIME_ASSIGNMENT):
            repository = MongoScenarioVersionRepository(
                database,
                client,
                tenant_id="tenant-a",
                assignment_key=assignment_key,
            )
            active = repository.get_active_definition()
            self.assertIsNotNone(active)
            page = repository.list_versions(after_scenario_ref=None, limit=10)
            self.assertEqual(repository.lane, page.lane)
            self.assertEqual(1, len(page.items))
            records_by_lane[repository.lane] = page.items[0]

        read_record = records_by_lane[ScenarioRuntimeLane.READ]
        action_record = records_by_lane[ScenarioRuntimeLane.ACTION]
        self.assertEqual(
            ScenarioVersionProvenance.AUTHORITY_FREE,
            read_record.provenance,
        )
        self.assertEqual(
            ScenarioVersionProvenance.CODE_OWNED,
            action_record.provenance,
        )
        read_repository = MongoScenarioVersionRepository(
            database,
            client,
            tenant_id="tenant-a",
            assignment_key=READ_RUNTIME_ASSIGNMENT,
        )
        action_repository = MongoScenarioVersionRepository(
            database,
            client,
            tenant_id="tenant-a",
            assignment_key=ACTION_RUNTIME_ASSIGNMENT,
        )
        self.assertIsNone(read_repository.get_version(action_record.scenario_ref))
        self.assertIsNone(action_repository.get_version(read_record.scenario_ref))

    def test_same_ref_later_clock_replays_exact_original_seed_documents(self) -> None:
        database = _Database()
        client = _Client(database)
        first_at = NOW + timedelta(hours=1)
        first = seed_default_scenarios(
            database,
            client,
            tenant_ids=("tenant-a",),
            model_name="gpt-5.6-luna",
            clock=lambda: first_at,
        )
        original = {
            name: deepcopy(database[name].documents)
            for name in (
                "scenario_versions",
                "scenario_assignments",
                "scenario_lifecycle_receipts",
            )
        }

        second = seed_default_scenarios(
            database,
            client,
            tenant_ids=("tenant-a",),
            model_name="gpt-5.6-luna",
            clock=lambda: first_at + timedelta(days=30),
        )

        self.assertEqual(first, second)
        for name, documents in original.items():
            self.assertEqual(documents, database[name].documents)

    def test_new_deployments_are_monotonic_for_both_lanes_even_with_older_clock(self) -> None:
        database = _Database()
        client = _Client(database)
        initial_at = NOW + timedelta(hours=2)
        deployments = (
            ("z-model", initial_at),
            ("a-model", initial_at),
            ("gpt-5.6-luna", initial_at - timedelta(days=1)),
        )
        records_by_deployment: list[
            dict[str, ScenarioVersionRecord]
        ] = []

        for index, (model_name, observed_at) in enumerate(deployments):
            seed_default_scenarios(
                database,
                client,
                tenant_ids=("tenant-a",),
                model_name=model_name,
                clock=lambda observed_at=observed_at: observed_at,
            )
            expected_by_lane = {
                READ_RUNTIME_ASSIGNMENT: default_scenario(
                    "tenant-a",
                    model_name=model_name,
                ).scenario_ref,
                ACTION_RUNTIME_ASSIGNMENT: default_action_scenario(
                    "tenant-a",
                    model_name=model_name,
                ).scenario_ref,
            }
            current: dict[str, ScenarioVersionRecord] = {}
            for assignment_key, expected_ref in expected_by_lane.items():
                repository = MongoScenarioVersionRepository(
                    database,
                    client,
                    tenant_id="tenant-a",
                    assignment_key=assignment_key,
                )
                assignment = repository.get_active_assignment()
                self.assertIsNotNone(assignment)
                assert assignment is not None and assignment.scenario_ref is not None
                self.assertEqual(expected_ref, assignment.scenario_ref)
                record = repository.get_version(expected_ref)
                self.assertIsNotNone(record)
                assert record is not None
                self.assertEqual(
                    initial_at + timedelta(milliseconds=index),
                    record.created_at,
                )
                current[assignment_key] = record
            records_by_deployment.append(current)

        for assignment_key in (READ_RUNTIME_ASSIGNMENT, ACTION_RUNTIME_ASSIGNMENT):
            equal_clock = records_by_deployment[1][assignment_key]
            older_clock = records_by_deployment[2][assignment_key]
            self.assertGreater(older_clock.created_at, equal_clock.created_at)
            # Scenario fingerprints are content hashes and intentionally have no
            # lexical deployment ordering.  Monotonicity comes from created_at;
            # the refs only need to distinguish the immutable deployments.
            self.assertNotEqual(
                scenario_ref_key(older_clock.scenario_ref),
                scenario_ref_key(equal_clock.scenario_ref),
            )

    def test_legacy_seed_records_migrate_to_lane_schema_and_stable_chain(self) -> None:
        database = _Database()
        client = _Client(database)
        seed_default_scenarios(database, client, tenant_ids=("tenant-a",))

        for document in database["scenario_versions"].documents:
            document.pop("schema_version")
            document.pop("lane")
            document.pop("provenance")
            identity = document["_id"]
            assert isinstance(identity, dict)
            identity.pop("lane")
        for document in database["scenario_assignments"].documents:
            document.pop("schema_version")
        for document in database["scenario_lifecycle_receipts"].documents:
            document.pop("schema_version")
            document.pop("lane")
            document.pop("stable_execution_fingerprint")
            identity = document["_id"]
            assert isinstance(identity, dict)
            identity.pop("lane")
            execution = document["execution"]
            assert isinstance(execution, dict)
            execution.pop("schema_version")
            proposal = execution["proposal"]
            authorization = execution["authorization"]
            command = execution["command"]
            receipt = document["receipt"]
            assert isinstance(proposal, dict)
            assert isinstance(authorization, dict)
            assert isinstance(command, dict)
            assert isinstance(receipt, dict)
            proposal.pop("schema_version")
            proposal.pop("authenticator_ref")
            proposal.pop("authenticated_at")
            authorization.pop("schema_version")
            authorization.pop("authenticator_ref")
            command.pop("schema_version")
            receipt.pop("schema_version")

        first = migrate(database, client)
        second = migrate(database, client)

        self.assertEqual(
            (10, 0, 0),
            (first.migrated, first.already_current, first.remediation_required),
        )
        self.assertEqual(
            (0, 10, 0),
            (second.migrated, second.already_current, second.remediation_required),
        )
        for assignment_key in (READ_RUNTIME_ASSIGNMENT, ACTION_RUNTIME_ASSIGNMENT):
            repository = MongoScenarioVersionRepository(
                database,
                client,
                tenant_id="tenant-a",
                assignment_key=assignment_key,
            )
            self.assertIsNotNone(repository.get_active_definition())
        for document in database["scenario_versions"].documents:
            identity = document["_id"]
            assert isinstance(identity, dict)
            self.assertEqual(
                {"tenant_id", "lane", "scenario_key"},
                set(identity),
            )
        for document in database["scenario_lifecycle_receipts"].documents:
            identity = document["_id"]
            assert isinstance(identity, dict)
            self.assertEqual(
                {"tenant_id", "lane", "idempotency_key"},
                set(identity),
            )

    def test_partially_migrated_documents_are_rekeyed_idempotently(self) -> None:
        database = _Database()
        client = _Client(database)
        seed_default_scenarios(database, client, tenant_ids=("tenant-a",))
        for document in database["scenario_versions"].documents:
            identity = document["_id"]
            assert isinstance(identity, dict)
            identity.pop("lane")
        for document in database["scenario_lifecycle_receipts"].documents:
            identity = document["_id"]
            assert isinstance(identity, dict)
            identity.pop("lane")

        first = migrate(database, client)
        second = migrate(database, client)

        self.assertEqual(
            (8, 2, 0),
            (first.migrated, first.already_current, first.remediation_required),
        )
        self.assertEqual(
            (0, 10, 0),
            (second.migrated, second.already_current, second.remediation_required),
        )

    def test_rekey_collision_is_remediation_and_preserves_both_documents(self) -> None:
        database = _Database()
        client = _Client(database)
        seed_default_scenarios(database, client, tenant_ids=("tenant-a",))
        versions = database["scenario_versions"]
        conflicting_source = deepcopy(versions.documents[0])
        canonical_identity = conflicting_source["_id"]
        assert isinstance(canonical_identity, dict)
        conflicting_source["_id"] = {
            "tenant_id": canonical_identity["tenant_id"],
            "scenario_key": canonical_identity["scenario_key"],
        }
        conflicting_source["state_revision"] += 10
        versions.documents.append(conflicting_source)
        before = deepcopy(versions.documents)

        result = migrate(database, client)

        self.assertEqual(0, result.migrated)
        self.assertEqual(10, result.already_current)
        self.assertEqual(1, result.remediation_required)
        self.assertEqual(before, versions.documents)

    def test_rekey_insert_failure_rolls_back_without_losing_legacy_source(self) -> None:
        database = _Database()
        client = _Client(database)
        seed_default_scenarios(database, client, tenant_ids=("tenant-a",))
        versions = database["scenario_versions"]
        identity = versions.documents[0]["_id"]
        assert isinstance(identity, dict)
        identity.pop("lane")
        before = deepcopy(versions.documents)
        versions.fail_next_insert = True

        with self.assertRaisesRegex(OSError, "simulated insert failure"):
            migrate(database, client)

        self.assertEqual(before, versions.documents)

    def test_assignment_to_other_lane_is_reported_without_rewriting_it(self) -> None:
        database = _Database()
        client = _Client(database)
        seed_default_scenarios(database, client, tenant_ids=("tenant-a",))
        assignments = database["scenario_assignments"].documents
        read_assignment = next(
            item
            for item in assignments
            if item["assignment_key"] == READ_RUNTIME_ASSIGNMENT
        )
        action_assignment = next(
            item
            for item in assignments
            if item["assignment_key"] == ACTION_RUNTIME_ASSIGNMENT
        )
        read_assignment["scenario_ref"] = deepcopy(action_assignment["scenario_ref"])
        read_assignment["scenario_state_revision"] = action_assignment[
            "scenario_state_revision"
        ]
        before = deepcopy(read_assignment)

        result = migrate(database, client)

        self.assertEqual(0, result.migrated)
        self.assertEqual(9, result.already_current)
        self.assertEqual(1, result.remediation_required)
        self.assertEqual(before, read_assignment)


if __name__ == "__main__":
    unittest.main()
