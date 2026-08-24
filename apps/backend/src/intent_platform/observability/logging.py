from __future__ import annotations

import json
import logging
import sys
import threading
from contextlib import suppress
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TextIO

from .events import FlowEvent, FlowExporter, FlowRecorder


@dataclass(frozen=True, slots=True)
class LoggingSettings:
    service: str
    environment: str
    level: str = "INFO"
    directory: Path = Path("logs")
    max_bytes: int = 10 * 1024 * 1024
    backup_count: int = 5
    console: bool = True

    def __post_init__(self) -> None:
        if self.level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("unsupported log level")
        if self.max_bytes < 1_024 or self.max_bytes > 100 * 1024 * 1024:
            raise ValueError("log rotation max_bytes is outside the safe range")
        if self.backup_count < 1 or self.backup_count > 20:
            raise ValueError("log backup count is outside the safe range")


class _HumanFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        flow = getattr(record, "flow_event", None)
        if isinstance(flow, FlowEvent):
            return (
                f"{flow.timestamp.isoformat()} {flow.severity.value} "
                f"service={flow.service} event={flow.event} stage={flow.stage} "
                f"status={flow.status} trace_id={flow.trace_id} span_id={flow.span_id} "
                f"sequence={flow.sequence} order_key={flow.order_key}"
            )
        # Non-FlowEvent messages can originate in provider libraries and may
        # contain payloads, exception text, or connection strings. The fallback
        # is deliberately content-free.
        return "operational_diagnostic status=degraded"


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        flow = getattr(record, "flow_event", None)
        if isinstance(flow, FlowEvent):
            return json.dumps(
                flow.model_dump(mode="json", exclude_none=True),
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            )
        return json.dumps(
            {
                "schema_version": "1.1",
                "severity": "WARNING",
                "service": "operational",
                "event": "diagnostic",
                "stage": "logging",
                "status": "degraded",
            },
            separators=(",", ":"),
            sort_keys=True,
        )


class _NonFatalRotatingFileHandler(RotatingFileHandler):
    """A broken optional sink cannot stop API or worker business processing."""

    _diagnostic_lock = threading.Lock()
    _reported_targets: set[str] = set()

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self._disabled = False
        self._state_lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        with self._state_lock:
            if self._disabled:
                return
        try:
            super().emit(record)
        except Exception:
            self._disable()

    def handleError(self, record: logging.LogRecord) -> None:
        del record
        self._disable()

    def _disable(self) -> None:
        with self._state_lock:
            self._disabled = True
        target = str(self.baseFilename)
        with self._diagnostic_lock:
            first = target not in self._reported_targets
            self._reported_targets.add(target)
        if first:
            print("operational_log_sink_failed status=degraded", file=sys.stderr)


def configure_flow_logging(
    settings: LoggingSettings,
    *,
    stream: TextIO | None = None,
    exporter: FlowExporter | None = None,
) -> FlowRecorder:
    """Configure isolated console, human file, and one-object-per-line JSONL sinks."""

    logger = logging.getLogger(f"intent_platform.{settings.service}.flow")
    for handler in tuple(logger.handlers):
        logger.removeHandler(handler)
        with suppress(Exception):
            handler.close()
    logger.setLevel(getattr(logging, settings.level))
    logger.propagate = False

    if settings.console:
        console = logging.StreamHandler(stream)
        console.setFormatter(_HumanFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logger.addHandler(console)

    try:
        settings.directory.mkdir(parents=True, exist_ok=True)
        for suffix, formatter in (
            ("log", _HumanFormatter("%(asctime)s %(levelname)s %(name)s %(message)s")),
            ("jsonl", _JsonFormatter()),
        ):
            handler = _NonFatalRotatingFileHandler(
                settings.directory / f"{settings.service}.{suffix}",
                maxBytes=settings.max_bytes,
                backupCount=settings.backup_count,
                encoding="utf-8",
                delay=True,
            )
            handler.setLevel(getattr(logging, settings.level))
            handler.setFormatter(formatter)
            logger.addHandler(handler)
    except OSError:
        print("operational_log_sink_failed status=degraded", file=sys.stderr)

    # Provider command logs can contain BSON or request payloads; never inherit
    # DEBUG even when first-party operational diagnostics do.
    for namespace in ("pymongo", "openai", "httpx", "httpcore"):
        logging.getLogger(namespace).setLevel(logging.WARNING)

    return FlowRecorder(
        service=settings.service,
        environment=settings.environment,
        logger=logger,
        exporter=exporter,
        owned_handlers=tuple(logger.handlers),
    )
