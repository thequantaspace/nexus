# Nexus: realtime gateway

## Purpose

Holds WebSocket connections and pushes new messages to clients as they are posted.

## Endpoints

Every response on 8443, including errors and the 404 for an unknown path, carries `X-Nexus-Service: realtime-gateway`.

### `GET /ws`

The client sends its token as `Authorization: Bearer <jwt>` (see auth's [Tokens](auth.md#tokens)). We take no token from the query string, because URLs end up in the gateway's access logs. We check the token before we look at the upgrade:

| Response | Meaning |
|---|---|
| `101 Switching Protocols` | A valid token and a WebSocket upgrade, over HTTP/1.1 or HTTP/2 extended CONNECT |
| `401 {"error":"unauthorized"}` with `WWW-Authenticate: Bearer` | A missing or bad token, with or without an upgrade |
| `426 {"error":"upgrade_required"}` | A valid token on a plain request |

An open socket receives every new message in the tenant, because channels are public within it. Each is one text frame, `{"type":"message.created","message":{"id","channelId","authorId","text","createdAt"}}`. We ignore what the client sends. When the token expires (its `exp` plus the 30 s leeway), we close the socket with code 1008, `token expired`, and the client reconnects with a new token. Events published while a client is away are not replayed: history comes from messaging.

### `POST /publish` (internal)

Messaging calls it after it stores a message. It gets no route. The caller must be an internal client (the rule in [auth](auth.md), with `INTERNAL_CLIENTS`, which the chart sets to `messaging`); anyone else gets `403 {"error":"forbidden_client"}`. It takes `{"message":{…}}` and answers `202 {"status":"queued"}` once Redis has the event, `400 {"error":"invalid_request"}` for a bad body, or `503 {"error":"unavailable"}` when Redis fails.

## Behaviour

- We publish each event to the tenant's Redis channel `realtime:events`. Every replica keeps one `SUBSCRIBE` connection to it and hands each event to its own sockets, so a client gets the message whichever replica holds its socket. A lost subscription reconnects with backoff from 250 ms to 10 s.
- `/readyz` also pings Redis, with a 1 s limit, and fails while this replica's subscription is down, because the replica would then miss other replicas' events.
- The metric `nexus_realtime_connections{tenant}` is the number of open sockets on this replica.
- We never log or trace a token or a message. A span records `auth_outcome` (`ok`, `missing`, `expired` or `invalid`).

## Redis

`src/resp.rs` is a small RESP2 client that we share byte for byte with video (a `diff` keeps them equal). It connects over TLS with SNI `redis`, trusts only `ca.crt`, presents our pod certificate as the client certificate (Redis runs with `tls-auth-clients yes`), then sends `AUTH`. It speaks PING, PUBLISH, SUBSCRIBE, EVAL, HGETALL and EXPIRE, with a 2 s limit on each command and on connecting. It sets TCP keepalive (15 s, 3 probes) on the socket, so a subscription, which waits without a limit, notices a dead Redis within about a minute. A command whose caller gives up midway (a readiness deadline) drops its connection instead of returning it to the pool with an unread reply. We wrote it instead of using the `redis` crate to keep the dependency tree small.

## Config

| Var | Default | Meaning |
|---|---|---|
| `TENANT_NAME` | required | The tenant, on every metric and span, and the `tenant` claim we accept |
| `JWT_SECRET` | required | From the Secret `auth-jwt`. Logged only as set |
| `STORE_BACKEND` | `memory` | `redis` in a tenant (the chart sets it). `memory` delivers to this replica only, for tests |
| `REDIS_HOST`, `REDIS_PORT`, `REDIS_PASSWORD` | `REDIS_PORT` 6379 | With `redis`, from the Secret `redis-auth` |
| `INTERNAL_CLIENTS` | empty | Client certificate DNS names allowed on `POST /publish`. Empty allows nobody |
| `TLS_DIR` | `/etc/nexus/tls` | Our certificate, key and `ca.crt`, for the listener and for Redis |
| `PORT`, `ADMIN_PORT` | `8443`, `9090` | Set by the chart |

## Routing

Needs long-lived connection timeouts on its route, configured through Envoy Gateway route timeouts or a policy. The exact mechanism is settled when the service is built.

## Scaling

Free gets 1 replica. Subscription gets 2 or more replicas and an HPA.

## Helm chart and operator

- Chart at `/charts/realtime-gateway`. Its `values.yaml` defaults are the image, `replicaCount: 1`, autoscaling off, the JWT secret name, `storeBackend: redis`, `internalClients: [messaging]`, and the WebSocket timeouts for its route.
- Its Helm operator lives at `/operators/helm/realtime-gateway` and watches the `RealtimeGateway` kind in `nexus.quantaspace.com/v1alpha1`.
- The tenant operator creates its CR after auth is ready.

## Default ServiceBlueprint

```yaml
apiVersion: tlm.quantaspace.com/v1alpha1
kind: ServiceBlueprint
metadata:
  name: realtime-gateway
spec:
  target:
    apiVersion: nexus.quantaspace.com/v1alpha1
    kind: RealtimeGateway
  dependsOn: [auth, messaging, redis]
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
    - {path: /ws, pathType: Exact, servicePort: 8443}
```

We route only the endpoints a browser or the public API needs, each to port 8443 (decision 33), and we map `podDisruptionBudget` and `podAntiAffinity` from `plan.pdb` (decision 32).

## Implementation

Written in Rust, for low memory use across many long-lived WebSocket connections, with axum. Fan-out goes through the `PubSub` interface (`src/pubsub.rs`), which has a memory and a Redis implementation.
