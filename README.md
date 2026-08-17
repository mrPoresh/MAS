# Intent-to-Action Platform

Production-shaped experimental platform that turns a message or message history into a controlled outcome through:

```text
assemble -> understand -> resolve -> retrieve -> verify
         -> propose -> authorize -> execute -> compose/store
```

The current milestone is **Phase 1: data and identity foundation**. Executable Phase 0 contracts are now backed by a local tenant-scoped MongoDB replica set, deterministic business fixtures, and trusted email identity resolution. FastAPI endpoints, a real GPT provider, and the Angular admin application remain later phases.

## Technology direction

- Admin UI: Angular
- API and worker: FastAPI / Python 3.12
- Contracts: Pydantic v2
- Persistence: MongoDB replica set
- Semantic inference and translation: GPT through a provider-neutral gateway

## Repository layout

```text
apps/backend/src/intent_platform/domain  strict provider-neutral contracts
apps/backend/src/intent_platform/storage tenant-scoped records, repositories, fixtures
apps/admin-ui                            Angular application placeholder
infra                                   local MongoDB replica set and index manifest
tests/unit                               executable invariant tests
docs/adr                                 architecture decisions
scripts                                  local verification commands
```

## Local setup

Create a Python 3.12+ environment and install the local development extras:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[mongo,dev]"
```

Start and verify the dedicated MongoDB 8 replica set. The host port is `27018` so this sandbox cannot accidentally connect to an unrelated MongoDB on the default port.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\mongo-config-check.ps1
powershell -ExecutionPolicy Bypass -File scripts\mongo-bootstrap.ps1
powershell -ExecutionPolicy Bypass -File scripts\mongo-seed.ps1 -PythonPath .\.venv\Scripts\python.exe
powershell -ExecutionPolicy Bypass -File scripts\mongo-smoke.ps1
```

The seed command is idempotent and writes the two-tenant experimental catalog in one transaction. The smoke command verifies a writable primary, every declared index, and a committed transaction.

## Verify

The default suite does not require an OpenAI API key.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\verify.ps1 -PythonPath .\.venv\Scripts\python.exe
```

To choose an explicit interpreter:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\verify.ps1 -PythonPath C:\\path\\to\\python.exe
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
