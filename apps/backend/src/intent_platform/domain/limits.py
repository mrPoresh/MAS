from __future__ import annotations

from typing import Annotated, ClassVar

from pydantic import Field, model_validator

from .base import ContractModel


class ExecutionLimits(ContractModel):
    """Per-run limits constrained by non-overridable platform ceilings."""

    PLATFORM_MAX_INTENTS: ClassVar[int] = 3
    PLATFORM_MAX_READ_CALLS: ClassVar[int] = 4
    PLATFORM_MAX_PARALLEL_READS: ClassVar[int] = 4
    PLATFORM_MAX_MODEL_CALLS: ClassVar[int] = 2
    PLATFORM_MAX_STATE_CHANGES: ClassVar[int] = 1
    PLATFORM_MAX_QUIET_SECONDS: ClassVar[float] = 2.0
    PLATFORM_MAX_HARD_SECONDS: ClassVar[float] = 8.0
    PLATFORM_MAX_MESSAGES: ClassVar[int] = 10
    PLATFORM_MAX_CHARACTERS: ClassVar[int] = 12_000

    max_intents: Annotated[int, Field(ge=1, le=PLATFORM_MAX_INTENTS)] = 3
    max_read_tool_calls: Annotated[int, Field(ge=1, le=PLATFORM_MAX_READ_CALLS)] = 4
    max_parallel_read_tools: Annotated[
        int, Field(ge=1, le=PLATFORM_MAX_PARALLEL_READS)
    ] = 4
    max_model_calls: Annotated[int, Field(ge=1, le=PLATFORM_MAX_MODEL_CALLS)] = 2
    max_state_changing_actions: Annotated[
        int, Field(ge=0, le=PLATFORM_MAX_STATE_CHANGES)
    ] = 1
    quiet_window_seconds: Annotated[
        float, Field(gt=0.0, le=PLATFORM_MAX_QUIET_SECONDS)
    ] = 2.0
    hard_window_seconds: Annotated[
        float, Field(gt=0.0, le=PLATFORM_MAX_HARD_SECONDS)
    ] = 8.0
    max_messages: Annotated[int, Field(ge=1, le=PLATFORM_MAX_MESSAGES)] = 10
    max_characters: Annotated[
        int, Field(ge=1, le=PLATFORM_MAX_CHARACTERS)
    ] = 12_000

    @model_validator(mode="after")
    def validate_related_limits(self) -> "ExecutionLimits":
        if self.max_parallel_read_tools > self.max_read_tool_calls:
            raise ValueError("parallel read limit cannot exceed total read-call limit")
        if self.quiet_window_seconds >= self.hard_window_seconds:
            raise ValueError("quiet window must be shorter than hard window")
        return self
