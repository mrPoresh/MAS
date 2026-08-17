from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from threading import Lock
from typing import Annotated, Protocol

from pydantic import Field, StringConstraints, field_validator, model_validator

from intent_platform.application.read_only_runtime import (
    ReadOnlyIntentRuntime,
    ReadOnlyRuntimeOutcome,
)
from intent_platform.domain.base import ContractModel, Fingerprint, OpaqueId, fingerprint_text
from intent_platform.domain.context import DependencyLock, RunContext

_LANGUAGE = re.compile(r"^[a-z]{2}(?:-[A-Z]{2})?$")
_MESSAGE_TEXT = Annotated[str, StringConstraints(min_length=1, max_length=12_000)]


class SimulatorServiceError(RuntimeError):
    """Safe base error for the experimental simulator boundary."""


class SimulatorUnavailableError(SimulatorServiceError):
    pass


class SimulatorConflictError(SimulatorServiceError):
    pass


class SimulatorSubjectNotFound(SimulatorServiceError):
    pass


class SimulationClaimDisposition(StrEnum):
    CLAIMED = "claimed"
    EXACT_REPLAY = "exact_replay"


class SimulationMessageRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"


class SimulationHistoryMessage(ContractModel):
    role: SimulationMessageRole
    text: _MESSAGE_TEXT

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        return _validate_message_text(value)


class SimulationTurnMessage(ContractModel):
    message_id: OpaqueId
    text: _MESSAGE_TEXT

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        return _validate_message_text(value)


class SimulationRequest(ContractModel):
    simulation_id: OpaqueId
    conversation_key: OpaqueId
    history: Annotated[tuple[SimulationHistoryMessage, ...], Field(max_length=10)] = ()
    turn_messages: Annotated[
        tuple[SimulationTurnMessage, ...],
        Field(min_length=1, max_length=10),
    ]

    @model_validator(mode="after")
    def validate_bounded_messages(self) -> SimulationRequest:
        message_ids = tuple(message.message_id for message in self.turn_messages)
        if len(message_ids) != len(set(message_ids)):
            raise ValueError("simulation turn cannot repeat a message id")
        if sum(len(message.text) for message in self.turn_messages) > 12_000:
            raise ValueError("simulation turn exceeds the character ceiling")
        if sum(len(message.text) for message in self.history) > 12_000:
            raise ValueError("simulation history exceeds the character ceiling")
        return self

    def canonical_model_input(self, *, expected_response_language: str) -> str:
        return json.dumps(
            {
                "expected_response_language": expected_response_language,
                "history": [
                    {"role": message.role.value, "text": message.text}
                    for message in self.history
                ],
                "current_user_turn": [
                    {"message_id": message.message_id, "text": message.text}
                    for message in self.turn_messages
                ],
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )


class SimulatorSubject(ContractModel):
    tenant_id: OpaqueId
    subject_id: OpaqueId
    revision: Annotated[int, Field(ge=0)]


class SimulatorIdentityPort(Protocol):
    def resolve_active(
        self,
        *,
        tenant_id: str,
        trusted_email: str,
    ) -> SimulatorSubject: ...


class RunBudgetInitializer(Protocol):
    def initialize_run(self, context: RunContext, created_at: datetime) -> None: ...


class RunBudgetFactory(Protocol):
    def for_tenant(self, tenant_id: str) -> RunBudgetInitializer: ...


class SimulationRunClaimPort(Protocol):
    def claim(
        self,
        *,
        tenant_id: str,
        simulation_id: str,
        request_fingerprint: Fingerprint,
    ) -> SimulationClaimDisposition: ...


class InMemorySimulationRunClaims:
    """Atomic process-local claim ledger used by deterministic tests and local demos."""

    def __init__(self) -> None:
        self._claims: dict[tuple[str, str], Fingerprint] = {}
        self._lock = Lock()

    def claim(
        self,
        *,
        tenant_id: str,
        simulation_id: str,
        request_fingerprint: Fingerprint,
    ) -> SimulationClaimDisposition:
        key = (tenant_id, simulation_id)
        with self._lock:
            existing = self._claims.get(key)
            if existing is None:
                self._claims[key] = request_fingerprint
                return SimulationClaimDisposition.CLAIMED
            if existing != request_fingerprint:
                raise SimulatorConflictError(
                    "simulation id was already used for another request"
                )
            return SimulationClaimDisposition.EXACT_REPLAY


class ReadOnlyRuntimeFactory(Protocol):
    def create(self, *, tenant_id: str, language: str) -> ReadOnlyIntentRuntime: ...


class DependencyLockFactory(Protocol):
    def __call__(self) -> DependencyLock: ...


class SimulatorRun(ContractModel):
    simulation_id: OpaqueId
    context: RunContext
    runtime: ReadOnlyRuntimeOutcome

    @model_validator(mode="after")
    def validate_scope(self) -> SimulatorRun:
        if (
            self.runtime.tenant_id != self.context.tenant_id
            or self.runtime.run_id != self.context.run_id
            or self.runtime.scenario_ref != self.context.scenario_ref
        ):
            raise ValueError("simulator runtime outcome crossed the pinned context")
        return self


class SimulatorServicePort(Protocol):
    def simulate(
        self,
        request: SimulationRequest,
        *,
        tenant_id: str,
        trusted_email: str,
        source_language: str,
        observed_at: datetime,
    ) -> SimulatorRun: ...


class ReadOnlySimulatorService:
    """Build an isolated run context and execute the read-only core synchronously."""

    def __init__(
        self,
        *,
        identity: SimulatorIdentityPort,
        budgets: RunBudgetFactory,
        claims: SimulationRunClaimPort,
        runtimes: ReadOnlyRuntimeFactory,
        dependency_lock_factory: DependencyLockFactory,
        deadline: timedelta = timedelta(seconds=60),
    ) -> None:
        if deadline <= timedelta(0) or deadline > timedelta(minutes=5):
            raise ValueError("simulator deadline must be in (0, 5 minutes]")
        self._identity = identity
        self._budgets = budgets
        self._claims = claims
        self._runtimes = runtimes
        self._dependency_lock_factory = dependency_lock_factory
        self._deadline = deadline

    def simulate(
        self,
        request: SimulationRequest,
        *,
        tenant_id: str,
        trusted_email: str,
        source_language: str,
        observed_at: datetime,
    ) -> SimulatorRun:
        try:
            return self._simulate(
                request,
                tenant_id=tenant_id,
                trusted_email=trusted_email,
                source_language=source_language,
                observed_at=observed_at,
            )
        except SimulatorServiceError:
            raise
        except Exception:
            raise SimulatorServiceError("simulation failed safely") from None

    def _simulate(
        self,
        request: SimulationRequest,
        *,
        tenant_id: str,
        trusted_email: str,
        source_language: str,
        observed_at: datetime,
    ) -> SimulatorRun:
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise SimulatorServiceError("simulator clock must be timezone-aware")
        if _LANGUAGE.fullmatch(source_language) is None:
            raise SimulatorServiceError("simulator source language is invalid")
        observed_at = observed_at.astimezone(UTC)
        subject = self._identity.resolve_active(
            tenant_id=tenant_id,
            trusted_email=trusted_email,
        )
        if subject.tenant_id != tenant_id:
            raise SimulatorServiceError("simulator identity crossed tenant scope")

        source_language_base = source_language.split("-", 1)[0]
        model_input = request.canonical_model_input(
            expected_response_language=source_language_base
        )
        turn_fingerprint = fingerprint_text(model_input)
        scope_seed = chr(31).join((tenant_id, request.simulation_id))
        run_id = f"sim-run-{fingerprint_text(scope_seed)[:32]}"
        conversation_id = (
            "sim-conversation-"
            f"{fingerprint_text(chr(31).join((tenant_id, request.conversation_key)))[:32]}"
        )
        turn_id = f"sim-turn-{fingerprint_text(run_id + chr(31) + turn_fingerprint)[:32]}"
        lock = self._dependency_lock_factory()
        context = RunContext(
            tenant_id=tenant_id,
            subject_id=subject.subject_id,
            conversation_id=conversation_id,
            turn_id=turn_id,
            turn_fingerprint=turn_fingerprint,
            run_id=run_id,
            conversation_revision=1,
            subject_revision=subject.revision,
            scenario_ref=lock.scenario,
            dependency_lock=lock,
            deadline_at=observed_at + self._deadline,
        )
        budget = self._budgets.for_tenant(tenant_id)
        try:
            budget.initialize_run(context, observed_at)
        except SimulatorConflictError:
            raise
        except SimulatorUnavailableError:
            raise
        except Exception as exc:
            raise SimulatorUnavailableError(
                "simulator run budget is unavailable"
            ) from exc
        request_fingerprint = fingerprint_text(
            chr(31).join(
                (
                    tenant_id,
                    subject.subject_id,
                    source_language_base,
                    request.canonical_fingerprint(),
                )
            )
        )
        disposition = self._claims.claim(
            tenant_id=tenant_id,
            simulation_id=request.simulation_id,
            request_fingerprint=request_fingerprint,
        )
        if disposition == SimulationClaimDisposition.EXACT_REPLAY:
            raise SimulatorConflictError(
                "simulation replay requires a new simulation id"
            )
        runtime = self._runtimes.create(
            tenant_id=tenant_id,
            language=source_language_base,
        )
        return SimulatorRun(
            simulation_id=request.simulation_id,
            context=context,
            runtime=runtime.run(context, model_input),
        )


def _validate_message_text(value: str) -> str:
    if not value.strip():
        raise ValueError("message text cannot be blank")
    if any(ord(character) < 32 and character not in "\t\n\r" for character in value):
        raise ValueError("message text contains unsupported control characters")
    return value
