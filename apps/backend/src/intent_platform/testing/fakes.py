from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from intent_platform.domain.base import Fingerprint, OpaqueId, VersionedRef
from intent_platform.domain.context import RunContext
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.domain.inference import UnderstandingResult
from intent_platform.domain.invariants import (
    assert_artifact_scope,
    assert_receipt_chain,
    assert_understanding_budget,
)
from intent_platform.domain.retrieval import ReadCallResult, ReadCallSpec


class ScriptExhaustedError(LookupError):
    """Raised when a deterministic fake receives an unscripted call."""


class FakeContractError(ValueError):
    """Raised when a scripted response does not match the requested contract."""


@dataclass(frozen=True, slots=True)
class ModelInvocation:
    tenant_id: OpaqueId
    run_id: OpaqueId
    turn_fingerprint: Fingerprint
    text: str


@dataclass(frozen=True, slots=True)
class ReadInvocation:
    tenant_id: OpaqueId
    run_id: OpaqueId
    call_id: OpaqueId
    tool_ref: VersionedRef


@dataclass(frozen=True, slots=True)
class ExecutionInvocation:
    tenant_id: OpaqueId
    run_id: OpaqueId
    command_id: OpaqueId
    command_fingerprint: Fingerprint
    idempotency_key: OpaqueId


class FakeModel:
    """Return immutable understanding artifacts from an ordered script."""

    def __init__(
        self,
        responses: Iterable[UnderstandingResult | Exception],
    ) -> None:
        self._responses = deque(responses)
        self._calls: list[ModelInvocation] = []

    @property
    def calls(self) -> tuple[ModelInvocation, ...]:
        return tuple(self._calls)

    def understand(self, context: RunContext, text: str) -> UnderstandingResult:
        self._calls.append(
            ModelInvocation(
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                turn_fingerprint=context.turn_fingerprint,
                text=text,
            )
        )
        if not self._responses:
            raise ScriptExhaustedError("fake model has no response for this invocation")
        scripted = self._responses.popleft()
        if isinstance(scripted, Exception):
            raise scripted
        try:
            assert_understanding_budget(context, scripted)
        except ValueError as error:
            raise FakeContractError("fake model response violates the run contract") from error
        return scripted


class FakeReadTool:
    """Return results by call ID so scheduling order cannot change test outcomes."""

    def __init__(
        self,
        responses: Mapping[str, ReadCallResult | Exception],
    ) -> None:
        self._responses = dict(responses)
        self._calls: list[ReadInvocation] = []

    @property
    def calls(self) -> tuple[ReadInvocation, ...]:
        return tuple(self._calls)

    def read(self, context: RunContext, call: ReadCallSpec) -> ReadCallResult:
        self._calls.append(
            ReadInvocation(
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                call_id=call.call_id,
                tool_ref=call.tool_ref,
            )
        )
        if call.tool_ref not in context.dependency_lock.tools:
            raise FakeContractError("fake read call uses an unpinned tool")
        if call.call_id not in self._responses:
            raise ScriptExhaustedError(
                f"fake read tool has no response for call {call.call_id!r}"
            )
        scripted = self._responses[call.call_id]
        if isinstance(scripted, Exception):
            raise scripted
        try:
            assert_artifact_scope(context, call, scripted)
        except ValueError as error:
            raise FakeContractError("fake read response is outside the run scope") from error
        if scripted.call_id != call.call_id:
            raise FakeContractError("fake read response has another call ID")
        if scripted.tool_ref != call.tool_ref:
            raise FakeContractError("fake read response has another tool version")
        return scripted


class FakeExecutor:
    """A scripted executor with deterministic, retry-safe idempotency behavior."""

    def __init__(
        self,
        responses: Mapping[str, ExecutionReceipt | Exception],
    ) -> None:
        self._responses = dict(responses)
        self._calls: list[ExecutionInvocation] = []
        self._command_fingerprints: dict[str, Fingerprint] = {}

    @property
    def calls(self) -> tuple[ExecutionInvocation, ...]:
        return tuple(self._calls)

    def execute(self, context: RunContext, command: ActionCommand) -> ExecutionReceipt:
        command_fingerprint = command.canonical_fingerprint()
        self._calls.append(
            ExecutionInvocation(
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                command_id=command.command_id,
                command_fingerprint=command_fingerprint,
                idempotency_key=command.idempotency_key,
            )
        )
        prior_fingerprint = self._command_fingerprints.setdefault(
            command.idempotency_key,
            command_fingerprint,
        )
        if prior_fingerprint != command_fingerprint:
            raise FakeContractError(
                "idempotency key was reused for a different command artifact"
            )
        if command.idempotency_key not in self._responses:
            raise ScriptExhaustedError(
                "fake executor has no response for this idempotency key"
            )
        scripted = self._responses[command.idempotency_key]
        if isinstance(scripted, Exception):
            raise scripted
        try:
            assert_receipt_chain(context, command, scripted)
        except ValueError as error:
            raise FakeContractError("fake receipt violates the command contract") from error
        return scripted
