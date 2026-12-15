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

The platform design lives in the [TLM architecture doc](https://github.com/thequantaspace/tlm-platform/blob/main/docs/architecture.md).

## License

Nexus is licensed under the Apache License 2.0. See [LICENSE](LICENSE).
