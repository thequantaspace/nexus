# Nexus Progress

This file tracks the status of each Nexus service, built in dependency order per `CLAUDE.md`.

Status legend: Not started / In progress / In review / Verified / Blocked.

| # | Milestone | Status | Owner | Summary |
|---|-----------|--------|-------|---------|
| 1 | auth | Not started | Senior Software Engineer | Go service, Postgres UserStore, chart, Helm operator, blueprint. |
| 2 | workspace | Not started | Senior Software Engineer | Python (FastAPI) service, Postgres store, chart, Helm operator, blueprint. |
| 3 | messaging | Not started | Senior Software Engineer | Go service, Postgres and Redis, chart, Helm operator, blueprint. |
| 4 | realtime-gateway | Not started | Senior Software Engineer | Rust service, Redis, chart, Helm operator, blueprint. |
| 5 | notification | Not started | Senior Software Engineer | Python service, no storage, chart, Helm operator, blueprint. |
| 6 | video | Not started | Senior Software Engineer | Rust service, Redis, chart, Helm operator, blueprint; the blueprint and feature key are `video-calls`. |

Note: TLM milestone 4 delivered a stub of every service here: mTLS on 8443, health and metrics on 9090, a Helm chart and a tenant-filtered Grafana dashboard. TLM milestone 5 adds the Helm operators and blueprints; we then replace each stub with the real service in the order above.

## Open questions

Design gaps are settled in tlm-platform docs/adr/0001-design-clarifications.md.
