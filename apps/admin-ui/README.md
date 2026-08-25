# Intent Platform Admin UI

Angular 21 standalone control room for the experimental intent-to-action core. The current slice
contains:

- a responsive application shell and tenant switcher;
- environment/session setup plus public health and configuration signals;
- tenant-scoped, keyset-paginated test-user list and create form;
- tenant-scoped promotion catalog create/list/enable controls;
- tenant-scoped bonus catalog create/list/active controls that require Owner authority, a durable
  mutation receipt, and never grant eligibility;
- persist-first live chat and conversation/turn inspection;
- a bounded run inspector for verification, authorization, commands, and receipts;
- a read-only message/history simulator with an allowlisted trace and dry-run action-policy view;
- a structured Scenario Editor that compiles and durably saves tenant-scoped immutable drafts;
- a Scenario versions workspace for exact READ-lane assignment and owner-only publish, activate,
  rollback, and revoke transitions.

The visual hierarchy follows the useful parts of `C:\Work\auto-support\admin-ui`, but this app does
not include Firebase, hostname-based auth bypasses, numeric domain IDs, legacy support models, or a
raw scenario/policy editor.

## Local setup

Requirements: Node.js 20.19+, 22.12+, or 24.x. The repository pins pnpm 10.34.5 through Corepack.

```powershell
cd C:\Work\mas\apps\admin-ui
corepack pnpm install --frozen-lockfile
corepack pnpm start
```

The development server reads `public/runtime-config.json`. Its default API base is `/api`, which the
Angular proxy forwards to `http://127.0.0.1:8000`. In a deployed build, replace
`runtime-config.json` without rebuilding the Angular bundle:

```json
{ "apiBaseUrl": "https://your-api.example" }
```

On the Environment page, enter:

1. the tenant ID, for example `tenant-a`;
2. a backend-owned bearer credential: `MAS_LOCAL_INGRESS_TOKEN` (or the optional
   `MAS_LOCAL_ADMIN_TESTER_TOKEN`) for TESTER access, or the distinct
   `MAS_LOCAL_ADMIN_OWNER_TOKEN` for owner-only mutations.

The bearer is kept only in `sessionStorage` and is attached only to URLs below the configured API
base. The tenant is sent as `X-MAS-Tenant-ID`. Simulator identity is sent separately in the trusted
`X-MAS-Trusted-Email` and `X-MAS-Source-Language` headers; neither value is accepted from the JSON
body. The backend must list the tenant in `MAS_TENANTS`; an unserved tenant receives `403` before
any application service is called.

The selected UI role is a presentation hint only. It is never sent as authority. The backend
derives the fixed actor, role, and authenticator from the matched credential and rejects
`X-MAS-Admin-Role`/`X-MAS-Admin-Actor-ID`; the ingress fallback can never become OWNER.

## Backend contracts

- `GET /health/live`
- `GET /health/config`
- `GET /v1/admin/users?limit=25&after_user_id=...`
- `POST /v1/admin/users` with `Idempotency-Key`
- `GET /v1/admin/promotions?limit=25&after_promotion_id=...`
- `POST /v1/admin/promotions` with `Idempotency-Key`
- `POST /v1/admin/promotions/{promotion_id}/enabled` with `Idempotency-Key` and `expected_revision`
- `GET /v1/admin/bonuses?limit=25&after_bonus_id=...`
- `POST /v1/admin/bonuses` with `Idempotency-Key`
- `POST /v1/admin/bonuses/{bonus_id}/active` with `Idempotency-Key` and `expected_revision`
- `GET /v1/admin/conversations?limit=25&after_conversation_id=...`
- `GET /v1/admin/conversations/{conversation_id}`
- `GET /v1/admin/runs/{run_id}`
- `POST /v1/admin/simulator/runs`
- `GET /v1/admin/scenario-editor/catalog`
- `POST /v1/admin/scenario-editor/compile`
- `GET /v1/admin/scenario-editor/versions`
- `GET /v1/admin/scenario-editor/active`
- `POST /v1/admin/scenario-editor/drafts` with `Idempotency-Key`
- `POST /v1/admin/scenario-editor/publish` with `Idempotency-Key` and `expected_revision`
- `POST /v1/admin/scenario-editor/activate` with `Idempotency-Key` and `expected_revision`
- `POST /v1/admin/scenario-editor/rollback` with `Idempotency-Key` and `expected_revision`
- `POST /v1/admin/scenario-editor/revoke` with `Idempotency-Key` and `expected_revision`
- `POST /v1/ingress/messages`

User amounts are decimal strings. IDs, tenant scope, revisions, and timestamps are server-owned.
Bonus `required_roles` are authoritative catalog metadata, not a user eligibility decision; only
the deterministic verifier/policy boundary can approve `bonus_eligibility`.
Bonus writes are not optimistic UI state: the page updates only after an exact `COMPLETED`
Proposal/Authorization/Command/Receipt result. Non-completed receipts trigger a bounded refresh.
The simulator request carries stable simulation/conversation/message IDs, up to ten history items,
and one to ten current-turn fragments. Its inspector renders only the explicit safe response DTO,
the exact pinned ACTION scenario, and a typed proposal/authorization preview. The preview stops
before commit, command, receipt, or mutation and does not imply that Live Chat's contextual-action
rollout gate is enabled. It never dumps arbitrary provider or repository payloads. The current
Scenario Editor manages the READ lane; Simulator deliberately resolves the ACTION lane for Live
semantic parity.

The simulator is deliberately unavailable in the backend's production environment. The Scenario
Editor accepts only structured selections from exact server-owned
`intent + tool + purpose` capabilities and their pinned schema/artifact metadata.
Compilation is side-effect free and always returns either typed diagnostics or an immutable
`inactive` + `draft` scenario with an audit trace. The editor can save only that exact compiled
draft. Durable versions are tenant/lane isolated and resolve only through the exact active +
published READ assignment. OWNER lifecycle changes use revision CAS, idempotency, and a durable
Proposal → Authorization → Command → Receipt chain; TESTER remains read-only except for saving a
compiled draft. The UI has no raw scenario/policy editor, arbitrary endpoint runner, or
secret-bearing configuration surface.

Live Chat and Simulator use the same canonical split between prior `history` and the
`current_user_turn`. Live Chat reconstructs bounded history from persisted, tenant-scoped messages
and includes assistant replies only when durable delivery is proven; Simulator lets a tester enter
the equivalent context directly and remains mutation-free. Context can resolve follow-ups but
cannot serve as Evidence, authorization, or proof that an action ran. The repository runbook
[`docs/runbooks/contextual-conversations.md`](../../docs/runbooks/contextual-conversations.md)
documents the envelope, rollout controls, scenario safety rules, and the bonus request -> status
regression flow.

## Verification

```powershell
corepack pnpm test
corepack pnpm build
```

Tests cover runtime configuration, session-only credential storage, header isolation, exact API
query/header contracts, tenant mismatch handling, page state, payload parsing, and simulator and
ingress ceilings. Scenario Editor/lifecycle tests cover exact catalog-derived payloads, typed
diagnostics, authoritative receipt/result matching, retry-key semantics, tenant-response fencing,
direction-safe lifecycle controls, and bounded client-side validation.
