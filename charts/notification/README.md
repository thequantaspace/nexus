# notification chart

We deploy the notification stub service here. It serves the platform contract (mTLS on 8443, `/healthz`, `/readyz`, `/metrics` on 9090) and answers 501 on every business endpoint.

Users don't install this chart by hand. The Helm operator from M5 installs it from the `notification` blueprint. We install it directly only to verify it, for example with `make chart-test`.

## In-cluster names

| What | Name |
| --- | --- |
| Blueprint, Deployment, Service, ServiceAccount | `notification` |
| Secrets mounted | `notification-tls` (mounted read-only at `/etc/nexus/tls`; the platform issues it). |
| Ports | `8443` (mTLS API), `9090` (metrics and health) |

## Values

| Key | Default | Meaning |
| --- | --- | --- |
| `tenantName` | `""` | Required. The tenant name. The release must live in the namespace `tenant-<tenantName>`. |
| `replicaCount` | `1` | Replica count. HPA, when enabled, takes over. |
| `smtp.host` | `mailpit.platform-mail.svc.cluster.local` | SMTP host (Mailpit in `platform-mail`). |
| `smtp.port` | `1025` | SMTP port. |
| `image.repository` | `nexus-notification` | Image repository. |
| `image.tag` | `""` | Image tag. Empty uses the chart `appVersion`. |
| `image.pullPolicy` | `IfNotPresent` | Image pull policy. |
| `otel.endpoint` | `http://otel-collector:4318` | OTLP/HTTP endpoint for traces. |
| `resources.requests` | `cpu: 25m, memory: 96Mi` | Fits the free plan's LimitRange. |
| `resources.limits` | `cpu: 250m, memory: 256Mi` | Fits the free plan's LimitRange. |
