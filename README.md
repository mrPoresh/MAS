# Intent-to-Action Platform

Production-shaped experimental platform that turns a message or message history into a controlled outcome through:

```text
assemble -> understand -> resolve -> retrieve -> verify
         -> propose -> authorize -> execute -> compose/store
```

The current milestone is **Phase 0: executable contracts**. It deliberately starts without a real GPT provider, MongoDB mutation, or Angular build so the safety boundary is testable before infrastructure is added.

## Technology direction

- Admin UI: Angular
- API and worker: FastAPI / Python 3.12
- Contracts: Pydantic v2
- Persistence: MongoDB replica set
- Semantic inference and translation: GPT through a provider-neutral gateway

## Repository layout

```text
apps/backend/src/intent_platform/domain  strict provider-neutral contracts
apps/admin-ui                            Angular application placeholder
tests/unit                               executable invariant tests
docs/adr                                 architecture decisions
scripts                                  local verification commands
```

## Verify Phase 0

The tests use only Python and Pydantic; no external service or API key is required.

```powershell
powershell -ExecutionPolicy Bypass -File scripts/verify.ps1
```

To choose an explicit interpreter:

```powershell
powershell -ExecutionPolicy Bypass -File scripts/verify.ps1 -PythonPath C:\\path\\to\\python.exe
```

## Current limits

| Limit | Platform ceiling |
|---|---:|
| Intents per logical turn | 3 |
| Read tool calls | 4 |
| Parallel read tools | 4 |
| GPT calls | 2 |
| State-changing actions | 1 |
| Quiet / hard turn window | 2s / 8s |
| Messages / characters per turn | 10 / 12000 |

The normative specification, implementation plan, and task statuses are maintained in Notion.
