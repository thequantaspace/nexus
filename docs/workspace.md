# Nexus: workspace service

## Purpose

Manages channels, membership and permissions for the tenant's workspace.

## Endpoints

- `GET` and `POST /channels`
- `POST /channels/{id}/members`
- `GET /members`
- `/healthz` and `/readyz`

## Behaviour

- On startup, creates a default `#general` channel and adds the workspace admin to it.
- Validates tokens against the auth service.
- Channels and members belong to one tenant. There are no shared channels across tenants (decision 36).

## Config

Env vars: `TENANT_NAME` and `AUTH_URL`. The service reads no feature values: the chart renders no ConfigMap and no `FEATURES_FILE`.

## Scaling

The plan's default replicas, plus an HPA on subscription.

## Helm chart and operator

- Chart at `/charts/workspace`. Its `values.yaml` defaults are the image, `replicaCount: 1`, autoscaling off, and `authUrl`.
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

Written in Python with FastAPI. Channels and memberships are stored in the tenant's Postgres, through a WorkspaceStore interface.
