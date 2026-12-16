# video chart

We deploy the video service here: call rooms and their participant counts, kept in the tenant's Redis with a 24 h TTL. It serves the platform contract (mTLS on 8443, `/healthz`, `/readyz`, `/metrics` on 9090) and verifies the caller's HS256 JWT on every business endpoint. See `docs/video.md`.

Users don't install this chart by hand. The Helm operator from M5 installs it from the `video-calls` blueprint. We install it directly only to verify it, for example with `make chart-test`.

## In-cluster names

| What | Name |
| --- | --- |
| Blueprint, Deployment, Service, ServiceAccount | `video-calls` |
| Secrets mounted | `video-calls-tls` (mounted read-only at `/etc/nexus/tls`; the platform issues it). `auth-jwt` and `redis-auth` are read through secretKeyRefs; nothing in this chart creates them. |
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
| `storeBackend` | `redis` | `redis` in a tenant; `memory` only for tests (env `STORE_BACKEND`). `memory` reads no Redis Secret. |
| `redis.secretName` | `redis-auth` | The redis chart's Secret. Its `host`, `port` and `password` keys become `REDIS_HOST`, `REDIS_PORT` and `REDIS_PASSWORD`. We connect over TLS with this pod's own certificate. |
| `maxParticipants` | `50` | Participant cap per room. |
| `image.repository` | `nexus-video` | Image repository. |
| `image.tag` | `""` | Image tag. Empty uses the chart `appVersion`. |
| `image.pullPolicy` | `IfNotPresent` | Image pull policy. |
| `otel.endpoint` | `http://otel-collector:4318` | OTLP/HTTP endpoint for traces. |
| `podDisruptionBudget.enabled` | `false` | Renders a PodDisruptionBudget. |
| `podDisruptionBudget.minAvailable` | `1` | PDB minimum available. |
| `podAntiAffinity.enabled` | `false` | Adds preferred pod anti-affinity by hostname (decision 32). |
| `resources.requests` | `cpu: 10m, memory: 16Mi` | Sized from measured stub use (decision 30). |
| `resources.limits` | `cpu: 100m, memory: 64Mi` | Sized from measured stub use (decision 30). |
