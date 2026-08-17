# Intent Platform Admin UI

Angular 21 standalone control room for the experimental intent-to-action core. This first slice
contains:

- a responsive application shell and tenant switcher;
- environment/session setup plus public health and configuration signals;
- tenant-scoped, keyset-paginated test-user list and create form;
- a read-only message/history simulator with an allowlisted trace view.

The visual hierarchy follows the useful parts of `C:\Work\auto-support\admin-ui`, but this app does
not include Firebase, hostname-based auth bypasses, numeric domain IDs, legacy support models, or a
raw scenario/policy editor.

## Local setup

Requirements: Node.js 20.19+, 22.12+, or 24.x and pnpm 11.

```powershell
cd C:\Work\mas\apps\admin-ui
pnpm install --frozen-lockfile=false
pnpm start
```

The development server reads `public/runtime-config.json`. Its default API base is `/api`, which the
Angular proxy forwards to `http://127.0.0.1:8000`. In a deployed build, replace
`runtime-config.json` without rebuilding the Angular bundle:

```json
{ "apiBaseUrl": "https://your-api.example" }
```

On the Environment page, enter:

1. the tenant ID, for example `tenant-a`;
2. the same local bearer value configured as `MAS_LOCAL_INGRESS_TOKEN` in the backend.

The bearer is kept only in `sessionStorage` and is attached only to URLs below the configured API
base. The tenant is sent as `X-MAS-Tenant-ID`. Simulator identity is sent separately in the trusted
`X-MAS-Trusted-Email` and `X-MAS-Source-Language` headers; neither value is accepted from the JSON
body.

## Backend contracts

- `GET /health/live`
- `GET /health/config`
- `GET /v1/admin/users?limit=25&after_user_id=...`
- `POST /v1/admin/users`
- `POST /v1/admin/simulator/runs`

User amounts are decimal strings. IDs, tenant scope, revisions, and timestamps are server-owned.
The simulator request carries stable simulation/conversation/message IDs, up to ten history items,
and one to ten current-turn fragments. Its inspector renders only the explicit safe response DTO;
it never dumps arbitrary provider or repository payloads.

The simulator is deliberately unavailable in the backend's production environment.

## Verification

```powershell
pnpm test
pnpm build
```

Tests cover runtime configuration, session-only credential storage, header isolation, exact API
query/header contracts, user payload parsing, and simulator message ceilings.
