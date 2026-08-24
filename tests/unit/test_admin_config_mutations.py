from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from intent_platform.application.admin_config_mutations import (
    AdminConfigMutationForbidden,
    AdminConfigMutationRejected,
    build_admin_config_execution,
    state_payload_fingerprint,
    validate_admin_config_receipt,
)
from intent_platform.domain.admin_config_mutations import (
    AdminConfigExecution,
    AdminConfigOperation,
    AdminConfigPrincipal,
    AdminConfigReceipt,
    AdminConfigResourceKind,
    AdminConfigRole,
    AdminConfigTargetRef,
    expected_admin_config_receipt_id,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.enums import ReceiptStatus
from pydantic import ValidationError

NOW = datetime(2026, 8, 24, 12, tzinfo=UTC)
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
) -> AdminConfigPrincipal:
    return AdminConfigPrincipal(
        tenant_id=tenant_id,
        actor_id="admin-1",
        role=role,
        authenticator_ref=AUTHENTICATOR,
        authenticated_at=NOW,
    )


def _target(
    *,
    tenant_id: str = "tenant-a",
    resource_kind: AdminConfigResourceKind = AdminConfigResourceKind.BONUS,
) -> AdminConfigTargetRef:
    return AdminConfigTargetRef(
        tenant_id=tenant_id,
        resource_kind=resource_kind,
        resource_id="welcome-bonus",
    )


def _execution(
    *,
    operation: AdminConfigOperation = AdminConfigOperation.SET_ACTIVE,
    expected_revision: int = 2,
    desired_state: bool | None = False,
    idempotency_key: str = "bonus-toggle-1",
) -> AdminConfigExecution:
    return build_admin_config_execution(
        principal=_principal(),
        operation=operation,
        target=_target(),
        expected_revision=expected_revision,
        desired_state=desired_state,
        payload_fingerprint=(
            fingerprint_text("bonus-create")
            if operation == AdminConfigOperation.CREATE
            else state_payload_fingerprint(operation=operation, state=bool(desired_state))
        ),
        idempotency_key=idempotency_key,
        now=NOW,
    )


class AdminConfigMutationContractTests(unittest.TestCase):
    def test_owner_builds_a_deterministic_strict_execution(self) -> None:
        first = _execution()
        second = _execution()

        self.assertEqual(first, second)
        self.assertEqual(first.proposal.to_ref(), first.command.proposal_ref)
        self.assertEqual(first.authorization.to_ref(), first.command.authorization_ref)
        self.assertEqual("bonus", first.command.target.resource_kind.value)

    def test_semantic_chain_is_stable_across_reauthentication_time(self) -> None:
        first = _execution()
        later = NOW + timedelta(minutes=5)
        second = build_admin_config_execution(
            principal=_principal().model_copy(update={"authenticated_at": later}),
            operation=AdminConfigOperation.SET_ACTIVE,
            target=_target(),
            expected_revision=2,
            desired_state=False,
            payload_fingerprint=state_payload_fingerprint(
                operation=AdminConfigOperation.SET_ACTIVE,
                state=False,
            ),
            idempotency_key="bonus-toggle-1",
            now=later,
        )

        self.assertNotEqual(first, second)
        self.assertEqual(first.semantic_fingerprint(), second.semantic_fingerprint())
        self.assertEqual(first.proposal.to_ref(), second.proposal.to_ref())
        self.assertEqual(first.authorization.to_ref(), second.authorization.to_ref())
        self.assertEqual(first.command.to_ref(), second.command.to_ref())

    def test_tester_is_denied_before_a_command_exists(self) -> None:
        with self.assertRaises(AdminConfigMutationForbidden) as raised:
            build_admin_config_execution(
                principal=_principal(role=AdminConfigRole.TESTER),
                operation=AdminConfigOperation.CREATE,
                target=_target(),
                expected_revision=0,
                desired_state=None,
                payload_fingerprint=fingerprint_text("bonus-create"),
                idempotency_key="bonus-create-1",
                now=NOW,
            )

        self.assertEqual("denied", raised.exception.authorization.decision.value)
        self.assertEqual(
            raised.exception.proposal.to_ref(),
            raised.exception.authorization.proposal_ref,
        )

    def test_resource_operation_revision_and_tenant_are_closed(self) -> None:
        cases = (
            {
                "operation": AdminConfigOperation.SET_ENABLED,
                "target": _target(),
                "expected_revision": 1,
                "desired_state": True,
            },
            {
                "operation": AdminConfigOperation.CREATE,
                "target": _target(),
                "expected_revision": 1,
                "desired_state": None,
            },
            {
                "operation": AdminConfigOperation.SET_ACTIVE,
                "target": _target(tenant_id="tenant-b"),
                "expected_revision": 1,
                "desired_state": True,
            },
        )
        for case in cases:
            with self.subTest(case=case), self.assertRaises(AdminConfigMutationRejected):
                build_admin_config_execution(
                    principal=_principal(),
                    payload_fingerprint=fingerprint_text("payload"),
                    idempotency_key="closed-operation",
                    now=NOW,
                    **case,  # type: ignore[arg-type]
                )

    def test_chain_rejects_a_tampered_command(self) -> None:
        execution = _execution()
        payload = execution.model_dump(mode="python")
        payload["command"]["idempotency_key"] = "different-key"  # type: ignore[index]

        with self.assertRaises(ValidationError):
            AdminConfigExecution.model_validate(payload)

    def test_receipts_attest_exactly_one_revision_or_no_change(self) -> None:
        execution = _execution()
        completed = AdminConfigReceipt(
            receipt_id=expected_admin_config_receipt_id(
                tenant_id="tenant-a",
                command_ref=execution.command.to_ref(),
            ),
            tenant_id="tenant-a",
            command_ref=execution.command.to_ref(),
            operation=execution.command.operation,
            target=execution.command.target,
            idempotency_key=execution.command.idempotency_key,
            status=ReceiptStatus.COMPLETED,
            before_revision=2,
            after_revision=3,
            result_fingerprint=fingerprint_text("bonus-revision-3"),
            result_code="admin_config_mutation_completed",
            completed_at=NOW,
        )
        validate_admin_config_receipt(execution, completed)

        stale = AdminConfigReceipt(
            receipt_id=expected_admin_config_receipt_id(
                tenant_id="tenant-a",
                command_ref=execution.command.to_ref(),
            ),
            tenant_id="tenant-a",
            command_ref=execution.command.to_ref(),
            operation=execution.command.operation,
            target=execution.command.target,
            idempotency_key=execution.command.idempotency_key,
            status=ReceiptStatus.REJECTED_STALE,
            before_revision=4,
            after_revision=4,
            result_code="admin_config_revision_stale",
            completed_at=NOW,
        )
        validate_admin_config_receipt(execution, stale)

        invalid = stale.model_dump(mode="python")
        invalid["after_revision"] = 5
        with self.assertRaises(ValidationError):
            AdminConfigReceipt.model_validate(invalid)


if __name__ == "__main__":
    unittest.main()
