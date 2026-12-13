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
# Usage: hack/build-images.sh [name ...]      (default: all six; names are chart names, e.g. video)
# stdout: one line per service, "<name> nexus-<name>:<tag>". Logs go to stderr.
# The tag is the first 12 hex digits of the image ID, so an unchanged build loads nothing.
# Safe to rerun. Env: CLUSTER_NAME (tlm), DOCKER_BUILD_NETWORK (host), KIND_LOAD (1).
set -euo pipefail

CLUSTER_NAME="${CLUSTER_NAME:-tlm}"
# Default host: the Docker bridge resolver on this VM refuses Go's DNS queries, so module downloads fail on the bridge.
DOCKER_BUILD_NETWORK="${DOCKER_BUILD_NETWORK:-host}"
KIND_LOAD="${KIND_LOAD:-1}"
ALL=(auth workspace messaging realtime-gateway notification video)

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

log() { printf '==> %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# Prints the content tag name, e.g. nexus-auth:0123456789ab.
content_image() {
  local name="$1" id
  id="$(docker image inspect "nexus-${name}:dev" --format '{{.Id}}')"
  id="${id#sha256:}"
  printf 'nexus-%s:%s' "${name}" "${id:0:12}"
}

# True when every kind node already has the image.
image_on_all_nodes() {
  local image="$1" node
  local nodes
  # "kind get nodes" exits 0 with no output for a cluster that does not exist, so we check for that.
  nodes="$(kind get nodes --name "${CLUSTER_NAME}")"
  [[ -n "${nodes}" ]] || die "kind cluster '${CLUSTER_NAME}' has no nodes; check CLUSTER_NAME and that the cluster is up"
  while read -r node; do
    docker exec "${node}" crictl inspecti "docker.io/library/${image}" >/dev/null 2>&1 || return 1
  done <<<"${nodes}"
}

# Prints "image" fields as comparable text: entrypoint, user and sorted env.
runtime_config() {
  docker image inspect "$1" --format '{{json .Config}}' |
    jq -S '{Entrypoint, User, Cmd, WorkingDir, Env: (.Env // [] | sort)}'
}

# Builds the --change flags that restore the runtime config on a flattened image.
change_flags() {
  local src="$1" cfg
  cfg="$(docker image inspect "${src}" --format '{{json .Config}}')"
  jq -r '
    (if .Entrypoint then "ENTRYPOINT " + (.Entrypoint | tojson) else empty end),
    (if .Cmd then "CMD " + (.Cmd | tojson) else empty end),
    (if (.User // "") != "" then "USER " + .User else empty end),
    (if (.WorkingDir // "") != "" then "WORKDIR " + .WorkingDir else empty end),
    ((.Env // [])[] | "ENV " + (index("=") as $i | .[:$i] + "=" + (.[$i+1:] | tojson)))
  ' <<<"${cfg}"
}

# Tags the dev image with the content tag and loads it into kind. The normal path is a plain
# "kind load". The legacy docker builder with the containerd image store leaves layer blobs out of
# "docker save", which can still exit 0, so a load only counts when the image is on every node
# afterwards. Otherwise we flatten the image (docker export | docker import), reapply the runtime
# config, assert it matches the source, and load that copy.
load_image() {
  local name="$1" image="$2" src="nexus-$1:dev" container platform flags=() line
  if image_on_all_nodes "${image}"; then
    log "${image} is already on every kind node"
    return
  fi
  docker tag "${src}" "${image}"
  if kind load docker-image "${image}" --name "${CLUSTER_NAME}" >&2 && image_on_all_nodes "${image}"; then
    return
  fi
  log "kind load did not leave ${image} on every node; flattening the image and loading that instead"
  while IFS= read -r line; do flags+=(--change "${line}"); done < <(change_flags "${src}")
  platform="$(docker image inspect "${src}" --format '{{.Os}}/{{.Architecture}}')"
  container="$(docker create "${src}")"
  docker export "${container}" | docker import --platform "${platform}" "${flags[@]}" - "${image}" >/dev/null
  docker rm "${container}" >/dev/null
  [[ "$(runtime_config "${src}")" == "$(runtime_config "${image}")" ]] ||
    die "flattened ${image} does not keep the runtime config of ${src}"
  kind load docker-image "${image}" --name "${CLUSTER_NAME}" >&2
  image_on_all_nodes "${image}" || die "${image} is not on every kind node after the flattened load"
}

main() {
  local names=("$@") name image
  [[ ${#names[@]} -gt 0 ]] || names=("${ALL[@]}")
  for name in "${names[@]}"; do
    [[ -f "${ROOT}/services/${name}/Dockerfile" ]] || die "services/${name}/Dockerfile not found"
    log "building nexus-${name}"
    docker build --network "${DOCKER_BUILD_NETWORK}" -t "nexus-${name}:dev" "${ROOT}/services/${name}" >&2
    image="$(content_image "${name}")"
    if [[ "${KIND_LOAD}" == "1" ]]; then
      log "loading ${image} into kind cluster ${CLUSTER_NAME}"
      load_image "${name}" "${image}"
    else
      docker tag "nexus-${name}:dev" "${image}"
    fi
    printf '%s %s\n' "${name}" "${image}"
  done
}

main "$@"
