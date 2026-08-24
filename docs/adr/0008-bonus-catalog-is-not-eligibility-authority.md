# ADR 0008: Bonus catalog data is not eligibility authority

Status: accepted

Date: 2026-08-24

## Context

MongoDB already declared tenant-scoped indexes for a `bonuses` collection, while the
deterministic read-only verifier decided `bonus_eligibility` from trusted account evidence and
policy. Adding an administrative catalog creates a tempting but unsafe shortcut: treating an
active record, country match, or listed required role as proof that a particular user is eligible.

Catalog maintenance and eligibility have different authorities. The catalog owns which bonus
definitions exist and their descriptive policy inputs. It does not observe all user evidence and
must not bypass deterministic verification.

## Decision

`BonusRecord` is authoritative tenant-scoped catalog data with the indexed fields `bonus_id`,
`active`, `country`, and `required_roles`, plus a server-owned revision. The admin boundary permits
only bounded keyset list, create, and active-state changes. Tenant identity comes exclusively from
the authenticated admin context.

Create and active-state changes are side effects. They therefore use the reusable bounded admin
configuration chain `Proposal -> AuthorizationRecord -> Command -> Receipt`. Only a
server-authenticated Owner principal may produce a command. Every mutation requires a
tenant-and-resource-scoped idempotency key; active-state changes also require the observed revision
and execute as compare-and-set. MongoDB commits the resource mutation and the immutable receipt in
one transaction. Exact semantic retries (including retries after reauthentication at a later time)
return the original receipt; a reused key with different actor, authenticator, operation, target,
revision, state, or payload conflicts.

The active catalog reader accepts only `country` and a bounded `limit`. It intentionally accepts
no subject ID or user roles and returns metadata, not an eligibility result. A matching record can
be used as deterministic policy input in a future explicitly reviewed scenario, but only the
verifier/policy boundary may decide `bonus_eligibility`. GPT output and catalog presence cannot
grant eligibility or authorize `request_bonus`.

## Consequences

- The catalog can be administered and read independently for every tenant, including overlapping
  bonus IDs.
- Required roles remain visible metadata and cannot become an implicit allow decision.
- Wiring the reader into a scenario requires a separate reviewed capability and verifier change;
  M-01 does not silently alter Phase 3 behavior.
- Disabling a bonus advances its revision and changes catalog visibility without rewriting its
  identity or policy metadata.
- Stale, missing, duplicate, unchanged, or expired commands persist a non-completed receipt and do
  not change catalog state. The API and UI treat only `COMPLETED` as success.
- The generic receipt ledger is indexed by tenant, closed resource kind, and idempotency key, so
  the same textual key remains independent across tenants and resource kinds.
- No arbitrary endpoint, code, JSON schema, provider configuration, or secret is accepted by the
  bonus admin API or UI.
