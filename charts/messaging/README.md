# messaging chart

We deploy the messaging stub service here. It serves the platform contract (mTLS on 8443, `/healthz`, `/readyz`, `/metrics` on 9090) and answers 501 on every business endpoint.

Users don't install this chart by hand. The Helm operator from M5 installs it from the `messaging` blueprint. We install it directly only to verify it, for example with `make chart-test`.

## In-cluster names

| What | Name |
| --- | --- |
| Blueprint, Deployment, Service, ServiceAccount | `messaging` |
| Secrets mounted | `messaging-tls` (mounted read-only at `/etc/nexus/tls`; the platform issues it). |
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
| `authUrl` | `https://auth:8443` | Base URL of the auth service. |
| `realtimeUrl` | `https://realtime-gateway:8443` | Base URL of the realtime-gateway. |
| `notifyUrl` | `https://notification:8443` | Base URL of the notification service. |
| `features.crossTenantCommunication` | `false` | Written to the `features.json` ConfigMap that the pod reads at startup. |
| `image.repository` | `nexus-messaging` | Image repository. |
| `image.tag` | `""` | Image tag. Empty uses the chart `appVersion`. |
| `image.pullPolicy` | `IfNotPresent` | Image pull policy. |
| `otel.endpoint` | `http://otel-collector:4318` | OTLP/HTTP endpoint for traces. |
| `resources.requests` | `cpu: 25m, memory: 32Mi` | Fits the free plan's LimitRange. |
| `resources.limits` | `cpu: 250m, memory: 128Mi` | Fits the free plan's LimitRange. |
