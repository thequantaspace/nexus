# CLAUDE.md (nexus)

This repository is Nexus, a Slack-like team chat app. It's the reference app that TLM deploys into each tenant. Each service has a design doc in `docs/`. The platform design lives in the `tlm-platform` repo, so read its `docs/architecture.md` first, especially the ServiceBlueprint, data stores and onboarding sections.

## Services and languages

| Service | Language | Data store | Depends on |
| --- | --- | --- | --- |
| auth | Go | Postgres | postgres |
| workspace | Python (FastAPI) | Postgres | auth, postgres |
| messaging | Go | Postgres | auth, workspace, postgres, redis |
| realtime-gateway | Rust | Redis | auth, messaging, redis |
| notification | Python | Redis (welcome-email dedupe claims) | auth, redis |
| video | Rust | Redis | auth, redis |
| search | Go | None (queries messaging; no database, owner answer Q1-A) | auth, messaging |

## Ground rules

- The design docs are the source of truth. If something is missing or contradictory, stop and ask.
- **Storage through interfaces only.** Business logic depends on interfaces such as `UserStore`, `MessageStore`, `PubSub` and `RoomStore`, never on a concrete client. Each interface has a Postgres or Redis implementation plus an in-memory one for unit tests. The backend is chosen at startup through `STORE_BACKEND`.
- Credentials come only from the Secrets mounted in the tenant namespace. Never hardcode them or log them.
- Every service exposes `/healthz` and `/readyz`, emits OpenTelemetry traces, exposes Prometheus metrics, and labels everything with `tenant`.
- Service-to-service calls use mutual TLS, with certificates from `platform-ca`.
- API group for service kinds: `nexus.quantaspace.com/v1alpha1`.

## Workflow: one service at a time

Build in dependency order: auth, workspace, messaging, realtime-gateway, notification, video. For each service:

1. **Read**: the service's design doc and its default blueprint. List the endpoints, behaviour and acceptance criteria.
2. **Plan**: write a short plan in `docs/progress.md`.
3. **Build the service** in `services/<name>`, with its Dockerfile.
4. **Test**: unit tests against the in-memory store, plus the shared contract tests run against both the in-memory and the real backend.
5. **Package**: the Helm chart in `charts/<name>`, the Helm operator in `operators/<name>`, and the blueprint in `blueprints/<name>.yaml`.
6. **Review** your own diff:
   - It matches the design doc.
   - Storage goes through interfaces only.
   - No secrets appear in code or values.
   - Health, metrics and tracing are in place.
   - The chart defaults are sane for the free plan.
7. **Verify** on kind, with the TLM platform installed:
   - Apply the blueprint and a sample Tenant.
   - Confirm the service CR reaches Ready and the Tenant status rolls up.
   - Hit the endpoints through the tenant URL.
   - Check its metrics and traces in Grafana.
8. **Record**: update `docs/progress.md` with what was done and how it was verified. Commit.
9. **Move on** to the next service only when every check passes.

## Definition of done

A service is done when its tests and contract tests pass, it deploys through TLM on a fresh kind cluster, its status rolls up into the Tenant, and `docs/progress.md` is updated.
