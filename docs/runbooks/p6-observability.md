# P6 local observability runbook

This profile is a professional diagnostic view for local development. It is not Evidence, authorization,
execution proof, or tenant isolation. Durable Run Audit, commands, and receipts remain authoritative.

## Start and verify

Prerequisites are Docker Desktop with Compose v2 and the normal API/worker environment. From the repository
root:

```powershell
powershell -ExecutionPolicy Bypass -File scripts/observability-config-check.ps1
powershell -ExecutionPolicy Bypass -File scripts/observability-up.ps1
```

`observability-up.ps1` runs the end-to-end smoke gate automatically. Run
`observability-smoke.ps1` separately whenever you want to recheck the already running profile.

Open Grafana at `http://127.0.0.1:3001`, then open **Intent Platform / Intent Platform · Flow
observability**. The default port can be changed with `MAS_GRAFANA_PORT`; all published ports remain bound
to loopback. The Collector accepts OTLP/HTTP at `http://127.0.0.1:4318` and OTLP/gRPC at
`127.0.0.1:4317`.

The profile tails `logs/api.jsonl*` and `logs/worker.jsonl*`. API and worker must never append to the same
file. Human-readable `.log` files are for local reading; JSONL is the single production log-ingestion
contract. Collector persists file offsets across restarts and uses each event's UTC timestamp, so restart
must neither replay old lines nor replace event time with ingestion time. OTLP remains the direct path for
traces and low-cardinality metrics.

The durable `trace_context` sidecar carries causal ordering state. Every schema `1.1` event has
`ordering_epoch`, `ordering_lane`, `lane_sequence`, and their fixed-width serialization `order_key`.
Within one lane, `lane_sequence` is monotonic. A handoff or restart creates a new lane and advances the
epoch. Two independent owners resumed from the same sidecar intentionally have the same next epoch and
different lanes: they are concurrent, and the lane component supplies only a deterministic display
tie-break. The numeric `sequence` and reservation ceiling remain compatibility/navigation fields; gaps
are expected and the scalar may repeat across independent owners. A chronological globally unique scalar
would require a shared durable allocator, which this optional provider-neutral boundary deliberately does
not introduce. If the optional sidecar is malformed, the application drops only that diagnostic metadata
and continues reading the authoritative business record.

## Find one flow

Use the dashboard filters for service, tenant, trace, run, turn, conversation, stage, status, attempt,
command, and receipt. For exact exploration:

1. Search Loki by `trace_id`, `run_id`, or `turn_id`. The timeline renders `order_key`; export exact rows
   and sort that field lexicographically when reconstructing causal order. Timestamp order is an
   operational approximation only, and two lanes in one epoch must be treated as concurrent.
2. Select the **Trace** derived field to open the correlated Tempo trace.
3. Select **Run inspector** to open `/runs/:runId` in the existing admin UI.
4. Use the action-chain panel to follow proposal → authorization → command → receipt. Treat the receipt in
   Run Inspector—not the log line—as proof of the effect.

Saved panels cover failed flows, slow stages, retries/recovery, token/cost usage, and state-changing action
chains. Tenant/run/conversation identifiers are never metric labels; metrics remain low-cardinality
aggregates by service, stage, status, and usage kind.

## Health and bounds

- Collector health: `http://127.0.0.1:13133/`
- Loki readiness: `http://127.0.0.1:3100/ready`
- Tempo readiness: `http://127.0.0.1:3200/ready`
- Prometheus readiness: `http://127.0.0.1:9090/-/ready`
- Grafana health: `http://127.0.0.1:3001/api/health`

Collector batches at most 512 records, queues at most 2048 batches per exporter, caps its persistent file
checkpoint database at 16 MiB, and stops retrying one export batch after 30 seconds. Loki and Tempo retain
seven days and apply ingestion/burst ceilings; Tempo additionally caps live traces and bytes per trace.
Prometheus retains seven days or 1 GB. Container memory and rotated Docker-log limits are declared in
Compose. Analytics and update checks are disabled; the bridge network itself is not an egress security
boundary. Application-side export is optional and non-fatal.

## Troubleshooting

- Missing JSONL logs: confirm `logs/` exists and that API/worker logging is enabled with different process
  names. Run the config check before restarting Collector.
- Logs but no traces: confirm the application OTLP endpoint is `http://127.0.0.1:4318`; file tailing creates
  searchable logs but cannot manufacture an authoritative span lifecycle.
- Trace links absent: validate 32 lowercase hexadecimal `trace_id` and 16 hexadecimal `span_id` values.
- Unexpected numeric `sequence` gaps or duplicates: these are valid across restart/handoff lanes. Check
  uniqueness of `order_key` instead. A decreasing `lane_sequence` within the same
  `(trace_id, ordering_epoch, ordering_lane)` is the ordering fault to investigate.
- Empty metrics: inspect `http://127.0.0.1:9090/targets`; the Collector exporter is scraped at port 8889
  inside the Compose network.
- Backend unavailable: application flow must continue. Expect only one sanitized
  `telemetry_export_failed` diagnostic per recorder, never a provider exception message.
- Tempo 3.0.3 may emit a paired `BackendScheduler/Next: no jobs found` error once per idle scheduler poll.
  This is upstream issue `grafana/tempo#7666`; it is benign only when scheduler jobs completed equals jobs
  created and `tempodb_compaction_errors_total` remains zero. Do not disable compaction to hide the line.

## Stop and clean up

```powershell
powershell -ExecutionPolicy Bypass -File scripts/observability-down.ps1
```

This preserves named telemetry volumes and local log files. `-PurgeData` additionally removes the named
Grafana/Loki/Tempo/Prometheus volumes; it still preserves `logs/`. Use that switch only deliberately.
