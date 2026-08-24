from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.enums import AuthorizationDecision, ReceiptStatus
from intent_platform.domain.scenario_lifecycle import (
    ScenarioAdminRole,
    ScenarioLifecycleAuthorizationRecord,
    ScenarioLifecycleCommand,
    ScenarioLifecycleExecution,
    ScenarioLifecycleOperation,
    ScenarioLifecycleProposal,
    ScenarioLifecycleReceipt,
    expected_scenario_authorization_id,
    expected_scenario_command_id,
    expected_scenario_proposal_id,
    expected_scenario_receipt_id,
)
from pydantic import ValidationError

NOW = datetime(2026, 8, 24, 15, 0, tzinfo=UTC)
SCENARIO = VersionedRef(
    kind="scenario",
    definition_id="support",
    version="1.0.0",
    fingerprint=fingerprint_text("scenario:support:1.0.0"),
)
POLICY = VersionedRef(
    kind="scenario-lifecycle-policy",
    definition_id="owner-tester",
    version="1.0.0",
    fingerprint=fingerprint_text("scenario-lifecycle-policy:owner-tester:1.0.0"),
)
AUTHENTICATOR = VersionedRef(
    kind="authenticator",
    definition_id="local-admin",
    version="1.0.0",
    fingerprint=fingerprint_text("authenticator:local-admin:1.0.0"),
)


def proposal(
    operation: ScenarioLifecycleOperation,
    *,
    role: ScenarioAdminRole = ScenarioAdminRole.OWNER,
) -> ScenarioLifecycleProposal:
    expected_revision = (
        None if operation == ScenarioLifecycleOperation.CREATE_DRAFT else 1
    )
    reason_code = f"request_{operation.value}"
    definition_fingerprint = (
        fingerprint_text("definition")
        if operation == ScenarioLifecycleOperation.CREATE_DRAFT
        else None
    )
    proposal_id = expected_scenario_proposal_id(
        tenant_id="tenant-a",
        actor_id="admin-1",
        actor_role=role,
        authenticator_ref=AUTHENTICATOR,
        operation=operation,
        scenario_ref=SCENARIO,
        expected_revision=expected_revision,
        idempotency_key=f"idem-{operation.value}",
        reason_code=reason_code,
        definition_fingerprint=definition_fingerprint,
    )
    return ScenarioLifecycleProposal(
        proposal_id=proposal_id,
        tenant_id="tenant-a",
        actor_id="admin-1",
        actor_role=role,
        authenticator_ref=AUTHENTICATOR,
        authenticated_at=NOW,
        operation=operation,
        scenario_ref=SCENARIO,
        expected_revision=expected_revision,
        idempotency_key=f"idem-{operation.value}",
        reason_code=reason_code,
        requested_at=NOW,
        definition_fingerprint=definition_fingerprint,
    )


def authorization(
    item: ScenarioLifecycleProposal,
    *,
    decision: AuthorizationDecision = AuthorizationDecision.ALLOWED,
) -> ScenarioLifecycleAuthorizationRecord:
    proposal_ref = item.to_ref()
    authorization_id = expected_scenario_authorization_id(
        tenant_id=item.tenant_id,
        proposal_ref=proposal_ref,
        policy_ref=POLICY,
    )
    return ScenarioLifecycleAuthorizationRecord(
        authorization_id=authorization_id,
        tenant_id=item.tenant_id,
        proposal_ref=proposal_ref,
        proposal_fingerprint=item.stable_fingerprint(),
        operation=item.operation,
        actor_id=item.actor_id,
        checked_role=item.actor_role,
        authenticator_ref=item.authenticator_ref,
        decision=decision,
        policy_ref=POLICY,
        reason_code=(
            "scenario_lifecycle_allowed"
            if decision == AuthorizationDecision.ALLOWED
            else "scenario_owner_required"
        ),
        checked_at=NOW,
        valid_until=NOW + timedelta(minutes=1),
    )


def execution(
    operation: ScenarioLifecycleOperation,
    *,
    role: ScenarioAdminRole = ScenarioAdminRole.OWNER,
) -> ScenarioLifecycleExecution:
    proposed = proposal(operation, role=role)
    authorized = authorization(proposed)
    proposal_ref = proposed.to_ref()
    authorization_ref = authorized.to_ref()
    command_id = expected_scenario_command_id(
        tenant_id=proposed.tenant_id,
        proposal_ref=proposal_ref,
        authorization_ref=authorization_ref,
    )
    command = ScenarioLifecycleCommand(
        command_id=command_id,
        tenant_id=proposed.tenant_id,
        operation=operation,
        scenario_ref=SCENARIO,
        expected_revision=proposed.expected_revision,
        proposal_ref=proposal_ref,
        authorization_ref=authorization_ref,
        idempotency_key=proposed.idempotency_key,
        deadline_at=NOW + timedelta(seconds=30),
    )
    return ScenarioLifecycleExecution(
        proposal=proposed,
        authorization=authorized,
        command=command,
    )


class ScenarioLifecycleContractTests(unittest.TestCase):
    def test_proposal_id_binds_all_stable_authority_and_request_material(self) -> None:
        base = {
            "tenant_id": "tenant-a",
            "actor_id": "admin-1",
            "actor_role": ScenarioAdminRole.OWNER,
            "authenticator_ref": AUTHENTICATOR,
            "operation": ScenarioLifecycleOperation.PUBLISH,
            "scenario_ref": SCENARIO,
            "expected_revision": 1,
            "idempotency_key": "proposal-key",
            "reason_code": "request_publish",
            "definition_fingerprint": None,
        }
        identities = {
            expected_scenario_proposal_id(**base),
            expected_scenario_proposal_id(**(base | {"actor_id": "admin-2"})),
            expected_scenario_proposal_id(
                **(base | {"actor_role": ScenarioAdminRole.TESTER})
            ),
            expected_scenario_proposal_id(
                **(
                    base
                    | {
                        "authenticator_ref": VersionedRef(
                            kind="authenticator",
                            definition_id="another-admin",
                            version="1.0.0",
                            fingerprint=fingerprint_text("another-admin"),
                        )
                    }
                )
            ),
            expected_scenario_proposal_id(
                **(base | {"operation": ScenarioLifecycleOperation.ACTIVATE})
            ),
            expected_scenario_proposal_id(
                **(
                    base
                    | {
                        "scenario_ref": VersionedRef(
                            kind="scenario",
                            definition_id="other",
                            version="1.0.0",
                            fingerprint=fingerprint_text("scenario:other:1.0.0"),
                        )
                    }
                )
            ),
            expected_scenario_proposal_id(**(base | {"expected_revision": 2})),
            expected_scenario_proposal_id(
                **(base | {"idempotency_key": "another-key"})
            ),
            expected_scenario_proposal_id(
                **(base | {"reason_code": "another_reason"})
            ),
            expected_scenario_proposal_id(
                **(base | {"definition_fingerprint": fingerprint_text("definition")})
            ),
        }

        self.assertEqual(10, len(identities))

    def test_owner_chain_and_completed_receipt_are_fully_linked(self) -> None:
        chain = execution(ScenarioLifecycleOperation.PUBLISH)
        command_ref = chain.command.to_ref()
        receipt = ScenarioLifecycleReceipt(
            receipt_id=expected_scenario_receipt_id(
                tenant_id="tenant-a",
                command_ref=command_ref,
            ),
            tenant_id="tenant-a",
            command_ref=command_ref,
            operation=ScenarioLifecycleOperation.PUBLISH,
            scenario_ref=SCENARIO,
            idempotency_key="idem-publish",
            status=ReceiptStatus.COMPLETED,
            before_revision=1,
            after_revision=2,
            result_fingerprint=fingerprint_text("published-record"),
            result_code="scenario_published",
            completed_at=NOW,
        )

        self.assertEqual(chain.command.to_ref(), receipt.command_ref)
        self.assertEqual(2, receipt.after_revision)

    def test_tester_may_create_a_draft_but_cannot_authorize_publish(self) -> None:
        chain = execution(
            ScenarioLifecycleOperation.CREATE_DRAFT,
            role=ScenarioAdminRole.TESTER,
        )
        self.assertEqual(AuthorizationDecision.ALLOWED, chain.authorization.decision)

        publish = proposal(
            ScenarioLifecycleOperation.PUBLISH,
            role=ScenarioAdminRole.TESTER,
        )
        denied = authorization(publish, decision=AuthorizationDecision.DENIED)
        self.assertEqual("scenario_owner_required", denied.reason_code)
        with self.assertRaisesRegex(ValidationError, "denied"):
            ScenarioLifecycleExecution(
                proposal=publish,
                authorization=denied,
                command=chain.command,
            )

    def test_authorization_and_command_cannot_cross_tenant_or_change_operation(self) -> None:
        chain = execution(ScenarioLifecycleOperation.ACTIVATE)
        with self.assertRaisesRegex(ValidationError, "tenant"):
            ScenarioLifecycleExecution(
                proposal=chain.proposal,
                authorization=chain.authorization.model_copy(
                    update={"tenant_id": "tenant-b"}
                ),
                command=chain.command,
            )
        with self.assertRaisesRegex(ValidationError, "operation"):
            ScenarioLifecycleExecution(
                proposal=chain.proposal,
                authorization=chain.authorization,
                command=chain.command.model_copy(
                    update={"operation": ScenarioLifecycleOperation.ROLLBACK}
                ),
            )

    def test_authorization_cannot_launder_actor_role_or_time(self) -> None:
        chain = execution(ScenarioLifecycleOperation.PUBLISH)
        for forged in (
            chain.authorization.model_copy(update={"actor_id": "other-admin"}),
            chain.authorization.model_copy(
                update={"checked_role": ScenarioAdminRole.TESTER}
            ),
            chain.authorization.model_copy(
                update={"checked_at": NOW - timedelta(seconds=1)}
            ),
        ):
            with self.subTest(forged=forged), self.assertRaises(ValidationError):
                ScenarioLifecycleExecution(
                    proposal=chain.proposal,
                    authorization=forged,
                    command=chain.command,
                )

    def test_non_completed_receipt_cannot_claim_a_revision_change(self) -> None:
        chain = execution(ScenarioLifecycleOperation.REVOKE)
        command_ref = chain.command.to_ref()
        common = {
            "receipt_id": expected_scenario_receipt_id(
                tenant_id="tenant-a",
                command_ref=command_ref,
            ),
            "tenant_id": "tenant-a",
            "command_ref": command_ref,
            "operation": ScenarioLifecycleOperation.REVOKE,
            "scenario_ref": SCENARIO,
            "idempotency_key": "idem-revoke",
            "status": ReceiptStatus.REJECTED_STALE,
            "before_revision": 2,
            "result_code": "scenario_revision_stale",
            "completed_at": NOW,
        }
        with self.assertRaisesRegex(ValidationError, "cannot attest"):
            ScenarioLifecycleReceipt(
                **common,
                after_revision=3,
            )

        receipt = ScenarioLifecycleReceipt(
            **common,
            after_revision=2,
        )
        self.assertEqual(receipt.before_revision, receipt.after_revision)

        with self.assertRaisesRegex(ValidationError, "result fingerprint"):
            ScenarioLifecycleReceipt(
                **common,
                after_revision=2,
                result_fingerprint=fingerprint_text("forged-result"),
            )

    def test_completed_receipt_cannot_skip_a_revision(self) -> None:
        chain = execution(ScenarioLifecycleOperation.PUBLISH)
        command_ref = chain.command.to_ref()
        with self.assertRaisesRegex(ValidationError, "exactly one"):
            ScenarioLifecycleReceipt(
                receipt_id=expected_scenario_receipt_id(
                    tenant_id="tenant-a",
                    command_ref=command_ref,
                ),
                tenant_id="tenant-a",
                command_ref=command_ref,
                operation=ScenarioLifecycleOperation.PUBLISH,
                scenario_ref=SCENARIO,
                idempotency_key="idem-publish",
                status=ReceiptStatus.COMPLETED,
                before_revision=1,
                after_revision=3,
                result_fingerprint=fingerprint_text("published-record"),
                result_code="scenario_published",
                completed_at=NOW,
            )


if __name__ == "__main__":
    unittest.main()
