# Nexus: realtime gateway

## Purpose

Holds WebSocket connections and pushes live updates, like new messages and typing indicators, to clients.

## Endpoints

- `GET /ws` upgrades to a WebSocket. The token goes in a query parameter or header and is validated with auth.
- `POST /publish` is internal. The messaging service calls it.
- `/healthz` and `/readyz`

## Behaviour

- Keeps an in-memory map of channel subscriptions.
- With multiple replicas on subscription, it needs fan-out between pods. Fan-out goes through the tenant's Redis.

## Routing

Needs long-lived connection timeouts on its route, configured through Envoy Gateway route timeouts or a policy. The exact mechanism is settled when the service is built.

## Scaling

Free gets 1 replica. Subscription gets 2 or more replicas and an HPA.

## Helm chart and operator

- Chart at `/charts/realtime-gateway`. Its `values.yaml` defaults are the image, `replicaCount: 1`, autoscaling off, `authUrl`, and the WebSocket timeouts for its route.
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

Written in Rust, for low memory use across many long-lived WebSocket connections. Fan-out between replicas goes through the tenant's Redis, using a PubSub interface.
