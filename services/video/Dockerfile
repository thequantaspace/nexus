# Copyright 2026 The Nexus Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Image for the Rust stub service. Build context: this directory.
# rust:1.100.0-slim-trixie and gcr.io/distroless/cc-debian13:nonroot, both pinned by digest.
# Both are Debian 13, so the glibc matches.
FROM rust:1.100.0-slim-trixie@sha256:24516ae4487ab804e3db145c93f7240e58e225587ab9b7c62ea31a218727bf67 AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
# Build the dependencies in their own cached layer, against empty crate roots.
RUN mkdir src && touch src/lib.rs && echo 'fn main() {}' > src/main.rs \
 && cargo build --release --locked && rm -rf src
COPY src ./src
# The sources are newer than the dummy build, so cargo rebuilds the crate itself.
RUN touch src/lib.rs src/main.rs && cargo build --release --locked \
 && bin="$(cargo metadata --no-deps --format-version 1 | grep -o '"kind":\["bin"\][^}]*"name":"[^"]*"' | head -1 | sed 's/.*"name":"//;s/"//')" \
 && cp "target/release/${bin:-}" /service

FROM gcr.io/distroless/cc-debian13:nonroot@sha256:147226966a55b5d45e282d5c504872f2b0abcc2ef2a3a7eba44f8e175f872bdd
COPY --from=build /service /service
USER 65532:65532
EXPOSE 8443 9090
ENTRYPOINT ["/service"]
