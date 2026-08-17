from __future__ import annotations

from typing import Annotated

from pydantic import Field, StringConstraints, model_validator

from .base import ArtifactModel, ArtifactRef, JsonScalar, OpaqueId, VersionedRef
from .enums import ReadCallStatus


class ReadArgument(ArtifactModel):
    name: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,63}$")]
    value: JsonScalar


class ReadCallSpec(ArtifactModel):
    call_id: OpaqueId
    tool_ref: VersionedRef
    purpose: Annotated[str, StringConstraints(min_length=1, max_length=240)]
    arguments: tuple[ArtifactRef, ...] = ()
    depends_on: tuple[OpaqueId, ...] = ()
    timeout_ms: Annotated[int, Field(ge=1, le=30_000)] = 5_000
    output_limit_bytes: Annotated[int, Field(ge=1, le=1_000_000)] = 64_000


class ReadPlan(ArtifactModel):
    calls: Annotated[tuple[ReadCallSpec, ...], Field(min_length=1, max_length=4)]
    max_parallelism: Annotated[int, Field(ge=1, le=4)] = 1

    @model_validator(mode="after")
    def validate_graph(self) -> "ReadPlan":
        call_ids = [call.call_id for call in self.calls]
        if len(call_ids) != len(set(call_ids)):
            raise ValueError("read plan call ids must be unique")
        known = set(call_ids)
        graph: dict[str, tuple[str, ...]] = {}
        for call in self.calls:
            if call.call_id in call.depends_on:
                raise ValueError("read call cannot depend on itself")
            if any(dependency not in known for dependency in call.depends_on):
                raise ValueError("read call depends on an unknown call")
            graph[call.call_id] = call.depends_on

        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(call_id: str) -> None:
            if call_id in visiting:
                raise ValueError("read plan must be acyclic")
            if call_id in visited:
                return
            visiting.add(call_id)
            for dependency in graph[call_id]:
                visit(dependency)
            visiting.remove(call_id)
            visited.add(call_id)

        for call_id in call_ids:
            visit(call_id)
        if self.max_parallelism > len(self.calls):
            raise ValueError("parallelism cannot exceed number of calls")
        return self


class ReadCallResult(ArtifactModel):
    call_id: OpaqueId
    tool_ref: VersionedRef
    status: ReadCallStatus
    evidence_refs: tuple[ArtifactRef, ...] = ()
    error_code: str | None = None
    duration_ms: Annotated[int, Field(ge=0)]
