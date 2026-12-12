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
- Reads its feature values from the Helm values set by the blueprint's valueMapping. If `crossTenantCommunication` is true, it allows shared channels with members from other tenants, keyed by tenant name.

## Config

Env vars: `TENANT_NAME` and `AUTH_URL`. Feature values come from the chart's values, which the chart renders into a ConfigMap.

## Scaling

The plan's default replicas, plus an HPA on subscription.

## Helm chart and operator

- Chart at `/charts/workspace`. Its `values.yaml` defaults are the image, `replicaCount: 1`, autoscaling off, `authUrl`, and `features.crossTenantCommunication: false`.
- Its Helm operator lives at `/operators/helm/workspace` and watches the `WorkspaceService` kind in `nexus.quantaspace.com/v1alpha1`.
- The tenant operator creates its CR after auth is ready, and sets the plan and feature values.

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
    features.crossTenantCommunication: features.crossTenantCommunication.enabled
  readiness:
    condition: Deployed
```

## Implementation

Written in Python with FastAPI. Channels and memberships are stored in the tenant's Postgres, through a WorkspaceStore interface.
