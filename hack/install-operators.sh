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

# Builds the seven service images and the nine operator images, loads them into the kind cluster
# and installs the operators in the namespace nexus-system. It also grants the TLM tenant operator the nine
# Nexus kinds (deploy/tlm/tenant-operator-rbac.yaml), since TLM itself knows no app kinds.
# Usage: hack/install-operators.sh [name ...]   (default: all nine; names are chart names)
# Safe to rerun: content tags mean an unchanged build loads nothing and rolls nothing.
# Env: CLUSTER_NAME (tlm), DOCKER_BUILD_NETWORK (host), WAIT_TIMEOUT (300s).
set -euo pipefail

CLUSTER_NAME="${CLUSTER_NAME:-tlm}"
DOCKER_BUILD_NETWORK="${DOCKER_BUILD_NETWORK:-host}"
WAIT_TIMEOUT="${WAIT_TIMEOUT:-300s}"
SERVICES=(auth workspace messaging realtime-gateway notification video search)
ALL=("${SERVICES[@]}" redis postgres)
CONTEXT="kind-${CLUSTER_NAME}"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=hack/lib/kind-images.sh
source "${ROOT}/hack/lib/kind-images.sh"

k() { kubectl --context "${CONTEXT}" "$@"; }

is_service() {
  local s
  for s in "${SERVICES[@]}"; do [[ "$1" == "${s}" ]] && return 0; done
  return 1
}

# Builds one operator image from the repository root and loads it. Prints the content image.
build_operator() {
  local name="$1" image old
  [[ -f "${ROOT}/operators/helm/${name}/Dockerfile" ]] || die "operators/helm/${name}/Dockerfile not found"
  log "building nexus-${name}-operator"
  old="$(image_id "nexus-${name}-operator:dev")"
  docker build --network "${DOCKER_BUILD_NETWORK}" -f "${ROOT}/operators/helm/${name}/Dockerfile" \
    -t "nexus-${name}-operator:dev" "${ROOT}" >&2
  image="$(content_image "nexus-${name}-operator:dev" "nexus-${name}-operator")"
  load_image "nexus-${name}-operator:dev" "${image}"
  drop_superseded "${old}" "nexus-${name}-operator:dev"
  printf '%s\n' "${image}"
}

# Renders config/default with the operator image and, for the service operators, the service image tag.
render_operator() {
  local name="$1" image="$2" tag="${3:-}"
  k kustomize "${ROOT}/operators/helm/${name}/config/default" |
    awk -v image="${image}" -v tag="${tag}" '
      /image: controller:latest/ { sub(/controller:latest/, image) }
      seen && /value:/ { sub(/value:.*/, "value: \"" tag "\""); seen = 0 }
      /name: SERVICE_IMAGE_TAG/ { seen = 1 }
      { print }'
}

main() {
  local names=("$@") name image tag svc_image
  [[ ${#names[@]} -gt 0 ]] || names=("${ALL[@]}")
  command -v docker >/dev/null || die "docker is not on PATH"
  command -v kind >/dev/null || die "kind is not on PATH"
  command -v kubectl >/dev/null || die "kubectl is not on PATH"
  command -v jq >/dev/null || die "jq is not on PATH"

  declare -A service_image=()
  local svc_names=()
  for name in "${names[@]}"; do is_service "${name}" && svc_names+=("${name}"); done
  if [[ ${#svc_names[@]} -gt 0 ]]; then
    while read -r name svc_image; do service_image["${name}"]="${svc_image}"; done \
      < <("${ROOT}/hack/build-images.sh" "${svc_names[@]}")
  fi

  declare -A operator_image=()
  for name in "${names[@]}"; do operator_image["${name}"]="$(build_operator "${name}")"; done

  log "applying the namespace nexus-system"
  k apply --server-side --force-conflicts -f "${ROOT}/operators/helm/namespace.yaml" >&2
  log "granting the TLM tenant operator the Nexus kinds"
  k apply --server-side --force-conflicts -f "${ROOT}/deploy/tlm/tenant-operator-rbac.yaml" >&2
  for name in "${names[@]}"; do
    tag=""
    if is_service "${name}"; then
      svc_image="${service_image[${name}]}"
      tag="${svc_image##*:}"
    fi
    log "installing nexus-${name}-operator (${operator_image[${name}]}${tag:+, service tag ${tag}})"
    render_operator "${name}" "${operator_image[${name}]}" "${tag}" |
      k apply --server-side --force-conflicts -f - >&2
  done
  for name in "${names[@]}"; do
    k -n nexus-system rollout status "deploy/nexus-${name}-operator" --timeout="${WAIT_TIMEOUT}" >&2
    k wait --for=condition=Established "crd/$(crd_name "${name}")" --timeout="${WAIT_TIMEOUT}" >&2
    printf '%s %s\n' "${name}" "${operator_image[${name}]}"
  done
}

# The CRD name of an operator, from the file the generator wrote.
crd_name() {
  local f
  f="$(ls "${ROOT}/operators/helm/$1/config/crd/bases/"*.yaml)"
  awk '/^  name:/ { print $2; exit }' "${f}"
}

main "$@"
