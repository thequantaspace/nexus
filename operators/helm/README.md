# Helm operators

We run one Helm operator per Nexus kind, each in its own Deployment in the namespace `nexus-system`. A service CR in a tenant namespace becomes a Helm release of the matching chart.

| Directory | Kind | Chart |
| --- | --- | --- |
| `auth` | `AuthService` | `charts/auth` |
| `workspace` | `WorkspaceService` | `charts/workspace` |
| `messaging` | `MessagingService` | `charts/messaging` |
| `realtime-gateway` | `RealtimeGateway` | `charts/realtime-gateway` |
| `notification` | `NotificationService` | `charts/notification` |
| `video` | `VideoService` | `charts/video` |
| `redis` | `RedisInstance` | `charts/redis` |
| `postgres` | `PostgresInstance` | `charts/postgres` |

Group and version are `nexus.quantaspace.com/v1alpha1`, namespaced.

## Who writes which file

- `operators/helm/scaffold.sh` writes `PROJECT` (from `operator-sdk init --plugins helm`), `Dockerfile`, `watches.yaml` and everything under `config/` except the two generated files. `scaffold.sh --check` fails on any drift.
- `hack/gen-crds.py` writes `config/crd/bases/*` from each chart's `values.schema.json`.
- `hack/gen-operator-rbac.sh` writes `config/rbac/role.yaml` from what the chart renders.

## Images

The image build uses the repository root as its context, and the root `.dockerignore` passes only `charts/` and `operators/helm/`. The Dockerfile copies `charts/<name>`, so no chart copy lives in the tree. `hack/install-operators.sh` builds the images, loads them into kind (`hack/lib/kind-images.sh`) and installs the operators. Rerunning it changes nothing.
The six service operators take the image tag from the env `SERVICE_IMAGE_TAG` through `overrideValues`; a tenant cannot pick an image. Redis and postgres pin upstream images by digest in their charts.

## Names

The Helm operator names the release after the CR, and the charts hard-code their object names after the blueprint. A CR must therefore be named after its blueprint: `auth`, `workspace`, `messaging`, `realtime-gateway`, `notification`, `video-calls`, `redis`, `postgres`.

## What `Deployed` means

`Deployed=True` means the release installed or upgraded without error. It does not mean the pods are Ready: it was True while a Deployment had no pods. `ReleaseFailed=True` carries Helm's error. The status has no `observedGeneration`. Milestone 6 adds the workload readiness check.

## Secrets access

Every operator can read and write Secrets in every namespace, because Helm stores releases in Secrets in the release namespace and tenant namespaces are created at run time. We accept this, as every Helm operator does.
