from __future__ import annotations

import json
import queue
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from typing import Any
from urllib.parse import urlsplit

from .events import FlowEvent, Severity

_PostJson = Callable[[str, bytes, float], None]
_UsageSeriesKey = tuple[str, str, str, str, str]
_STOP = object()
_MAX_USAGE_SERIES = 1_024


class OtlpExportUnavailable(RuntimeError):
    """Sanitized bounded failure at the optional diagnostic boundary."""


@dataclass(frozen=True, slots=True)
class OtlpHttpExporterSettings:
    """Loopback-only OTLP/HTTP JSON settings for the P6 local profile."""

    endpoint: str = "http://127.0.0.1:4318"
    queue_size: int = 1_024
    batch_size: int = 64
    flush_interval_seconds: float = 0.5
    request_timeout_seconds: float = 1.0
    include_logs: bool = True

    def __post_init__(self) -> None:
        parsed = urlsplit(self.endpoint)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("the P6 OTLP endpoint must be loopback HTTP")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("the OTLP endpoint cannot carry credentials")
        if parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
            raise ValueError("the OTLP endpoint must be an origin without path or query")
        if parsed.port is None:
            raise ValueError("the OTLP endpoint requires an explicit port")
        if not 1 <= self.queue_size <= 8_192:
            raise ValueError("OTLP queue_size is outside the bounded range")
        if not 1 <= self.batch_size <= min(self.queue_size, 512):
            raise ValueError("OTLP batch_size is outside the bounded range")
        if not 0.05 <= self.flush_interval_seconds <= 10:
            raise ValueError("OTLP flush interval is outside the bounded range")
        if not 0.1 <= self.request_timeout_seconds <= 5:
            raise ValueError("OTLP timeout is outside the bounded range")


class OtlpHttpFlowExporter:
    """Non-blocking, bounded adapter from safe FlowEvent records to OTLP JSON.

    It has no provider SDK types and no secret-bearing configuration. The daemon
    worker bounds queueing and request time; a later ``export`` call reports one
    sanitized degradation after background transport failure.
    """

    def __init__(
        self,
        settings: OtlpHttpExporterSettings | None = None,
        *,
        post_json: _PostJson | None = None,
    ) -> None:
        settings = settings or OtlpHttpExporterSettings()
        self._settings = settings
        self._post_json = post_json or _post_json
        self._queue: queue.Queue[FlowEvent | object] = queue.Queue(settings.queue_size)
        self._state_lock = threading.Lock()
        self._shutdown = threading.Event()
        self._failure_pending = False
        self._closed = False
        self._usage_totals: dict[_UsageSeriesKey, int] = {}
        self._usage_starts: dict[_UsageSeriesKey, int] = {}
        self._worker = threading.Thread(
            target=self._run,
            name="intent-platform-otlp-exporter",
            daemon=True,
        )
        self._worker.start()

    def export(self, event: FlowEvent) -> None:
        if not isinstance(event, FlowEvent):
            raise TypeError("OTLP exporter accepts only validated FlowEvent records")
        with self._state_lock:
            if self._closed:
                raise OtlpExportUnavailable("telemetry exporter is closed")
            if self._failure_pending:
                self._failure_pending = False
                raise OtlpExportUnavailable("telemetry exporter is degraded")
        try:
            self._queue.put_nowait(event)
        except queue.Full as exc:
            raise OtlpExportUnavailable("telemetry exporter queue is full") from exc

    def close(self, *, timeout_seconds: float = 2.0) -> None:
        if not 0 <= timeout_seconds <= 10:
            raise ValueError("close timeout is outside the bounded range")
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        self._shutdown.set()
        # The worker observes ``_shutdown`` after draining a full bounded queue.
        with suppress(queue.Full):
            self._queue.put_nowait(_STOP)
        self._worker.join(timeout_seconds)

    def __enter__(self) -> OtlpHttpFlowExporter:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        del exc_type, exc, traceback
        self.close()

    def _run(self) -> None:
        while True:
            if self._shutdown.is_set() and self._queue.empty():
                return
            try:
                first = self._queue.get(timeout=self._settings.flush_interval_seconds)
            except queue.Empty:
                if self._shutdown.is_set():
                    return
                continue
            if first is _STOP:
                return
            if not isinstance(first, FlowEvent):
                continue
            batch = [first]
            stop_after_batch = False
            while len(batch) < self._settings.batch_size:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item is _STOP:
                    stop_after_batch = True
                    break
                if isinstance(item, FlowEvent):
                    batch.append(item)
            try:
                self._send_batch(batch)
            except Exception:
                with self._state_lock:
                    self._failure_pending = True
            if stop_after_batch or (self._shutdown.is_set() and self._queue.empty()):
                return

    def _send_batch(self, events: Sequence[FlowEvent]) -> None:
        payloads = _otlp_payloads(
            events,
            include_logs=self._settings.include_logs,
            usage_totals=self._usage_totals,
            usage_starts=self._usage_starts,
        )
        endpoint = self._settings.endpoint.rstrip("/")
        for signal, payload in payloads.items():
            if payload:
                body = json.dumps(
                    payload,
                    ensure_ascii=True,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode("utf-8")
                self._post_json(
                    f"{endpoint}/v1/{signal}",
                    body,
                    self._settings.request_timeout_seconds,
                )


def _post_json(url: str, body: bytes, timeout_seconds: float) -> None:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.port is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"/v1/logs", "/v1/traces", "/v1/metrics"}
    ):
        raise OtlpExportUnavailable("telemetry export target is invalid")

    # Do not consult process proxy settings, DNS for ``localhost``, or follow
    # redirects: the local diagnostic boundary must remain loopback-only.
    host = "127.0.0.1" if parsed.hostname == "localhost" else parsed.hostname
    connection = HTTPConnection(host, parsed.port, timeout=timeout_seconds)
    try:
        connection.request(
            "POST",
            parsed.path,
            body=body,
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        response.read(1)
        if not 200 <= response.status < 300:
            raise OtlpExportUnavailable("telemetry export was rejected")
    finally:
        connection.close()


def _otlp_payloads(
    events: Sequence[FlowEvent],
    *,
    include_logs: bool,
    usage_totals: dict[_UsageSeriesKey, int],
    usage_starts: dict[_UsageSeriesKey, int],
) -> dict[str, Mapping[str, Any]]:
    logs = [_resource_logs(event) for event in events] if include_logs else []
    spans = [_resource_spans(event) for event in events if event.duration_ms is not None]
    metrics = [
        item
        for event in events
        if (
            item := _resource_metrics(
                event,
                usage_totals=usage_totals,
                usage_starts=usage_starts,
            )
        )
        is not None
    ]
    return {
        "logs": {"resourceLogs": logs} if logs else {},
        "traces": {"resourceSpans": spans} if spans else {},
        "metrics": {"resourceMetrics": metrics} if metrics else {},
    }


def _resource(event: FlowEvent) -> dict[str, object]:
    return {
        "attributes": [
            _attribute("service.name", f"intent-platform-{event.service}"),
            _attribute("service.namespace", "intent-platform"),
            _attribute("deployment.environment.name", event.environment),
        ]
    }


def _resource_logs(event: FlowEvent) -> dict[str, object]:
    body = json.dumps(
        event.model_dump(mode="json", exclude_none=True),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return {
        "resource": _resource(event),
        "scopeLogs": [
            {
                "scope": {"name": "intent_platform.flow", "version": event.schema_version},
                "logRecords": [
                    {
                        "timeUnixNano": str(_unix_nanos(event.timestamp)),
                        "severityNumber": _severity_number(event.severity),
                        "severityText": event.severity.value,
                        "body": {"stringValue": body},
                        "attributes": _event_attributes(event),
                        "traceId": event.trace_id,
                        "spanId": event.span_id,
                    }
                ],
            }
        ],
    }


def _resource_spans(event: FlowEvent) -> dict[str, object]:
    end_nanos = _unix_nanos(event.timestamp)
    duration_nanos = int((event.duration_ms or 0) * 1_000_000)
    span: dict[str, object] = {
        "traceId": event.trace_id,
        "spanId": event.span_id,
        "name": event.event,
        "kind": 1,
        "startTimeUnixNano": str(max(0, end_nanos - duration_nanos)),
        "endTimeUnixNano": str(end_nanos),
        "attributes": _event_attributes(event),
        "status": {"code": 2 if _is_failure(event) else 1},
    }
    if event.parent_span_id is not None:
        span["parentSpanId"] = event.parent_span_id
    return {
        "resource": _resource(event),
        "scopeSpans": [
            {
                "scope": {"name": "intent_platform.flow", "version": event.schema_version},
                "spans": [span],
            }
        ],
    }


def _resource_metrics(
    event: FlowEvent,
    *,
    usage_totals: dict[_UsageSeriesKey, int],
    usage_starts: dict[_UsageSeriesKey, int],
) -> dict[str, object] | None:
    metrics: list[dict[str, object]] = []
    timestamp = str(_unix_nanos(event.timestamp))
    low_cardinality = [
        _attribute("stage", event.stage),
        _attribute("status", event.status),
    ]
    if event.duration_ms is not None:
        metrics.append(
            {
                "name": "flow.stage.duration.milliseconds",
                "unit": "ms",
                "gauge": {
                    "dataPoints": [
                        {
                            "timeUnixNano": timestamp,
                            "asDouble": event.duration_ms,
                            "attributes": low_cardinality,
                        }
                    ]
                },
            }
        )
    usage = {
        "input_tokens": event.input_tokens,
        "output_tokens": event.output_tokens,
        "cached_input_tokens": event.cached_input_tokens,
        "cost_microunits": event.cost_microunits,
    }
    usage_points: list[dict[str, object]] = []
    for kind, value in usage.items():
        if value is None:
            continue
        key = (event.service, event.environment, event.stage, event.status, kind)
        if key not in usage_totals and len(usage_totals) >= _MAX_USAGE_SERIES:
            raise OtlpExportUnavailable("telemetry usage series limit is exhausted")
        usage_starts.setdefault(key, int(timestamp))
        total = usage_totals.get(key, 0) + value
        usage_totals[key] = total
        usage_points.append(
            {
                "startTimeUnixNano": str(usage_starts[key]),
                "timeUnixNano": timestamp,
                "asInt": str(total),
                "attributes": [
                    *low_cardinality,
                    _attribute("usage_kind", kind),
                ],
            }
        )
    if usage_points:
        metrics.append(
            {
                "name": "flow.usage",
                "unit": "1",
                "sum": {
                    "aggregationTemporality": 2,
                    "isMonotonic": True,
                    "dataPoints": usage_points,
                },
            }
        )
    if not metrics:
        return None
    return {
        "resource": _resource(event),
        "scopeMetrics": [
            {
                "scope": {"name": "intent_platform.flow", "version": event.schema_version},
                "metrics": metrics,
            }
        ],
    }


def _event_attributes(event: FlowEvent) -> list[dict[str, object]]:
    excluded = {
        "schema_version",
        "timestamp",
        "severity",
        "service",
        "environment",
        "trace_id",
        "span_id",
        "parent_span_id",
        "duration_ms",
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "cost_microunits",
    }
    values = event.model_dump(mode="python", exclude_none=True)
    return [
        _attribute(key.replace("_id", ".id"), value)
        for key, value in values.items()
        if key not in excluded
    ]


def _attribute(key: str, value: object) -> dict[str, object]:
    if isinstance(value, bool):
        encoded: dict[str, object] = {"boolValue": value}
    elif isinstance(value, int):
        encoded = {"intValue": str(value)}
    elif isinstance(value, float):
        encoded = {"doubleValue": value}
    else:
        encoded = {"stringValue": str(value)}
    return {"key": key, "value": encoded}


def _severity_number(severity: Severity) -> int:
    return {
        Severity.DEBUG: 5,
        Severity.INFO: 9,
        Severity.WARNING: 13,
        Severity.ERROR: 17,
        Severity.CRITICAL: 21,
    }[severity]


def _is_failure(event: FlowEvent) -> bool:
    return event.severity in {Severity.ERROR, Severity.CRITICAL} or event.status in {
        "error",
        "failed",
        "rejected",
    }


def _unix_nanos(value: datetime) -> int:
    utc_value = value.astimezone(UTC)
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    delta: timedelta = utc_value - epoch
    return (
        delta.days * 86_400_000_000_000 + delta.seconds * 1_000_000_000 + delta.microseconds * 1_000
    )
