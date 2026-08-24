# ADR 0004: Persist-first ingress and durable turn assembly

## Status

Accepted for the experimental application.

## Context

One logical user turn may arrive as several channel events. Channels can retry an
event, requests can race, and the API or worker can restart between persistence and
assembly. Treating an HTTP request or an in-process timer as the source of truth would
therefore create duplicate messages, lose fragments, or assemble different turns after
a restart.

The local API is also a trust boundary. Tenant and identity attributes must not be
accepted from the same JSON body that contains user text.

## Decision

- FastAPI accepts a strict untrusted message body. A local Bearer credential is checked
  before tenant, trusted email, and source language headers are converted into an
  internal `InboundEnvelope`. This local credential is an experimental admin boundary,
  not the future production identity adapter.
- Ingress is persist-first. One MongoDB transaction binds the external conversation to
  a resolved user, advances the canonical conversation revision and message sequence,
  inserts one immutable inbound message, records the idempotent receipt, and creates
  exactly one assembly event.
- Deduplication keys are tenant-scoped. An exact replay returns the original identifiers;
  reuse of a source event or idempotency key with different content fails closed.
- Assembly events are durable inputs, not timers. A worker leases them and applies each
  fragment to one persisted `TurnCandidate` per tenant and conversation. Candidate state
  contains ordered messages, high watermark, pinned limits, and logical deadlines, so a
  process restart cannot reset a window.
- Quiet and hard deadlines derive from persisted message receipt times. Worker clock time
  may decide that a deadline has elapsed but cannot rewrite it.
- While a restarted worker drains already-durable events, each fragment is fenced against
  the previous deadline by its persisted receipt time. Processing time closes the candidate
  only after the due event backlog is empty, so delayed processing cannot split one historical
  message burst into several turns.
- A closed candidate is stored as an immutable `TurnSnapshot`. The accepted ceilings are
  a two-second quiet window, an eight-second hard window, ten messages, and 12,000
  assembled characters.
- A fragment received before the explicit `ActionCommit` fence supersedes the active run.
  After that fence it is audit-only for that run and starts or joins later work instead.
- Clarification progress is stored as one versioned episode on the canonical conversation.
  Attempts one and two request clarification; the third produces a handoff decision and a
  persisted revision watermark prevents a replay from counting the same sealed turn twice.
  The run record, episode compare-and-swap, and sealed-turn stamp share one MongoDB transaction;
  superseded and failed-closed runs do not change the episode.
- API and worker remain separate processes over the same domain contracts and MongoDB
  state. FastAPI background tasks are not a durable scheduling mechanism.
- `Conversation.revision` and message `sequence` use the successful MongoDB CAS/transaction
  as their linearization point. Overlapping HTTP requests do not promise wall-clock timestamp
  order; callers that require stronger ordering must submit sequentially, while a production
  channel adapter must provide a trusted source sequence or ordered partition.
- The Phase 2 worker intentionally processes one item per tenant tick with event-first priority.
  This is sufficient for interactive prototype traffic, but fair bounded batching and measured
  backlog/SLO gates are required before sustained production ingress.

## Consequences

- MongoDB must run as a replica set because the ingress boundary is transactional.
- The system writes more small records, but every accepted response can be reconciled to
  a receipt, message, event, candidate, and eventually a snapshot.
- A caller with the local Bearer token can select the experimental tenant and identity.
  Production must replace this dependency with verified channel or authentication claims;
  the message body remains untrusted in either case.
- Candidate and event leases need bounded retry and recovery tests. Expired leases may be
  reclaimed, but stale workers cannot complete state through a failed compare-and-swap.
- The checked-in worker ID is only for one local process. Scaled or restarted production workers
  require a unique instance identity plus a lease generation/token fence so a zombie process can
  never share ownership with its replacement.
- The local runtime handles its tenant allowlist in one process. Production requires per-tenant
  failure isolation or external supervision so one tenant adapter failure cannot stop progress
  for the rest of the allowlist.

## Production migration gate

Before exposing ingress outside a developer machine, replace the local shared token with
an authenticated channel adapter, move secrets to the deployment secret store, add rate
limits and DLP/retention policy, introduce trusted source ordering where the channel requires it,
replace the one-item scheduler with fair bounded batching and backlog metrics, add generation-
fenced worker identities, isolate tenant failures, and run the same repository and turn-assembly
contract tests against the production adapters.
