from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol

from pydantic import ValidationError

from intent_platform.application.scenario_versions import (
    ScenarioAssignment,
    ScenarioIdempotencyConflict,
    ScenarioRuntimeLane,
    ScenarioStoreContractError,
    ScenarioStoreError,
    ScenarioStoreScopeMismatch,
    ScenarioVersionConflict,
    ScenarioVersionNotFound,
    ScenarioVersionPage,
    ScenarioVersionRecord,
    ScenarioVersionStore,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.enums import AuthorizationDecision
from intent_platform.domain.scenario_lifecycle import (
    ScenarioAdminPrincipal,
    ScenarioLifecycleAuthorizationRecord,
    ScenarioLifecycleCommand,
    ScenarioLifecycleExecution,
    ScenarioLifecycleOperation,
    ScenarioLifecycleProposal,
    ScenarioLifecycleReceipt,
    expected_scenario_authorization_id,
    expected_scenario_command_id,
    expected_scenario_proposal_id,
    role_allows_operation,
)
from intent_platform.domain.scenarios import (
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
)

SCENARIO_LIFECYCLE_POLICY_REF = VersionedRef(
    kind="scenario-lifecycle-policy",
    definition_id="owner-tester",
    version="1.0.0",
    fingerprint=fingerprint_text("scenario-lifecycle-policy:owner-tester:1.0.0"),
)


class ScenarioLifecycleMutationStore(ScenarioVersionStore, Protocol):
    def execute_lifecycle(
        self,
        execution: ScenarioLifecycleExecution,
        *,
        definition: ScenarioDefinition | None,
        completed_at: datetime,
    ) -> ScenarioLifecycleReceipt: ...


ScenarioLifecycleStoreFactory = Callable[[str], ScenarioLifecycleMutationStore]


class ScenarioLifecycleServiceError(RuntimeError):
    """Safe base error for scenario lifecycle administration."""


class ScenarioLifecycleRejected(ScenarioLifecycleServiceError):
    """The strict request, clock, or server-owned compilation is invalid."""


class ScenarioLifecycleForbidden(ScenarioLifecycleServiceError):
    """The authenticated scenario role is not allowed to request this operation."""

    def __init__(
        self,
        message: str,
        *,
        proposal: ScenarioLifecycleProposal,
        authorization: ScenarioLifecycleAuthorizationRecord,
    ) -> None:
        super().__init__(message)
        self.proposal = proposal
        self.authorization = authorization


class ScenarioLifecycleMissing(ScenarioLifecycleServiceError):
    """The exact tenant-scoped scenario version does not exist."""


class ScenarioLifecycleConflict(ScenarioLifecycleServiceError):
    """A version, revision, transition, or idempotency key conflicts."""


class ScenarioLifecycleUnavailable(ScenarioLifecycleServiceError):
    """The durable lifecycle boundary cannot safely answer."""


class ScenarioLifecycleService(Protocol):
    def create_draft(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        definition: ScenarioDefinition,
        idempotency_key: str,
        now: datetime,
    ) -> ScenarioLifecycleReceipt: ...

    def publish(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        scenario_ref: VersionedRef,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> ScenarioLifecycleReceipt: ...

    def activate(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        scenario_ref: VersionedRef,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> ScenarioLifecycleReceipt: ...

    def rollback(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        scenario_ref: VersionedRef,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> ScenarioLifecycleReceipt: ...

    def revoke(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        scenario_ref: VersionedRef,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> ScenarioLifecycleReceipt: ...

    def get_version(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        scenario_ref: VersionedRef,
    ) -> ScenarioVersionRecord: ...

    def list_versions(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        after_scenario_ref: VersionedRef | None,
        limit: int,
    ) -> ScenarioVersionPage: ...

    def get_active_assignment(
        self,
        *,
        principal: ScenarioAdminPrincipal,
    ) -> ScenarioAssignment | None: ...


class ScenarioLifecycleApplicationService:
    """Authorize and execute strict scenario changes through a durable receipt chain."""

    def __init__(
        self,
        *,
        store_factory: ScenarioLifecycleStoreFactory,
        authorization_ttl: timedelta = timedelta(minutes=1),
        command_ttl: timedelta = timedelta(seconds=30),
    ) -> None:
        if authorization_ttl <= timedelta(0) or authorization_ttl > timedelta(minutes=5):
            raise ValueError("scenario authorization TTL must be in (0, 5 minutes]")
        if command_ttl <= timedelta(0) or command_ttl > authorization_ttl:
            raise ValueError("scenario command TTL must fit the authorization TTL")
        self._store_factory = store_factory
        self._authorization_ttl = authorization_ttl
        self._command_ttl = command_ttl

    def create_draft(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        definition: ScenarioDefinition,
        idempotency_key: str,
        now: datetime,
    ) -> ScenarioLifecycleReceipt:
        if not isinstance(definition, ScenarioDefinition):
            raise ScenarioLifecycleRejected("create draft requires a strict scenario")
        if (
            definition.tenant_id != principal.tenant_id
            or definition.lifecycle_status != ScenarioLifecycleStatus.INACTIVE
            or definition.publication_status != ScenarioPublicationStatus.DRAFT
        ):
            raise ScenarioLifecycleRejected(
                "create draft requires this tenant's inactive compiled draft"
            )
        return self._execute(
            principal=principal,
            operation=ScenarioLifecycleOperation.CREATE_DRAFT,
            scenario_ref=definition.scenario_ref,
            expected_revision=None,
            idempotency_key=idempotency_key,
            now=now,
            definition=definition,
        )

    def publish(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        scenario_ref: VersionedRef,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> ScenarioLifecycleReceipt:
        return self._transition(
            principal=principal,
            operation=ScenarioLifecycleOperation.PUBLISH,
            scenario_ref=scenario_ref,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            now=now,
        )

    def activate(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        scenario_ref: VersionedRef,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> ScenarioLifecycleReceipt:
        return self._transition(
            principal=principal,
            operation=ScenarioLifecycleOperation.ACTIVATE,
            scenario_ref=scenario_ref,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            now=now,
        )

    def rollback(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        scenario_ref: VersionedRef,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> ScenarioLifecycleReceipt:
        return self._transition(
            principal=principal,
            operation=ScenarioLifecycleOperation.ROLLBACK,
            scenario_ref=scenario_ref,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            now=now,
        )

    def revoke(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        scenario_ref: VersionedRef,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> ScenarioLifecycleReceipt:
        return self._transition(
            principal=principal,
            operation=ScenarioLifecycleOperation.REVOKE,
            scenario_ref=scenario_ref,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            now=now,
        )

    def get_version(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        scenario_ref: VersionedRef,
    ) -> ScenarioVersionRecord:
        try:
            store = self._store(principal)
            record = store.get_version(scenario_ref)
            if record is None:
                raise ScenarioLifecycleMissing("scenario version does not exist")
            self._require_record_scope(principal, record, lane=store.lane)
            return record
        except ScenarioLifecycleServiceError:
            raise
        except ScenarioVersionNotFound as exc:
            raise ScenarioLifecycleMissing("scenario version does not exist") from exc
        except ScenarioStoreError as exc:
            raise ScenarioLifecycleUnavailable("scenario store is unavailable") from exc

    def list_versions(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        after_scenario_ref: VersionedRef | None,
        limit: int,
    ) -> ScenarioVersionPage:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ScenarioLifecycleRejected("scenario page limit must be in [1, 100]")
        try:
            store = self._store(principal)
            page = store.list_versions(
                after_scenario_ref=after_scenario_ref,
                limit=limit,
            )
            if (
                not isinstance(page, ScenarioVersionPage)
                or page.tenant_id != principal.tenant_id
                or page.lane != store.lane
            ):
                raise ScenarioLifecycleUnavailable("scenario page crossed tenant scope")
            return page
        except ScenarioLifecycleServiceError:
            raise
        except ScenarioStoreError as exc:
            raise ScenarioLifecycleUnavailable("scenario store is unavailable") from exc

    def get_active_assignment(
        self,
        *,
        principal: ScenarioAdminPrincipal,
    ) -> ScenarioAssignment | None:
        try:
            store = self._store(principal)
            assignment = store.get_active_assignment()
            if assignment is not None and (
                assignment.tenant_id != principal.tenant_id
                or assignment.assignment_key != store.assignment_key
            ):
                raise ScenarioLifecycleUnavailable("scenario assignment crossed tenant scope")
            return assignment
        except ScenarioLifecycleServiceError:
            raise
        except ScenarioStoreError as exc:
            raise ScenarioLifecycleUnavailable("scenario store is unavailable") from exc

    def _transition(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        operation: ScenarioLifecycleOperation,
        scenario_ref: VersionedRef,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> ScenarioLifecycleReceipt:
        if type(expected_revision) is not int or expected_revision < 1:
            raise ScenarioLifecycleRejected("expected scenario revision must be positive")
        return self._execute(
            principal=principal,
            operation=operation,
            scenario_ref=scenario_ref,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            now=now,
            definition=None,
        )

    def _execute(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        operation: ScenarioLifecycleOperation,
        scenario_ref: VersionedRef,
        expected_revision: int | None,
        idempotency_key: str,
        now: datetime,
        definition: ScenarioDefinition | None,
    ) -> ScenarioLifecycleReceipt:
        execution = self._execution(
            principal=principal,
            operation=operation,
            scenario_ref=scenario_ref,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            now=now,
            definition=definition,
        )
        try:
            receipt = self._store(principal).execute_lifecycle(
                execution,
                definition=definition,
                completed_at=_utc(now),
            )
            self._require_receipt(execution, receipt)
            return receipt
        except ScenarioLifecycleServiceError:
            raise
        except ScenarioVersionNotFound as exc:
            raise ScenarioLifecycleMissing("scenario version does not exist") from exc
        except (ScenarioVersionConflict, ScenarioIdempotencyConflict) as exc:
            raise ScenarioLifecycleConflict("scenario lifecycle conflict") from exc
        except (ScenarioStoreScopeMismatch, ScenarioStoreContractError) as exc:
            raise ScenarioLifecycleUnavailable("scenario store contract failed") from exc
        except ScenarioStoreError as exc:
            raise ScenarioLifecycleUnavailable("scenario store is unavailable") from exc

    def _execution(
        self,
        *,
        principal: ScenarioAdminPrincipal,
        operation: ScenarioLifecycleOperation,
        scenario_ref: VersionedRef,
        expected_revision: int | None,
        idempotency_key: str,
        now: datetime,
        definition: ScenarioDefinition | None,
    ) -> ScenarioLifecycleExecution:
        if not isinstance(principal, ScenarioAdminPrincipal):
            raise ScenarioLifecycleRejected("scenario principal is invalid")
        if not isinstance(scenario_ref, VersionedRef) or scenario_ref.kind != "scenario":
            raise ScenarioLifecycleRejected("scenario reference is invalid")
        requested_at = _utc(now)
        try:
            reason_code = f"scenario_{operation.value}_requested"
            definition_fingerprint = (
                definition.canonical_fingerprint() if definition is not None else None
            )
            proposal_id = expected_scenario_proposal_id(
                tenant_id=principal.tenant_id,
                actor_id=principal.actor_id,
                actor_role=principal.role,
                authenticator_ref=principal.authenticator_ref,
                operation=operation,
                scenario_ref=scenario_ref,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                reason_code=reason_code,
                definition_fingerprint=definition_fingerprint,
            )
            proposal = ScenarioLifecycleProposal(
                proposal_id=proposal_id,
                tenant_id=principal.tenant_id,
                actor_id=principal.actor_id,
                actor_role=principal.role,
                authenticator_ref=principal.authenticator_ref,
                authenticated_at=principal.authenticated_at,
                operation=operation,
                scenario_ref=scenario_ref,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                reason_code=reason_code,
                requested_at=requested_at,
                definition_fingerprint=definition_fingerprint,
            )
            allowed = role_allows_operation(principal.role, operation)
            decision = (
                AuthorizationDecision.ALLOWED if allowed else AuthorizationDecision.DENIED
            )
            proposal_ref = proposal.to_ref()
            authorization = ScenarioLifecycleAuthorizationRecord(
                authorization_id=expected_scenario_authorization_id(
                    tenant_id=principal.tenant_id,
                    proposal_ref=proposal_ref,
                    policy_ref=SCENARIO_LIFECYCLE_POLICY_REF,
                ),
                tenant_id=principal.tenant_id,
                proposal_ref=proposal_ref,
                proposal_fingerprint=proposal.stable_fingerprint(),
                operation=operation,
                actor_id=principal.actor_id,
                checked_role=principal.role,
                authenticator_ref=principal.authenticator_ref,
                decision=decision,
                policy_ref=SCENARIO_LIFECYCLE_POLICY_REF,
                reason_code=(
                    "scenario_lifecycle_allowed" if allowed else "scenario_owner_required"
                ),
                checked_at=requested_at,
                valid_until=requested_at + self._authorization_ttl,
            )
            if not allowed:
                raise ScenarioLifecycleForbidden(
                    "scenario owner role is required for this operation",
                    proposal=proposal,
                    authorization=authorization,
                )
            authorization_ref = authorization.to_ref()
            command = ScenarioLifecycleCommand(
                command_id=expected_scenario_command_id(
                    tenant_id=principal.tenant_id,
                    proposal_ref=proposal_ref,
                    authorization_ref=authorization_ref,
                ),
                tenant_id=principal.tenant_id,
                operation=operation,
                scenario_ref=scenario_ref,
                expected_revision=expected_revision,
                proposal_ref=proposal_ref,
                authorization_ref=authorization_ref,
                idempotency_key=idempotency_key,
                deadline_at=requested_at + self._command_ttl,
            )
            return ScenarioLifecycleExecution(
                proposal=proposal,
                authorization=authorization,
                command=command,
            )
        except ScenarioLifecycleServiceError:
            raise
        except (TypeError, ValueError, ValidationError) as exc:
            raise ScenarioLifecycleRejected("scenario lifecycle request was rejected") from exc

    def _store(self, principal: ScenarioAdminPrincipal) -> ScenarioLifecycleMutationStore:
        store = self._store_factory(principal.tenant_id)
        if store.tenant_id != principal.tenant_id:
            raise ScenarioLifecycleUnavailable("scenario store tenant scope does not match")
        return store

    @staticmethod
    def _require_record_scope(
        principal: ScenarioAdminPrincipal,
        record: ScenarioVersionRecord,
        *,
        lane: ScenarioRuntimeLane,
    ) -> None:
        if (
            not isinstance(record, ScenarioVersionRecord)
            or record.tenant_id != principal.tenant_id
            or record.lane != lane
        ):
            raise ScenarioLifecycleUnavailable("scenario record crossed tenant scope")

    @staticmethod
    def _require_receipt(
        execution: ScenarioLifecycleExecution,
        receipt: ScenarioLifecycleReceipt,
    ) -> None:
        command = execution.command
        if not isinstance(receipt, ScenarioLifecycleReceipt):
            raise ScenarioLifecycleUnavailable("scenario store returned no strict receipt")
        if (
            receipt.tenant_id != command.tenant_id
            or receipt.command_ref != command.to_ref()
            or receipt.operation != command.operation
            or receipt.scenario_ref != command.scenario_ref
            or receipt.idempotency_key != command.idempotency_key
        ):
            raise ScenarioLifecycleUnavailable("scenario receipt contradicts its command")


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ScenarioLifecycleRejected("scenario lifecycle clock must be timezone-aware")
    return value.astimezone(UTC)
