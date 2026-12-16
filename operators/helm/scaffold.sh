#!/usr/bin/env bash
# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0

# Scaffolds the Helm operators under operators/helm/<name> and trims them to the layout in
# the M5 design brief (1.1). It owns every file in an operator directory except
# config/crd/bases/* and config/rbac/role.yaml, which hack/gen-crds.py and
# hack/gen-operator-rbac.sh generate.
#
# Usage: operators/helm/scaffold.sh [--check] [name ...]   (default: all nine)
#   --check   generate into a temp tree and fail on any diff with the repo; writes nothing.
# The PROJECT file comes from "operator-sdk init --plugins helm" (the one scaffold output we
# keep verbatim). Everything else is written here, so a rerun on an unchanged repo changes nothing.
set -euo pipefail

OPERATOR_SDK_VERSION="v1.42.3"
BASE_IMAGE="quay.io/operator-framework/helm-operator:v1.42.3@sha256:80e0787ff36e85129d7983dc219736ba8a61e69857fbe46ec7389fddcbbf92f1"
ALL=(auth workspace messaging realtime-gateway notification video search redis postgres)

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OPERATORS_DIR="${ROOT}/operators/helm"

log() { printf '==> %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# kind_of <name>: prints "<Kind> <plural>".
kind_of() {
  case "$1" in
    auth) echo "AuthService authservices" ;;
    workspace) echo "WorkspaceService workspaceservices" ;;
    messaging) echo "MessagingService messagingservices" ;;
    realtime-gateway) echo "RealtimeGateway realtimegateways" ;;
    notification) echo "NotificationService notificationservices" ;;
    video) echo "VideoService videoservices" ;;
    search) echo "SearchService searchservices" ;;
    redis) echo "RedisInstance redisinstances" ;;
    postgres) echo "PostgresInstance postgresinstances" ;;
    *) die "unknown operator '$1'" ;;
  esac
}

# The seven service charts take their image tag from the operator's environment (brief 1.4).
# redis and postgres pin upstream images by digest and have no override.
is_service() {
  case "$1" in redis | postgres) return 1 ;; *) return 0 ;; esac
}

# The sample CR is a free-plan CR named after its blueprint; the video CR is named video-calls.
sample_spec() {
  case "$1" in
    redis) printf '  tenantName: t1\n  replicas: 1\n  auth:\n    existingSecret: redis-auth\n' ;;
    postgres) printf '  tenantName: t1\n  instances: 1\n' ;;
    *) printf '  tenantName: t1\n  replicaCount: 1\n' ;;
  esac
}

sample_name() { [[ "$1" == video ]] && echo video-calls || echo "$1"; }

header_yaml='# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0'

# write_project <name> <dest>: PROJECT from operator-sdk init, run in a scratch directory.
write_project() {
  local name="$1" dest="$2" kind plural tmp
  read -r kind plural <<<"$(kind_of "${name}")"
  [[ -d "${ROOT}/charts/${name}" ]] || die "charts/${name} does not exist"
  tmp="$(mktemp -d)"
  (cd "${tmp}" && operator-sdk init --plugins helm --domain quantaspace.com --group nexus --version v1alpha1 \
    --kind "${kind}" --project-name "nexus-${name}-operator" --helm-chart "${ROOT}/charts/${name}" >/dev/null 2>&1) ||
    die "operator-sdk init failed for ${name}"
  cp "${tmp}/PROJECT" "${dest}/PROJECT"
  rm -rf "${tmp}"
}

write_dockerfile() {
  local name="$1" dest="$2"
  cat >"${dest}/Dockerfile" <<EOF
# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0
# Build from the repository root: docker build -f operators/helm/${name}/Dockerfile .
# The chart is copied from charts/${name} at build time, so there is no second copy in the tree.
FROM ${BASE_IMAGE}
ENV HOME=/opt/helm
COPY operators/helm/${name}/watches.yaml \${HOME}/watches.yaml
COPY charts/${name} \${HOME}/helm-charts/${name}
WORKDIR \${HOME}
EOF
}

write_watches() {
  local name="$1" dest="$2" kind plural
  read -r kind plural <<<"$(kind_of "${name}")"
  {
    echo "${header_yaml}"
    echo "- group: nexus.quantaspace.com"
    echo "  version: v1alpha1"
    echo "  kind: ${kind}"
    echo "  chart: helm-charts/${name}"
    echo "  watchDependentResources: true"
    if is_service "${name}"; then
      echo "  overrideValues:"
      echo "    image.tag: \$SERVICE_IMAGE_TAG"
    fi
  } >"${dest}/watches.yaml"
}

write_config() {
  local name="$1" dest="$2" kind plural c="$2/config" op="nexus-$1-operator" env=""
  read -r kind plural <<<"$(kind_of "${name}")"
  mkdir -p "${c}"/{crd,rbac,manager,default,samples}

  cat >"${c}/crd/kustomization.yaml" <<EOF
${header_yaml}
resources:
  - bases/nexus.quantaspace.com_${plural}.yaml
EOF

  cat >"${c}/default/kustomization.yaml" <<EOF
${header_yaml}
namespace: nexus-system
namePrefix: nexus-${name}-
resources:
  - ../crd
  - ../rbac
  - ../manager
EOF

  cat >"${c}/rbac/kustomization.yaml" <<EOF
${header_yaml}
resources:
  - service_account.yaml
  - role.yaml
  - role_binding.yaml
  - leader_election_role.yaml
  - leader_election_role_binding.yaml
EOF

  cat >"${c}/rbac/service_account.yaml" <<EOF
${header_yaml}
apiVersion: v1
kind: ServiceAccount
metadata:
  name: operator
  namespace: system
  labels:
    app.kubernetes.io/name: ${op}
EOF

  cat >"${c}/rbac/role_binding.yaml" <<EOF
${header_yaml}
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: manager-rolebinding
  labels:
    app.kubernetes.io/name: ${op}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: manager-role
subjects:
  - kind: ServiceAccount
    name: operator
    namespace: system
EOF

  cat >"${c}/rbac/leader_election_role.yaml" <<EOF
${header_yaml}
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: leader-election-role
  namespace: system
  labels:
    app.kubernetes.io/name: ${op}
rules:
  - apiGroups: [""]
    resources: ["configmaps"]
    verbs: ["create", "delete", "get", "list", "patch", "update", "watch"]
  - apiGroups: ["coordination.k8s.io"]
    resources: ["leases"]
    verbs: ["create", "delete", "get", "list", "patch", "update", "watch"]
  - apiGroups: [""]
    resources: ["events"]
    verbs: ["create", "patch"]
EOF

  cat >"${c}/rbac/leader_election_role_binding.yaml" <<EOF
${header_yaml}
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: leader-election-rolebinding
  namespace: system
  labels:
    app.kubernetes.io/name: ${op}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: leader-election-role
subjects:
  - kind: ServiceAccount
    name: operator
    namespace: system
EOF

  cat >"${c}/manager/kustomization.yaml" <<EOF
${header_yaml}
resources:
  - manager.yaml
EOF

  if is_service "${name}"; then
    env='          env:
            # hack/install-operators.sh sets the content tag of the service image (brief 1.4).
            - name: SERVICE_IMAGE_TAG
              value: ""
'
  fi
  cat >"${c}/manager/manager.yaml" <<EOF
${header_yaml}
apiVersion: apps/v1
kind: Deployment
metadata:
  name: operator
  namespace: system
  labels:
    app.kubernetes.io/name: ${op}
spec:
  replicas: 1
  selector:
    matchLabels:
      app.kubernetes.io/name: ${op}
  template:
    metadata:
      labels:
        app.kubernetes.io/name: ${op}
      annotations:
        kubectl.kubernetes.io/default-container: manager
    spec:
      serviceAccountName: operator
      terminationGracePeriodSeconds: 10
      securityContext:
        runAsNonRoot: true
        runAsUser: 1001
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: manager
          image: controller:latest
          args:
            - --leader-elect
            - --leader-election-id=${op}
            - --suppress-override-values
            - --health-probe-bind-address=:8081
            - --metrics-bind-address=:8080
${env}          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities:
              drop: ["ALL"]
          livenessProbe:
            httpGet: {path: /healthz, port: 8081}
            initialDelaySeconds: 15
            periodSeconds: 20
          readinessProbe:
            httpGet: {path: /readyz, port: 8081}
            initialDelaySeconds: 5
            periodSeconds: 10
          resources:
            requests: {cpu: 10m, memory: 64Mi}
            limits: {cpu: 500m, memory: 256Mi}
          volumeMounts:
            - {name: tmp, mountPath: /tmp}
      volumes:
        - name: tmp
          emptyDir: {}
EOF

  cat >"${c}/samples/nexus_v1alpha1_$(tr '[:upper:]' '[:lower:]' <<<"${kind}").yaml" <<EOF
${header_yaml}
# A free-plan ${kind}. Apply it in the namespace tenant-t1.
apiVersion: nexus.quantaspace.com/v1alpha1
kind: ${kind}
metadata:
  name: $(sample_name "${name}")
spec:
$(sample_spec "${name}")
EOF
}

# generate <name> <root>: writes the owned files of one operator under <root>/<name>.
generate() {
  local name="$1" dest="$2/$1"
  mkdir -p "${dest}"
  write_project "${name}" "${dest}"
  write_dockerfile "${name}" "${dest}"
  write_watches "${name}" "${dest}"
  write_config "${name}" "${dest}"
}

write_namespace() {
  cat >"$1/namespace.yaml" <<EOF
${header_yaml}
# One namespace for every Nexus operator, so deleting one operator never deletes the others' home.
apiVersion: v1
kind: Namespace
metadata:
  name: nexus-system
  labels:
    pod-security.kubernetes.io/enforce: restricted
    pod-security.kubernetes.io/enforce-version: latest
EOF
}

main() {
  local check=0 names=() name tmp rc=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --check) check=1 ;;
      -*) die "unknown flag $1" ;;
      *) names+=("$1") ;;
    esac
    shift
  done
  [[ ${#names[@]} -gt 0 ]] || names=("${ALL[@]}")
  command -v operator-sdk >/dev/null || die "operator-sdk is not on PATH"
  [[ "$(operator-sdk version)" == *"\"${OPERATOR_SDK_VERSION}\""* ]] || die "operator-sdk ${OPERATOR_SDK_VERSION} is required"

  if [[ "${check}" == 1 ]]; then
    tmp="$(mktemp -d)"
    trap "rm -rf ${tmp}" EXIT
    write_namespace "${tmp}"
    for name in "${names[@]}"; do
      generate "${name}" "${tmp}"
      # The generators own these two files; copy them across so the diff ignores them.
      if [[ -d "${OPERATORS_DIR}/${name}/config/crd/bases" ]]; then
        cp -r "${OPERATORS_DIR}/${name}/config/crd/bases" "${tmp}/${name}/config/crd/"
      fi
      if [[ -f "${OPERATORS_DIR}/${name}/config/rbac/role.yaml" ]]; then
        cp "${OPERATORS_DIR}/${name}/config/rbac/role.yaml" "${tmp}/${name}/config/rbac/role.yaml"
      fi
      diff -r "${OPERATORS_DIR}/${name}" "${tmp}/${name}" || rc=1
    done
    diff "${OPERATORS_DIR}/namespace.yaml" "${tmp}/namespace.yaml" || rc=1
    [[ "${rc}" == 0 ]] && log "operators match the scaffold recipe"
    return "${rc}"
  fi

  write_namespace "${OPERATORS_DIR}"
  for name in "${names[@]}"; do
    log "scaffolding ${name}"
    generate "${name}" "${OPERATORS_DIR}"
  done
}

main "$@"
