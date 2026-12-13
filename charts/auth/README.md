# auth chart

We deploy the auth stub service here. It serves the platform contract (mTLS on 8443, `/healthz`, `/readyz`, `/metrics` on 9090) and answers 501 on every business endpoint.

Users don't install this chart by hand. The Helm operator from M5 installs it from the `auth` blueprint. We install it directly only to verify it, for example with `make chart-test`.

## In-cluster names

| What | Name |
| --- | --- |
| Blueprint, Deployment, Service, ServiceAccount | `auth` |
| Secrets mounted | `auth-tls` (mounted read-only at `/etc/nexus/tls`; the platform issues it). Also `auth-jwt` (optional, key `JWT_SECRET`, read as `JWT_SECRET`). Nothing in this chart creates it. |
| Ports | `8443` (mTLS API), `9090` (metrics and health) |

## Values

| Key | Default | Meaning |
| --- | --- | --- |
| `tenantName` | `""` | Required. The tenant name. The release must live in the namespace `tenant-<tenantName>`. |
| `replicaCount` | `1` | Replica count. HPA, when enabled, takes over. |
| `autoscaling.enabled` | `false` | Renders a HorizontalPodAutoscaler. |
| `autoscaling.minReplicas` | `2` | HPA minimum. |
| `autoscaling.maxReplicas` | `10` | HPA maximum. |
| `autoscaling.targetCPUUtilizationPercentage` | `70` | HPA CPU target. |
| `podDisruptionBudget.enabled` | `false` | Renders a PodDisruptionBudget. |
| `podDisruptionBudget.minAvailable` | `1` | PDB minimum available. |
| `jwtSecret.name` | `auth-jwt` | Secret holding the JWT signing key. |
| `jwtSecret.key` | `JWT_SECRET` | Key inside that Secret. |
| `image.repository` | `nexus-auth` | Image repository. |
| `image.tag` | `""` | Image tag. Empty uses the chart `appVersion`. |
| `image.pullPolicy` | `IfNotPresent` | Image pull policy. |
| `otel.endpoint` | `http://otel-collector:4318` | OTLP/HTTP endpoint for traces. |
| `podAntiAffinity.enabled` | `false` | Adds preferred pod anti-affinity by hostname (decision 32). |
| `resources.requests` | `cpu: 10m, memory: 16Mi` | Sized from measured stub use (decision 30). |
| `resources.limits` | `cpu: 100m, memory: 64Mi` | Sized from measured stub use (decision 30). |
