# workspace chart

We deploy the workspace service here: channels and their members, kept in the tenant's Postgres (`pg-workspace-app`). It serves the platform contract (mTLS on 8443, `/healthz`, `/readyz`, `/metrics` on 9090) and verifies the caller's HS256 JWT on every business endpoint. See `docs/workspace.md`.

Users don't install this chart by hand. The Helm operator from M5 installs it from the `workspace` blueprint. We install it directly only to verify it, for example with `make chart-test`.

## In-cluster names

| What | Name |
| --- | --- |
| Blueprint, Deployment, Service, ServiceAccount | `workspace` |
| Secrets mounted | `workspace-tls` (mounted read-only at `/etc/nexus/tls`; the platform issues it). `auth-jwt` and `pg-workspace-app` are read through secretKeyRefs; nothing in this chart creates them. |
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
| `jwtSecret.name` | `auth-jwt` | Secret holding the HS256 key auth signs tokens with (env `JWT_SECRET`, a required secretKeyRef). |
| `jwtSecret.key` | `JWT_SECRET` | Key inside that Secret. |
| `storeBackend` | `postgres` | `postgres` in a tenant; `memory` only for tests (env `STORE_BACKEND`). `memory` reads no database Secret. |
| `postgres.secretName` | `pg-workspace-app` | The postgres chart's Secret for the `workspace` role. Its `host`, `port`, `database`, `username` and `password` keys become `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER` and `DB_PASSWORD`. |
| `postgres.sslMode` | `require` | `DB_SSLMODE`. Not `verify-full`: the only CA Secret CloudNativePG gives us also holds the CA key. |
| `image.repository` | `nexus-workspace` | Image repository. |
| `image.tag` | `""` | Image tag. Empty uses the chart `appVersion`. |
| `image.pullPolicy` | `IfNotPresent` | Image pull policy. |
| `otel.endpoint` | `http://otel-collector:4318` | OTLP/HTTP endpoint for traces. |
| `podDisruptionBudget.enabled` | `false` | Renders a PodDisruptionBudget. |
| `podDisruptionBudget.minAvailable` | `1` | PDB minimum available. |
| `podAntiAffinity.enabled` | `false` | Adds preferred pod anti-affinity by hostname (decision 32). |
| `resources.requests` | `cpu: 10m, memory: 64Mi` | Sized from measured stub use (decision 30). |
| `resources.limits` | `cpu: 150m, memory: 160Mi` | Sized from measured stub use (decision 30). |

## No features file

The chart takes no `features` values and renders no ConfigMap. Until milestone 6 it wrote a `features.json` ConfigMap, mounted at `/etc/nexus/config` and read through `FEATURES_FILE`, whose only key was the cross-tenant communication flag. Decision 36 takes that feature out of scope, so we removed the whole contract instead of keeping an empty file: the service no longer reads `FEATURES_FILE`, and the strict schema rejects a `features` key. If a later design brings per-tenant feature settings back, it defines a new contract.
