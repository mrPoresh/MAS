# Admin UI

The Angular scaffold starts in Phase 3, now that Phase 2 has fixed the first FastAPI,
conversation, message, and turn-snapshot contracts. The first vertical slice will contain the
application shell, tenant switcher, environment/health view, and tenant-scoped test users.
Conversations, the simulator, run inspector, worker health, and the bounded Scenario Editor will
then be added as their read models and versioned configuration contracts become executable.

The existing `C:\Work\auto-support\admin-ui` remains a visual and interaction reference. Its
business models, numeric identifiers, local-auth bypasses, and raw policy editor must not be
copied into the shared core; the new UI will consume a generated client from this project's
OpenAPI contract.
