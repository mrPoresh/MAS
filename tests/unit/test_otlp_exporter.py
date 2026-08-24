from __future__ import annotations

import json
import threading
import time
import unittest
from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import patch

from intent_platform.observability import otlp
from intent_platform.observability.events import FlowEvent, Severity
from intent_platform.observability.otlp import (
    OtlpExportUnavailable,
    OtlpHttpExporterSettings,
    OtlpHttpFlowExporter,
)


def _event(*, sequence: int = 1) -> FlowEvent:
    return FlowEvent(
        timestamp=datetime(2026, 8, 24, 18, 0, tzinfo=UTC),
        severity=Severity.INFO,
        service="worker",
        environment="test",
        event="run.finished",
        stage="understand",
        status="completed",
        reason_code="understanding_completed",
        duration_ms=12.5,
        sequence=sequence,
        ordering_epoch=1,
        ordering_lane="d" * 32,
        lane_sequence=sequence,
        order_key=f"{'1':0>20}/{'d' * 32}/{str(sequence):0>20}",
        input_tokens=21,
        output_tokens=8,
        cost_microunits=17,
        trace_id="a" * 32,
        span_id="b" * 16,
        parent_span_id="c" * 16,
        tenant_id="tenant-a",
        run_id="run-1",
    )


class OtlpHttpExporterTests(unittest.TestCase):
    def test_builtin_transport_ignores_proxy_dns_and_rejects_redirects(self) -> None:
        with (
            patch.dict(
                "os.environ",
                {"HTTP_PROXY": "http://attacker.invalid:8080"},
            ),
            patch.object(otlp, "HTTPConnection") as connection_factory,
        ):
            connection = connection_factory.return_value
            response = connection.getresponse.return_value
            response.status = 204
            response.read.return_value = b""

            otlp._post_json(  # noqa: SLF001
                "http://localhost:4318/v1/traces",
                b"{}",
                0.5,
            )

            connection_factory.assert_called_once_with("127.0.0.1", 4318, timeout=0.5)
            connection.request.assert_called_once_with(
                "POST",
                "/v1/traces",
                body=b"{}",
                headers={"Content-Type": "application/json"},
            )
            connection.close.assert_called_once()

        with patch.object(otlp, "HTTPConnection") as connection_factory:
            response = connection_factory.return_value.getresponse.return_value
            response.status = 302
            response.read.return_value = b""
            with self.assertRaises(OtlpExportUnavailable, msg="redirects must not be followed"):
                otlp._post_json(  # noqa: SLF001
                    "http://127.0.0.1:4318/v1/logs",
                    b"{}",
                    0.5,
                )
            connection_factory.return_value.close.assert_called_once()

        with self.assertRaises(OtlpExportUnavailable, msg="target is revalidated at send time"):
            otlp._post_json(  # noqa: SLF001
                "http://collector.invalid:4318/v1/metrics",
                b"{}",
                0.5,
            )

    def test_endpoint_is_loopback_bounded_and_cannot_carry_credentials(self) -> None:
        for endpoint in (
            "https://127.0.0.1:4318",
            "http://collector:4318",
            "http://user:secret@127.0.0.1:4318",
            "http://127.0.0.1:4318/custom",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                OtlpHttpExporterSettings(endpoint=endpoint)
        with self.assertRaises(ValueError):
            OtlpHttpExporterSettings(queue_size=0)
        with self.assertRaises(ValueError):
            OtlpHttpExporterSettings(request_timeout_seconds=30)

    def test_one_safe_event_exports_correlated_logs_traces_and_low_card_metrics(self) -> None:
        posted: list[tuple[str, dict[str, object]]] = []

        def capture(url: str, body: bytes, timeout: float) -> None:
            self.assertLessEqual(timeout, 5)
            posted.append((url, json.loads(body)))

        exporter = OtlpHttpFlowExporter(
            OtlpHttpExporterSettings(flush_interval_seconds=0.05),
            post_json=capture,
        )
        exporter.export(_event())
        exporter.close()

        self.assertEqual(
            {
                "http://127.0.0.1:4318/v1/logs",
                "http://127.0.0.1:4318/v1/traces",
                "http://127.0.0.1:4318/v1/metrics",
            },
            {url for url, _ in posted},
        )
        by_url = {url: payload for url, payload in posted}
        log_text = json.dumps(by_url["http://127.0.0.1:4318/v1/logs"])
        trace_text = json.dumps(by_url["http://127.0.0.1:4318/v1/traces"])
        metrics_text = json.dumps(by_url["http://127.0.0.1:4318/v1/metrics"])
        self.assertIn("tenant-a", log_text)
        self.assertIn("run-1", trace_text)
        self.assertIn(_event().order_key, log_text)
        self.assertIn(_event().order_key, trace_text)
        self.assertIn("flow.stage.duration.milliseconds", metrics_text)
        self.assertIn("flow.usage", metrics_text)
        metrics_payload = cast(
            dict[str, Any],
            by_url["http://127.0.0.1:4318/v1/metrics"],
        )
        usage = metrics_payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][1]
        self.assertEqual(2, usage["sum"]["aggregationTemporality"])
        self.assertTrue(usage["sum"]["isMonotonic"])
        for high_cardinality in (
            "tenant-a",
            "run-1",
            "a" * 32,
            "b" * 16,
            "d" * 32,
            _event().order_key,
        ):
            self.assertNotIn(high_cardinality, metrics_text)
        for forbidden in ("raw_message", "prompt", "authorization_header", "exception"):
            self.assertNotIn(forbidden, log_text)
            self.assertNotIn(forbidden, trace_text)

    def test_background_transport_failure_is_reported_without_provider_detail(self) -> None:
        attempted = threading.Event()

        def fail(url: str, body: bytes, timeout: float) -> None:
            del url, body, timeout
            attempted.set()
            raise RuntimeError("provider-secret-detail")

        exporter = OtlpHttpFlowExporter(
            OtlpHttpExporterSettings(flush_interval_seconds=0.05),
            post_json=fail,
        )
        exporter.export(_event())
        self.assertTrue(attempted.wait(1))
        for _ in range(20):
            try:
                exporter.export(_event(sequence=2))
            except OtlpExportUnavailable as exc:
                self.assertNotIn("provider-secret-detail", str(exc))
                break
            time.sleep(0.01)
        else:
            self.fail("background failure was not surfaced on a later export")
        exporter.close()

    def test_queue_backpressure_is_bounded_and_never_blocks_the_caller(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        def block(url: str, body: bytes, timeout: float) -> None:
            del url, body, timeout
            entered.set()
            release.wait(1)

        exporter = OtlpHttpFlowExporter(
            OtlpHttpExporterSettings(
                queue_size=1,
                batch_size=1,
                flush_interval_seconds=0.05,
            ),
            post_json=block,
        )
        exporter.export(_event())
        self.assertTrue(entered.wait(1))
        exporter.export(_event(sequence=2))
        with self.assertRaises(OtlpExportUnavailable, msg="the third event must not block"):
            exporter.export(_event(sequence=3))
        release.set()
        exporter.close()
        self.assertFalse(exporter._worker.is_alive())  # noqa: SLF001

    def test_usage_is_exported_as_one_process_cumulative_counter(self) -> None:
        posted: list[dict[str, object]] = []

        def capture(url: str, body: bytes, timeout: float) -> None:
            del timeout
            if url.endswith("/v1/metrics"):
                posted.append(json.loads(body))

        exporter = OtlpHttpFlowExporter(
            OtlpHttpExporterSettings(batch_size=1, flush_interval_seconds=0.05),
            post_json=capture,
        )
        exporter.export(_event(sequence=1))
        exporter.export(_event(sequence=2))
        exporter.close()

        totals = [
            int(
                cast(dict[str, Any], payload)["resourceMetrics"][0]["scopeMetrics"][0][
                    "metrics"
                ][1]["sum"]["dataPoints"][0]["asInt"]
            )
            for payload in posted
        ]
        self.assertEqual([21, 42], totals)

    def test_local_file_log_mode_skips_the_duplicate_direct_log_signal(self) -> None:
        posted_urls: list[str] = []

        def capture(url: str, body: bytes, timeout: float) -> None:
            del body, timeout
            posted_urls.append(url)

        exporter = OtlpHttpFlowExporter(
            OtlpHttpExporterSettings(
                include_logs=False,
                flush_interval_seconds=0.05,
            ),
            post_json=capture,
        )
        exporter.export(_event())
        exporter.close()

        self.assertNotIn("http://127.0.0.1:4318/v1/logs", posted_urls)
        self.assertIn("http://127.0.0.1:4318/v1/traces", posted_urls)
        self.assertIn("http://127.0.0.1:4318/v1/metrics", posted_urls)


if __name__ == "__main__":
    unittest.main()
