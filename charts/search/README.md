# search chart

We deploy the search service here. It has no database: `GET /search` verifies the caller's HS256 JWT and forwards it over mTLS to messaging's internal `GET /messages/search` (owner answer QA1-A). It serves the platform contract (mTLS on 8443, `/healthz`, `/readyz`, `/metrics` on 9090). See `docs/search.md`.

Users don't install this chart by hand. The search Helm operator installs it from the optional `search` blueprint (`blueprints/extra/search.yaml`). We install it directly only to verify it, for example with `make chart-test`.

## In-cluster names

| What | Name |
| --- | --- |
| Blueprint, Deployment, Service, ServiceAccount | `search` |
| Secrets mounted | `search-tls` (mounted read-only at `/etc/nexus/tls`; the platform issues it). `auth-jwt` is read through a secretKeyRef; nothing in this chart creates it. |
| Ports | `8443` (mTLS API), `9090` (metrics and health) |

We mount no database Secret. The blueprint declares `dependsOn: [postgres]` only to order startup; the stub keeps no data, so the postgres chart creates no `search` role or database.

## Values

| Key | Default | Meaning |
| --- | --- | --- |
| `tenantName` | `""` | Required. The tenant name. The release must live in the namespace `tenant-<tenantName>`. |
| `replicaCount` | `1` | Replica count. HPA, when enabled, takes over. |
| `autoscaling.enabled` | `false` | Renders a HorizontalPodAutoscaler. |
| `autoscaling.minReplicas` | `2` | HPA minimum. |
| `autoscaling.maxReplicas` | `10` | HPA maximum. |
| `autoscaling.targetCPUUtilizationPercentage` | `70` | HPA CPU target. |
| `jwtSecret.name` | `auth-jwt` | Secret holding the HS256 key auth signs tokens with (env `JWT_SECRET`, a required secretKeyRef). |
| `jwtSecret.key` | `JWT_SECRET` | Key inside that Secret. |
| `messagingUrl` | `https://messaging:8443` | Base URL of the messaging service (env `MESSAGING_URL`). |
| `image.repository` | `nexus-search` | Image repository. |
| `image.tag` | `""` | Image tag. Empty uses the chart `appVersion`. |
| `image.pullPolicy` | `IfNotPresent` | Image pull policy. |
| `otel.endpoint` | `http://otel-collector:4318` | OTLP/HTTP endpoint for traces. |
| `podDisruptionBudget.enabled` | `false` | Renders a PodDisruptionBudget. |
| `podDisruptionBudget.minAvailable` | `1` | PDB minimum available. |
| `podAntiAffinity.enabled` | `false` | Adds preferred pod anti-affinity by hostname (decision 32). |
| `resources.requests` | `cpu: 10m, memory: 16Mi` | The same sizing as the other Go stubs (decision 30). |
| `resources.limits` | `cpu: 100m, memory: 64Mi` | The same sizing as the other Go stubs (decision 30). |
