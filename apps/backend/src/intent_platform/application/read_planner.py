from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Protocol

from pydantic import Field, model_validator

from intent_platform.domain.base import (
    ArtifactMeta,
    ArtifactRef,
    ContractModel,
    OpaqueId,
    VersionedRef,
    fingerprint_text,
)
from intent_platform.domain.context import RunContext
from intent_platform.domain.enums import IntentId
from intent_platform.domain.inference import UnderstandingResult
from intent_platform.domain.invariants import (
    assert_read_plan_budget,
    assert_understanding_budget,
)
from intent_platform.domain.limits import ExecutionLimits
from intent_platform.domain.retrieval import ReadCallSpec, ReadPlan
from intent_platform.domain.scenarios import (
    ReadToolDefinition,
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
    ScenarioReadBinding,
)


class ScenarioResolutionError(LookupError):
    """A pinned scenario cannot safely back the current run."""


class ReadPlanningError(ValueError):
    """A scenario cannot produce a bounded, allowlisted read plan."""


class ScenarioRepository(Protocol):
    def get_pinned(
        self,
        *,
        tenant_id: str,
        scenario_ref: VersionedRef,
    ) -> ScenarioDefinition | None: ...


class ReadToolDefinitionLookup(Protocol):
    def definition_for(self, tool_ref: VersionedRef) -> ReadToolDefinition | None: ...


class PlannedReadContract(ContractModel):
    call_id: OpaqueId
    intent_id: IntentId
    binding_ids: Annotated[
        tuple[OpaqueId, ...],
        Field(min_length=1, max_length=ExecutionLimits.PLATFORM_MAX_READ_CALLS),
    ]
    input_schema_ref: VersionedRef
    output_schema_ref: VersionedRef

    @model_validator(mode="after")
    def validate_contract(self) -> PlannedReadContract:
        if len(self.binding_ids) != len(set(self.binding_ids)):
            raise ValueError("planned read contract cannot repeat a binding id")
        if self.input_schema_ref.kind != "tool-input-schema":
            raise ValueError("planned read contract must pin an input schema")
        if self.output_schema_ref.kind != "tool-output-schema":
            raise ValueError("planned read contract must pin an output schema")
        return self


class PlannedReadBatch(ContractModel):
    """Existing ReadPlan plus the immutable intent/schema ownership it omits."""

    plan: ReadPlan
    contracts: Annotated[
        tuple[PlannedReadContract, ...],
        Field(min_length=1, max_length=ExecutionLimits.PLATFORM_MAX_READ_CALLS),
    ]

    @model_validator(mode="after")
    def align_contracts_with_plan(self) -> PlannedReadBatch:
        plan_ids = tuple(call.call_id for call in self.plan.calls)
        contract_ids = tuple(contract.call_id for contract in self.contracts)
        if plan_ids != contract_ids:
            raise ValueError("planned read contracts must match read-plan order exactly")
        return self


class ScenarioResolver:
    def __init__(self, repository: ScenarioRepository) -> None:
        self._repository = repository

    def resolve(
        self,
        context: RunContext,
        understanding: UnderstandingResult,
    ) -> ScenarioDefinition:
        try:
            assert_understanding_budget(context, understanding)
        except ValueError as exc:
            raise ScenarioResolutionError(
                "understanding is outside the pinned run contract"
            ) from exc
        scenario = self._repository.get_pinned(
            tenant_id=context.tenant_id,
            scenario_ref=context.scenario_ref,
        )
        if scenario is None:
            raise ScenarioResolutionError("pinned scenario version was not found")
        _require_resolvable_scenario(context, understanding, scenario)
        return scenario


class ReadPlanner:
    def __init__(self, tool_definitions: ReadToolDefinitionLookup) -> None:
        self._tool_definitions = tool_definitions

    def plan(
        self,
        context: RunContext,
        understanding: UnderstandingResult,
        scenario: ScenarioDefinition,
        *,
        created_at: datetime,
        arguments_by_binding: Mapping[str, tuple[ArtifactRef, ...]] | None = None,
    ) -> PlannedReadBatch:
        try:
            assert_understanding_budget(context, understanding)
        except ValueError as exc:
            raise ReadPlanningError("understanding is outside the run contract") from exc
        try:
            _require_resolvable_scenario(context, understanding, scenario)
        except ScenarioResolutionError as exc:
            raise ReadPlanningError(str(exc)) from exc

        supplied_arguments = dict(arguments_by_binding or {})
        all_binding_ids = {binding.binding_id for binding in scenario.read_bindings}
        unknown_argument_bindings = set(supplied_arguments) - all_binding_ids
        if unknown_argument_bindings:
            raise ReadPlanningError("arguments were supplied for an unknown read binding")

        understood_intents = {hypothesis.intent_id for hypothesis in understanding.intents}
        selected = [
            binding
            for binding in scenario.read_bindings
            if binding.intent_id in understood_intents
        ]
        if not selected:
            raise ReadPlanningError("scenario has no reads for the understood intents")
        selected_ids = {binding.binding_id for binding in selected}
        if any(
            dependency not in selected_ids
            for binding in selected
            for dependency in binding.depends_on
        ):
            raise ReadPlanningError("selected read depends on an unselected binding")

        arguments: dict[str, tuple[ArtifactRef, ...]] = {}
        for binding in selected:
            definition = self._tool_definitions.definition_for(binding.tool_ref)
            if definition is None:
                raise ReadPlanningError("scenario references a tool outside the registry")
            _validate_binding_definition(
                context=context,
                binding=binding,
                definition=definition,
            )
            binding_arguments = supplied_arguments.get(binding.binding_id, ())
            _validate_arguments(context, binding, binding_arguments)
            arguments[binding.binding_id] = binding_arguments

        drafts_by_binding: dict[str, _PlannedCallDraft] = {}
        drafts_by_signature: dict[str, _PlannedCallDraft] = {}
        selected_by_depth = sorted(
            enumerate(selected),
            key=lambda item: (bool(item[1].depends_on), item[0]),
        )
        for original_index, binding in selected_by_depth:
            dependency_drafts = tuple(
                drafts_by_binding[dependency_id]
                for dependency_id in binding.depends_on
            )
            dependency_call_ids = tuple(
                draft.call_id
                for draft in sorted(
                    set(dependency_drafts),
                    key=lambda item: item.first_index,
                )
            )
            signature = _read_signature(
                binding,
                arguments[binding.binding_id],
                dependency_call_ids,
            )
            draft = drafts_by_signature.get(signature)
            if draft is None:
                draft = _PlannedCallDraft(
                    signature=signature,
                    call_id=f"read-{signature[:32]}",
                    first_index=original_index,
                    binding=binding,
                    arguments=arguments[binding.binding_id],
                    depends_on=dependency_call_ids,
                    binding_ids=[binding.binding_id],
                )
                drafts_by_signature[signature] = draft
            else:
                draft.binding_ids.append(binding.binding_id)
            drafts_by_binding[binding.binding_id] = draft

        drafts = sorted(
            set(drafts_by_binding.values()),
            key=lambda item: (bool(item.depends_on), item.first_index),
        )
        if len(drafts) > context.limits.max_read_tool_calls:
            raise ReadPlanningError("coalesced read plan exceeds the run read-call budget")

        calls = tuple(
            _build_call(context, draft, created_at=created_at) for draft in drafts
        )
        root_count = sum(not draft.depends_on for draft in drafts)
        dependent_count = len(drafts) - root_count
        largest_wave = max(root_count, dependent_count, 1)
        max_parallelism = min(
            largest_wave,
            context.limits.max_parallel_read_tools,
        )
        plan_fingerprint = fingerprint_text(
            "\x1f".join(
                (
                    context.run_id,
                    scenario.scenario_ref.canonical_fingerprint(),
                    understanding.canonical_fingerprint(),
                    *(draft.signature for draft in drafts),
                )
            )
        )
        plan = ReadPlan(
            meta=ArtifactMeta(
                artifact_id=f"read-plan-{plan_fingerprint[:32]}",
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                created_at=created_at,
            ),
            calls=calls,
            max_parallelism=max_parallelism,
        )
        try:
            assert_read_plan_budget(context, plan)
        except ValueError as exc:
            raise ReadPlanningError("read plan violates the pinned run budget") from exc

        contracts = tuple(
            PlannedReadContract(
                call_id=draft.call_id,
                intent_id=draft.binding.intent_id,
                binding_ids=tuple(draft.binding_ids),
                input_schema_ref=draft.binding.input_schema_ref,
                output_schema_ref=draft.binding.output_schema_ref,
            )
            for draft in drafts
        )
        return PlannedReadBatch(plan=plan, contracts=contracts)


@dataclass(eq=False, slots=True)
class _PlannedCallDraft:
    signature: str
    call_id: str
    first_index: int
    binding: ScenarioReadBinding
    arguments: tuple[ArtifactRef, ...]
    depends_on: tuple[str, ...]
    binding_ids: list[str]


def _require_resolvable_scenario(
    context: RunContext,
    understanding: UnderstandingResult,
    scenario: ScenarioDefinition,
) -> None:
    if scenario.tenant_id != context.tenant_id:
        raise ScenarioResolutionError("scenario crossed tenant scope")
    if scenario.scenario_ref != context.scenario_ref:
        raise ScenarioResolutionError("repository returned another scenario version")
    if scenario.dependency_lock != context.dependency_lock:
        raise ScenarioResolutionError("scenario dependency lock differs from the run pin")
    if scenario.lifecycle_status != ScenarioLifecycleStatus.ACTIVE:
        raise ScenarioResolutionError("pinned scenario is not active")
    if scenario.publication_status != ScenarioPublicationStatus.PUBLISHED:
        raise ScenarioResolutionError("pinned scenario is not published")
    intent_ids = tuple(hypothesis.intent_id for hypothesis in understanding.intents)
    if not intent_ids:
        raise ScenarioResolutionError("understanding has no scenario-resolvable intents")
    if len(intent_ids) > context.limits.max_intents:
        raise ScenarioResolutionError("understanding exceeds the run intent budget")
    if any(intent_id not in scenario.supported_intents for intent_id in intent_ids):
        raise ScenarioResolutionError("scenario does not cover every understood intent")


def _validate_binding_definition(
    *,
    context: RunContext,
    binding: ScenarioReadBinding,
    definition: ReadToolDefinition,
) -> None:
    if definition.tool_ref != binding.tool_ref:
        raise ReadPlanningError("registry returned another tool version")
    if (
        definition.input_schema_ref != binding.input_schema_ref
        or definition.output_schema_ref != binding.output_schema_ref
    ):
        raise ReadPlanningError("scenario tool schemas differ from the registry")
    if definition.input_artifact_kinds != binding.argument_artifact_kinds:
        raise ReadPlanningError("scenario tool input shape differs from the registry")
    if not definition.grants_access(
        tenant_id=context.tenant_id,
        purpose=binding.purpose,
    ):
        raise ReadPlanningError("tool is not granted for this tenant and purpose")


def _validate_arguments(
    context: RunContext,
    binding: ScenarioReadBinding,
    arguments: tuple[ArtifactRef, ...],
) -> None:
    argument_kinds = tuple(argument.artifact_kind for argument in arguments)
    if argument_kinds != binding.argument_artifact_kinds:
        raise ReadPlanningError("read arguments do not match the pinned input schema")
    if any(
        argument.tenant_id != context.tenant_id or argument.run_id != context.run_id
        for argument in arguments
    ):
        raise ReadPlanningError("read argument crossed tenant or run scope")


def _read_signature(
    binding: ScenarioReadBinding,
    arguments: tuple[ArtifactRef, ...],
    dependency_call_ids: tuple[str, ...],
) -> str:
    payload = {
        "intent_id": binding.intent_id.value,
        "tool_ref": binding.tool_ref.model_dump(mode="json"),
        "purpose": binding.purpose,
        "input_schema_ref": binding.input_schema_ref.model_dump(mode="json"),
        "output_schema_ref": binding.output_schema_ref.model_dump(mode="json"),
        "arguments": [argument.model_dump(mode="json") for argument in arguments],
        "depends_on": dependency_call_ids,
        "timeout_ms": binding.timeout_ms,
        "output_limit_bytes": binding.output_limit_bytes,
    }
    return fingerprint_text(
        json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    )


def _build_call(
    context: RunContext,
    draft: _PlannedCallDraft,
    *,
    created_at: datetime,
) -> ReadCallSpec:
    return ReadCallSpec(
        meta=ArtifactMeta(
            artifact_id=f"read-call-{draft.signature[:32]}",
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            created_at=created_at,
        ),
        call_id=draft.call_id,
        tool_ref=draft.binding.tool_ref,
        purpose=draft.binding.purpose,
        arguments=draft.arguments,
        depends_on=draft.depends_on,
        timeout_ms=draft.binding.timeout_ms,
        output_limit_bytes=draft.binding.output_limit_bytes,
    )
