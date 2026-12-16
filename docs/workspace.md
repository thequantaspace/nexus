# Nexus: workspace service

## Purpose

Manages channels, membership and permissions for the tenant's workspace.

## Endpoints

Every route but the health checks needs `Authorization: Bearer <jwt>`, a token from auth. Errors are `{"error":"<code>"}`.

| Route | Answer |
|---|---|
| `GET /channels` | `200 {"channels":[{id, name, topic, createdBy, createdAt}]}`, sorted by name |
| `POST /channels` `{name, topic?}` | `201` the channel, and the caller joins it. `409 name_taken`. `name` matches `^[a-z0-9][a-z0-9_-]{0,79}$`, `topic` is at most 250 characters or null, else `400 invalid_request` |
| `POST /channels/{id}/members` `{userId?}` | `201 {userId, channelId, joinedAt}` when new, `200` when already a member. `userId` defaults to the caller. `404 channel_not_found` for an unknown id |
| `GET /members[?channelId=]` | `200 {"members":[{userId, joinedAt}]}`: the workspace's distinct members, or one channel's (with `channelId`). `404 channel_not_found` |
| `/healthz`, `/readyz` | `/readyz` pings the store with a 1 s limit |

Without a valid token we answer `401 {"error":"unauthorized"}` with `WWW-Authenticate: Bearer`. A store failure is `503 {"error":"unavailable"}`, an unknown path `404 not_found` and a wrong method `405 method_not_allowed`. Every answer on 8443 carries `X-Nexus-Service: workspace`.

## Behaviour

- One tenant is one workspace (owner default QA2). The first migration creates `#general`.
- We verify each token ourselves with HS256 and `JWT_SECRET` (Addendum A.1): `alg` must be HS256, `iss` `nexus-auth`, `aud` `nexus`, `tenant` equal to `TENANT_NAME`, `exp` within 30 s leeway and `sub` a UUID. We don't call auth, so a request costs no round trip. Spans record `auth_outcome`, never the token.
- The first request from a user adds them to `#general`, so the admin is in it after signing in. We remember up to 10,000 users per process to skip the repeat insert.
- Channels and members belong to one tenant. There are no shared channels across tenants (decision 36).

## Storage

`STORE_BACKEND=postgres` (the chart's default) keeps channels and memberships in the tenant's `pg-workspace-app` database through asyncpg, with a pool of 1 to 4 connections and 5 s timeouts. On startup we apply the SQL files in `workspace/migrations` that `schema_migrations` doesn't list yet, holding a `pg_advisory_lock` so one replica migrates at a time. A database that isn't up yet is retried for 2 minutes. Errors are logged as the SQLSTATE or error class only, never a query or value. `STORE_BACKEND=memory` keeps everything in the process, for tests and the contract test.

## Config

Env vars: `TENANT_NAME`, `JWT_SECRET` (from the `auth-jwt` Secret), `STORE_BACKEND` and, for postgres, `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` (from the `pg-workspace-app` Secret) and `DB_SSLMODE` (`require` by default). The service reads no feature values: the chart renders no ConfigMap and no `FEATURES_FILE`.

## Scaling

The plan's default replicas, plus an HPA on subscription.

## Helm chart and operator

- Chart at `/charts/workspace`. Its `values.yaml` defaults are the image, `replicaCount: 1`, autoscaling off, `storeBackend: postgres` and `postgres.secretName: pg-workspace-app`. Secrets reach the pod only as `secretKeyRef`s.
- Its Helm operator lives at `/operators/helm/workspace` and watches the `WorkspaceService` kind in `nexus.quantaspace.com/v1alpha1`.
- The tenant operator creates its CR after auth is ready, and sets the plan values.

## Default ServiceBlueprint

```yaml
apiVersion: tlm.quantaspace.com/v1alpha1
kind: ServiceBlueprint
metadata:
  name: workspace
spec:
  target:
    apiVersion: nexus.quantaspace.com/v1alpha1
    kind: WorkspaceService
  dependsOn: [auth, postgres]
  eligibility:
    plans: [free, subscription]
  defaultEnablement: optOut
  valueMapping:
    tenantName: tenant.name
    replicaCount: plan.replicas
    autoscaling: plan.autoscaling
    podDisruptionBudget: plan.pdb
    podAntiAffinity: plan.pdb
  readiness:
    condition: Deployed
  ingress:
    - {path: /channels, pathType: Exact, servicePort: 8443}
    - {path: '/channels/[^/]+/members', pathType: RegularExpression, servicePort: 8443}
    - {path: /members, pathType: Exact, servicePort: 8443}
```

We route only the endpoints a browser or the public API needs, each to port 8443 (decision 33), and we map `podDisruptionBudget` and `podAntiAffinity` from `plan.pdb` (decision 32).

## Implementation

Written in Python with FastAPI. The handlers depend on the `WorkspaceStore` interface (`workspace/store.py`), with `MemoryStore` and `PostgresStore` behind it, and one contract suite runs against both. We verify JWTs with the standard library's `hmac`, so the only new dependency is asyncpg.
