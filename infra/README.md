# Local MongoDB replica set

This infrastructure is for local experiments only. It starts one unauthenticated MongoDB 8
member, initiates replica set `rs0`, and idempotently creates the baseline collections and
indexes. The port is bound to loopback and is not exposed to the local network.

## Prerequisites

- Docker Desktop with Docker Compose v2
- PowerShell 7 or Windows PowerShell 5.1
- Python 3.12+ with the project `mongo` extra (for deterministic seed data)

Use this application connection string from the host:

```text
mongodb://localhost:27018/?replicaSet=rs0&directConnection=true
```

`directConnection=true` is intentional for this single-node Docker topology. Port `27018`
keeps this sandbox isolated from unrelated local MongoDB instances; services inside the
Compose network use `mongo:27017` instead.

## Validate and start

```powershell
powershell -ExecutionPolicy Bypass -File scripts/mongo-config-check.ps1
powershell -ExecutionPolicy Bypass -File scripts/mongo-bootstrap.ps1
powershell -ExecutionPolicy Bypass -File scripts/mongo-seed.ps1 -PythonPath ./.venv/Scripts/python.exe
powershell -ExecutionPolicy Bypass -File scripts/mongo-smoke.ps1
```

Replica initiation, index creation, and fixture seeding are idempotent. Re-running the
bootstrap verifies the existing configuration; re-running the seed atomically replaces the
same tenant-scoped fixture identities. The smoke check commits a real replica-set transaction.
Configuration drift, including an index with the same name but different keys or options,
fails rather than being silently rewritten.

Phase 2 actively writes `conversation_bindings`, `ingress_receipts`, `assembly_events`,
`turn_candidates`, and immutable `turn_snapshots` in addition to conversations and messages.
`runs`, `action_commands`, and `execution_receipts` remain reserved for later phases. Their first
repositories must introduce explicit storage envelopes and index-projection tests; writing raw
domain `model_dump()` output is unsupported.

To stop MongoDB without losing data:

```powershell
docker compose -f infra/compose.yaml down
```

The `mongo-data` volume persists across restarts. Adding `--volumes` to the down command deletes
the local database and must only be used deliberately.
