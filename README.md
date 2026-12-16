# Nexus

Nexus is a Slack-like team chat app built as a set of small services in Go, Python and Rust. It's the reference app deployed by [TLM](https://github.com/thequantaspace/tlm-platform), and doubles as the worked example of plugging your own app into TLM through `ServiceBlueprint`s.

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
