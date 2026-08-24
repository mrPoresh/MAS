from __future__ import annotations

import contextvars
import logging
import secrets
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

TraceId = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
SpanId = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{16}$")]
SequenceReservationId = Annotated[
    str,
    StringConstraints(pattern=r"^[a-f0-9]{32}$"),
]
OrderingLane = Annotated[
    str,
    StringConstraints(pattern=r"^[a-f0-9]{32}$"),
]
_MAX_ORDER_COMPONENT = 99_999_999_999_999_999_999


class TraceContext(BaseModel):
    """W3C-shaped opaque lineage carried as non-authoritative metadata."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: str = "1.1"
    trace_id: TraceId
    span_id: SpanId
    parent_span_id: SpanId | None = None
    sampled: bool = True
    sequence: Annotated[int, Field(ge=0)] = 0
    sequence_reservation_id: SequenceReservationId | None = None
    sequence_reserved_until: Annotated[int | None, Field(ge=1)] = None
    ordering_epoch: Annotated[int, Field(ge=0, le=_MAX_ORDER_COMPONENT)] = 0
    ordering_lane: OrderingLane | None = None
    lane_sequence: Annotated[int, Field(ge=0, le=_MAX_ORDER_COMPONENT)] = 0

    @model_validator(mode="after")
    def validate_sequence_reservation(self) -> TraceContext:
        if (self.sequence_reservation_id is None) != (self.sequence_reserved_until is None):
            raise ValueError("sequence reservation id and ceiling must appear together")
        if (
            self.sequence_reserved_until is not None
            and self.sequence > self.sequence_reserved_until
        ):
            raise ValueError("trace sequence cannot exceed its reserved ceiling")
        if self.ordering_lane is None:
            if self.ordering_epoch != 0 or self.lane_sequence != 0:
                raise ValueError("an unowned trace cannot carry composite ordering state")
        elif self.ordering_epoch < 1 or self.lane_sequence < 1:
            raise ValueError("an owned trace requires a positive epoch and lane sequence")
        return self

    def child(self, *, span_id: str | None = None) -> TraceContext:
        return TraceContext(
            trace_id=self.trace_id,
            span_id=span_id or secrets.token_hex(8),
            parent_span_id=self.span_id,
            sampled=self.sampled,
            sequence=self.sequence,
            sequence_reservation_id=self.sequence_reservation_id,
            sequence_reserved_until=self.sequence_reserved_until,
            ordering_epoch=self.ordering_epoch,
            ordering_lane=self.ordering_lane,
            lane_sequence=self.lane_sequence,
        )


_CURRENT_TRACE: contextvars.ContextVar[TraceContext | None] = contextvars.ContextVar(
    "intent_platform_trace_context",
    default=None,
)
_INVALID_STORED_TRACE_LOCK = threading.Lock()
_INVALID_STORED_TRACE_REPORTED = False


def new_trace(*, trace_id: str | None = None, sampled: bool = True) -> TraceContext:
    return TraceContext(
        trace_id=trace_id or secrets.token_hex(16),
        span_id=secrets.token_hex(8),
        sampled=sampled,
    )


def current_trace() -> TraceContext | None:
    return _CURRENT_TRACE.get()


def advance_current_sequence(
    *,
    trace_id: str,
    sequence: int,
    reservation_id: str,
    reserved_until: int,
    ordering_epoch: int,
    ordering_lane: str,
    lane_sequence: int,
) -> None:
    """Advance the active lineage high-water without changing its span identity."""

    active = _CURRENT_TRACE.get()
    if active is None or active.trace_id != trace_id or sequence <= active.sequence:
        return
    _CURRENT_TRACE.set(
        active.model_copy(
            update={
                "sequence": sequence,
                "sequence_reservation_id": reservation_id,
                "sequence_reserved_until": reserved_until,
                "ordering_epoch": ordering_epoch,
                "ordering_lane": ordering_lane,
                "lane_sequence": lane_sequence,
            }
        )
    )


def decode_optional_trace_context(value: object) -> TraceContext | None:
    """Decode non-authoritative lineage without making storage reads fail.

    A malformed telemetry sidecar is dropped as a unit. Its value and provider
    exception are never logged, and one process emits at most one safe signal.
    """

    if value is None:
        return None
    if isinstance(value, TraceContext):
        return value
    try:
        if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
            raise TypeError("invalid optional trace context")
        return TraceContext.model_validate(
            {str(key): item for key, item in value.items()},
            strict=True,
        )
    except (TypeError, ValueError):
        _report_invalid_stored_trace_once()
        return None


def _report_invalid_stored_trace_once() -> None:
    global _INVALID_STORED_TRACE_REPORTED
    with _INVALID_STORED_TRACE_LOCK:
        if _INVALID_STORED_TRACE_REPORTED:
            return
        _INVALID_STORED_TRACE_REPORTED = True
    logging.getLogger("intent_platform.observability.trace").warning(
        "stored_trace_context_rejected status=degraded"
    )


@contextmanager
def activate_trace(context: TraceContext) -> Iterator[TraceContext]:
    if not isinstance(context, TraceContext):
        raise TypeError("trace context must be strict")
    previous = _CURRENT_TRACE.get()
    token = _CURRENT_TRACE.set(context)
    try:
        yield context
    finally:
        latest = _CURRENT_TRACE.get()
        _CURRENT_TRACE.reset(token)
        if (
            previous is not None
            and latest is not None
            and previous.trace_id == latest.trace_id
            and latest.sequence > previous.sequence
        ):
            _CURRENT_TRACE.set(
                previous.model_copy(
                    update={
                        "sequence": latest.sequence,
                        "sequence_reservation_id": latest.sequence_reservation_id,
                        "sequence_reserved_until": latest.sequence_reserved_until,
                        "ordering_epoch": latest.ordering_epoch,
                        "ordering_lane": latest.ordering_lane,
                        "lane_sequence": latest.lane_sequence,
                    }
                )
            )


def run_in_copied_context[T](function: Callable[..., T], /, *args: object) -> T:
    """Run a synchronous call with the submitter's contextvars.

    A fresh ``Context`` is required per call because one copied context cannot
    be entered concurrently by multiple executor threads.
    """

    context = contextvars.copy_context()
    return context.run(function, *args)


def bind_current_context[T](function: Callable[..., T], /, *args: object) -> Callable[[], T]:
    """Capture now and return a zero-argument callable safe to submit later."""

    context = contextvars.copy_context()

    def invoke() -> T:
        return context.run(function, *args)

    return invoke
