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

# The Postgres store contract suites against a real Postgres (brief section 6.2): auth's UserStore,
# messaging's MessageStore and workspace's WorkspaceStore. Each runs the same suite as its memory
# store, plus the postgres package's own tests, with a missing database counted as a failure. The
# workspace suite drops and recreates its tables, which is why it only ever sees this throwaway
# database.
#
# The database is a throwaway pod in the kind cluster, from the CloudNativePG PostgreSQL image the
# platform already runs, pinned by digest, so the run downloads nothing. The pod, its namespace and
# the port-forward are removed on exit. The password is random per run and never printed.
# Usage: hack/store-contract-test.sh   (env: KUBE_CONTEXT, default kind-tlm; PG_IMAGE)
set -euo pipefail

KUBE_CONTEXT=${KUBE_CONTEXT:-kind-tlm}
PG_IMAGE=${PG_IMAGE:-ghcr.io/cloudnative-pg/postgresql:19.0-minimal-trixie@sha256:e0e62f175db53e4aa6b019b83c3999bb3db6ff04feb9325b7e311b59873c0c23}
NS=nexus-store-test
ROOT=$(cd "$(dirname "$0")/.." && pwd)
TMP=$(mktemp -d)
chmod 700 "$TMP"
PF=""
k() { kubectl --context "$KUBE_CONTEXT" "$@"; }
cleanup() {
  [[ -z "$PF" ]] || kill "$PF" 2>/dev/null || true
  [[ -z "$PF" ]] || wait "$PF" 2>/dev/null || true
  k delete namespace "$NS" --ignore-not-found --timeout=120s >/dev/null 2>&1 || true
  rm -rf "$TMP"
}
trap cleanup EXIT

PASSWORD=$(openssl rand -hex 24)
# A namespace left by an interrupted run would keep its old pod and password.
k delete namespace "$NS" --ignore-not-found --timeout=120s >/dev/null
k create namespace "$NS" --dry-run=client -o yaml | k apply -f - >/dev/null
k label namespace "$NS" pod-security.kubernetes.io/enforce=restricted --overwrite >/dev/null
k -n "$NS" create secret generic pg --from-literal=password="$PASSWORD" --dry-run=client -o yaml | k apply -f - >/dev/null
k -n "$NS" apply -f - >/dev/null <<YAML
apiVersion: v1
kind: Pod
metadata:
  name: postgres
  labels: {app.kubernetes.io/name: store-test-postgres}
spec:
  automountServiceAccountToken: false
  securityContext: {runAsNonRoot: true, runAsUser: 26, runAsGroup: 26, fsGroup: 26, seccompProfile: {type: RuntimeDefault}}
  containers:
    - name: postgres
      image: $PG_IMAGE
      imagePullPolicy: IfNotPresent
      command: [bash, -c]
      args:
        - |
          set -e
          initdb -D /tmp/pg -U nexus --auth=scram-sha-256 --pwfile=/etc/pg/password >/dev/null
          exec postgres -D /tmp/pg -c listen_addresses='*' -c unix_socket_directories=/tmp -c fsync=off
      env: [{name: PATH, value: "/usr/lib/postgresql/19/bin:/usr/local/bin:/usr/bin:/bin"}]
      ports: [{containerPort: 5432}]
      readinessProbe: {exec: {command: [pg_isready, -h, /tmp, -U, nexus]}, periodSeconds: 1}
      resources: {requests: {cpu: 50m, memory: 128Mi}, limits: {cpu: "1", memory: 512Mi}}
      securityContext: {allowPrivilegeEscalation: false, capabilities: {drop: [ALL]}}
      volumeMounts: [{name: pg, mountPath: /etc/pg, readOnly: true}, {name: tmp, mountPath: /tmp}]
  volumes:
    - {name: pg, secret: {secretName: pg}}
    - {name: tmp, emptyDir: {}}
YAML
k -n "$NS" wait --for=condition=Ready pod/postgres --timeout=120s >/dev/null
echo "postgres ready: $(k -n "$NS" exec postgres -- postgres --version)"

PORT=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')
# kubectl itself, not the k function: a backgrounded function is a subshell, and killing it leaves kubectl running.
kubectl --context "$KUBE_CONTEXT" -n "$NS" port-forward pod/postgres "$PORT:5432" >"$TMP/pf.log" 2>&1 &
PF=$!
for _ in $(seq 40); do (exec 3<>"/dev/tcp/127.0.0.1/$PORT") 2>/dev/null && break; sleep 0.25; done

cd "$ROOT/services/auth"
AUTH_TEST_PG_REQUIRED=1 AUTH_TEST_PG_HOST=127.0.0.1 AUTH_TEST_PG_PORT=$PORT AUTH_TEST_PG_DATABASE=postgres \
  AUTH_TEST_PG_USER=nexus AUTH_TEST_PG_PASSWORD="$PASSWORD" \
  go test -race -count=1 -v ./internal/store/...

cd "$ROOT/services/messaging"
MESSAGING_TEST_PG_REQUIRED=1 MESSAGING_TEST_PG_HOST=127.0.0.1 MESSAGING_TEST_PG_PORT=$PORT MESSAGING_TEST_PG_DATABASE=postgres \
  MESSAGING_TEST_PG_USER=nexus MESSAGING_TEST_PG_PASSWORD="$PASSWORD" \
  go test -race -count=1 -v ./internal/store/...

cd "$ROOT/services/workspace"
WORKSPACE_TEST_PG_REQUIRED=1 WORKSPACE_TEST_PG_HOST=127.0.0.1 WORKSPACE_TEST_PG_PORT=$PORT WORKSPACE_TEST_PG_DATABASE=postgres \
  WORKSPACE_TEST_PG_USER=nexus WORKSPACE_TEST_PG_PASSWORD="$PASSWORD" \
  uv run pytest -v tests/test_store.py
