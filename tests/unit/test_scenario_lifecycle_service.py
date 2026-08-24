from __future__ import annotations

import unittest
from datetime import UTC, datetime

from intent_platform.application.scenario_lifecycle import (
    ScenarioLifecycleApplicationService,
    ScenarioLifecycleForbidden,
    ScenarioLifecycleRejected,
    ScenarioLifecycleUnavailable,
)
from intent_platform.application.scenario_versions import (
    READ_RUNTIME_ASSIGNMENT,
    ScenarioAssignment,
    ScenarioRuntimeLane,
    ScenarioStoreError,
    ScenarioVersionPage,
    ScenarioVersionProvenance,
    ScenarioVersionRecord,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.context import DependencyLock
from intent_platform.domain.enums import IntentId, ReceiptStatus
from intent_platform.domain.scenario_lifecycle import (
    ScenarioAdminPrincipal,
    ScenarioAdminRole,
    ScenarioLifecycleExecution,
    ScenarioLifecycleOperation,
    ScenarioLifecycleReceipt,
    expected_scenario_receipt_id,
)
from intent_platform.domain.scenarios import (
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
)

NOW = datetime(2026, 8, 24, 15, 30, tzinfo=UTC)


def ref(kind: str, definition_id: str, version: str = "1.0.0") -> VersionedRef:
    return VersionedRef(
        kind=kind,
        definition_id=definition_id,
        version=version,
        fingerprint=fingerprint_text(f"{kind}:{definition_id}:{version}"),
    )


SCENARIO_REF = ref("scenario", "support")


def definition(*, tenant_id: str = "tenant-a") -> ScenarioDefinition:
    lock = DependencyLock(
        scenario=SCENARIO_REF,
        prompt_bundle=ref("prompt", "understand"),
        model_profile=ref("model", "profile"),
    )
    return ScenarioDefinition(
        tenant_id=tenant_id,
        scenario_ref=SCENARIO_REF,
        lifecycle_status=ScenarioLifecycleStatus.INACTIVE,
        publication_status=ScenarioPublicationStatus.DRAFT,
        supported_intents=(IntentId.GREETING,),
        dependency_lock=lock,
    )


def principal(
    role: ScenarioAdminRole = ScenarioAdminRole.OWNER,
    *,
    tenant_id: str = "tenant-a",
) -> ScenarioAdminPrincipal:
    return ScenarioAdminPrincipal(
        tenant_id=tenant_id,
        actor_id="admin-1",
        role=role,
        authenticator_ref=ref("authenticator", "local-admin"),
        authenticated_at=NOW,
    )


def record(*, tenant_id: str = "tenant-a") -> ScenarioVersionRecord:
    item = definition(tenant_id=tenant_id)
    return ScenarioVersionRecord(
        tenant_id=tenant_id,
        lane=ScenarioRuntimeLane.READ,
        provenance=ScenarioVersionProvenance.AUTHORITY_FREE,
        definition=item,
        definition_fingerprint=item.canonical_fingerprint(),
        lifecycle_status=ScenarioLifecycleStatus.INACTIVE,
        publication_status=ScenarioPublicationStatus.DRAFT,
        state_revision=1,
        created_at=NOW,
        updated_at=NOW,
    )


class FakeScenarioLifecycleStore:
    def __init__(self, *, tenant_id: str = "tenant-a") -> None:
        self.tenant_id = tenant_id
        self.assignment_key = READ_RUNTIME_ASSIGNMENT
        self.lane = ScenarioRuntimeLane.READ
        self.executions: list[
            tuple[ScenarioLifecycleExecution, ScenarioDefinition | None]
        ] = []
        self.stored = record(tenant_id=tenant_id)
        self.receipt_override: ScenarioLifecycleReceipt | None = None

    def execute_lifecycle(
        self,
        execution: ScenarioLifecycleExecution,
        *,
        definition: ScenarioDefinition | None,
        completed_at: datetime,
    ) -> ScenarioLifecycleReceipt:
        self.executions.append((execution, definition))
        if self.receipt_override is not None:
            return self.receipt_override
        command = execution.command
        command_ref = command.to_ref()
        return ScenarioLifecycleReceipt(
            receipt_id=expected_scenario_receipt_id(
                tenant_id=self.tenant_id,
                command_ref=command_ref,
            ),
            tenant_id=self.tenant_id,
            command_ref=command_ref,
            operation=command.operation,
            scenario_ref=command.scenario_ref,
            idempotency_key=command.idempotency_key,
            status=ReceiptStatus.COMPLETED,
            before_revision=0 if definition is not None else command.expected_revision or 0,
            after_revision=(
                1 if definition is not None else (command.expected_revision or 0) + 1
            ),
            result_fingerprint=fingerprint_text(f"result:{command.operation.value}"),
            result_code=f"scenario_{command.operation.value}",
            completed_at=completed_at,
        )

    def get_version(self, scenario_ref: VersionedRef) -> ScenarioVersionRecord | None:
        return self.stored if scenario_ref == self.stored.scenario_ref else None

    def list_versions(
        self,
        *,
        after_scenario_ref: VersionedRef | None,
        limit: int,
    ) -> ScenarioVersionPage:
        del after_scenario_ref, limit
        return ScenarioVersionPage(
            tenant_id=self.tenant_id,
            lane=self.lane,
            items=(self.stored,),
        )

    def get_active_assignment(self) -> ScenarioAssignment | None:
        return None

    def get_active_definition(self) -> ScenarioDefinition | None:
        return None

    def get_pinned(
        self,
        *,
        tenant_id: str,
        scenario_ref: VersionedRef,
    ) -> ScenarioDefinition | None:
        del tenant_id, scenario_ref
        return None


class ScenarioLifecycleServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = FakeScenarioLifecycleStore()
        self.service = ScenarioLifecycleApplicationService(
            store_factory=lambda tenant_id: self.store
        )

    def test_tester_can_create_compiled_draft_through_full_receipt_chain(self) -> None:
        receipt = self.service.create_draft(
            principal=principal(ScenarioAdminRole.TESTER),
            definition=definition(),
            idempotency_key="draft-1",
            now=NOW,
        )

        execution, stored_definition = self.store.executions[0]
        self.assertEqual(ScenarioLifecycleOperation.CREATE_DRAFT, execution.command.operation)
        self.assertEqual(execution.proposal.to_ref(), execution.command.proposal_ref)
        self.assertEqual(
            execution.authorization.to_ref(),
            execution.command.authorization_ref,
        )
        self.assertEqual(definition(), stored_definition)
        self.assertEqual(ReceiptStatus.COMPLETED, receipt.status)

    def test_tester_cannot_publish_and_no_command_reaches_storage(self) -> None:
        with self.assertRaises(ScenarioLifecycleForbidden) as raised:
            self.service.publish(
                principal=principal(ScenarioAdminRole.TESTER),
                scenario_ref=SCENARIO_REF,
                expected_revision=1,
                idempotency_key="publish-1",
                now=NOW,
            )

        self.assertEqual("denied", raised.exception.authorization.decision.value)
        self.assertEqual([], self.store.executions)

    def test_owner_can_request_every_lifecycle_transition(self) -> None:
        operations = (
            (ScenarioLifecycleOperation.PUBLISH, self.service.publish),
            (ScenarioLifecycleOperation.ACTIVATE, self.service.activate),
            (ScenarioLifecycleOperation.ROLLBACK, self.service.rollback),
            (ScenarioLifecycleOperation.REVOKE, self.service.revoke),
        )
        for operation, method in operations:
            with self.subTest(operation=operation):
                receipt = method(
                    principal=principal(),
                    scenario_ref=SCENARIO_REF,
                    expected_revision=1,
                    idempotency_key=f"idem-{operation.value}",
                    now=NOW,
                )
                self.assertEqual(operation, receipt.operation)
        self.assertEqual(
            [operation for operation, _ in operations],
            [execution.command.operation for execution, _ in self.store.executions],
        )

    def test_create_rejects_cross_tenant_or_published_client_material(self) -> None:
        with self.assertRaises(ScenarioLifecycleRejected):
            self.service.create_draft(
                principal=principal(),
                definition=definition(tenant_id="tenant-b"),
                idempotency_key="draft-crossed",
                now=NOW,
            )
        with self.assertRaises(ScenarioLifecycleRejected):
            self.service.create_draft(
                principal=principal(),
                definition=definition().model_copy(
                    update={"publication_status": ScenarioPublicationStatus.PUBLISHED}
                ),
                idempotency_key="draft-forged",
                now=NOW,
            )

    def test_contradictory_receipt_and_store_scope_fail_closed(self) -> None:
        other = FakeScenarioLifecycleStore(tenant_id="tenant-b")
        service = ScenarioLifecycleApplicationService(store_factory=lambda tenant_id: other)
        with self.assertRaisesRegex(ScenarioLifecycleUnavailable, "tenant"):
            service.list_versions(
                principal=principal(),
                after_scenario_ref=None,
                limit=10,
            )

        command_chain = self.service._execution(  # noqa: SLF001 - contract corruption test
            principal=principal(),
            operation=ScenarioLifecycleOperation.PUBLISH,
            scenario_ref=SCENARIO_REF,
            expected_revision=1,
            idempotency_key="publish-corrupt",
            now=NOW,
            definition=None,
        )
        valid = self.store.execute_lifecycle(
            command_chain,
            definition=None,
            completed_at=NOW,
        )
        self.store.executions.clear()
        self.store.receipt_override = valid.model_copy(
            update={"idempotency_key": "another-key"}
        )
        with self.assertRaisesRegex(ScenarioLifecycleUnavailable, "contradicts"):
            self.service.publish(
                principal=principal(),
                scenario_ref=SCENARIO_REF,
                expected_revision=1,
                idempotency_key="publish-corrupt",
                now=NOW,
            )

    def test_neutral_store_error_is_unavailable_but_programming_error_propagates(self) -> None:
        class UnavailableStore(FakeScenarioLifecycleStore):
            def get_version(self, scenario_ref: VersionedRef) -> ScenarioVersionRecord | None:
                del scenario_ref
                raise ScenarioStoreError("neutral port failure")

        unavailable = ScenarioLifecycleApplicationService(
            store_factory=lambda tenant_id: UnavailableStore(tenant_id=tenant_id)
        )
        with self.assertRaisesRegex(ScenarioLifecycleUnavailable, "unavailable"):
            unavailable.get_version(
                principal=principal(),
                scenario_ref=SCENARIO_REF,
            )

        bug = RuntimeError("application wiring bug")
        broken = ScenarioLifecycleApplicationService(
            store_factory=lambda tenant_id: (_ for _ in ()).throw(bug)
        )
        with self.assertRaisesRegex(RuntimeError, "wiring bug"):
            broken.get_version(
                principal=principal(),
                scenario_ref=SCENARIO_REF,
            )


if __name__ == "__main__":
    unittest.main()
