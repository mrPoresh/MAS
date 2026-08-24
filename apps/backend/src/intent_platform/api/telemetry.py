from __future__ import annotations

import re
from time import monotonic

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from intent_platform.observability import (
    FlowRecorder,
    Severity,
    TraceContext,
    activate_trace,
    new_trace,
)

_TRACEPARENT = re.compile(
    rb"^00-([a-f0-9]{32})-([a-f0-9]{16})-([a-f0-9]{2})$"
)


class FlowTelemetryMiddleware:
    """Correlate an HTTP request without observing its URL, body, or headers."""

    def __init__(self, app: ASGIApp, *, recorder: FlowRecorder) -> None:
        self.app = app
        self._recorder = recorder

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        trace = _request_trace(scope)
        started = monotonic()
        status_code = 500
        with activate_trace(trace):
            self._recorder.emit(
                event="http.request.started",
                stage="ingress",
                status="started",
                trace=trace,
            )

            async def correlated_send(message: Message) -> None:
                nonlocal status_code
                if message["type"] == "http.response.start":
                    status_code = int(message["status"])
                    headers = list(message.get("headers", ()))
                    headers.append((b"traceparent", _traceparent(trace)))
                    message["headers"] = headers
                await send(message)

            try:
                await self.app(scope, receive, correlated_send)
            except Exception:
                self._recorder.emit(
                    event="http.request.finished",
                    stage="ingress",
                    status="failed",
                    severity=Severity.ERROR,
                    trace=trace,
                    duration_ms=(monotonic() - started) * 1_000,
                    http_status=500,
                )
                raise
            self._recorder.emit(
                event="http.request.finished",
                stage="ingress",
                status="completed" if status_code < 500 else "failed",
                severity=Severity.INFO if status_code < 500 else Severity.ERROR,
                trace=trace,
                duration_ms=(monotonic() - started) * 1_000,
                http_status=status_code,
            )


def _request_trace(scope: Scope) -> TraceContext:
    for name, value in scope.get("headers", ()):
        if name.lower() != b"traceparent":
            continue
        match = _TRACEPARENT.fullmatch(value.lower())
        if match is None:
            break
        trace_id = match.group(1).decode("ascii")
        parent_span_id = match.group(2).decode("ascii")
        if trace_id == "0" * 32 or parent_span_id == "0" * 16:
            break
        sampled = bool(int(match.group(3), 16) & 1)
        return TraceContext(
            trace_id=trace_id,
            span_id=new_trace().span_id,
            parent_span_id=parent_span_id,
            sampled=sampled,
        )
    return new_trace()


def _traceparent(trace: TraceContext) -> bytes:
    flags = "01" if trace.sampled else "00"
    return f"00-{trace.trace_id}-{trace.span_id}-{flags}".encode("ascii")
