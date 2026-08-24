"""Safe, provider-neutral operational telemetry.

Operational events are deliberately separate from domain artifacts and durable
audit records: they can explain execution, but can never authorize or prove it.
"""

from .context import (
    TraceContext,
    activate_trace,
    bind_current_context,
    current_trace,
    new_trace,
    run_in_copied_context,
)
from .events import (
    REQUIRED_FLOW_STAGES,
    FlowEvent,
    FlowExporter,
    FlowRecorder,
    Severity,
    get_flow_recorder,
    set_flow_recorder,
)
from .logging import LoggingSettings, configure_flow_logging
from .otlp import OtlpHttpExporterSettings, OtlpHttpFlowExporter

__all__ = [
    "FlowEvent",
    "FlowExporter",
    "FlowRecorder",
    "LoggingSettings",
    "OtlpHttpExporterSettings",
    "OtlpHttpFlowExporter",
    "Severity",
    "REQUIRED_FLOW_STAGES",
    "TraceContext",
    "activate_trace",
    "bind_current_context",
    "configure_flow_logging",
    "current_trace",
    "get_flow_recorder",
    "new_trace",
    "run_in_copied_context",
    "set_flow_recorder",
]
