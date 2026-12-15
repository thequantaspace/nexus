# notification chart

We deploy the notification service here. It serves the platform contract (mTLS on 8443, `/healthz`, `/readyz`, `/metrics` on 9090). `POST /welcome` sends the admin's welcome email through SMTP, and only to callers whose client certificate SAN is in `internalClients`. `POST /notify` still answers 501.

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
| `smtp.host` | `mailpit.platform-mail.svc.cluster.local.` | SMTP host (Mailpit in `platform-mail`). The trailing dot makes it absolute, so DNS skips the search list. |
| `smtp.port` | `1025` | SMTP port. The tenant operator's `allow-egress-platform-mail` policy opens it for pods labelled `tlm.quantaspace.com/service: notification`. |
| `productName` | `Nexus` | Product name in the welcome email's subject, `Welcome to <productName>`. Env `PRODUCT_NAME`. |
| `mailFrom` | `no-reply@example.com` | Sender address, also the domain of the `Message-ID`. Env `MAIL_FROM`. |
| `internalClients` | `[tlm-tenant-operator.tlm-system.svc]` | DNS SANs of client certificates allowed to call `POST /welcome` (see `docs/notification.md` for the full rule), rendered comma-joined as env `INTERNAL_CLIENTS`. Empty allows nobody. |
| `image.repository` | `nexus-notification` | Image repository. |
| `image.tag` | `""` | Image tag. Empty uses the chart `appVersion`. |
| `image.pullPolicy` | `IfNotPresent` | Image pull policy. |
| `otel.endpoint` | `http://otel-collector:4318` | OTLP/HTTP endpoint for traces. |
| `podDisruptionBudget.enabled` | `false` | Renders a PodDisruptionBudget. |
| `podDisruptionBudget.minAvailable` | `1` | PDB minimum available. |
| `podAntiAffinity.enabled` | `false` | Adds preferred pod anti-affinity by hostname (decision 32). |
| `resources.requests` | `cpu: 10m, memory: 64Mi` | Sized from measured stub use (decision 30). |
| `resources.limits` | `cpu: 150m, memory: 160Mi` | Sized from measured stub use (decision 30). |
