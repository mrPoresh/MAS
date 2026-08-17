# ADR 0003: Tenant-scoped MongoDB foundation

Status: Accepted  
Date: 2026-08-17

## Context

The prototype must exercise the same identity and isolation boundaries that a
production adapter will use. Email is the business lookup key in the existing
environment, while one shared core serves multiple brands (tenants).

## Decision

- Run local MongoDB as a single-node replica set so transactions, retryable
  writes, and causal revision checks are available during the prototype.
- Give every business document an explicit `tenant_id`; repositories are
  constructed with a non-optional tenant scope and never accept an unscoped
  query.
- Use immutable internal `user_id` as the primary reference. Store
  `email_normalized` only as a trusted lookup key with a unique compound index
  on `(tenant_id, email_normalized)`.
- Resolve identity only from trusted ingress metadata. Message text is never an
  identity source.
- Preserve upstream `raw_status` next to a deterministic normalized category
  and a separately allowlisted safe reason.
- Keep index declarations and deterministic seed fixtures in code. Bootstrap is
  idempotent and testable without a live server; a live replica-set smoke test
  verifies the same declarations when MongoDB is available.
- Treat `runs`, `action_commands`, and `execution_receipts` as reserved
  collections only in this phase. Before their first writer is enabled, the
  owning phase must add an explicit storage projection/codec and prove every
  indexed path against that projection; a domain `model_dump()` is not a
  persistence contract.

## Consequences

- The same email may exist in different tenants but cannot be duplicated inside
  one tenant.
- Missing, duplicate, inactive, or untrusted identity states are typed failures,
  not `None` or best-effort matches.
- Cross-tenant access requires an explicit programming error and is covered by
  repository guard tests.
- Production migration replaces Mongo adapters without changing the domain or
  identity contracts.
- Reserved runtime collections have no Phase 1 writer. Their current indexes
  must not be relied on until Phase 3/4 projection tests accept them.
