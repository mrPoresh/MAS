# ADR 0010: Local OpenTelemetry observability profile

- Status: Accepted
- Date: 2026-08-24

## Context

Durable Run Audit, commands, and receipts explain business truth, but they are deliberately not an
operational log stream. P6 needs a searchable, ordered view across the API and worker without making
diagnostic telemetry authoritative or placing user content, Evidence facts, credentials, or provider
payloads into another store.

## Decision

Use one optional, local-only OpenTelemetry-compatible profile:

1. API and worker emit the same validated, allowlisted flow-event schema to separate bounded rotating
   human and JSONL files. JSONL is the sole production log-ingestion path; the provider-neutral exporter
   sends correlated traces and low-cardinality metrics, avoiding duplicate log delivery. Durable
   trace-context sidecars carry a provider-neutral causal ordering tuple: `ordering_epoch`, a
   collision-resistant process-owner `ordering_lane`, and a lane-local monotonic `lane_sequence`.
   `order_key` is the fixed-width serialization of that tuple. A handoff or restart advances the epoch;
   independent owners resumed from the same predecessor occupy distinct lanes in the same epoch and are
   explicitly concurrent. Their lexicographic lane order is a deterministic display tie-break, not a
   claim about wall-clock chronology. The legacy numeric `sequence` remains a compatibility/navigation
   field and is not globally unique across owners. This avoids an impossible distributed scalar-order
   promise without adding a shared allocator or unbounded per-trace state. Malformed sidecars are
   discarded as optional telemetry and never quarantine the business record.
2. OpenTelemetry Collector receives OTLP traces and metrics and tails the two JSONL files. Persistent
   file checkpoints prevent replay after restart, while embedded UTC timestamps preserve event time;
   causal reconstruction still uses the application `order_key`. Collector storage, memory, batches,
   queues, retries, and timeouts are bounded.
3. Loki stores logs for seven days, Tempo stores traces for seven days, and Prometheus stores metrics for
   seven days or 1 GB, whichever is reached first.
4. Grafana provides the search/timeline UI, provisioned correlations, and read-only dashboards. Links can
   open the existing Admin Run Inspector, which remains the place to inspect durable authority.
5. `tenant_id`, `trace_id`, `run_id`, `turn_id`, `conversation_id`, `command_id`, and `receipt_id` may be
   structured log/span attributes but are forbidden as metric labels. A tenant filter is navigation, not
   authorization.

The pinned local reference images are:

- OpenTelemetry Collector Contrib `0.159.0` (Apache-2.0)
- Grafana `13.2.0` (AGPL-3.0-only)
- Loki `3.7.6` (AGPL-3.0-only, with upstream-noted Apache exceptions)
- Tempo `3.0.3` (AGPL-3.0-only, with upstream-noted Apache exceptions)
- Prometheus `3.14.0` (Apache-2.0)

The versions were checked against the projects' signed releases on 2026-08-24. They are pinned by tag;
upgrades require config validation, a security/license review, and a full smoke test. This repository does
not link against or modify the Grafana components, but distribution and managed-service use still require
the operator's own license review.

## Security boundary

- Every published port binds to `127.0.0.1`; non-local exposure is prohibited until P7 supplies an
  authenticated reverse proxy and a tenant-isolation decision.
- Analytics, update checks, and plugin preinstallation are disabled. The Compose bridge is not treated as
  an egress security boundary; published listeners remain loopback-only for Docker Desktop compatibility.
- Grafana permits anonymous Viewer access only because the listener is loopback-only. Sign-up, login form,
  initial admin creation, analytics, and update reporting are disabled.
- Loki and Tempo have no authentication in this development topology and therefore must not be exposed.
- Application events are validated before export. Collector storage is defense in depth, not a redaction
  boundary. Export failures are bounded and non-fatal.
- Raw messages/responses, prompts, `RunAudit.raw_input`, command arguments, Evidence facts, email, auth
  headers/tokens, secrets, provider payloads, exception messages, and secret-bearing URIs are forbidden.

## Consequences

The full flow can be searched by trace, run, turn, stage, status, attempt, command, receipt, and composite
order key while business correctness still depends only on persisted domain records. The profile costs
local memory and disk, uses AGPL server components, and is explicitly unsuitable for remote or production
access without the P7 controls. Tempo 3.0.3 has a known false error-level message for an idle compaction scheduler
(`grafana/tempo#7666`); its health and compaction counters, not that exact message, determine profile health.

## Sources reviewed

- https://github.com/open-telemetry/opentelemetry-collector-contrib/releases
- https://github.com/grafana/grafana/releases
- https://github.com/grafana/loki/releases
- https://github.com/grafana/tempo/releases
- https://github.com/prometheus/prometheus/releases
- https://grafana.com/docs/loki/latest/send-data/otel/
- https://grafana.com/docs/tempo/latest/reference-tempo-architecture/deployment-modes/
