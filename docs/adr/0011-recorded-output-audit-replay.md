# ADR 0011: Recorded-output audit and comparative replay

- Status: Accepted
- Date: 2026-08-24

## Context

P6 needs to replay a run for audit and compare two runs without silently performing the run again.
Re-executing understanding, reads, policy, or commands would observe newer state, could spend model
budget, and could repeat a side effect. Returning the existing `RunAudit` directly would also expose
raw input and response text that are intentionally absent from evaluation and observability records.

## Decision

Audit replay is a read-only projection over the persisted `RunInspection`:

1. `AuditReplayApplicationService` depends only on `RunInspectionService`. Its dependency graph has
   no model, read-tool, business mutation repository, outbox writer, or executor port.
2. A replay uses the `RunAudit`, command summaries, and receipt summaries already recorded for the
   requested tenant and run. Missing, cross-tenant, malformed, incomplete, or contradictory chains
   fail with typed errors. Evidence refs must remain within their recorded intent, and an action
   chain requires both an explicit recorded request and an approved verification verdict.
3. Raw input, response text, Evidence facts, classifications, resource identifiers, reason detail,
   provider payloads, command arguments, and secrets are excluded. Where equality must be detected,
   the projection emits a SHA-256 diagnostic reference. A hash is neither Evidence nor authority and
   can never authorize or execute an action.
4. Comparative replay uses the same P6 structural trajectory comparator as the frozen evaluation
   suite. It compares ordered intents, reads/tool refs, Evidence refs, verdicts, the action chain,
   redacted response/failure facts, resource counters, latency, tokens, and cost. Comparator or
   result-contract failures are also translated to sanitized, typed replay errors.
5. Read parallelism is never inferred from read count. New `RunUsageAudit` records the actual
   `max_parallel_reads_observed` from the durable read reservation plus an explicit recorded flag.
   Historical audits with reads but without this evidence are incomplete for replay and fail closed.
6. Admin access is through authenticated GET endpoints. Replay output is diagnostic and immutable;
   no POST/PUT mutation endpoint exists.

## Consequences

Operators can reproduce exactly what the persisted record says and compare it with another recorded
run without touching business state. Historical records that predate a required recorded field may
remain inspectable in the Run Inspector but cannot be presented as a complete replay. Fingerprints
support safe equality checks but do not prove the truth of the underlying content.
