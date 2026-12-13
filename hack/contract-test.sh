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

# Black-box contract test: every image honours the stub contract (design brief section 1).
# Usage: hack/contract-test.sh [name ...]   (names are chart names; default all six)
# Needs docker, openssl and curl. Certificates are throwaway and live in a temp dir.
set -euo pipefail

ALL=(auth workspace messaging realtime-gateway notification video)
NAMES=("$@"); [[ ${#NAMES[@]} -gt 0 ]] || NAMES=("${ALL[@]}")
TMP=$(mktemp -d)
CID=""
cleanup() { [[ -z "$CID" ]] || docker rm -f "$CID" >/dev/null 2>&1 || true; rm -rf "$TMP"; }
trap cleanup EXIT

fail=0
ok()  { echo "ok   $1 $2"; }
bad() { echo "FAIL $1 $2" >&2; fail=1; }
check() { # name, description, command...
  local n=$1 d=$2; shift 2
  if "$@" >/dev/null 2>&1; then ok "$n" "$d"; else bad "$n" "$d"; fi
}

cd "$TMP"
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -subj /CN=contract-ca -days 1 2>/dev/null
openssl req -x509 -newkey rsa:2048 -nodes -keyout rogue.key -out rogue.crt -subj /CN=rogue -days 1 2>/dev/null
openssl req -newkey rsa:2048 -nodes -keyout client.key -out client.csr -subj /CN=probe 2>/dev/null
printf 'subjectAltName=DNS:probe\nextendedKeyUsage=clientAuth\n' > client.ext
openssl x509 -req -in client.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out client.crt -days 1 -extfile client.ext 2>/dev/null

blueprint() { [[ $1 == video ]] && echo video-calls || echo "$1"; }
doc_route() {
  case $1 in
    auth) echo "POST /login" ;; workspace) echo "GET /channels" ;; messaging) echo "POST /messages" ;;
    realtime-gateway) echo "POST /publish" ;; notification) echo "POST /notify" ;; video) echo "POST /rooms" ;;
  esac
}

for name in "${NAMES[@]}"; do
  bp=$(blueprint "$name")
  rm -rf "$TMP/tls"; mkdir "$TMP/tls"
  openssl req -newkey rsa:2048 -nodes -keyout tls/tls.key -out srv.csr -subj "/CN=$bp" 2>/dev/null
  printf 'subjectAltName=DNS:%s\nextendedKeyUsage=serverAuth\n' "$bp" > srv.ext
  openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out tls/tls.crt -days 1 -extfile srv.ext 2>/dev/null
  cp ca.crt tls/ca.crt; chmod -R a+rX tls
  mkdir -p "$TMP/config"; echo '{"crossTenantCommunication": true}' > "$TMP/config/features.json"; chmod -R a+rX "$TMP/config"

  CID=$(docker run -d --read-only --tmpfs /tmp --user 65532:65532 --cap-drop ALL --network host \
    -e TENANT_NAME=contract -e PORT=18443 -e ADMIN_PORT=19090 \
    -e OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:1 -v "$TMP/tls:/etc/nexus/tls:ro" -v "$TMP/config:/etc/nexus/config:ro" "nexus-$name:dev")
  for _ in $(seq 40); do curl -sf http://127.0.0.1:19090/readyz >/dev/null 2>&1 && break; sleep 0.25; done

  case $name in workspace|messaging)
    check "$name" "startup log shows crossTenantCommunication true" bash -c "docker logs $CID 2>&1 | grep -Eq 'cross_tenant_communication\"?: ?true'" ;;
  esac

  mtls=(curl -sf --cacert ca.crt --cert client.crt --key client.key --resolve "$bp:18443:127.0.0.1")
  check "$name" "admin /healthz 200" curl -sf http://127.0.0.1:19090/healthz
  check "$name" "admin /readyz 200" curl -sf http://127.0.0.1:19090/readyz
  check "$name" "mTLS /healthz 200 with client cert" "${mtls[@]}" "https://$bp:18443/healthz"
  check "$name" "handshake refused without client cert" bash -c "! curl -sf --cacert ca.crt --resolve $bp:18443:127.0.0.1 https://$bp:18443/healthz"
  check "$name" "handshake refused for client cert from another CA" bash -c "! curl -sf --cacert ca.crt --cert rogue.crt --key rogue.key --resolve $bp:18443:127.0.0.1 https://$bp:18443/healthz"
  check "$name" "plain HTTP on 8443 gets no success" bash -c "! curl -sf http://127.0.0.1:18443/healthz"
  check "$name" "TLS 1.2 refused" bash -c "! curl -sf --tls-max 1.2 --cacert ca.crt --cert client.crt --key client.key --resolve $bp:18443:127.0.0.1 https://$bp:18443/healthz"

  read -r method path <<<"$(doc_route "$name")"
  code=$(curl -s -o /dev/null -w '%{http_code}' -X "$method" --cacert ca.crt --cert client.crt --key client.key --resolve "$bp:18443:127.0.0.1" "https://$bp:18443$path" 2>/dev/null || true)
  [[ $code == 501 ]] && ok "$name" "$method $path 501" || bad "$name" "$method $path got '$code', want 501"

  # A known path with the wrong method is a 405 labelled with its template. An unknown path is a 404 labelled unmatched.
  code=$(curl -s -o /dev/null -w '%{http_code}' -X DELETE --cacert ca.crt --cert client.crt --key client.key --resolve "$bp:18443:127.0.0.1" "https://$bp:18443$path" 2>/dev/null || true)
  [[ $code == 405 ]] && ok "$name" "DELETE $path 405" || bad "$name" "DELETE $path got '$code', want 405"
  code=$(curl -s -o /dev/null -w '%{http_code}' --cacert ca.crt --cert client.crt --key client.key --resolve "$bp:18443:127.0.0.1" "https://$bp:18443/no-such-path" 2>/dev/null || true)
  [[ $code == 404 ]] && ok "$name" "unknown path 404" || bad "$name" "unknown path got '$code', want 404"

  metrics=$(curl -sf http://127.0.0.1:19090/metrics || true)
  series() { grep '^http_requests_total{' <<<"$metrics" | grep "code=\"$1\"" | grep -q "route=\"$2\""; }
  series 405 "$path" && ok "$name" "405 counted with route=$path" || bad "$name" "405 not counted with route=$path"
  series 404 unmatched && ok "$name" "404 counted with route=unmatched" || bad "$name" "404 not counted with route=unmatched"
  untagged=$(grep -v '^#' <<<"$metrics" | grep -vc 'tenant="contract"' || true)
  [[ -n $metrics && $untagged == 0 ]] && ok "$name" "every /metrics series has tenant=contract" || bad "$name" "series without tenant: $untagged"
  grep -q "http_requests_total{.*code=\"501\".*} 1" <<<"$metrics" && ok "$name" "501 counted" || bad "$name" "501 not counted"

  start=$SECONDS
  docker stop -t 20 "$CID" >/dev/null
  rc=$(docker inspect -f '{{.State.ExitCode}}' "$CID")
  if [[ $rc == 0 && $((SECONDS - start)) -le 20 ]]; then ok "$name" "docker stop exit 0 in $((SECONDS - start))s"; else bad "$name" "docker stop exit $rc after $((SECONDS - start))s"; fi
  docker rm -f "$CID" >/dev/null; CID=""
done

exit "$fail"
