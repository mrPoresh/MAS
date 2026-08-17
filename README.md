# Intent-to-Action Platform

Production-shaped experimental platform that turns a message or message history into a controlled outcome through:

```text
assemble -> understand -> resolve -> retrieve -> verify
         -> propose -> authorize -> execute -> compose/store
```

The current milestone is **Phase 2: persist-first ingress and turn assembly**. A trusted local
FastAPI boundary resolves a tenant-scoped user, atomically stores every inbound message, and emits
durable work for a separate restart-safe worker. The worker assembles short message bursts into an
immutable `TurnSnapshot` using the pinned quiet, hard, message, and character limits.

## Technology direction

- Admin UI: Angular
- API and worker: FastAPI / Python 3.12
- Contracts: Pydantic v2
- Persistence: MongoDB replica set
- Semantic inference and translation: GPT through a provider-neutral gateway

## Repository layout

```text
apps/backend/src/intent_platform/domain  strict provider-neutral contracts
apps/backend/src/intent_platform/application provider-neutral ingress and worker use cases
apps/backend/src/intent_platform/api     FastAPI transport and runtime composition
apps/backend/src/intent_platform/storage tenant-scoped records, repositories, fixtures
apps/backend/src/intent_platform/worker  standalone turn-assembly process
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
.\.venv\Scripts\python.exe -m pip install -e ".[api,mongo,dev]"
```

Create the local configuration file and replace the ingress token with a random value. Keep
`.env` local; it is intentionally excluded from Git.

```powershell
Copy-Item .env.example .env
$tokenBytes = New-Object byte[] 32
$tokenGenerator = [System.Security.Cryptography.RandomNumberGenerator]::Create()
$tokenGenerator.GetBytes($tokenBytes)
$token = [Convert]::ToBase64String($tokenBytes)
$tokenGenerator.Dispose()
$token
```

Put the printed value after `MAS_LOCAL_INGRESS_TOKEN=` in `.env`. Phase 2 does not call GPT, so
`MAS_OPENAI_API_KEY` stays empty.

Start and verify the dedicated MongoDB 8 replica set. The host port is `27018` so this sandbox cannot accidentally connect to an unrelated MongoDB on the default port.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\mongo-config-check.ps1
powershell -ExecutionPolicy Bypass -File scripts\mongo-bootstrap.ps1
powershell -ExecutionPolicy Bypass -File scripts\mongo-seed.ps1 -PythonPath .\.venv\Scripts\python.exe
powershell -ExecutionPolicy Bypass -File scripts\mongo-smoke.ps1
```

The seed command is idempotent and writes the two-tenant experimental catalog in one transaction. The smoke command verifies a writable primary, every declared index, and a committed transaction.

MongoDB Compass does not auto-discover this local container as an Atlas cluster. Create a new
Compass connection manually with:

```text
mongodb://localhost:27018/?replicaSet=rs0&directConnection=true
```

The database is `intent_platform`. It is a single local MongoDB member configured as replica set
`rs0`, which is enough for the transactions used by the prototype.

## Run Phase 2

Start the API and worker in two separate terminals:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run-api.ps1
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run-worker.ps1
```

The API is available at `http://127.0.0.1:8000`; its interactive OpenAPI page is `/docs`. The
worker processes only the explicit comma-separated tenant allowlist in `MAS_WORKER_TENANTS`.
The local HTTP contract linearizes overlapping requests by their committed conversation sequence,
not by client wall-clock timestamps. Send the next fragment after the previous `202` response;
production channel adapters that need a stronger guarantee will supply trusted source ordering.

With the generated token still in `$token`, send two fragments within the two-second quiet window:

```powershell
$headers = @{
    Authorization = "Bearer $token"
    "X-MAS-Tenant-ID" = "tenant-a"
    "X-MAS-Trusted-Email" = "shared@example.test"
    "X-MAS-Source-Language" = "ru"
}
$first = @{
    source_event_id = "demo-event-1"
    conversation_key = "demo-conversation"
    idempotency_key = "demo-idempotency-1"
    message_text = "Когда будет моя выплата"
} | ConvertTo-Json
$second = @{
    source_event_id = "demo-event-2"
    conversation_key = "demo-conversation"
    idempotency_key = "demo-idempotency-2"
    message_text = "и могу ли я получить бонус?"
} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/v1/ingress/messages -Headers $headers -ContentType application/json -Body $first
Start-Sleep -Milliseconds 500
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/v1/ingress/messages -Headers $headers -ContentType application/json -Body $second
```

After the quiet window, one document in `turn_snapshots` contains both message IDs and the joined
text. Repeating an identical event and idempotency key returns the same identifiers without a
second message, revision, event, or snapshot.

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

The Angular admin panel begins in Phase 3 with shell, tenant selection, environment health, and
test-user management. The normative specification, implementation plan, and task statuses are
maintained in Notion.
