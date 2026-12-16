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

# Black-box contract test: every image honours the service contract (design brief section 1, Addendum A).
# Usage: hack/contract-test.sh [name ...]   (names are chart names; default all seven)
# Needs docker, openssl and curl. Certificates and the JWT key are throwaway and live in a temp dir.
# Every service runs with STORE_BACKEND=memory and one JWT_SECRET. Each answer on 8443 must carry
# X-Nexus-Service. Each service's protected route answers 401 without a token and its success code
# with a token we mint here with openssl, as auth signs it (HS256, Addendum A.1).
set -euo pipefail

ALL=(auth workspace messaging realtime-gateway notification video search)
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
# The tenant operator's identity (brief section 3.1): the only client allowed on the internal onboarding endpoints.
# The look-alikes carry the right value where it must not count: the old bare name as a DNS SAN, the
# right name as a URI or email SAN (with the right CN), and the right DNS SAN without the clientAuth EKU.
OPERATOR=tlm-tenant-operator.tlm-system.svc
issue_client() { # file, extensions
  openssl req -newkey rsa:2048 -nodes -keyout "$1.key" -out "$1.csr" -subj "/CN=$OPERATOR" 2>/dev/null
  printf '%b' "$2" > "$1.ext"
  openssl x509 -req -in "$1.csr" -CA ca.crt -CAkey ca.key -CAcreateserial -out "$1.crt" -days 1 -extfile "$1.ext" 2>/dev/null
}
issue_client operator "subjectAltName=DNS:$OPERATOR\nextendedKeyUsage=clientAuth\n"
issue_client bare "subjectAltName=DNS:tlm-tenant-operator\nextendedKeyUsage=clientAuth\n"
issue_client uri "subjectAltName=URI:$OPERATOR\nextendedKeyUsage=clientAuth\n"
issue_client email "subjectAltName=email:$OPERATOR\nextendedKeyUsage=clientAuth\n"
issue_client noeku "subjectAltName=DNS:$OPERATOR\n"
LOOKALIKES=(bare uri email noeku)

JWT_KEY=$(openssl rand -hex 32)
b64url() { openssl base64 -A | tr '+/' '-_' | tr -d '='; }
# An HS256 token for tenant "contract" (or $1), signed with $JWT_KEY (or $2). Never printed.
mint() {
  local tenant=${1:-contract} key=${2:-$JWT_KEY} now head body sig
  now=$(date +%s)
  head=$(printf '{"alg":"HS256","typ":"JWT"}' | b64url)
  body=$(printf '{"iss":"nexus-auth","aud":"nexus","sub":"6f1c2b0e-8a4d-4c3e-9b7a-2d5e1f0a9c41","tenant":"%s","role":"workspace-admin","iat":%d,"exp":%d}' \
    "$tenant" "$now" $((now + 600)) | b64url)
  sig=$(printf '%s.%s' "$head" "$body" | openssl dgst -sha256 -mac HMAC -macopt "key:$key" -binary | b64url)
  printf '%s.%s.%s' "$head" "$body" "$sig"
}
TOKEN=$(mint)

blueprint() { [[ $1 == video ]] && echo video-calls || echo "$1"; }
# A route that exists, for the 405 check (DELETE on it) and its metrics label.
known_route() {
  case $1 in
    auth) echo "/login" ;; workspace) echo "/channels" ;; messaging) echo "/messages" ;;
    realtime-gateway) echo "/publish" ;; notification) echo "/welcome" ;; video) echo "/rooms" ;;
    search) echo "/search" ;;
  esac
}
# The protected route: method, path, the code it answers with a valid token, and a JSON body.
# realtime-gateway answers 101 to an authenticated upgrade. search has no store and messaging isn't
# running here, so its authenticated answer is the 400 for a missing q (the token check comes first).
# notification has no JWT route: POST /notify is removed (owner default QA3), so it answers 404.
protected_route() {
  case $1 in
    auth) echo "GET /validate 200" ;;
    workspace) echo "GET /channels 200" ;;
    messaging) echo "GET /channels/4c1b9f5e-1f53-4c34-a4b8-50ab2a0f6b8e/messages 200" ;;
    realtime-gateway) echo "GET /ws 101" ;;
    video) echo "POST /rooms 201" ;;
    search) echo "GET /search 400" ;;
  esac
}
body_for() { [[ $1 == video ]] && echo '{"name":"contract"}' || echo '{}'; }

for name in "${NAMES[@]}"; do
  bp=$(blueprint "$name")
  rm -rf "$TMP/tls"; mkdir "$TMP/tls"
  openssl req -newkey rsa:2048 -nodes -keyout tls/tls.key -out srv.csr -subj "/CN=$bp" 2>/dev/null
  printf 'subjectAltName=DNS:%s\nextendedKeyUsage=serverAuth\n' "$bp" > srv.ext
  openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out tls/tls.crt -days 1 -extfile srv.ext 2>/dev/null
  cp ca.crt tls/ca.crt; chmod -R a+rX tls

  # Every service gets the JWT key and the memory store. Peers point at a closed port: no call in
  # this test reaches them. notification gets a closed SMTP port.
  extra=(-e "JWT_SECRET=$JWT_KEY" -e STORE_BACKEND=memory)
  case $name in
    auth) extra+=(-e INTERNAL_CLIENTS=$OPERATOR) ;;
    messaging) extra+=(-e WORKSPACE_URL=https://127.0.0.1:1 -e REALTIME_URL=https://127.0.0.1:1 -e INTERNAL_CLIENTS=search) ;;
    realtime-gateway) extra+=(-e INTERNAL_CLIENTS=messaging) ;;
    notification) extra+=(-e INTERNAL_CLIENTS=$OPERATOR -e SMTP_HOST=127.0.0.1 -e SMTP_PORT=1) ;;
    search) extra+=(-e MESSAGING_URL=https://127.0.0.1:1) ;;
  esac
  CID=$(docker run -d --read-only --tmpfs /tmp --user 65532:65532 --cap-drop ALL --network host \
    -e TENANT_NAME=contract -e PORT=18443 -e ADMIN_PORT=19090 "${extra[@]}" \
    -e OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:1 -v "$TMP/tls:/etc/nexus/tls:ro" "nexus-$name:dev")
  for _ in $(seq 40); do curl -sf http://127.0.0.1:19090/readyz >/dev/null 2>&1 && break; sleep 0.25; done

  # Decision 36: no service reads a features file, so the container starts without /etc/nexus/config.
  check "$name" "startup log names no features file" bash -c "! docker logs $CID 2>&1 | grep -qi features"

  mtls=(curl -sf --cacert ca.crt --cert client.crt --key client.key --resolve "$bp:18443:127.0.0.1")
  check "$name" "admin /healthz 200" curl -sf http://127.0.0.1:19090/healthz
  check "$name" "admin /readyz 200" curl -sf http://127.0.0.1:19090/readyz
  check "$name" "mTLS /healthz 200 with client cert" "${mtls[@]}" "https://$bp:18443/healthz"
  check "$name" "handshake refused without client cert" bash -c "! curl -sf --cacert ca.crt --resolve $bp:18443:127.0.0.1 https://$bp:18443/healthz"
  check "$name" "handshake refused for client cert from another CA" bash -c "! curl -sf --cacert ca.crt --cert rogue.crt --key rogue.key --resolve $bp:18443:127.0.0.1 https://$bp:18443/healthz"
  check "$name" "plain HTTP on 8443 gets no success" bash -c "! curl -sf http://127.0.0.1:18443/healthz"
  check "$name" "TLS 1.2 refused" bash -c "! curl -sf --tls-max 1.2 --cacert ca.crt --cert client.crt --key client.key --resolve $bp:18443:127.0.0.1 https://$bp:18443/healthz"

  # Every answer on 8443 names the service (Addendum A.1): the status line and the header, case-insensitive.
  answer() { curl -s -D - -o /dev/null --max-time 3 --http1.1 --cacert ca.crt --cert client.crt --key client.key \
    --resolve "$bp:18443:127.0.0.1" "$@" 2>/dev/null | tr -d '\r' || true; }
  expect_answer() { # description, want code, curl args...
    local d=$1 want=$2 hdrs got; shift 2
    hdrs=$(answer "$@")
    got=$(sed -n '1s/^HTTP\/[0-9.]* \([0-9]*\).*/\1/p' <<<"$hdrs")
    [[ $got == "$want" ]] && ok "$name" "$d $want" || bad "$name" "$d got '$got', want $want"
    grep -qix "x-nexus-service: $bp" <<<"$hdrs" && ok "$name" "$d names $bp" || bad "$name" "$d lacks X-Nexus-Service: $bp"
    if [[ $want == 401 ]]; then
      grep -qix "www-authenticate: Bearer" <<<"$hdrs" && ok "$name" "$d sends WWW-Authenticate" || bad "$name" "$d lacks WWW-Authenticate: Bearer"
    fi
  }
  path=$(known_route "$name")
  expect_answer "mTLS /healthz" 200 "https://$bp:18443/healthz"
  # A known path with the wrong method is a 405 labelled with its template. An unknown path is a 404 labelled unmatched.
  expect_answer "DELETE $path" 405 -X DELETE "https://$bp:18443$path"
  expect_answer "unknown path" 404 "https://$bp:18443/no-such-path"

  if [[ $name == notification ]]; then
    expect_answer "POST /notify (removed)" 404 -X POST "https://$bp:18443/notify"
  else
    read -r pmethod ppath pwant <<<"$(protected_route "$name")"
    pbody=(-H 'Content-Type: application/json' -d "$(body_for "$name")")
    [[ $pmethod == GET ]] && pbody=(-G)
    upgrade=()
    [[ $name == realtime-gateway ]] && upgrade=(-H 'Connection: Upgrade' -H 'Upgrade: websocket' \
      -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==')
    url="https://$bp:18443$ppath"
    expect_answer "$pmethod $ppath without a token" 401 -X "$pmethod" "${pbody[@]}" "${upgrade[@]}" "$url"
    expect_answer "$pmethod $ppath with another tenant's token" 401 -X "$pmethod" "${pbody[@]}" "${upgrade[@]}" \
      -H "Authorization: Bearer $(mint other)" "$url"
    expect_answer "$pmethod $ppath with a token from another key" 401 -X "$pmethod" "${pbody[@]}" "${upgrade[@]}" \
      -H "Authorization: Bearer $(mint contract "$(openssl rand -hex 32)")" "$url"
    expect_answer "$pmethod $ppath with a token" "$pwant" -X "$pmethod" "${pbody[@]}" "${upgrade[@]}" \
      -H "Authorization: Bearer $TOKEN" "$url"
  fi

  op=(--cacert ca.crt --cert operator.crt --key operator.key --resolve "$bp:18443:127.0.0.1")
  probe=(--cacert ca.crt --cert client.crt --key client.key --resolve "$bp:18443:127.0.0.1")
  as_client() { echo --cacert ca.crt --cert "$1.crt" --key "$1.key" --resolve "$bp:18443:127.0.0.1"; }
  status_of() { curl -s -o /dev/null -w '%{http_code}' "$@" 2>/dev/null || true; }
  expect_code() { # name, description, want, curl args...
    local n=$1 d=$2 want=$3 got; shift 3
    got=$(status_of "$@")
    [[ $got == "$want" ]] && ok "$n" "$d $want" || bad "$n" "$d got '$got', want $want"
  }
  if [[ $name == auth ]]; then
    hdrs=$(curl -s -D - -o /dev/null "${probe[@]}" "https://$bp:18443/setup?token=contract-probe" 2>/dev/null | tr -d '\r' || true)
    grep -qE '^HTTP/[0-9.]+ 200' <<<"$hdrs" && ok "$name" "GET /setup 200" || bad "$name" "GET /setup is not 200"
    for h in "Cache-Control: no-store" "Referrer-Policy: no-referrer" "X-Content-Type-Options: nosniff" \
      "Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"; do
      grep -qiF "$h" <<<"$hdrs" && ok "$name" "GET /setup sends $h" || bad "$name" "GET /setup lacks $h"
    done
    body='{"firstName":"Jane","lastName":"Doe","email":"admin@example.com","role":"workspace-admin","reissueSetupToken":false}'
    users=(-X POST -H 'Content-Type: application/json' -H 'Idempotency-Key: tlm-admin-contract' -d "$body")
    expect_code "$name" "POST /users from the probe client" 403 "${users[@]}" "${probe[@]}" "https://$bp:18443/users"
    for c in "${LOOKALIKES[@]}"; do
      # shellcheck disable=SC2046 # as_client prints separate curl arguments without spaces in them
      expect_code "$name" "POST /users from the $c look-alike" 403 "${users[@]}" $(as_client "$c") "https://$bp:18443/users"
    done
    expect_code "$name" "POST /users from the operator" 201 "${users[@]}" "${op[@]}" "https://$bp:18443/users"
    expect_code "$name" "POST /users replay" 200 "${users[@]}" "${op[@]}" "https://$bp:18443/users"
    expect_code "$name" "GET /users/status" 200 "${op[@]}" "https://$bp:18443/users/status?key=tlm-admin-contract"
    expect_code "$name" "GET /users/status from the probe client" 403 "${probe[@]}" "https://$bp:18443/users/status?key=tlm-admin-contract"
    expect_code "$name" "POST /setup with a made-up token" 400 -X POST -H 'Content-Type: application/json' \
      -d '{"token":"made-up","password":"contract-password-1"}' "${probe[@]}" "https://$bp:18443/setup"
  fi
  if [[ $name == notification ]]; then
    body='{"email":"admin@example.com","firstName":"Jane","lastName":"Doe","tenantURL":"https://contract.example.com","setupURL":"https://contract.example.com/setup?token=x","expiresAt":"2026-12-31T00:00:00Z"}'
    welcome=(-X POST -H 'Content-Type: application/json' -H 'Idempotency-Key: tlm-invite-contract' -d "$body")
    expect_code "$name" "POST /welcome from the probe client" 403 "${welcome[@]}" "${probe[@]}" "https://$bp:18443/welcome"
    for c in "${LOOKALIKES[@]}"; do
      # shellcheck disable=SC2046 # as_client prints separate curl arguments without spaces in them
      expect_code "$name" "POST /welcome from the $c look-alike" 403 "${welcome[@]}" $(as_client "$c") "https://$bp:18443/welcome"
    done
    body_of() { curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -H 'Idempotency-Key: tlm-invite-contract-2' -d "$1" "${op[@]}" "https://$bp:18443/welcome" 2>/dev/null || true; }
    got=$(body_of "${body/admin@example.com/a,b@example.com}")
    [[ $got == 400 ]] && ok "$name" "POST /welcome to a,b@example.com 400" || bad "$name" "POST /welcome to a,b@example.com got '$got', want 400"
    expect_code "$name" "POST /welcome with no SMTP server" 502 "${welcome[@]}" "${op[@]}" "https://$bp:18443/welcome"
    # H1: with the redis backend and no Redis, nothing is sent and the answer is a retryable 503.
    redis_pw=$(openssl rand -hex 16)
    RCID=$(docker run -d --read-only --tmpfs /tmp --user 65532:65532 --cap-drop ALL --network host \
      -e TENANT_NAME=contract -e PORT=28443 -e ADMIN_PORT=29090 -e INTERNAL_CLIENTS=$OPERATOR \
      -e SMTP_HOST=127.0.0.1 -e SMTP_PORT=1 -e STORE_BACKEND=redis -e REDIS_HOST=127.0.0.1 -e REDIS_PORT=1 \
      -e "REDIS_PASSWORD=$redis_pw" -e OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:1 \
      -v "$TMP/tls:/etc/nexus/tls:ro" "nexus-$name:dev")
    for _ in $(seq 40); do curl -sf http://127.0.0.1:29090/readyz >/dev/null 2>&1 && break; sleep 0.25; done
    got=$(curl -s -w ' %{http_code}' "${welcome[@]}" --cacert ca.crt --cert operator.crt --key operator.key \
      --resolve "$bp:28443:127.0.0.1" "https://$bp:28443/welcome" 2>/dev/null || true)
    [[ $got == '{"error":"store_unavailable"} 503' ]] && ok "$name" "POST /welcome with Redis down 503 store_unavailable" \
      || bad "$name" "POST /welcome with Redis down got '$got', want 503 store_unavailable"
    check "$name" "log holds no Redis password" bash -c "! docker logs $RCID 2>&1 | grep -qF $redis_pw"
    docker rm -f "$RCID" >/dev/null
  fi
  # No service logs the JWT (Addendum A.1); auth and notification log neither the admin's email nor name.
  check "$name" "log holds no JWT" bash -c "! docker logs $CID 2>&1 | grep -qF -e '${TOKEN##*.}' -e '$JWT_KEY'"
  if [[ $name == auth || $name == notification ]]; then
    check "$name" "log holds no admin email or name" bash -c "! docker logs $CID 2>&1 | grep -qwE 'admin@example\.com|Jane|Doe'"
  fi

  metrics=$(curl -sf http://127.0.0.1:19090/metrics || true)
  series() { grep '^http_requests_total{' <<<"$metrics" | grep "code=\"$1\"" | grep -q "route=\"$2\""; }
  series 405 "$path" && ok "$name" "405 counted with route=$path" || bad "$name" "405 not counted with route=$path"
  series 404 unmatched && ok "$name" "404 counted with route=unmatched" || bad "$name" "404 not counted with route=unmatched"
  untagged=$(grep -v '^#' <<<"$metrics" | grep -vc 'tenant="contract"' || true)
  [[ -n $metrics && $untagged == 0 ]] && ok "$name" "every /metrics series has tenant=contract" || bad "$name" "series without tenant: $untagged"
  # Addendum A: no 501 is left anywhere.
  ! grep -q 'code="501"' <<<"$metrics" && ok "$name" "no 501 counted" || bad "$name" "a 501 was counted"
  if [[ $name != notification ]]; then
    grep -q "http_requests_total{.*code=\"401\".*}" <<<"$metrics" && ok "$name" "401 counted" || bad "$name" "401 not counted"
  fi

  start=$SECONDS
  docker stop -t 20 "$CID" >/dev/null
  rc=$(docker inspect -f '{{.State.ExitCode}}' "$CID")
  if [[ $rc == 0 && $((SECONDS - start)) -le 20 ]]; then ok "$name" "docker stop exit 0 in $((SECONDS - start))s"; else bad "$name" "docker stop exit $rc after $((SECONDS - start))s"; fi
  docker rm -f "$CID" >/dev/null; CID=""
done

exit "$fail"
