# ADR 0009: Durable scenario resolution follows an exact tenant assignment

- Status: Accepted
- Date: 2026-08-24

## Context

The compiler produces an authority-free, inactive draft, while runs must pin one exact Active and
Published scenario. The previous API and worker composition recreated code-owned scenarios in
memory. That made a missing version look available after a process restart and provided no durable
assignment, lifecycle receipt, or tenant-scoped compare-and-set boundary.

The action path also has a stronger dependency lock than the Scenario Editor may author. Its
scenario includes server-owned policies, authenticators, actions, and action bindings. Treating an
authority-free editor draft as that scenario would either disable actions or silently grant
authority that was absent from the authorized lifecycle command.

## Decision

Persist immutable scenario content in `scenario_versions`. Every cross-boundary record and
lifecycle artifact carries exact `schema_version = 1.0`. Content is always the compiler-safe
Inactive and Draft definition and is never updated. Publication and lifecycle are a separately
revisioned projection on the same record. Each version durably records its lane and provenance:
`read-runtime` accepts only authority-free definitions, while `action-runtime` accepts only
code-owned definitions with complete action bindings. `scenario_assignments` points one named
tenant runtime lane to an exact scenario reference and exact state revision.

Resolution has no fallback. A repository is constructed with one mandatory tenant and assignment
key. It returns a pinned definition only when all of these remain true:

- the caller tenant equals the repository tenant;
- the requested reference equals the current assignment;
- the assigned state revision equals the stored version state revision; and
- the version is Active and Published.

Missing, Draft, Inactive, Revoked, unpublished, stale-assignment, and cross-tenant material all
fail closed.

Every mutation accepts a strict `ScenarioLifecycleExecution`, containing its Proposal,
AuthorizationRecord, and Command. The state update and `ScenarioLifecycleReceipt` are committed in
one MongoDB transaction. The receipt ledger is also the tenant-scoped idempotency record. Publish
and revoke use a version compare-and-set. Activate and rollback additionally mark the previous
version Inactive, mark the target Active, and move the assignment in the same transaction. An
assigned version must be switched away before it can be revoked.

Idempotency compares stable semantic execution material: tenant, actor, role, server
authenticator, operation, exact scenario/ref/revision/definition, and idempotency key. Volatile
authentication, request, authorization-check, validity, deadline, and completion timestamps do
not change that identity. The ledger still retains the complete original timestamped chain for
audit, and an exact replay returns the original receipt. Reusing a key with different stable
material is a conflict; concurrent identical requests converge on the single committed winner.

Read-only authoring and acting authority use separate durable lanes: `read-runtime` and
`action-runtime`. Owner lifecycle operations over compiler output control only `read-runtime`.
The code-owned acting scenario is installed through its own authorized seed chain and is resolved
from `action-runtime`. One command never mutates both scenario targets or adds authority absent
from its proposal.

The outbox executor registry is keyed by the complete versioned `action_binding_ref`, never by the
logical action name. Each executor is composed with one immutable `ActionBindingLock`; before it
touches a mutation port, it requires the command's action, `action_ref`, and binding ref to match
that lock exactly. Its receipt attests the lock's configured binding and executor refs rather than
copying authority from the command. A deployment may drain a supported older binding only by
registering that exact code-owned lock and executor explicitly alongside the current binding.
There is no dynamic or arbitrary scenario configuration path for executor registration.

## Consequences

- API and worker use the same Mongo adapter and exact resolver semantics, while retaining distinct
  dependency-lock authority.
- A deployment must install its code-owned default scenario versions and assignments before
  serving runs; runtime composition never recreates a missing scenario.
- Restarting a process cannot restore a revoked or deleted assignment.
- A pending command cannot be rerouted through a newer executor merely because its logical action
  name is unchanged; an unavailable exact binding fails closed.
- Concurrent activation cannot expose a torn assignment/version pair; Mongo transaction conflicts
  are safe retry outcomes.
- Published version content remains immutable. Lifecycle state and assignment history are
  reproducible from strict receipts without storing raw editor input.
- Existing databases must run `scripts/mongo-migrate-scenarios.ps1` (also invoked by
  `scripts/mongo-seed.ps1`) before seeding. Legacy code-owned seed records are upgraded
  deterministically; lifecycle audit records without enough persisted authenticator provenance
  are reported for explicit remediation rather than assigned fabricated authority.
- The migration also re-keys legacy version and lifecycle `_id` values to the exact
  tenant+lane identity. Each re-key is a delete+insert inside one Mongo transaction and the
  canonical replacement is verified before commit. A collision with different material is left
  untouched and reported for remediation; an interrupted insert rolls back to the legacy source.
