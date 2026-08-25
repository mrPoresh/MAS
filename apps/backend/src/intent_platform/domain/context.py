from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StringConstraints, field_validator, model_validator

from .base import ContractModel, Fingerprint, OpaqueId, UtcDateTime, VersionedRef
from .enums import ActionName, TurnCloseReason
from .limits import ExecutionLimits

ModelInputMode = Literal["legacy", "shadow", "contextual"]


class ActionBindingLock(ContractModel):
    """Pinned relationship between a logical action and its concrete executor."""

    action: ActionName
    action_ref: VersionedRef
    binding_ref: VersionedRef
    executor_ref: VersionedRef

    @model_validator(mode="after")
    def validate_reference_kinds(self) -> ActionBindingLock:
        if self.action_ref.kind != "action":
            raise ValueError("action binding must reference an action")
        if self.binding_ref.kind != "action-binding":
            raise ValueError("action binding must have kind action-binding")
        if self.executor_ref.kind != "executor":
            raise ValueError("action binding must reference an executor")
        return self


class DependencyLock(ContractModel):
    scenario: VersionedRef
    prompt_bundle: VersionedRef
    model_profile: VersionedRef
    policies: tuple[VersionedRef, ...] = ()
    tools: tuple[VersionedRef, ...] = ()
    verifiers: tuple[VersionedRef, ...] = ()
    authenticators: tuple[VersionedRef, ...] = ()
    approval_roles: tuple[OpaqueId, ...] = ()
    actions: tuple[VersionedRef, ...] = ()
    action_bindings: tuple[ActionBindingLock, ...] = ()

    @model_validator(mode="after")
    def reject_duplicate_refs(self) -> DependencyLock:
        refs = (
            (self.scenario, self.prompt_bundle, self.model_profile)
            + self.policies
            + self.tools
            + self.verifiers
            + self.authenticators
            + self.actions
        )
        keys = [(ref.kind, ref.definition_id, ref.version) for ref in refs]
        if len(keys) != len(set(keys)):
            raise ValueError("dependency lock contains duplicate versioned references")
        expected_kinds = {
            "scenario": (self.scenario,),
            "prompt": (self.prompt_bundle,),
            "model": (self.model_profile,),
            "policy": self.policies,
            "tool": self.tools,
            "verifier": self.verifiers,
            "authenticator": self.authenticators,
            "action": self.actions,
        }
        for expected_kind, typed_refs in expected_kinds.items():
            if any(ref.kind != expected_kind for ref in typed_refs):
                raise ValueError(f"dependency lock contains an invalid {expected_kind} ref")
        binding_keys = [
            (
                binding.binding_ref.kind,
                binding.binding_ref.definition_id,
                binding.binding_ref.version,
            )
            for binding in self.action_bindings
        ]
        if len(binding_keys) != len(set(binding_keys)):
            raise ValueError("dependency lock contains duplicate action bindings")
        if any(binding.action_ref not in self.actions for binding in self.action_bindings):
            raise ValueError("action binding references an action outside the dependency lock")
        if len(self.approval_roles) != len(set(self.approval_roles)):
            raise ValueError("dependency lock contains duplicate approval roles")
        return self


class InboundEnvelope(ContractModel):
    tenant_id: OpaqueId
    source: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,63}$")]
    source_language: Annotated[
        str, StringConstraints(pattern=r"^[a-z]{2}(?:-[A-Z]{2})?$")
    ]
    source_event_id: OpaqueId
    conversation_key: OpaqueId
    trusted_lookup_email: Annotated[
        str | None,
        StringConstraints(strip_whitespace=True, min_length=3, max_length=320),
    ] = None
    message_text: Annotated[str, StringConstraints(min_length=1, max_length=12_000)]
    received_at: UtcDateTime
    idempotency_key: OpaqueId

    @field_validator("trusted_lookup_email")
    @classmethod
    def validate_email_shape(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value.count("@") != 1 or value.startswith("@") or value.endswith("@"):
            raise ValueError("trusted lookup email has invalid shape")
        return value


class MessageRecord(ContractModel):
    tenant_id: OpaqueId
    message_id: OpaqueId
    conversation_id: OpaqueId
    source_event_id: OpaqueId
    sequence: Annotated[int, Field(ge=1)]
    text: Annotated[str, StringConstraints(min_length=1, max_length=12_000)]
    received_at: UtcDateTime


class TurnSnapshot(ContractModel):
    tenant_id: OpaqueId
    conversation_id: OpaqueId
    turn_id: OpaqueId
    conversation_revision: Annotated[int, Field(ge=1)]
    high_watermark: Annotated[int, Field(ge=1)]
    message_ids: Annotated[tuple[OpaqueId, ...], Field(min_length=1, max_length=10)]
    text: Annotated[str, StringConstraints(min_length=1, max_length=12_000)]
    closed_at: UtcDateTime
    close_reason: TurnCloseReason

    @model_validator(mode="after")
    def validate_snapshot(self) -> TurnSnapshot:
        if len(self.message_ids) != len(set(self.message_ids)):
            raise ValueError("turn snapshot cannot contain duplicate message ids")
        if self.high_watermark > self.conversation_revision:
            raise ValueError("high watermark cannot exceed conversation revision")
        return self


class RunContext(ContractModel):
    tenant_id: OpaqueId
    subject_id: OpaqueId
    conversation_id: OpaqueId
    turn_id: OpaqueId
    turn_fingerprint: Fingerprint
    # These fields are absent only while a sealed turn is being prepared, or
    # when decoding a pre-contextual run. Every new run must bind both values
    # before its budget is initialized or Understanding is invoked.
    model_input_mode: ModelInputMode | None = None
    model_input_fingerprint: Fingerprint | None = None
    run_id: OpaqueId
    conversation_revision: Annotated[int, Field(ge=1)]
    subject_revision: Annotated[int, Field(ge=0)]
    scenario_ref: VersionedRef
    dependency_lock: DependencyLock
    limits: ExecutionLimits = ExecutionLimits()
    deadline_at: UtcDateTime

    @model_validator(mode="after")
    def scenario_must_be_pinned(self) -> RunContext:
        if self.scenario_ref != self.dependency_lock.scenario:
            raise ValueError("run scenario must match the pinned dependency lock")
        if (self.model_input_mode is None) != (self.model_input_fingerprint is None):
            raise ValueError("model input mode and fingerprint must move together")
        return self
