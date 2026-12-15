# Nexus: video service

## Purpose

Handles video call rooms. It's deployed only when `spec.features.video-calls.enabled` is true, and the operator deletes it if the flag is turned off.

## Endpoints

- `POST /rooms` creates a room.
- `POST /rooms/{id}/join` returns 409 once the room is full.
- `GET /rooms/{id}`
- `/healthz` and `/readyz`

## Participant cap

- Comes from `spec.features.video-calls.parameters.maxParticipants`, which defaults to 50, through the blueprint's valueMapping.
- To get a higher cap, the admin requests it and the platform raises the value in the Tenant spec. The operator rolls out the new config. An optional upper bound for each plan is enforced in the webhook.

## Implementation

For the demo, this is a stub that only does room bookkeeping. It doesn't need real media, and WebRTC signalling is a stretch goal.

## Scaling

Free gets 1 replica. Subscription gets 2 or more replicas and an HPA.

## Helm chart and operator

- Chart at `/charts/video`. Its `values.yaml` defaults are the image, `replicaCount: 1`, autoscaling off, `authUrl` and `maxParticipants: 50`.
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
