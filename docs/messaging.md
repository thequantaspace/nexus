# Nexus: messaging service

## Purpose

Stores messages in channels and serves their history and full-text search. Direct messages are out of scope.

## Endpoints

Every endpoint takes `Authorization: Bearer <jwt>` (see auth's [Tokens](auth.md#tokens)). A missing or bad token gets `401 {"error":"unauthorized"}` with `WWW-Authenticate: Bearer`. Every response on 8443 carries `X-Nexus-Service: messaging`.

### `POST /messages`

It takes `{"channelId": "<uuid>", "text": "..."}`. The text has 1 to 4000 characters, isn't only white space and holds no NUL.

| Response | Meaning |
|---|---|
| `201 {"id","channelId","authorId","text","createdAt"}` | Stored. `authorId` is the token's `sub` |
| `400 {"error":"invalid_request"}` | A bad body, channel ID or text |
| `404 {"error":"channel_not_found"}` | The tenant has no such channel |
| `503 {"error":"unavailable"}` | Workspace or the store failed |

We check the channel with workspace over mTLS: `GET $WORKSPACE_URL/channels`, forwarding the caller's token, so workspace applies its own rules to the caller. After the insert we hand the message to realtime-gateway with `POST $REALTIME_URL/publish` over mTLS. The hand-off is best effort, with a 2 s limit: the message is already stored, so a failure never fails the request. We log it as `publish_failed` and record `publish_outcome` on the span.

### `GET /channels/{id}/messages?limit=50&before=<RFC 3339>`

It answers `200 {"messages":[…]}`, newest first. `limit` is 1 to 100 (default 50), and `before` returns only messages created earlier, which pages back through history. Channels are public within the tenant, so this asks workspace nothing: an unknown channel simply has no messages. That also means it works without workspace, as in memory mode.

### `GET /messages/search?q=&limit=20` (internal)

The search service calls it. It gets no route, and the `Exact` `/messages` route doesn't match it. The caller must be an internal client (the rule in [auth](auth.md), with `INTERNAL_CLIENTS`, which the chart sets to `search`) and must also forward the user's token. A wrong client gets `403 {"error":"forbidden_client"}` before we look at the token.

It answers `200 {"results":[message…]}`, newest first, the messages that hold every word of `q`. We match words case-insensitively with Postgres's `simple` text search configuration: `plainto_tsquery('simple', q)` against a generated `tsvector` column with a GIN index. `q` has 1 to 200 bytes and isn't blank; `limit` is 1 to 100 (default 20). Otherwise the answer is `400 {"error":"invalid_request"}`.

## Behaviour

- Messages stay inside the tenant. There is no cross-tenant messaging (decision 36), and the tenant namespace has no network path to another tenant. Every token is checked against our `TENANT_NAME`, too.
- We never log or trace a token, message text or search query. Each request logs one line with the route and an `outcome` code, and database errors are logged by SQLSTATE only.
- We don't use Redis. Fan-out between realtime replicas happens inside realtime-gateway, which owns the tenant's Redis channel.

## Storage

Messages live in the tenant's Postgres database `messaging`, through the `MessageStore` interface (`internal/store`). It has a `memory` and a `postgres` (pgx) implementation, and both pass one contract suite, `storetest`. As in auth, we migrate at startup from embedded SQL under a Postgres advisory lock. `0001_messages.sql` creates:

- `messages(id uuid primary key, channel_id uuid, author_id uuid, text text, created_at timestamptz default now(), tsv tsvector generated always as (to_tsvector('simple', text)) stored)`
- an index on `(channel_id, created_at desc)` for history, and a GIN index on `tsv` for search.

With the Postgres store, `/readyz` also pings the database with a 1 s limit.

## Config

| Var | Default | Meaning |
|---|---|---|
| `TENANT_NAME` | required | The tenant, on every metric and span, and the `tenant` claim we accept |
| `JWT_SECRET` | required | From the Secret `auth-jwt`. Logged only as set |
| `PORT`, `ADMIN_PORT` | `8443`, `9090` | The mTLS port and the plain health and metrics port |
| `STORE_BACKEND` | `memory` | `postgres` in a tenant (the chart sets it), `memory` for tests |
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` | `DB_PORT` 5432 | With `postgres`, from the Secret `pg-messaging-app` |
| `DB_SSLMODE` | `require` | As for auth |
| `WORKSPACE_URL` | `https://workspace:8443` | Where we check channels |
| `REALTIME_URL` | `https://realtime-gateway:8443` | Where we publish new messages |
| `INTERNAL_CLIENTS` | empty | Client certificate DNS names allowed on `GET /messages/search`. Empty allows nobody |
| `TLS_DIR` | `/etc/nexus/tls` | Our certificate, key and `ca.crt`, for the listener and for our calls to workspace and realtime |

Written in Go, from auth's skeleton.

## Scaling

The plan's default replicas, plus an HPA on subscription.

## Helm chart and operator

- Chart at `/charts/messaging`. Its `values.yaml` defaults are the image, `replicaCount: 1`, autoscaling off, the JWT secret name, `storeBackend: postgres`, the workspace and realtime URLs and `internalClients: [search]`. The chart takes no feature values and renders no ConfigMap.
- Its Helm operator lives at `/operators/helm/messaging` and watches the `MessagingService` kind in `nexus.quantaspace.com/v1alpha1`.
- The tenant operator creates its CR after auth is ready.

## Default ServiceBlueprint

```yaml
apiVersion: tlm.quantaspace.com/v1alpha1
kind: ServiceBlueprint
metadata:
  name: messaging
spec:
  target:
    apiVersion: nexus.quantaspace.com/v1alpha1
    kind: MessagingService
  dependsOn: [auth, workspace, postgres, redis]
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
    - {path: /messages, pathType: Exact, servicePort: 8443}
    - {path: '/channels/[^/]+/messages', pathType: RegularExpression, servicePort: 8443}
```

The blueprint still lists `redis` in `dependsOn`; that only orders startup, because messaging no longer uses Redis. We route only the endpoints a browser or the public API needs, each to port 8443 (decision 33), and we map `podDisruptionBudget` and `podAntiAffinity` from `plan.pdb` (decision 32).
