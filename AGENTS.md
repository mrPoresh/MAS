# Repository instructions

These instructions apply to the whole repository.

## Architecture boundaries

- `intent_platform.domain` must not import FastAPI, MongoDB, OpenAI, Angular, or provider SDK types.
- Domain contracts are strict, immutable, tenant-scoped, versioned, and independently testable.
- GPT output is inference, never authoritative Evidence, authorization, or execution.
- Side effects require Proposal -> AuthorizationRecord -> Command -> Receipt.
- Repository, cache, command, and idempotency keys must include tenant scope.
- API and worker are separate processes that depend on the same shared core.

## Development rules

- Preserve the accepted platform ceilings: 3 intents, 4 read calls/parallel reads, 2 model calls, 1 state-changing action.
- Preserve TurnAssembler ceilings: quiet 2s, hard 8s, 10 messages, 12000 characters.
- Add or update automated tests for every domain invariant or state transition.
- Do not add arbitrary-code, arbitrary-endpoint, or secret-bearing scenario configuration.
- Keep external integrations behind ports and contract tests.

## Verification

Run `powershell -ExecutionPolicy Bypass -File scripts/verify.ps1` from the repository root.
