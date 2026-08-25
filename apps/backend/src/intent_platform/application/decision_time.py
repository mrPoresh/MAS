from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from pydantic import TypeAdapter

from intent_platform.application.read_only_runtime import ReadOnlyRuntimeCompleted
from intent_platform.domain.base import ReasonCode, UtcDateTime
from intent_platform.domain.context import RunContext

Clock = Callable[[], datetime]

_UTC_DATETIME_ADAPTER = TypeAdapter(UtcDateTime)


def capture_post_runtime_decision_time(
    context: RunContext,
    runtime: ReadOnlyRuntimeCompleted,
    *,
    tick_at: datetime,
    clock: Clock,
) -> tuple[datetime, ReasonCode | None]:
    """Capture one trusted time after every runtime artifact already exists.

    Live execution and Simulator previews consume the same Evidence and verification
    contracts. They therefore share the same clock floor: no proposal or policy
    decision may predate the request tick or an artifact it consumes.
    """

    evidence_items = (
        runtime.read_execution.evidence_items
        if runtime.read_execution is not None
        else ()
    )
    runtime_floor = max(
        tick_at,
        runtime.outcome.verification.meta.created_at,
        runtime.outcome.response.meta.created_at,
        *(item.observed_at for item in evidence_items),
    )
    try:
        decision_at = _UTC_DATETIME_ADAPTER.validate_python(clock(), strict=True)
    except (TypeError, ValueError):
        return runtime_floor, "action_decision_clock_invalid"
    if decision_at < tick_at:
        return runtime_floor, "action_decision_clock_regressed"
    if decision_at < runtime_floor:
        return runtime_floor, "action_decision_clock_precedes_runtime_artifact"
    if decision_at >= context.deadline_at:
        return decision_at, "run_deadline_expired"
    return decision_at, None
