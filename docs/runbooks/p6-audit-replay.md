# P6 audit replay runbook

Audit replay reads already-persisted outputs. It never calls GPT, read tools, policy engines,
business mutation collections, the command dispatcher, or an executor.

## Endpoints

With the same authenticated admin headers used by the Run Inspector:

```text
GET /v1/admin/runs/{run_id}/audit-replay
GET /v1/admin/runs/{baseline_run_id}/comparative-replay?candidate_run_id={run_id}
```

The first endpoint returns a strict `recorded_outputs` trajectory and its fingerprint. The second
returns safe field paths, redacted expected/actual values, and bounded latency/token/cost deltas.
Both responses state `read_only: true`.

## Interpreting failures

- `audit_replay_not_found` (`404`): no run with that identifier exists in the authenticated tenant.
- `audit_replay_rejected` (`400`): the identifier is invalid.
- `audit_replay_incomplete` (`409`): the run exists, but a recorded audit, terminal receipt, or
  observed parallel-read value is missing. Wait for a running command to settle; historical missing
  data must not be invented.
- `audit_replay_malformed` (`500`): recorded stages contradict the strict trajectory contract.
- `audit_replay_unavailable` (`503`): tenant-scoped inspection storage cannot be read safely.

Never treat a replay, comparison, or SHA-256 diagnostic reference as Evidence, authorization, a
receipt, or proof that a response was delivered. Durable domain records remain authoritative.

## Verification

```powershell
.\.venv\Scripts\python.exe -m unittest `
  tests.unit.test_audit_replay `
  tests.unit.test_admin_audit_replay_api `
  tests.integration.test_audit_replay_storage_integration -v
```
