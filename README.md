# Nexus

Nexus is a multi-channel conversational chat application built as a set of small services in Go, Python and Rust. It's the reference app deployed by [TLM](https://github.com/thequantaspace/tlm-platform), and doubles as the worked example of plugging your own app into TLM through `ServiceBlueprint`s.

## Services

| Service | Language | Doc |
|---|---|---|
| auth | Go | [docs/auth.md](docs/auth.md) |
| workspace | Python | [docs/workspace.md](docs/workspace.md) |
| messaging | Go | [docs/messaging.md](docs/messaging.md) |
| realtime-gateway | Rust | [docs/realtime-gateway.md](docs/realtime-gateway.md) |
| notification | Python | [docs/notification.md](docs/notification.md) |
| video | Rust | [docs/video.md](docs/video.md) |
| search (optional) | Go | [docs/search.md](docs/search.md) |

| Service | Data store | Depends on |
|---|---|---|
| auth | Postgres | postgres |
| workspace | Postgres | auth, postgres |
| messaging | Postgres | auth, workspace, postgres, redis |
| realtime-gateway | Redis | auth, messaging, redis |
| notification | Redis (welcome-email dedupe claims) | auth, redis |
| video | Redis | auth, redis |
| search (optional) | None (it queries messaging) | auth, messaging |

## Design rules

- **Storage goes through interfaces.** Business logic depends on interfaces such as `UserStore`, `MessageStore`, `PubSub` and `RoomStore`, never on a concrete client. Each has a Postgres or Redis implementation and an in-memory one for unit tests. `STORE_BACKEND` picks the backend at startup.
- **Credentials come from Secrets.** Services read them only from Secrets mounted in the tenant namespace, through `secretKeyRef`s. We never hardcode or log them.
- **Every service honours the platform contract.** `/healthz` and `/readyz`, OpenTelemetry traces, Prometheus metrics labelled with `tenant`, and mutual TLS on 8443 with certificates from `platform-ca`. Each service verifies auth's HS256 JWT itself with `JWT_SECRET` from the `auth-jwt` Secret, and every answer on 8443 carries `X-Nexus-Service`.
- **Service kinds** live in the API group `nexus.quantaspace.com/v1alpha1`, one kind per service, each with its own chart (`charts/`), Helm operator (`operators/helm/`) and blueprint (`blueprints/`).

## Building and testing

`make test` and `make lint` run each service's own tests and linters. `make contract-test` runs every image as a black box against the service contract, and `make store-contract-test` runs the store suites against a real Postgres. `make chart-test`, `make blueprint-test` and `make generator-test` cover the charts, the blueprints and the generators. `make operator-test` runs the operator lifecycle on a kind cluster that has TLM installed.

CI (`.github/workflows/ci.yml`) runs on every pull request and on every push to `main`: `make test`, `make lint`, the chart, generator and blueprint checks, and `make contract-test`. It doesn't run `make operator-test`, which needs a cluster with TLM installed, or `make store-contract-test`, which needs a cluster to run Postgres in. We run those two locally.

Rust builds take gigabytes per service, so `make test` and `make lint` delete each Rust service's `target/` when it finishes. `make test CARGO_CLEAN=` keeps it, which makes repeated runs faster. `hack/build-images.sh` deletes the compile image that a new build replaces.

## Notes

- We removed the cross-tenant feature: the workspace and messaging charts take no `features` values, and the tenant operator's ClusterRole (`deploy/tlm/tenant-operator-rbac.yaml`) lets it manage the Nexus kinds.
- The operator test suite measures its deadlines with a monotonic clock, so a VM suspend can't time out a wait.

## Adding a service: search

We added search, the seventh service, entirely on the Nexus side, and TLM picked it up with no TLM code change. It is the worked example of [bringing your own app](https://github.com/thequantaspace/tlm-platform/blob/main/docs/bring-your-own-app.md) for one more kind:

1. The service: `services/search`, a Go service that honours the platform contract and answers searches by querying messaging.
2. The chart: `charts/search`, the same templates as messaging.
3. The Helm operator: `operators/helm/search`. Its CRD comes from `hack/gen-crds.py` and its RBAC from `hack/gen-operator-rbac.sh`.
4. The grant: `searchservices` and `searchservices/status` in `deploy/tlm/tenant-operator-rbac.yaml`, so the TLM tenant operator can manage the kind.
5. The blueprint: `blueprints/extra/search.yaml`, registered only after `make install-operators` has installed the operator and its CRD.

`make install-operators install-blueprints` installs nine operators and the eight default blueprints. We register search on demand with `kubectl apply --server-side -f blueprints/extra/search.yaml`; see [docs/search.md](docs/search.md) for why it stays out of the default catalog.

The platform design lives in the [TLM architecture doc](https://github.com/thequantaspace/tlm-platform/blob/main/docs/architecture.md).

## License

Nexus is licensed under the Apache License 2.0. See [LICENSE](LICENSE).
