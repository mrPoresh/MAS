# P6 restart, recovery, and bounded-load gate

## Purpose

This deterministic acceptance harness runs the production `ActionOutboxWorker` and
`RequestBonusExecutor` over strict `ActionCommand`, `ExecutionReceipt`, and `ActionOutboxEntry`
contracts. Its in-memory persistence adapters implement the same tenant-scoped claim, lease,
receipt, retry, acknowledgement, and idempotent mutation ports as the Mongo-backed runtime. It is an
operational diagnostic, not authoritative Evidence, authorization, execution, or a Receipt. It
never calls a model, provider, external endpoint, or MongoDB.

The fixed `p6-recovery-load-v1` plan submits 108 unique messages across three tenants and 36
conversations. Eight submissions arrive per logical tick while four worker slots drain them. Every
fifth item is delayed by six ticks, and every seventh submission is repeated with the same
tenant-scoped idempotency key. One logical tick is 25 ms. The run is hard-bounded at 2,000 ticks,
96 outstanding items, and 1,000 ms p95 end-to-end latency.

The same opaque idempotency values are deliberately reused in different tenants. They must coexist;
only `(tenant_id, idempotency_key)` is an identity.

## Crash boundaries

The plan deterministically restarts worker generations at both durable crash windows:

1. after a queue item is claimed, before its effect exists;
2. after its tenant-scoped effect exists, before the queue acknowledgement.

The old generation's lease is not cleared by the crashed process. Supervision constructs a new real
worker generation, and work becomes claimable only when that persisted lease expires. At the second
boundary, the production executor re-enters its tenant-scoped mutation port: the exact stored
mutation is replayed into the same receipt without applying the role grant twice. A passing report
therefore requires expired-lease recovery, a deduplicated replay for each post-effect crash, one
effect per accepted command, valid worker/repository state transitions, and a completely drained
delayed backlog.

## Run

From the repository root:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run-bounded-load.ps1
```

The default machine-readable report is written to
`.local/reports/p6-recovery-load.json`; `.local` is intentionally ignored. Select another path when
CI needs to retain the artifact:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run-bounded-load.ps1 `
  -OutputPath artifacts\p6-recovery-load.json
```

The command exits nonzero if any assertion fails. Re-running the same revision produces the same
report and fingerprint because the harness uses a logical clock and contains no random or wall-clock
input.

## Required report evidence

The JSON report includes:

- accepted, completed, duplicate, recovered, retry, and exactly-once effect counts;
- worker restarts and coverage of both crash windows;
- outstanding and due-backlog high-watermarks;
- p50, p95, p99, and maximum end-to-end latency;
- delayed-work and cross-tenant opaque-key collision counts;
- observed workload maxima and explicit assertions for all platform ceilings: three intents, four
  reads/four parallel reads, two model calls, one state-changing action, and TurnAssembler windows of
  2 s/8 s, 10 messages, and 12,000 characters.
- real worker tick, executed/replayed terminal outcome, and repository contract-violation counts.
- one boolean `ceiling_guard_coverage` result for every positive boundary, per-run overflow, platform
  contract rejection, planner cap, model reservation exhaustion, and assembler rollover/closure path.

Ceiling observations are not copied from `ExecutionLimits`. The gate obtains them from production
paths: `assert_understanding_budget`, `ReadPlanner.plan`, `InMemoryModelCallReservations`,
`reserve_run_usage`, and TurnAssembler's `start_candidate`/`append_message`/`evaluate_candidate`
transitions. Each path is exercised at its accepted boundary and beyond it (or, for parallel reads,
at a lower pinned cap). CI mutation tests remove representative understanding, planner, usage/model
reservation, action, and assembler guards; they also disable acknowledgement, expired-lease
recovery, and business idempotency. Every deliberate regression must make the gate fail.

The report proves the production application workers and ports over a deterministic persistence
implementation. It complements (and does not replace) the live Mongo integration suite, deployment
monitoring, or receipt reconciliation.
