# ADR 0002: Inference is not authority

- Status: Accepted
- Date: 2026-08-17

## Decision

GPT may produce structured intent hypotheses and response language, but it cannot create
authoritative Evidence, bind identity, verify eligibility, authorize, or execute a command.

Every side effect follows a typed chain:

```text
Evidence -> Verification -> ActionProposal -> AuthorizationRecord -> ActionCommand -> Receipt
```

## Consequences

The runtime remains explainable and testable. Provider output can change without changing the
business authority boundary.
