# Nexus: video service

## Purpose

Handles video call rooms. It's deployed only when `spec.features.video-calls.enabled` is true, and the operator deletes it if the flag is turned off.

## Endpoints

Every route but the health checks needs `Authorization: Bearer <jwt>`, a token from auth. Errors are `{"error":"<code>"}`.

| Route | Answer |
|---|---|
| `POST /rooms` `{name}` | `201 {id, name, maxParticipants, participants, createdAt}`. `name` is 1 to 80 characters with no control characters, else `400 invalid_request` |
| `GET /rooms/{id}` | `200` the room, or `404 room_not_found` |
| `POST /rooms/{id}/join` | `201 {roomId, participantId, participants}`, `409 room_full` once the room holds `maxParticipants`, `404 room_not_found` |
| `/healthz`, `/readyz` | `/readyz` pings the store with a 1 s limit |

Without a valid token we answer `401 {"error":"unauthorized"}` with `WWW-Authenticate: Bearer`. A store failure is `503 {"error":"unavailable"}`, an unknown path `404 not_found` and a wrong method `405 method_not_allowed`. Every answer on 8443 carries `X-Nexus-Service: video-calls`, the blueprint's name.

We verify tokens ourselves with HS256 and `JWT_SECRET`, using `ring::hmac` and `base64` rather than a JWT crate (Addendum A.1). Spans record `auth_outcome`, never the token.

## Participant cap

- Comes from `spec.features.video-calls.parameters.maxParticipants`, which defaults to 50, through the blueprint's valueMapping.
- To get a higher cap, the admin requests it and the platform raises the value in the Tenant spec. The operator rolls out the new config. An optional upper bound for each plan is enforced in the webhook.

## Implementation

We do room bookkeeping only: no media, and WebRTC signalling stays a stretch goal. The handlers depend on the `RoomStore` trait (`src/rooms.rs`).

- `STORE_BACKEND=redis` (the chart's default) keeps each room in the hash `video:room:<id>` in the tenant's Redis, which expires 24 h after creation; joining doesn't extend it. One Lua `EVAL` reads the count and increments it, so the cap holds across replicas. We talk RESP2 over TLS through `src/resp.rs`, a byte-for-byte copy of realtime-gateway's client, so we add no Redis crate. Env: `REDIS_HOST`, `REDIS_PORT`, `REDIS_PASSWORD` from the `redis-auth` Secret.
- `STORE_BACKEND=memory` keeps rooms in the process, for tests and the contract test.

## Scaling

Free gets 1 replica. Subscription gets 2 or more replicas and an HPA.

## Helm chart and operator

- Chart at `/charts/video`. Its `values.yaml` defaults are the image, `replicaCount: 1`, autoscaling off, `maxParticipants: 50`, `storeBackend: redis` and `redis.secretName: redis-auth`. `JWT_SECRET` comes from the `auth-jwt` Secret. Secrets reach the pod only as `secretKeyRef`s.
- Its Helm operator lives at `/operators/helm/video` and watches the `VideoService` kind in `nexus.quantaspace.com/v1alpha1`.
- The tenant operator creates this CR only when `video-calls.enabled` is true, and passes `maxParticipants` through as a value. When the flag is turned off, it deletes the CR and the Helm operator uninstalls the release.

## Default ServiceBlueprint

The blueprint is named `video-calls` so that it matches the Tenant's feature key. Kubernetes object names must be lowercase, so the name and the feature key are both lowercase. It's opt-in, so a tenant gets video only when `features.video-calls.enabled` is true.

```yaml
apiVersion: tlm.quantaspace.com/v1alpha1
kind: ServiceBlueprint
metadata:
  name: video-calls
spec:
  target:
    apiVersion: nexus.quantaspace.com/v1alpha1
    kind: VideoService
  dependsOn: [auth, redis]
  eligibility:
    plans: [free, subscription]
  defaultEnablement: optIn
  parameters:
    maxParticipants:
      type: integer
      default: 50
      minimum: 2
  valueMapping:
    tenantName: tenant.name
    replicaCount: plan.replicas
    autoscaling: plan.autoscaling
    podDisruptionBudget: plan.pdb
    podAntiAffinity: plan.pdb
    maxParticipants: features.video-calls.parameters.maxParticipants
  readiness:
    condition: Deployed
  ingress:
    - {path: /rooms, pathType: PathPrefix, servicePort: 8443}
```

We route only the endpoints a browser or the public API needs, each to port 8443 (decision 33), and we map `podDisruptionBudget` and `podAntiAffinity` from `plan.pdb` (decision 32).

## Implementation

Written in Rust. Room state and participant counts are stored in the tenant's Redis through a RoomStore interface, so every replica sees the same rooms.
