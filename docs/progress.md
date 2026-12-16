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

Note: TLM milestone 10 added a seventh service, `search`, entirely on the Nexus side: a Go service (`GET /search`, a JWT-checked facade over messaging's full-text search; no `POST /index`), its chart, its Helm operator and an optional blueprint at `blueprints/extra/search.yaml` (see `docs/search.md`). `make install-operators` now installs nine operators and `deploy/tlm/tenant-operator-rbac.yaml` grants the nine kinds; `make install-blueprints` still registers the eight default blueprints, and TLM's demo and e2e register search on demand. Search gets no database (owner answer Q1-A). `check-operators` checks nine operators, nine CRDs, the eight default blueprints and that search is not registered, and `make operator-test` runs the lifecycle for `SearchService` too.

Note: TLM milestone 10 (Addendum A) made the services real. Each verifies auth's HS256 JWT itself with `JWT_SECRET` from the `auth-jwt` Secret, and every answer on 8443 carries `X-Nexus-Service`. workspace keeps channels and members in `pg-workspace-app` through asyncpg; video keeps rooms in Redis with a Lua-checked cap and a 24 h TTL; notification dropped `POST /notify`. The charts pass every secret as a `secretKeyRef` (`auth-jwt`, `pg-<app>-app`, `redis-auth`) and add `storeBackend`; workspace, video, messaging and realtime-gateway no longer take `authUrl`. `hack/contract-test.sh` now runs each image with `STORE_BACKEND=memory`, checks 401 without a token and success with an openssl-minted one, and checks that no 501 is left.

## Open questions

Design gaps are settled in tlm-platform docs/adr/0001-design-clarifications.md.
