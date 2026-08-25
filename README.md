# Intent-to-Action Platform

Production-shaped experimental platform that turns a message or message history into a controlled outcome through:

```text
assemble -> understand -> resolve -> retrieve -> verify
         -> propose -> authorize -> execute -> compose/store
```

The current milestone has completed the **Phase 5 admin and scenario-configuration backend/UI
slice** and is moving into whole-application verification. Persist-first ingress and restart-safe turn assembly remain intact. The bounded run
path performs structured GPT understanding, resolves an exact published scenario, reads
tenant-scoped MongoDB Evidence in parallel, verifies it deterministically, and composes a safe
response. An opt-in worker path can additionally authorize, enqueue, execute, and receipt the two
published business mutations, then schedule a receipt-backed depth-one child that durably stores
the outbound reply. The admin UI now covers environment setup, users, promotion and bonus catalogs,
durable scenario authoring/lifecycle, live ingress, conversations, run inspection, and the
read-only simulator.

## Technology direction

- Admin UI: Angular
- API and worker: FastAPI / Python 3.12
- Contracts: Pydantic v2
- Persistence: MongoDB replica set
- Semantic understanding: GPT through a provider-neutral gateway, as inference only
- Response composition: deterministic templates, currently `en`, `pl`, `de`, `ru` with an `en` fallback

## Repository layout

```text
apps/backend/src/intent_platform/domain  strict provider-neutral contracts
apps/backend/src/intent_platform/application provider-neutral ingress and worker use cases
apps/backend/src/intent_platform/api     FastAPI transport and runtime composition
apps/backend/src/intent_platform/storage tenant-scoped records, repositories, fixtures
apps/backend/src/intent_platform/worker  standalone turn-assembly process
apps/admin-ui                            Angular 21 experiment control room
infra                                   local MongoDB replica set and index manifest
tests/unit                               executable invariant tests
docs/adr                                 architecture decisions
scripts                                  local verification commands
```

## Local setup

Create a Python 3.12+ environment and install the local development extras:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[api,mongo,gpt,dev]"
```

Create the local configuration file and replace the ingress and admin OWNER tokens with distinct
random values. Keep
`.env` local; it is intentionally excluded from Git. Settings classes never discover this file on
their own. The local API and worker scripts pass its path explicitly at their process boundaries,
while tests and reusable constructors remain independent of a developer's checkout.

```powershell
Copy-Item .env.example .env
function New-MasLocalToken {
    $tokenBytes = New-Object byte[] 32
    $tokenGenerator = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $tokenGenerator.GetBytes($tokenBytes)
        [Convert]::ToBase64String($tokenBytes)
    } finally {
        $tokenGenerator.Dispose()
    }
}
$token = New-MasLocalToken
$ownerToken = New-MasLocalToken
$token
$ownerToken
```

Put the first value after `MAS_LOCAL_INGRESS_TOKEN=` and the second after
`MAS_LOCAL_ADMIN_OWNER_TOKEN=` in `.env`. They must be distinct. The optional
`MAS_LOCAL_ADMIN_TESTER_TOKEN` can hold a third distinct value; when it is empty, the ingress
credential is accepted by admin routes as TESTER only. OWNER authority always requires the
separate owner credential. Actor, role, and authenticator are derived from the matched server
credential; `X-MAS-Admin-Role` and `X-MAS-Admin-Actor-ID` are rejected. Local admin routes are
disabled when `MAS_ENV=production`.

Keep `MAS_TENANTS` and
`MAS_WORKER_TENANTS` aligned: the former is the API allowlist and the latter is the worker
allowlist. A syntactically valid tenant header outside `MAS_TENANTS` is rejected with `403` before
any tenant-scoped service or repository is called. To exercise the real semantic simulator, also
put your key after `MAS_OPENAI_API_KEY=`. Keep it empty when you only need Mongo,
ingress, users, or the deterministic test suite; the simulator then returns a safe `503` and no
external model call is attempted. `MAS_OPENAI_MODEL` defaults to the exact pinned `gpt-5.6-luna`
profile and can be changed without editing code. The model name feeds the scenario fingerprint, so
changing it pins a different dependency lock rather than silently reusing the previous one.

Start and verify the dedicated MongoDB 8 replica set. The host port is `27018` so this sandbox cannot accidentally connect to an unrelated MongoDB on the default port.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\mongo-config-check.ps1
powershell -ExecutionPolicy Bypass -File scripts\mongo-bootstrap.ps1
powershell -ExecutionPolicy Bypass -File scripts\mongo-seed.ps1 -PythonPath .\.venv\Scripts\python.exe
# One-off safe re-key/schema migration for pre-lane scenario records.
powershell -ExecutionPolicy Bypass -File scripts\mongo-migrate-scenarios.ps1 -PythonPath .\.venv\Scripts\python.exe
# One-off, only for a database that ran the action path before run_budgets existed.
powershell -ExecutionPolicy Bypass -File scripts\mongo-migrate-run-budgets.ps1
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

## Run the current stack

Start the API and worker in two separate terminals:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run-api.ps1
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run-worker.ps1
```

The API is available at `http://127.0.0.1:8000`; its interactive OpenAPI page is `/docs`. Admin
features, ingress, and the simulator use the API process. The API accepts only the explicit
comma-separated allowlist in `MAS_TENANTS`. The worker is required for persist-first turn assembly
and processes only the explicit comma-separated allowlist in `MAS_WORKER_TENANTS`.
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

### Enable the action path

By default the worker only assembles turns: the platform is read-only under
`docs/adr/0005-read-only-runtime-scope.md`, and nothing consumes `turn_snapshots`.

Setting `MAS_WORKER_ACTION_PATH_ENABLED=true` adds two more ticks per tenant. The first claims a
sealed turn, runs the read-only core against the acting scenario, and drives propose → authorize →
commit → enqueue. Its launch transaction writes the `RunRecord`, optional business command, fixed
`ReplyPlan`, and clarification stamp together. The second tick dispatches durable commands into
their pinned executors. Completing a business receipt atomically makes the parent terminal and
enqueues one deterministic depth-one `StoreReply` child.

That switch lets the worker **change user roles or flag a conversation for an operator**, so it stays off
unless an operator turns it on, and the process refuses to start without `MAS_OPENAI_API_KEY`
because launching a run makes a model call.

Two business mutations are reachable from published intents. `request_bonus` awards nothing: it
adds the `bonus_req` role, which records that the subject is worth reviewing, and the back office
reacts to that role change on its own. A `bonus_blocked` role is refused at verification, so no
action is even proposed, and the role grant is conditional inside MongoDB so a blocked or
already-requested account is never mutated. `mark_operator_required` revision-fences and flags the
conversation for a human. `store_reply` is deliberately not intent-owned: only a completed
business receipt can create its child run and outbox entry. Noncompleted receipts create no child,
and a `StoreReply` command cannot create a grandchild. The parent and child each execute at most
one state-changing action, as specified by
`docs/adr/0006-receipt-backed-durable-delivery.md`.

Clarification progress is part of the same durable run commit, not a best-effort write after it.
The conversation stores one versioned episode with a sealed-revision watermark: unresolved turns
one and two finish as `needs_clarification`, the third finishes as `handoff`, and no fourth question
can be produced. The exact third transition atomically prepares the
`mark_operator_required` command, so a committed handoff cannot stop without executable operator
delivery. A superseded run or a runtime that failed closed changes neither the counter nor the
episode. A recognized result closes the episode while retaining the last-counted revision for
idempotent replay checks. The run record, optional command, reply plan, episode CAS, and sealed-turn
stamp commit in one MongoDB transaction, so a race rolls the launch back and retries the turn.

Existing local databases must be migrated with the API and workers stopped before the updated
worker is enabled:

```powershell
powershell -ExecutionPolicy Bypass -File scripts/mongo-migrate-clarification-episodes.ps1
```

Missing and zero legacy counters migrate automatically. A nonzero counter cannot prove which
sealed revision produced it or whether its reply/handoff committed, so the script leaves it intact,
reports remediation required, and exits nonzero instead of inventing history.

The receipt-backed action path is also a hard cutover boundary. Before enabling it against a
persisted environment, stop the workers and drain or explicitly reconcile every nonterminal legacy
action command, or perform an offline backfill from authoritative audit data. Current user roles,
handoff flags, or outbound messages are not enough to invent exact `action_mutations` provenance,
so the runtime deliberately fails closed instead of declaring an old crash-window mutation
completed. New run envelopes use schema `3.0`; schemas `1.0` and `2.0` remain readable for
inspection and explicit legacy handling only. Schema `3.0` also carries the transactional sequence
visibility fence that prevents a late completed `StoreReply` receipt from changing an already
sealed conversation snapshot.
If dispatch encounters a legacy, orphaned, or malformed command, it atomically quarantines that
command in dead letter with an explicit reconciliation reason instead of executing it or repeatedly
poisoning the queue.

Because no published action moves value, none of them is high risk and none requires an in-band
approval. `approval_roles`, `ApproverPrincipal`, and the pinned authenticator stay in the dependency
lock as the vocabulary an approval must draw from once such an action is published.

One limit is worth knowing: there is no live emergency-deny source. The policy engine and the commit
boundary both read the same pinned epoch, so a future switch can only make the gate stricter, never
looser.

### Run the Angular admin panel

The frontend package manager is pinned by the `packageManager` field and resolved through
Corepack, which ships with Node. Do not install pnpm globally; the pin is what keeps a clean clone
reproducible. Node 20.19+ is required, matching the `engines` range.

In a third terminal, install the locked frontend dependencies and start Angular:

```powershell
cd C:\Work\mas\apps\admin-ui
corepack pnpm install --frozen-lockfile
corepack pnpm start
```

`pnpm-lock.yaml` is committed, so `--frozen-lockfile` must succeed without rewriting it. The
`apps/admin-ui/pnpm-workspace.yaml` uses `allowBuilds` to name the exact packages permitted to run
install scripts; anything not on that list is installed without executing code.

Open `http://localhost:4200`. On **Environment**, enter `tenant-a` and a configured bearer from
`.env`: ingress/tester for read-only exploration, or the separate OWNER token for mutations. The
role selector is presentation-only; the server ignores it for authorization and derives authority
from the bearer. **Test users** exposes tenant-scoped keyset list/create. **Promotions** manages the
tenant's promotion catalog; **Bonus catalog** manages authoritative bonus metadata through
owner-authorized, idempotent, CAS-checked durable receipts without granting `bonus_eligibility`,
which remains a deterministic verifier/policy decision. **Live chat** sends real persist-first ingress messages;
**Conversations** and **Run inspector** expose stored turns, bounded audit stages, durable commands,
and receipts without raw provider payloads. Live chat labels a reply `delivered` only when the
completed `StoreReply` receipt matches the exact stored outbound message; pending, failed, and
missing proof remain visibly non-delivered. **Simulator** accepts optional history plus 1–10
current-turn fragments and renders the allowlisted understanding/read/verification trace plus a
mutation-free proposal/authorization preview from the same pinned ACTION lane used by Live Chat.
It never crosses the commit boundary.
**Scenario Editor** builds a structured draft from tenant-filtered, server-owned
`intent + tool + purpose` capabilities and compiles it to an immutable `inactive` + `draft`
scenario. A TESTER or OWNER credential can save that compiled draft through a durable
Proposal → Authorization → Command → Receipt chain. **Scenario versions** lists the tenant's
immutable READ-lane versions and exact runtime assignment; only the server-authenticated OWNER can
publish, activate a newer version, roll back to an older version, or revoke an inactive published
version. For the seeded combined
example, use `shared@example.test`, language `ru`, and two fragments:
`Когда моя выплата?` and `И могу ли я получить бонус?`. Generate a new `simulation_id` for each
experiment; reuse is rejected with `409` until durable result replay is implemented.

The development UI reads `apps/admin-ui/public/runtime-config.json`. Its `/api` base is proxied to
`http://127.0.0.1:8000`; no backend CORS relaxation is required. The bearer is stored only in the
current tab's `sessionStorage`.

Live Chat and Simulator now share the same bounded, history-aware model-input contract. Live Chat
sources tenant/user/conversation-fenced history from stored messages and accepts assistant text
only when receipt-backed delivery is proven; Simulator accepts the equivalent history explicitly
and stays read-only. Context may resolve follow-ups but is never Evidence or authorization. See
[`docs/runbooks/contextual-conversations.md`](docs/runbooks/contextual-conversations.md) for the
JSON envelope, rollout modes and canary gates, safety rules, and the bonus request -> status test.

All admin writes below require `Idempotency-Key`; catalog state changes also carry the current
`expected_revision` in the JSON body. Reads are available to a server-authenticated TESTER or
OWNER. User, promotion, bonus, and scenario lifecycle mutations require OWNER, except saving a
compiled scenario draft, which TESTER may also perform:

- `POST /v1/admin/users`
- `POST /v1/admin/promotions`
- `POST /v1/admin/promotions/{promotion_id}/enabled`
- `POST /v1/admin/bonuses`
- `POST /v1/admin/bonuses/{bonus_id}/active`
- `POST /v1/admin/scenario-editor/drafts`
- `POST /v1/admin/scenario-editor/{publish|activate|rollback|revoke}`

The API derives OWNER/TESTER, actor, and authenticator from the matched server-owned bearer. It
never trusts a UI selector or actor/role header, and the ingress-token fallback is TESTER-only.

## Verify

The default suite does not require an OpenAI API key.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\verify.ps1 -PythonPath .\.venv\Scripts\python.exe
```

To choose an explicit interpreter:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\verify.ps1 -PythonPath C:\\path\\to\\python.exe
```

Optional live Mongo integration tests use the seeded local replica set and a deterministic fake
model, so they also make no external GPT call. The live action E2E covers both bonus and operator
business receipts through their single stored outbound replies:

```powershell
$env:MAS_RUN_LIVE_MONGO_TESTS = "1"
.\.venv\Scripts\python.exe -m pytest -q tests\integration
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

The current admin slice includes shell, tenant selection, environment health, receipt-backed
test-user/promotion/bonus management, live ingress chat, conversation/run persistence views,
command/receipt inspection, the read-only simulator, and durable structured scenario authoring,
lifecycle, assignment, and runtime resolution. Remaining roadmap work belongs to the subsequent
whole-application acceptance and release phases. The normative specification, implementation plan, current task statuses, and
stabilization snapshots are maintained in Notion; repository code and executable tests remain the
delivery evidence.
