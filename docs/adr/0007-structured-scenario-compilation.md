# ADR 0007: Structured scenario compilation is allowlisted and authority-free

- Status: Accepted
- Date: 2026-08-24

## Context

Operators need to author tenant-scoped scenarios without turning the admin surface into an
arbitrary-code, arbitrary-endpoint, or secret-bearing configuration system. Runtime scenarios are
immutable and version-pinned, while the existing read planner trusts exact tool, input-schema,
output-schema, purpose-grant, graph, and execution-limit contracts.

## Decision

The Scenario Editor submits only a strict structured `ScenarioDraft`. Tenant identity comes from
the authenticated admin context and is not accepted in the body. Every read must match a
server-owned `(intent_id, exact tool_ref, exact purpose)` capability in the selected base profile.
Schemas and artifact kinds come from the same tenant-filtered catalog; runtime handlers and
provider configuration are never exposed.

Compilation is deterministic over the normalized draft, catalog, base profile, tenant, and
compiler version. It validates exact references and tenant grants, graph cycles and depth,
cross-intent dependencies, and the worst valid combination of up to three intents against the
four-read and four-parallel-read ceilings. The semantic fingerprint covers the complete draft, so
changing any binding changes the compiled scenario reference.

A successful result is always `draft` and `inactive`. Its dependency lock is authority-free and
contains only the exact tenant-visible tools selected by the draft. It includes a content-free
typed audit trace and cannot be resolved or executed. Rejected input returns bounded diagnostics
without persisting or reflecting raw payloads.

P5-03 is compile-only. Durable scenario/version storage and tenant-scoped resolution belong to
P5-05. Publish, activate, revoke, assignment, and owner/tester authorization belong to P5-04.

## Consequences

- The editor cannot introduce code, URLs, headers, credentials, provider settings, policies,
  actions, executors, or arbitrary JSON schemas.
- A tenant grant for one purpose cannot be reused under another intent, even when both reference
  the same tool.
- A scenario may support the full intent catalog; limits apply to every possible run subset of at
  most three intents rather than to the catalog as a whole.
- The server compiler remains authoritative even when the Angular editor performs advisory input
  validation.
- Adding a new tool or base profile requires a code-reviewed catalog change before authors can use
  it.
