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

# Shared by hack/build-images.sh and hack/install-operators.sh. Source it; it runs nothing.
# The caller sets CLUSTER_NAME and may override log and die.

log() { printf '==> %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# content_image <dev image> <repository>: prints <repository>:<first 12 hex digits of the image ID>.
# Prints the image ID of a reference, or nothing when it doesn't exist.
image_id() { docker image inspect "$1" --format '{{.Id}}' 2>/dev/null || true; }

# Removes the image a rebuild of $2 replaced ($1, its ID before the build), when nothing else tags
# it. We remove only that ID: a blanket "docker image prune" with the containerd image store also
# deletes BuildKit's cache records, so the next unchanged build gets a new image ID and a new
# content tag, and every rerun of the install rolls the Deployments.
drop_superseded() {
  local old="$1" ref="$2" tags
  [[ -n "${old}" && "${old}" != "$(image_id "${ref}")" ]] || return 0
  tags="$(docker image inspect "${old}" --format '{{len .RepoTags}}' 2>/dev/null || echo 1)"
  [[ "${tags}" == 0 ]] || return 0
  docker image rm "${old}" >/dev/null 2>&1 || true
}

content_image() {
  local id
  id="$(docker image inspect "$1" --format '{{.Id}}')"
  id="${id#sha256:}"
  printf '%s:%s' "$2" "${id:0:12}"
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

# load_image <dev image> <content image>: tags the dev image with the content tag and loads it into kind. The normal path is a plain
# "kind load". The legacy docker builder with the containerd image store leaves layer blobs out of
# "docker save", which can still exit 0, so a load only counts when the image is on every node
# afterwards. Otherwise we flatten the image (docker export | docker import), reapply the runtime
# config, assert it matches the source, and load that copy.
load_image() {
  local src="$1" image="$2" container platform flags=() line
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

