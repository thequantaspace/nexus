# auth chart

We deploy the auth service here: users, setup links and sign-in, kept in the tenant's Postgres (`pg-auth-app`). `POST /login` issues the HS256 JWT that every other service verifies with the same `auth-jwt` key. It serves the platform contract (mTLS on 8443, `/healthz`, `/readyz`, `/metrics` on 9090). See `docs/auth.md`.

Users don't install this chart by hand. The Helm operator from M5 installs it from the `auth` blueprint. We install it directly only to verify it, for example with `make chart-test`.

## In-cluster names

| What | Name |
| --- | --- |
| Blueprint, Deployment, Service, ServiceAccount | `auth` |
| Secrets mounted | `auth-tls` (mounted read-only at `/etc/nexus/tls`; the platform issues it). `auth-jwt` (key `JWT_SECRET`, required) and `pg-auth-app` are read through secretKeyRefs; nothing in this chart creates them. The tenant operator creates `auth-jwt` from the blueprint's generatedSecrets. |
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
| `storeBackend` | `postgres` | `postgres` in a tenant; `memory` only for tests (env `STORE_BACKEND`). `memory` reads no database Secret. |
| `postgres.secretName` | `pg-auth-app` | The postgres chart's Secret for the `auth` role. Its `host`, `port`, `database`, `username` and `password` keys become `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER` and `DB_PASSWORD`. |
| `postgres.sslMode` | `require` | `DB_SSLMODE`. Not `verify-full`: the only CA Secret CloudNativePG gives us also holds the CA key. |
| `setupTokenTTL` | `72h` | How long a setup link works (env `SETUP_TOKEN_TTL`, at most 720h). |
| `internalClients` | `[tlm-tenant-operator.tlm-system.svc]` | Client certificate DNS SANs allowed on `POST /users` and `GET /users/status` (env `INTERNAL_CLIENTS`). |
| `bcryptCost` | `10` | bcrypt cost for passwords set through `/setup`, 10 to 14 (env `PASSWORD_BCRYPT_COST`). |
| `jwtTTL` | `1h` | Lifetime of a token from `POST /login` (env `JWT_TTL`, a Go duration, 5m to 24h). |
| `image.repository` | `nexus-auth` | Image repository. |
| `image.tag` | `""` | Image tag. Empty uses the chart `appVersion`. |
| `image.pullPolicy` | `IfNotPresent` | Image pull policy. |
| `otel.endpoint` | `http://otel-collector:4318` | OTLP/HTTP endpoint for traces. |
| `podAntiAffinity.enabled` | `false` | Adds preferred pod anti-affinity by hostname (decision 32). |
| `resources.requests` | `cpu: 10m, memory: 16Mi` | Sized from measured stub use (decision 30). |
| `resources.limits` | `cpu: 100m, memory: 64Mi` | Sized from measured stub use (decision 30). |
