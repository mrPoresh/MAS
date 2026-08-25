from __future__ import annotations

import logging
import secrets
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from time import monotonic
from typing import Annotated, Protocol

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_serializer,
    model_validator,
)

from .context import (
    TraceContext,
    activate_trace,
    advance_current_sequence,
    current_trace,
    new_trace,
)

SafeName = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,79}$"),
]
SafeId = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,159}$"),
]
SafeRef = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,319}$"),
]

REQUIRED_FLOW_STAGES = (
    "ingress",
    "identity",
    "persist",
    "assemble",
    "launch",
    "understand",
    "scenario_resolve",
    "read_plan",
    "read_execute",
    "verify",
    "propose",
    "authorize",
    "enqueue",
    "execute",
    "receipt",
    "reply_store",
    "delivery_projection",
)
_SEQUENCE_RESERVATION_SIZE = 1_000_000
_MAX_ORDER_COMPONENT = 99_999_999_999_999_999_999


class Severity(StrEnum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class FlowEvent(BaseModel):
    """Closed allowlist for operational metadata; there is no free-form payload."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: str = "1.1"
    timestamp: datetime
    severity: Severity
    service: SafeName
    environment: SafeName
    event: SafeName
    stage: SafeName
    status: SafeName
    reason_code: SafeName | None = None
    duration_ms: Annotated[float, Field(ge=0, le=86_400_000)] | None = None
    http_status: Annotated[int, Field(ge=100, le=599)] | None = None
    attempt: Annotated[int, Field(ge=0, le=1_000_000)] | None = None
    # Compatibility/navigation scalar. It is monotonic inside one recorder but
    # is not a distributed identity; use order_key for cross-owner ordering.
    sequence: Annotated[int, Field(ge=1)]
    ordering_epoch: Annotated[int, Field(ge=1, le=_MAX_ORDER_COMPONENT)]
    ordering_lane: Annotated[
        str,
        StringConstraints(pattern=r"^[a-f0-9]{32}$"),
    ]
    lane_sequence: Annotated[int, Field(ge=1, le=_MAX_ORDER_COMPONENT)]
    order_key: Annotated[
        str,
        StringConstraints(pattern=r"^[0-9]{20}/[a-f0-9]{32}/[0-9]{20}$"),
    ]
    message_count: Annotated[int, Field(ge=0, le=10)] | None = None
    history_message_count: Annotated[int, Field(ge=0, le=10)] | None = None
    current_turn_message_count: Annotated[int, Field(ge=0, le=10)] | None = None
    history_character_count: Annotated[int, Field(ge=0, le=12_000)] | None = None
    current_turn_character_count: Annotated[int, Field(ge=0, le=12_000)] | None = None
    current_turn_sequence_from: Annotated[int, Field(ge=1)] | None = None
    current_turn_sequence_to: Annotated[int, Field(ge=1)] | None = None
    intent_count: Annotated[int, Field(ge=0, le=3)] | None = None
    read_call_count: Annotated[int, Field(ge=0, le=4)] | None = None
    parallel_read_count: Annotated[int, Field(ge=0, le=4)] | None = None
    model_call_count: Annotated[int, Field(ge=0, le=2)] | None = None
    input_tokens: Annotated[int, Field(ge=0)] | None = None
    output_tokens: Annotated[int, Field(ge=0)] | None = None
    cached_input_tokens: Annotated[int, Field(ge=0)] | None = None
    cost_microunits: Annotated[int, Field(ge=0)] | None = None
    dependency_fingerprint: Annotated[
        str | None,
        StringConstraints(pattern=r"^[a-f0-9]{64}$"),
    ] = None
    model_input_mode: Annotated[
        str | None,
        StringConstraints(pattern=r"^(legacy|shadow|contextual)$"),
    ] = None
    trace_id: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
    span_id: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{16}$")]
    parent_span_id: Annotated[
        str | None,
        StringConstraints(pattern=r"^[a-f0-9]{16}$"),
    ] = None
    tenant_id: SafeId | None = None
    conversation_id: SafeId | None = None
    turn_id: SafeId | None = None
    run_id: SafeId | None = None
    call_id: SafeId | None = None
    proposal_id: SafeId | None = None
    authorization_id: SafeId | None = None
    command_id: SafeId | None = None
    receipt_id: SafeId | None = None
    worker_id: SafeId | None = None
    evidence_refs: Annotated[tuple[SafeRef, ...], Field(max_length=32)] = ()
    verdict_refs: Annotated[tuple[SafeRef, ...], Field(max_length=3)] = ()
    policy_refs: Annotated[tuple[SafeRef, ...], Field(max_length=32)] = ()
    response_refs: Annotated[tuple[SafeRef, ...], Field(max_length=8)] = ()
    verification_decision: SafeName | None = None
    verification_ref: SafeRef | None = None
    authorization_decision: SafeName | None = None
    action_name: SafeName | None = None
    processor: SafeName | None = None

    @field_serializer("timestamp")
    def serialize_timestamp(self, timestamp: datetime) -> str:
        return timestamp.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    @model_validator(mode="after")
    def validate_timestamp(self) -> FlowEvent:
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() != timedelta(0):
            raise ValueError("flow event timestamp must be UTC")
        if (
            self.cached_input_tokens is not None
            and self.input_tokens is not None
            and self.cached_input_tokens > self.input_tokens
        ):
            raise ValueError("cached input tokens cannot exceed input tokens")
        if self.order_key != _order_key(
            self.ordering_epoch,
            self.ordering_lane,
            self.lane_sequence,
        ):
            raise ValueError("flow event order_key contradicts its composite ordering fields")
        if (self.current_turn_sequence_from is None) != (
            self.current_turn_sequence_to is None
        ):
            raise ValueError("current-turn sequence bounds must move together")
        if (
            self.current_turn_sequence_from is not None
            and self.current_turn_sequence_to is not None
            and self.current_turn_sequence_from > self.current_turn_sequence_to
        ):
            raise ValueError("current-turn sequence bounds are reversed")
        return self


class FlowExporter(Protocol):
    """Adapter boundary for professional telemetry exporters (for example OTLP)."""

    def export(self, event: FlowEvent) -> None: ...


class _NoopExporter:
    def export(self, event: FlowEvent) -> None:
        del event


class FlowRecorder:
    """Thread-safe bounded-memory causal-lane allocator and safe event emitter."""

    def __init__(
        self,
        *,
        service: str,
        environment: str,
        logger: logging.Logger | None = None,
        exporter: FlowExporter | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        owned_handlers: Sequence[logging.Handler] = (),
    ) -> None:
        self._service = service
        self._environment = environment
        self._logger = logger or logging.getLogger(f"intent_platform.{service}.flow")
        self._exporter = exporter or _NoopExporter()
        self._clock = clock
        self._owned_handlers = list(owned_handlers)
        self._lock = threading.Lock()
        self._export_failure_reported = False
        self._sequence_floor = 1_000_000 if service == "worker" else 0
        self._sequence_reservation_id = secrets.token_hex(16)
        self._ordering_lane = self._sequence_reservation_id
        self._last_lane_sequence = 0
        # Recorder-wide scalar high-water marks keep both compatibility and lane
        # counters bounded in memory. Cross-owner identity comes from the
        # persisted epoch/lane tuple, not from a distributed scalar promise.
        self._last_sequence = self._sequence_floor

    @property
    def service(self) -> str:
        return self._service

    def close(self) -> None:
        """Idempotently release only handlers owned by this recorder."""

        with self._lock:
            handlers = tuple(self._owned_handlers)
            self._owned_handlers.clear()
        for handler in handlers:
            self._logger.removeHandler(handler)
            with suppress(Exception):
                handler.close()

    def emit(
        self,
        *,
        event: str,
        stage: str,
        status: str,
        severity: Severity = Severity.INFO,
        trace: TraceContext | None = None,
        **fields: object,
    ) -> FlowEvent:
        return self._emit_fields(
            event=event,
            stage=stage,
            status=status,
            severity=severity,
            trace=trace,
            fields=fields,
        )

    def _emit_fields(
        self,
        *,
        event: str,
        stage: str,
        status: str,
        severity: Severity,
        trace: TraceContext | None,
        fields: Mapping[str, object],
    ) -> FlowEvent:
        contextual = current_trace()
        active = (
            contextual
            if contextual is not None
            and trace is not None
            and contextual.trace_id == trace.trace_id
            else trace or contextual or new_trace()
        )
        with self._lock:
            same_reservation = active.sequence_reservation_id == self._sequence_reservation_id
            active_ceiling = active.sequence_reserved_until or 0
            if same_reservation:
                base = max(self._last_sequence, active.sequence, self._sequence_floor)
                reserved_until = active_ceiling
            else:
                base = max(
                    self._last_sequence,
                    active.sequence,
                    active_ceiling,
                    self._sequence_floor,
                )
                reserved_until = base + _SEQUENCE_RESERVATION_SIZE
            if base + 1 > reserved_until:
                reserved_until = base + _SEQUENCE_RESERVATION_SIZE
            sequence = base + 1
            self._last_sequence = sequence
            same_ordering_lane = active.ordering_lane == self._ordering_lane
            ordering_epoch = (
                active.ordering_epoch
                if same_ordering_lane
                else active.ordering_epoch + 1
            )
            lane_sequence = max(
                self._last_lane_sequence,
                active.lane_sequence if same_ordering_lane else 0,
            ) + 1
            self._last_lane_sequence = lane_sequence
        advance_current_sequence(
            trace_id=active.trace_id,
            sequence=sequence,
            reservation_id=self._sequence_reservation_id,
            reserved_until=reserved_until,
            ordering_epoch=ordering_epoch,
            ordering_lane=self._ordering_lane,
            lane_sequence=lane_sequence,
        )
        core: dict[str, object] = {
            "timestamp": self._clock(),
            "severity": severity,
            "service": self._service,
            "environment": self._environment,
            "event": event,
            "stage": stage,
            "status": status,
            "sequence": sequence,
            "ordering_epoch": ordering_epoch,
            "ordering_lane": self._ordering_lane,
            "lane_sequence": lane_sequence,
            "order_key": _order_key(ordering_epoch, self._ordering_lane, lane_sequence),
            "trace_id": active.trace_id,
            "span_id": active.span_id,
            "parent_span_id": active.parent_span_id,
        }
        try:
            record = FlowEvent.model_validate({**core, **fields}, strict=True)
        except ValidationError:
            # Optional metadata may originate in older, otherwise-valid domain
            # identifiers (for example an opaque ID containing ``:``). It must
            # neither leak nor turn diagnostic telemetry into a business-flow
            # failure. Retain only the already allowlisted flow context.
            try:
                record = FlowEvent.model_validate(
                    {**core, "reason_code": "metadata_rejected"},
                    strict=True,
                )
            except ValidationError:
                # A bad injected clock or misconfigured core name is also an
                # optional telemetry failure. This last-resort record contains
                # no caller-controlled metadata at all.
                record = FlowEvent(
                    timestamp=datetime.now(UTC),
                    severity=Severity.WARNING,
                    service="operational",
                    environment="unknown",
                    event="telemetry.metadata_rejected",
                    stage="telemetry",
                    status="degraded",
                    reason_code="metadata_rejected",
                    sequence=sequence,
                    ordering_epoch=ordering_epoch,
                    ordering_lane=self._ordering_lane,
                    lane_sequence=lane_sequence,
                    order_key=_order_key(
                        ordering_epoch,
                        self._ordering_lane,
                        lane_sequence,
                    ),
                    trace_id=active.trace_id,
                    span_id=active.span_id,
                    parent_span_id=active.parent_span_id,
                )
        self._logger.log(
            getattr(logging, severity.value),
            "%s stage=%s status=%s trace_id=%s sequence=%d",
            event,
            stage,
            status,
            record.trace_id,
            sequence,
            extra={"flow_event": record},
        )
        try:
            self._exporter.export(record)
        except Exception:
            if not self._export_failure_reported:
                self._export_failure_reported = True
                self._logger.warning(
                    "telemetry_export_failed stage=export status=degraded",
                    extra={"flow_event": None},
                )
        return record

    def emit_metadata(
        self,
        *,
        event: str,
        stage: str,
        status: str,
        severity: Severity = Severity.INFO,
        trace: TraceContext | None = None,
        fields: Mapping[str, object] | None = None,
    ) -> FlowEvent:
        return self._emit_fields(
            event=event,
            stage=stage,
            status=status,
            severity=severity,
            trace=trace,
            fields=dict(fields or {}),
        )

    @contextmanager
    def stage(
        self,
        *,
        event: str,
        stage: str,
        trace: TraceContext | None = None,
        fields: Mapping[str, object] | None = None,
    ) -> Iterator[TraceContext]:
        parent = trace or current_trace() or new_trace()
        child = parent.child()
        started = monotonic()
        with activate_trace(child):
            metadata = dict(fields or {})
            self._emit_fields(
                event=f"{event}.started",
                stage=stage,
                status="started",
                severity=Severity.INFO,
                trace=child,
                fields=metadata,
            )
            try:
                yield child
            except Exception:
                self._emit_fields(
                    event=f"{event}.finished",
                    stage=stage,
                    status="failed",
                    severity=Severity.ERROR,
                    trace=child,
                    fields={
                        **metadata,
                        "duration_ms": (monotonic() - started) * 1_000,
                    },
                )
                raise
            else:
                self._emit_fields(
                    event=f"{event}.finished",
                    stage=stage,
                    status="completed",
                    severity=Severity.INFO,
                    trace=child,
                    fields={
                        **metadata,
                        "duration_ms": (monotonic() - started) * 1_000,
                    },
                )

    def observe[T](
        self,
        *,
        event: str,
        stage: str,
        operation: Callable[[], T],
        trace: TraceContext | None = None,
        fields: Mapping[str, object] | None = None,
    ) -> T:
        with self.stage(
            event=event,
            stage=stage,
            trace=trace,
            fields=fields,
        ):
            return operation()


_ACTIVE_RECORDER: FlowRecorder | None = None
_RECORDER_LOCK = threading.Lock()


def set_flow_recorder(recorder: FlowRecorder | None) -> None:
    global _ACTIVE_RECORDER
    with _RECORDER_LOCK:
        _ACTIVE_RECORDER = recorder


def get_flow_recorder() -> FlowRecorder | None:
    with _RECORDER_LOCK:
        return _ACTIVE_RECORDER


def _order_key(epoch: int, lane: str, lane_sequence: int) -> str:
    """Serialize one causal tuple for deterministic lexicographic display."""

    return f"{epoch:020d}/{lane}/{lane_sequence:020d}"
