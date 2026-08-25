# Contextual conversations

History-aware understanding is the baseline product behavior for Live Chat. The worker builds one
bounded conversation envelope for the model, while the Simulator builds the same envelope from the
history entered by the tester. Both paths therefore exercise the same understanding instructions,
scenario resolution, read limits, deterministic verification, and response composition.

The two tools still have different responsibilities:

- **Live Chat** persists inbound messages, assembles real turns, reads receipt-backed conversation
  history from MongoDB, and can execute enabled business actions.
- **Simulator** accepts explicit test history, performs no business mutation, and returns an
  allowlisted diagnostic trace. It is the safe laboratory for constructing regression cases before
  trying them through Live Chat.

## Model-input contract

Understanding receives canonical JSON, not a concatenated transcript:

```json
{
  "expected_response_language": "pl",
  "history": [
    { "role": "user", "text": "Chcę otrzymać bonus." },
    { "role": "assistant", "text": "Twój wniosek jest rozpatrywany." }
  ],
  "current_user_turn": [
    { "message_id": "message-example-follow-up", "text": "Kiedy go otrzymam?" }
  ]
}
```

`history` and `current_user_turn` are separate on purpose. History can resolve a pronoun, ellipsis,
or follow-up such as “when will I receive it?”, but only the current turn can express a new action
request. The language comes from the trusted conversation identity, not from model inference.

The production reader applies all of these fences:

- tenant, user, conversation, sealed message IDs, sequence window, and joined current-turn text must
  match exactly;
- the current turn contains 1–10 inbound messages and at most 12,000 characters;
- history is the newest whole-message suffix of at most 10 messages and 12,000 characters;
- inbound history is eligible; assistant history is eligible only after a completed `StoreReply`
  receipt supplied its delivery provenance;
- a completed `StoreReply` advances the conversation's delivery-proof epoch and stores a
  `receipt_visible_from_sequence` fence in the same MongoDB transaction as the receipt. A sealed
  snapshot can use that reply only when its high watermark reaches the fence, so a late receipt
  cannot retroactively change an already sealed model input. Read-only schema `2.0` records use the
  documented conservative fallback `outbound sequence + 1`; new schema `3.0` records must carry
  the explicit fence;
- the complete canonical envelope is capped at 32,000 characters; older history is removed first;
- invalid or unavailable context fails closed in `contextual` mode instead of silently making a
  context-free decision.

The exact envelope fingerprint is persisted only in the tenant-scoped `RunContext` and bounded
`RunAudit`, where it binds inference and later decisions to one immutable model input. Operational
flow telemetry contains only the selected mode, status, message/character counts, and sequence
bounds. It intentionally contains neither conversation text nor a content-derived fingerprint.

## Safety boundary

Conversation text is untrusted context, never authoritative Evidence. It cannot prove current
account state, eligibility, authorization, delivery, or that an earlier action executed. Those
facts must still come from tenant-scoped repositories and pass deterministic verification.

For the bonus flow the scenario distinguishes three intents:

| Intent | Meaning | May create `request_bonus`? |
|---|---|---:|
| `bonus_eligibility` | “Am I eligible for a bonus?” | No |
| `bonus_request` | The **current turn** explicitly asks to create/submit a new request | Yes, but only after authoritative eligibility verification and policy authorization |
| `bonus_request_status` | An existing request is recorded, pending, under review, or the user asks when it will complete | No |

A prior `bonus_request` can therefore make “Kiedy go otrzymam?” understandable as
`bonus_request_status`, but it cannot cause a second request. If bounded history does not resolve a
follow-up, the model must request clarification instead of guessing.

These rules are part of the scenario's pinned understanding instructions. A changed instruction,
intent/tool capability, response artifact, or policy must follow the normal immutable scenario
compile, publish, and activation lifecycle; conversation history is not a shortcut around that
lifecycle.

## Rollout controls

The worker settings in `.env` control rollout independently for each tenant:

```dotenv
MAS_WORKER_ACTION_PATH_ENABLED=true
MAS_WORKER_CONTEXT_MODE=contextual
MAS_WORKER_CONTEXT_TENANTS=tenant-a
MAS_WORKER_CONTEXT_ACTIONS_ENABLED=false
```

| Mode | Context construction | Canonical model input |
|---|---|---|
| `legacy` | Not built | Sealed current-turn text |
| `shadow` | Built, validated, and fingerprinted | Sealed current-turn text |
| `contextual` | Built and validated | Canonical history/current-turn JSON envelope |

An empty `MAS_WORKER_CONTEXT_TENANTS` applies `shadow` or `contextual` to every tenant in
`MAS_WORKER_TENANTS`; a non-empty strict CSV selects a canary subset. Other tenants stay on the
legacy input. The subset must be contained in `MAS_WORKER_TENANTS`, and it must be empty in
`legacy` mode.

Keep `MAS_WORKER_CONTEXT_ACTIONS_ENABLED=false` during the first contextual canary. The worker can
still produce receipt-backed read-only replies, while contextual business mutations remain gated.
Set it to `true` only when both the contextual canary and its action cases have passed; settings
validation also requires `MAS_WORKER_ACTION_PATH_ENABLED=true`. `shadow` is observational and falls
back to the sealed turn if context construction fails. `contextual` deliberately retries/fails
closed on the same failure.

Recommended progression:

1. `shadow` for one tenant; inspect `model.input.selected` counts, sequence bounds, and degraded
   events. Use the tenant-scoped run audit—not flow telemetry—when an exact input binding must be
   investigated.
2. `contextual` for that tenant with contextual actions disabled; test read-only and follow-up
   answers.
3. Enable contextual actions for the same tenant; test exactly-once receipts and mutations.
4. Expand `MAS_WORKER_CONTEXT_TENANTS`, then leave it empty after every worker tenant is accepted.

Restart the worker after changing these environment values.

### Upgrade and rollback order

The understanding prompt is part of each immutable READ- and ACTION-lane scenario reference. A
code upgrade that changes these instructions must therefore activate the scenarios produced by the
same release before that release handles model calls.

For an existing database:

1. Stop the API and worker processes, or otherwise hold model-call traffic.
2. Install the new release and its dependencies.
3. From that release's repository root, with `MAS_MONGO_URI` and `MAS_MONGO_DATABASE` pointing at
   the target database, run:

   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\mongo-seed.ps1 -PythonPath .\.venv\Scripts\python.exe
   ```

   The script performs the storage migration first and then creates, publishes, and activates the
   code-owned default scenario in both runtime lanes. Do not start the new worker if this command
   fails.
4. Start the API and worker with `MAS_WORKER_CONTEXT_MODE=shadow` or with contextual actions
   disabled for the first canary, then follow the progression above.

A feature-only rollback does not require changing scenario assignments: set
`MAS_WORKER_CONTEXT_MODE=legacy`, keep the current release, and restart the worker. The current
prompt explicitly supports the plaintext legacy input.

If the new release has not persisted any run yet, a binary rollback is still possible: stop the API
and worker, install the previous release, run that release's same `scripts\mongo-seed.ps1` command
against the database, and only then start the previous processes. This reactivates the exact prompt
and model-profile references expected by the previous gateway.

After the new release persists its first schema `3.0` run, do **not** perform an in-place binary
rollback. The previous release cannot decode those records. Keep the current binary in `legacy`
mode, or restore the complete pre-upgrade database snapshot before installing the previous release
and running its seed command. An in-place binary rollback requires a separately reviewed and tested
down-migration; none is supplied by this rollout. Never start a previous worker while either the
scenario assignments or stored run schemas are newer than that worker supports.

## Manual bonus request -> status check

Use one existing test user and one unchanged Live Chat conversation:

1. Start MongoDB, API, worker, and Admin UI. Configure the worker with the action path, contextual
   mode, and contextual actions enabled for the selected tenant.
2. Confirm the user satisfies authoritative bonus eligibility and does not already have the
   `bonus_req` or `bonus_blocked` role.
3. In **Live Chat**, send an explicit request such as `Chcę otrzymać bonus.` Wait until its outbound
   reply is marked `delivered`; this proves the `StoreReply` receipt exists.
4. In the same conversation, send `Kiedy go otrzymam?`.
5. Confirm the second run is `bonus_request_status`, produces a status reply, and does not enqueue a
   second `request_bonus` command. The user must still have exactly one `bonus_req` role grant.
6. Compare the result in **Simulator** by entering the first user message and delivered assistant
   reply under **Prior history**, then the follow-up under **Current turn**. The inferred intent and
   safe response should agree with Live Chat; only Live Chat has persistence and receipt evidence.

The deterministic live-Mongo regression test performs the same assertion without an external
model call:

```powershell
$env:MAS_RUN_LIVE_MONGO_TESTS = "1"
.\.venv\Scripts\python.exe -m pytest -q tests\integration\test_action_path_end_to_end_live.py -k bonus_status_follow_up
```

Unset the opt-in flag after the run if later test commands should skip live MongoDB:

```powershell
Remove-Item Env:MAS_RUN_LIVE_MONGO_TESTS
```
