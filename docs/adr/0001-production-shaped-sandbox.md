# ADR 0001: Production-shaped sandbox

- Status: Accepted
- Date: 2026-08-17

## Decision

The prototype uses production contracts for tenant scope, revisions, authorization,
idempotency, receipts, recovery, replay, and evaluation while limiting all data and side effects
to the local sandbox.

## Consequences

The first demo takes longer than a disposable chatbot, but core code can move behind production
adapters. External channels and the real role system remain out of scope until exit gates pass.
