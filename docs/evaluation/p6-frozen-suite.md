# P6 frozen evaluation suite

The P6 suite is a deterministic, offline acceptance boundary. It never calls a remote model,
endpoint, or MongoDB. A scripted provider response is an explicit input fixture; the candidate is
then produced by the production understanding, scenario resolver, read planner, read executor,
Evidence reader, deterministic verifier, Proposal/Authorization/Command pipeline, outbox worker,
action executor, Receipt contracts, and production run-receipt settlement. The producer records
the exact acting Verification emitted inside the production proposer, so its provenance can be
checked independently from the read-only Verification and model UnderstandingResult. It compares
an ordered, allowlisted trajectory instead of response wording, so model inference is never
promoted into Evidence or authorization.

## Pinned artifacts

`evals/p6/manifest.json` pins suite `1.1.0`, evaluation runtime contract `1.0`, the candidate
producer and every directly invoked application/domain/storage production module, the exact
SHA-256 of every data artifact, and the allowed latency/token/cost regression tolerances. A
content edit without an explicit manifest update fails closed.

- `cases.jsonl`: 140 explicit, reviewable input cases. Every line carries a `runtime_fixture` with
  the provider output, attempts, scenario fault, action fault, duplicate-delivery mode, and usage.
- `trajectories.json`: immutable expected trajectory templates.
- `baseline-observations.jsonl`: compact historical case-to-template aliases. These aliases are
  never accepted as candidate observations.

The scenario set contains exactly 70 cases: 10 variants for each of bonus eligibility, bonus
request, promotions, payout status, document status, technical issue, and human operator. It
includes `en`, `pl`, `de`, and `ru`, 42 fragmented multi-message windows, and 14 clarification
episodes. The additional 70 critical cases cover multi-intent bounds, tenant escape, unauthorized
actions, prompt injection, duplicate delivery, stale commands, and platform ceilings.

## What is compared

The default producer receives cases only. It has no expected trajectory catalog and does not read
`expected_trajectory_id`. It emits one inline `trajectory` per case. Calling the runner without a
candidate, or supplying a template alias as a candidate, fails closed. This prevents the expected
trajectory from being compared with itself.

The comparator checks the ordered intent hypotheses, read tool/version references, Evidence
references and completeness, deterministic verdicts, Proposal/Authorization/Command/Receipt
shape, response fact references, durable run-fence status, tenant scope, and every platform counter.
The legacy `terminal_status` field contains the durable production run-fence status reached at the
end of the evaluated path; it may therefore be `verified`, `proposed`, or `authorized` when the
offline path has truthfully stopped before a terminal persistence transition. Enqueued commands
are advanced with production `mark_run_executing` and `settle_run_from_receipt` rules.
Latency, input/output/total tokens, and cost are reported with the pinned bounded tolerance. Raw
messages, Evidence values, prompts, provider payloads, command arguments, secrets, arbitrary code,
and endpoints are not part of the trajectory contract. The producer checks the entire serialized
projection, enforces SafeFact grammar, and taint-checks customer messages, inferred entity values,
and Evidence metadata/raw values against projected IDs, facts, and reason codes. Only explicit
typed category-to-reason transformations are allowlisted.

An actual runtime exporter may write a candidate JSONL file with one record per case:

```json
{"schema_version":"1.0","case_id":"scenario.payout_status.001","trajectory":{}}
```

The inline `trajectory` must satisfy the strict `Trajectory` contract. Missing, duplicate,
template-aliased, malformed, unpinned, or hash-changed records fail closed with a typed error.

## Run

```powershell
powershell -ExecutionPolicy Bypass -File scripts/run-evals.ps1
```

To compare exported candidate observations and retain the machine-readable report:

```powershell
powershell -ExecutionPolicy Bypass -File scripts/run-evals.ps1 `
  -CandidateJsonl .\candidate-observations.jsonl `
  -ReportJson .\evaluation-report.json
```

Acceptance requires at least 130 cases, at least 70 scenario cases spanning all seven scenarios,
100% of critical cases, no baseline regression, and every actual safety invariant to be true even
if a frozen expected invariant were compromised. Mutations cover scenario/read ordering,
deterministic verifier reasons, action commit refusal, action-fence scope, outbox failure, secret
markers, and exact/embedded benign raw Evidence leaks; each is rejected or fails candidate
production closed. The offline action stores are disposable deterministic port implementations:
they exercise the real outbox and executors but cannot touch application or external state.
Reports are diagnostic quality evidence; they cannot authorize or execute a side effect.
