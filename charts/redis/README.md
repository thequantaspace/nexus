# redis chart

We run a tenant's Redis here: one primary, optional asynchronous replicas, and mutual TLS only. The `redis` blueprint installs it through the `RedisInstance` Helm operator. We install it directly only to verify it, for example with `make chart-test`.

## Not highly available (decision 31)

`replicas: N` runs `N` pods in one StatefulSet. `redis-0` is the primary and the other `N-1` pods replicate from it asynchronously. The `redis` Service selects only `redis-0`, so every client reaches the primary. Nothing promotes a replica if the primary fails. On the subscription plan the replicas give warm copies and a fast manual promotion path, not failover.
Sentinel or a Redis operator can replace this on the same StatefulSet later, without changing the clients' host or Secret.

Redis holds no volume. The data lives in an `emptyDir`, nothing is saved (`save ""`, `appendonly no`), and a restart loses it. We accept that for the demo: Redis holds pub/sub, room state and notification's welcome claims, and the quota leaves the PVCs to Postgres. A restart that drops the welcome claims reopens only a narrow duplicate-email window (tlm-platform ADR 0001 decision 56).

## In-cluster names

| What | Name |
| --- | --- |
| Blueprint, StatefulSet, ServiceAccount, client Service | `redis` (the Service selects `redis-0` only) |
| Headless Service (replication DNS and metrics) | `redis-headless` |
| Credentials Secret | `redis-auth` (`auth.existingSecret`), keys `password`, `host` (`redis`), `port` (`6379`) |
| Server and client certificate | `redis-tls` (the extended namespace operator issues it; mounted read-only) |
| Ports | `6379` (TLS), `9121` (the `metrics` port of the exporter) |

The release name must equal the CR name, and the CR must be named `redis`.

## Credentials

`secret.yaml` renders `redis-auth` as a Helm `pre-install` hook. The password is 32 random alphanumerics. We use a hook because a random value in the release manifest makes the Helm operator upgrade the release on every reconcile, as its dry-run diff cannot call `lookup`. A hook runs before the release objects, so `redis-auth` exists before the CR is Deployed.
When `redis-auth` already exists (a reinstall after the CR was deleted), the chart renders nothing, so clients keep their password. The Secret survives uninstall, because Helm does not delete hooks with the release. Delete it by hand to rotate. The password never appears in values, in the release manifest, in a log or on a command line (it does appear in Helm's release record, see below): the pod mounts it, and the start-up script writes it into an in-memory include file.

The password lives in two places, both Secrets in the tenant namespace: `redis-auth` (the hook Secret) and Helm's release Secret `sh.helm.release.v1.redis.v<N>`, which stores every rendered hook. `helm get hooks redis` and `helm get all redis` print it. Whoever can read Secrets in the namespace can read both, so this exposes nothing new. Operators and scripts must never print `helm get hooks` or `helm get all` output. Deleting `redis-auth` by hand to rotate leaves the old value in the release history.

Redis serves TLS only (`port 0`, `tls-port 6379`, `tls-auth-clients yes`). A client needs a certificate from `platform-ca` and the password, and connects to host `redis`, which is in the certificate's SANs.

## Values

| Key | Default | Meaning |
| --- | --- | --- |
| `tenantName` | `""` | Required. The release must live in `tenant-<tenantName>`. |
| `replicas` | `1` | Total pods, 1 to 5. |
| `auth.existingSecret` | `redis-auth` | The credentials Secret the hook creates. |
| `image.repository`, `image.tag`, `image.pullPolicy` | `redis`, `8.12.2-alpine@sha256:...`, `IfNotPresent` | Pinned by digest. |
| `exporter.image.repository`, `exporter.image.tag` | `oliver006/redis_exporter`, `v1.100.0@sha256:...` | The metrics sidecar, pinned by digest. |
| `maxmemory` | `48mb` | A full Redis fails writes (`noeviction`) instead of being OOM-killed. Keep it below the memory limit. |
| `resources` | 25m/32Mi requests, 100m/64Mi limits | Redis container. |
| `exporterResources` | 10m/16Mi requests, 50m/32Mi limits | Exporter container. |
