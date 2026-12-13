# Nexus: messaging service

## Purpose

Sends and stores messages in channels and DMs.

## Endpoints

- `POST /messages`, with a channel ID or DM target
- `GET /channels/{id}/messages`
- `/healthz` and `/readyz`

## Behaviour

- Validates tokens with the auth service.
- After it stores a message, it publishes an event to the realtime gateway so connected clients see it, and to the notification service for mentions and DMs.
- Cross-tenant messages are allowed only when `crossTenantCommunication` is true. Otherwise it returns 403.

## Config

Env vars: `TENANT_NAME`, `AUTH_URL`, `REALTIME_URL` and `NOTIFY_URL`. Written in Go. Messages are stored in the tenant's Postgres through a MessageStore interface, and events are published through Redis via a PubSub interface.

## Scaling

The plan's default replicas, plus an HPA on subscription.

## Helm chart and operator

- Chart at `/charts/messaging`. Its `values.yaml` defaults are the image, `replicaCount: 1`, autoscaling off, the auth, realtime and notify URLs, and `features.crossTenantCommunication: false`.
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
    features.crossTenantCommunication: features.crossTenantCommunication.enabled
  readiness:
    condition: Deployed
  ingress:
    - {path: /messages, pathType: Exact, servicePort: 8443}
    - {path: '/channels/[^/]+/messages', pathType: RegularExpression, servicePort: 8443}
```

We route only the endpoints a browser or the public API needs, each to port 8443 (decision 33), and we map `podDisruptionBudget` and `podAntiAffinity` from `plan.pdb` (decision 32).
