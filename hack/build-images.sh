#!/usr/bin/env bash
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

# Builds the Nexus service images and loads them into the kind cluster.
# Usage: hack/build-images.sh [name ...]      (default: all seven; names are chart names, e.g. video)
# stdout: one line per service, "<name> nexus-<name>:<tag>". Logs go to stderr.
# The tag is the first 12 hex digits of the image ID, so an unchanged build loads nothing.
# Safe to rerun. Env: CLUSTER_NAME (tlm), DOCKER_BUILD_NETWORK (host), KIND_LOAD (1).
set -euo pipefail

CLUSTER_NAME="${CLUSTER_NAME:-tlm}"
# Default host: on some hosts the Docker bridge resolver refuses Go's DNS queries, so module downloads fail on the bridge.
DOCKER_BUILD_NETWORK="${DOCKER_BUILD_NETWORK:-host}"
KIND_LOAD="${KIND_LOAD:-1}"
ALL=(auth workspace messaging realtime-gateway notification video search)

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# shellcheck source=hack/lib/kind-images.sh
source "${ROOT}/hack/lib/kind-images.sh"

main() {
  local names=("$@") name image old old_build
  [[ ${#names[@]} -gt 0 ]] || names=("${ALL[@]}")
  for name in "${names[@]}"; do
    [[ -f "${ROOT}/services/${name}/Dockerfile" ]] || die "services/${name}/Dockerfile not found"
    log "building nexus-${name}"
    old="$(image_id "nexus-${name}:dev")"
    old_build="$(image_id "nexus-${name}:build")"
    docker build --network "${DOCKER_BUILD_NETWORK}" --target build -t "nexus-${name}:build" "${ROOT}/services/${name}" >&2
    docker build --network "${DOCKER_BUILD_NETWORK}" -t "nexus-${name}:dev" "${ROOT}/services/${name}" >&2
    image="$(content_image "nexus-${name}:dev" "nexus-${name}")"
    if [[ "${KIND_LOAD}" == "1" ]]; then
      log "loading ${image} into kind cluster ${CLUSTER_NAME}"
      load_image "nexus-${name}:dev" "${image}"
    else
      docker tag "nexus-${name}:dev" "${image}"
    fi
    # A changed build leaves the previous image untagged; those filled the disk once.
    drop_superseded "${old}" "nexus-${name}:dev"
    # The same for the compile stage, which holds the release build and its dependencies. We tag it so that we can find
    # the previous one. The current one stays: without it, an unchanged build compiles again.
    drop_superseded "${old_build}" "nexus-${name}:build"
    printf '%s %s\n' "${name}" "${image}"
  done
}

main "$@"
