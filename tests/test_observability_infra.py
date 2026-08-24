from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "infra" / "observability"


class ObservabilityInfrastructureTests(unittest.TestCase):
    def test_images_are_version_pinned_and_every_port_is_loopback_only(self) -> None:
        compose = (PROFILE / "compose.yaml").read_text(encoding="utf-8")
        for image in (
            "otel/opentelemetry-collector-contrib:0.159.0",
            "grafana/loki:3.7.6",
            "grafana/tempo:3.0.3",
            "prom/prometheus:v3.14.0",
            "grafana/grafana:13.2.0",
        ):
            self.assertIn(f"image: {image}", compose)
        self.assertNotRegex(compose, r"(?m)^\s*image:\s*\S+:latest\s*$")
        published = re.findall(r'^\s+-\s+"([^"]+:\d+)"\s*$', compose, re.MULTILINE)
        self.assertGreaterEqual(len(published), 7)
        self.assertTrue(all(item.startswith("127.0.0.1:") for item in published))
        self.assertEqual(5, compose.count("healthcheck:"))
        self.assertEqual(6, compose.count("no-new-privileges:true"))
        self.assertEqual(6, compose.count("logging: *local-logging"))
        self.assertIn('max-size: "10m"', compose)
        self.assertIn('max-file: "3"', compose)
        self.assertIn('user: "0:0"', compose)
        self.assertIn("condition: service_completed_successfully", compose)
        self.assertIn("chown 10001:10001", compose)
        self.assertIn("- FOWNER", compose)
        self.assertIn("network_mode: none", compose)

    def test_storage_queue_memory_and_cardinality_are_bounded(self) -> None:
        collector = (PROFILE / "otel-collector.yaml").read_text(encoding="utf-8")
        loki = (PROFILE / "loki.yaml").read_text(encoding="utf-8")
        tempo = (PROFILE / "tempo.yaml").read_text(encoding="utf-8")
        prometheus = (PROFILE / "prometheus.yaml").read_text(encoding="utf-8")

        for expected in (
            "limit_mib: 384",
            "send_batch_max_size: 512",
            "queue_size: 2048",
            "max_elapsed_time: 30s",
            "max_request_body_size: 4194304",
        ):
            self.assertIn(expected, collector)
        self.assertIn("retention_period: 168h", loki)
        self.assertIn("max_label_names_per_series: 15", loki)
        self.assertIn("ignore_defaults: true", loki)
        self.assertIn("block_retention: 168h", tempo)
        self.assertIn("rate_limit_bytes: 1048576", tempo)
        self.assertIn("burst_size_bytes: 2097152", tempo)
        self.assertIn("max_traces_per_user: 1000", tempo)
        self.assertIn("max_bytes_per_trace: 5242880", tempo)
        for high_cardinality in (
            "tenant_id:",
            "trace_id:",
            "run_id:",
            "turn_id:",
            "conversation_id:",
            "command_id:",
            "receipt_id:",
        ):
            self.assertNotIn(high_cardinality, prometheus)

    def test_jsonl_receivers_are_process_separated_and_otlp_has_all_signals(self) -> None:
        collector = (PROFILE / "otel-collector.yaml").read_text(encoding="utf-8")
        self.assertIn("/var/log/intent-platform/api.jsonl", collector)
        self.assertIn("/var/log/intent-platform/worker.jsonl", collector)
        for pipeline in ("logs:", "traces:", "metrics:"):
            self.assertIn(pipeline, collector)
        self.assertIn("endpoint: http://loki:3100/otlp", collector)
        self.assertIn("endpoint: http://tempo:4318", collector)
        self.assertIn("/var/log/intent-platform/observability-smoke.jsonl", collector)
        self.assertEqual(3, collector.count("storage: file_storage"))
        self.assertIn("directory: /var/lib/otelcol/file_storage", collector)
        self.assertIn("max_size: 16777216", collector)
        self.assertEqual(3, collector.count("parse_from: attributes.timestamp"))
        self.assertEqual(3, collector.count("layout: '%Y-%m-%dT%H:%M:%S.%fZ'"))
        self.assertEqual(3, collector.count("location: UTC"))
        self.assertIn("resource_to_telemetry_conversion:", collector)

    def test_grafana_is_provisioned_for_search_correlation_and_run_inspection(self) -> None:
        datasources = (
            PROFILE / "grafana" / "provisioning" / "datasources" / "datasources.yaml"
        ).read_text(encoding="utf-8")
        dashboard_path = PROFILE / "grafana" / "dashboards" / "p6-flow-overview.json"
        dashboard = json.loads(dashboard_path.read_text(encoding="utf-8"))

        for uid in ("loki", "tempo", "prometheus"):
            self.assertIn(f"uid: {uid}", datasources)
        self.assertTrue(
            (PROFILE / "grafana" / "provisioning" / "plugins" / "plugins.yaml").is_file()
        )
        self.assertTrue(
            (PROFILE / "grafana" / "provisioning" / "alerting" / "alerting.yaml").is_file()
        )
        self.assertIn("tracesToLogsV2", datasources)
        self.assertIn("tracesToMetrics", datasources)
        self.assertIn("http://localhost:4200/runs/${__value.raw}", datasources)
        self.assertEqual("intent-platform-p6-flow", dashboard["uid"])
        self.assertGreaterEqual(len(dashboard["panels"]), 6)
        variables = {item["name"] for item in dashboard["templating"]["list"]}
        self.assertEqual(
            {
                "service",
                "tenant_id",
                "trace_id",
                "run_id",
                "turn_id",
                "conversation_id",
                "stage",
                "status",
                "attempt",
                "command_id",
                "receipt_id",
            },
            variables,
        )
        timeline_query = dashboard["panels"][0]["targets"][0]["expr"]
        for field in variables - {"service"}:
            self.assertIn(f"${field}", timeline_query)
        self.assertIn("order_key", timeline_query)
        rendered = json.dumps(dashboard, sort_keys=True)
        for view in (
            "Causal flow timeline - composite order_key",
            "Failed and retrying flows",
            "Slow stages",
            "Token and cost usage",
            "State-changing action chain",
            "Retries and recovery",
        ):
            self.assertIn(view, rendered)

    def test_cleanup_preserves_data_unless_the_explicit_purge_switch_is_used(self) -> None:
        script = (ROOT / "scripts" / "observability-down.ps1").read_text(encoding="utf-8")
        self.assertIn("[switch]$PurgeData", script)
        self.assertRegex(script, r"if \(\$PurgeData\) \{\s*\$Arguments \+= '--volumes'")
        self.assertNotIn("Remove-Item", script)

    def test_local_ui_is_non_authoritative_and_start_runs_the_real_smoke_gate(self) -> None:
        compose = (PROFILE / "compose.yaml").read_text(encoding="utf-8")
        adr = (ROOT / "docs" / "adr" / "0010-local-observability-profile.md").read_text(
            encoding="utf-8"
        )
        start = (ROOT / "scripts" / "observability-up.ps1").read_text(encoding="utf-8")
        smoke = (ROOT / "scripts" / "observability-smoke.ps1").read_text(encoding="utf-8")

        self.assertIn('GF_AUTH_ANONYMOUS_ENABLED: "true"', compose)
        self.assertIn("GF_AUTH_ANONYMOUS_ORG_ROLE: Viewer", compose)
        self.assertIn('GF_AUTH_DISABLE_LOGIN_FORM: "true"', compose)
        self.assertIn('GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES: "false"', compose)
        self.assertIn('GF_PLUGINS_PREINSTALL_DISABLED: "true"', compose)
        self.assertNotIn("internal: true", compose)
        self.assertIn("tenant filter is navigation, not", adr.lower())
        self.assertIn('"observability-smoke.ps1"', start)
        for variable in (
            "MAS_OTLP_GRPC_PORT",
            "MAS_OTLP_HTTP_PORT",
            "MAS_OTEL_HEALTH_PORT",
            "MAS_LOKI_PORT",
            "MAS_TEMPO_PORT",
            "MAS_PROMETHEUS_PORT",
            "MAS_GRAFANA_PORT",
        ):
            self.assertIn(variable, start)
        self.assertIn("@SmokePorts", start)
        self.assertIn("AppendAllText", smoke)
        self.assertIn("restart otel-collector", smoke)
        self.assertIn("file_log/smoke", smoke)
        self.assertIn("ReceiverAfterRestart", smoke)
        self.assertIn("CheckpointNano", smoke)
        self.assertIn("MetricSentinel", smoke)
        self.assertIn("UsageSentinel", smoke)
        self.assertIn("RestartStartedSeconds", smoke)


if __name__ == "__main__":
    unittest.main()
