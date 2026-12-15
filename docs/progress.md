# Nexus Progress

This file tracks the status of each Nexus service, built in dependency order per `CLAUDE.md`.

Status legend: Not started / In progress / In review / Verified / Blocked.

| # | Milestone | Status | Owner | Summary |
|---|-----------|--------|-------|---------|
| 1 | auth | Not started | Senior Software Engineer | Go service, Postgres UserStore, chart, Helm operator, blueprint. |
| 2 | workspace | Not started | Senior Software Engineer | Python (FastAPI) service, Postgres store, chart, Helm operator, blueprint. |
| 3 | messaging | Not started | Senior Software Engineer | Go service, Postgres and Redis, chart, Helm operator, blueprint. |
| 4 | realtime-gateway | Not started | Senior Software Engineer | Rust service, Redis, chart, Helm operator, blueprint. |
| 5 | notification | Not started | Senior Software Engineer | Python service, Redis for the welcome-email claims, chart, Helm operator, blueprint. |
| 6 | video | Not started | Senior Software Engineer | Rust service, Redis, chart, Helm operator, blueprint; the blueprint and feature key are `video-calls`. |

Note: TLM milestones 4 and 5 delivered a stub of every service, its Helm chart and its Helm operator, plus Redis and Postgres and the default blueprints; we now replace each stub with the real service in the order above.

Note: TLM milestone 6 removed the cross-tenant communication feature from the workspace and messaging charts, blueprints, service config and docs (tlm-platform ADR 0001 decision 36). It also added `deploy/tlm/tenant-operator-rbac.yaml`, the ClusterRole that lets the TLM tenant operator manage the eight Nexus kinds, which `hack/install-operators.sh` applies.

Note: the operator test suite now measures its deadlines with a monotonic clock, so a VM suspend can't time out a wait (found during TLM milestone 7).

Note: TLM milestone 8b moved notification's welcome-email dedupe into the tenant's Redis, so the notification blueprint depends on auth and redis (tlm-platform ADR 0001 decisions 56 and 59). The operator test suite now creates a blueprint's whole `dependsOn` chain before it.

## Open questions

Design gaps are settled in tlm-platform docs/adr/0001-design-clarifications.md.
