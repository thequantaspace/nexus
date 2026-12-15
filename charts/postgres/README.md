# postgres chart

We run a tenant's Postgres here: one CloudNativePG `Cluster`, and for each application a role, a database and a credentials Secret. The `postgres` blueprint installs it through the `PostgresInstance` Helm operator (decision 27). The CloudNativePG operator itself comes with the platform.

## What it renders

| Object | Name | How |
| --- | --- | --- |
| Secret (`kubernetes.io/basic-auth`) per application | `pg-<app>-app` | `pre-install` hook |
| `Cluster` | `postgres-db` | release manifest |
| `Database` per application | `postgres-db-<app>` | release manifest |

`apps` (default `auth`, `workspace`, `messaging`) drives all three. The services read their credentials from `pg-<app>-app` in the Nexus phase. Disabling a service keeps its role, database and Secret: they belong to the data store.

## Why the Cluster is `postgres-db`

The extended namespace operator creates a ServiceAccount, Role and RoleBinding named `postgres` in every tenant namespace. CloudNativePG creates the same three objects named after its Cluster. A Cluster named `postgres` would put two controllers on one set of objects. `postgres-db` avoids the sharing. Services never use the name: they read the host from their Secret (`postgres-db-rw`).

## Credentials

Each Secret holds `username`, `password` (32 random alphanumerics), `host` (`postgres-db-rw`), `port` and `database`. `kubernetes.io/basic-auth` requires only `username` and `password`, and CloudNativePG reads only those two. The label `cnpg.io/reload: "true"` makes CloudNativePG pick up a changed password.
The Secrets are `pre-install` hooks for the reason in the redis chart: a random value in the release manifest makes the Helm operator upgrade on every reconcile. A Secret that already exists is not rendered again, so a reinstall keeps every password. The Secrets survive uninstall. A Secret deleted by hand is not repaired until the next install; a `pre-upgrade` hook would recreate every password on each upgrade, so we do not use one.

Each password lives in two places, both Secrets in the tenant namespace: the hook Secret `pg-<app>-app` and Helm's release Secret `sh.helm.release.v1.postgres.v<N>`, which stores every rendered hook. `helm get hooks postgres` and `helm get all postgres` print the passwords. Whoever can read Secrets in the namespace can read both, so this exposes nothing new. Operators and scripts must never print `helm get hooks` or `helm get all` output. Deleting a Secret by hand leaves the old value in the release history.

## Isolation

Postgres grants `CONNECT` on a new database to `PUBLIC`. The `pg_hba` lines in `cluster.yaml` (`hostssl <app> <app> all scram-sha-256`, then `host <app> all all reject`) keep an application out of the others' databases and require TLS. CloudNativePG places them before its catch-all rule.

## Delete and readiness

Deleting the `PostgresInstance` uninstalls the release, which deletes the Cluster, and CloudNativePG deletes its PVCs: the tenant's data is gone. The Secrets stay.
The CR's `Deployed` condition means the Cluster and the Databases were accepted, not that Postgres serves. The Cluster becomes Ready some seconds later, and the Databases are applied after that, so a service must treat an unreachable database as not ready and retry with backoff.

## Values

| Key | Default | Meaning |
| --- | --- | --- |
| `tenantName` | `""` | Required. The release must live in `tenant-<tenantName>`. |
| `instances` | `1` | Total instances, 1 to 3 (free 1, subscription 3). |
| `image` | `ghcr.io/cloudnative-pg/postgresql:19.0-minimal-trixie@sha256:...` | Pinned by digest. |
| `storage.size` | `1Gi` | One volume per instance. |
| `resources` | 100m/256Mi requests, 500m/512Mi limits | Explicit, because the LimitRange default limit is below Postgres's default `shared_buffers`. |
| `sharedBuffers` | `64MB` | Fits the memory limit with headroom. |
| `apps` | `[auth, workspace, messaging]` | One role, database and Secret each. Repeating a name fails the render. |
