from __future__ import annotations

from typing import Annotated

from pydantic import Field, model_validator

from .base import ArtifactModel, ArtifactRef, ContractModel, ReasonCode
from .enums import RunStatus
from .state_machine import TERMINAL_STATUSES


class RunUsage(ContractModel):
    """Cumulative, persisted counters for a single run."""

    model_calls: Annotated[int, Field(ge=0)] = 0
    read_tool_calls: Annotated[int, Field(ge=0)] = 0
    max_parallel_reads_observed: Annotated[int, Field(ge=0)] = 0
    state_changing_actions: Annotated[int, Field(ge=0)] = 0
    input_messages: Annotated[int, Field(ge=0)] = 0
    input_characters: Annotated[int, Field(ge=0)] = 0


class RunCheckpoint(ArtifactModel):
    status: RunStatus
    run_revision: Annotated[int, Field(ge=0)]
    usage: RunUsage = RunUsage()
    understanding_ref: ArtifactRef | None = None
    read_plan_ref: ArtifactRef | None = None
    evidence_refs: tuple[ArtifactRef, ...] = ()
    verification_ref: ArtifactRef | None = None
    proposal_ref: ArtifactRef | None = None
    authorization_ref: ArtifactRef | None = None
    approval_ref: ArtifactRef | None = None
    command_ref: ArtifactRef | None = None
    receipt_refs: tuple[ArtifactRef, ...] = ()
    terminal_reason: ReasonCode | None = None

    @model_validator(mode="after")
    def validate_checkpoint_shape(self) -> "RunCheckpoint":
        expected_kinds = {
            "understanding_ref": "understanding_result",
            "read_plan_ref": "read_plan",
            "verification_ref": "verification_result",
            "proposal_ref": "action_proposal",
            "authorization_ref": "authorization_record",
            "approval_ref": "approval_record",
            "command_ref": "action_command",
        }
        for field_name, expected_kind in expected_kinds.items():
            artifact_ref = getattr(self, field_name)
            if artifact_ref is None:
                continue
            if (
                artifact_ref.tenant_id != self.meta.tenant_id
                or artifact_ref.run_id != self.meta.run_id
            ):
                raise ValueError(f"{field_name} is outside checkpoint scope")
            if artifact_ref.artifact_kind != expected_kind:
                raise ValueError(f"{field_name} has unexpected artifact kind")
        for evidence_ref in self.evidence_refs:
            if (
                evidence_ref.tenant_id != self.meta.tenant_id
                or evidence_ref.run_id != self.meta.run_id
            ):
                raise ValueError("Evidence reference is outside checkpoint scope")
            if evidence_ref.artifact_kind != "evidence_item":
                raise ValueError("evidence_refs must contain only Evidence items")
        evidence_keys = [
            (
                ref.tenant_id,
                ref.run_id,
                ref.artifact_id,
                ref.fingerprint,
            )
            for ref in self.evidence_refs
        ]
        if len(evidence_keys) != len(set(evidence_keys)):
            raise ValueError("checkpoint cannot repeat Evidence references")
        for receipt_ref in self.receipt_refs:
            if (
                receipt_ref.tenant_id != self.meta.tenant_id
                or receipt_ref.run_id != self.meta.run_id
            ):
                raise ValueError("receipt reference is outside checkpoint scope")
            if receipt_ref.artifact_kind != "execution_receipt":
                raise ValueError("receipt_refs must contain only execution receipts")
        receipt_keys = [
            (
                ref.tenant_id,
                ref.run_id,
                ref.artifact_id,
                ref.fingerprint,
            )
            for ref in self.receipt_refs
        ]
        if len(receipt_keys) != len(set(receipt_keys)):
            raise ValueError("checkpoint cannot repeat receipt references")
        if self.authorization_ref is not None and self.proposal_ref is None:
            raise ValueError("authorization checkpoint requires a proposal")
        if self.approval_ref is not None and self.authorization_ref is None:
            raise ValueError("approval checkpoint requires an authorization")
        if self.command_ref is not None and self.authorization_ref is None:
            raise ValueError("command checkpoint requires an authorization")
        if self.receipt_refs and self.command_ref is None:
            raise ValueError("receipt checkpoint requires a command")
        if self.proposal_ref is not None and self.verification_ref is None:
            raise ValueError("proposal checkpoint requires verification")

        requirements: dict[RunStatus, tuple[str, ...]] = {
            RunStatus.INFERRED: ("understanding_ref",),
            RunStatus.RETRIEVING: ("understanding_ref", "read_plan_ref"),
            RunStatus.EVIDENCE_READY: ("read_plan_ref", "evidence_refs"),
            RunStatus.VERIFIED: ("verification_ref",),
            RunStatus.PROPOSED: ("verification_ref", "proposal_ref"),
            RunStatus.AWAITING_APPROVAL: (
                "verification_ref",
                "proposal_ref",
                "authorization_ref",
            ),
            RunStatus.AUTHORIZED: (
                "verification_ref",
                "proposal_ref",
                "authorization_ref",
            ),
            RunStatus.COMMAND_READY: (
                "verification_ref",
                "proposal_ref",
                "authorization_ref",
                "command_ref",
            ),
            RunStatus.EXECUTING: (
                "verification_ref",
                "proposal_ref",
                "authorization_ref",
                "command_ref",
            ),
            RunStatus.RECONCILING: ("command_ref", "receipt_refs"),
        }
        for field_name in requirements.get(self.status, ()):
            if not getattr(self, field_name):
                raise ValueError(f"{self.status} checkpoint requires {field_name}")
        if self.status == RunStatus.COMPLETED and self.command_ref and not self.receipt_refs:
            raise ValueError("completed action run requires a receipt")
        if self.status in TERMINAL_STATUSES and self.terminal_reason is None:
            raise ValueError("terminal checkpoint requires a reason code")
        if self.status not in TERMINAL_STATUSES and self.terminal_reason is not None:
            raise ValueError("non-terminal checkpoint cannot have a terminal reason")
        return self
