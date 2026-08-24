# ADR 0006: Receipt-backed durable delivery

- Status: Accepted
- Date: 2026-08-24

## Context

A deterministic success reply must not be stored before its business action completes. Doing the
business mutation and storing its reply in one run would also exceed the ceiling of one
state-changing action per run.

## Decision

- The launch transaction commits the `RunRecord`, its optional business command, the fixed
  `ReplyPlan`, and the clarification revision stamp together.
- The exact third unresolved clarification atomically prepares `MarkOperatorRequired`; it cannot
  finish as a handoff with no executable command.
- A business mutation and its receipt retain exact tenant, command, binding, idempotency, and
  before/after revision provenance. An outbound message additionally retains its content
  fingerprint and original delivery revision window for exact replay.
- Only a `COMPLETED` business receipt may atomically commit the receipt, terminal parent run, and
  one deterministic depth-one child containing one `StoreReply` command and outbox entry.
- A child recovered after a worker crash receives its bounded delivery window from the atomic
  parent-receipt persistence attempt, not from the older business-mutation timestamp.
- A noncompleted receipt creates no child. `StoreReply` cannot create another child, so delivery
  has no grandchild path.
- The parent business run and delivery child each retain the one-action ceiling. The child uses no
  model or read calls and can only store the already fixed reply.

## Consequences

Success text is durable only after the receipt proves the business effect. Crashes replay the same
provenance instead of duplicating a reply, and a newer inbound revision does not cancel an already
committed delivery. Live Mongo end-to-end coverage now proves bonus and operator business paths
through their outbound messages. The admin conversation projection reports `delivered` only when
the completed child `StoreReply` receipt and its exact provenance-bearing outbound message agree;
an in-flight, failed, or incomplete chain is reported as pending, failed, or missing without
exposing composed text as if it had been sent.

This is a hard cutover for nonterminal commands created by the earlier action path. Existing roles,
handoff flags, and messages cannot prove which exact command produced them, so deployment must
drain those commands or backfill them offline from authoritative audit data. The runtime must never
infer a completed receipt from current mutable state. Version-1 runs remain read-only inspection
artifacts; their legacy or orphan commands are quarantined with an explicit reconciliation reason
instead of being executed or allowed to poison dispatch.
