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

# Usage: hack/verify-observability.sh usage|targets
# Read-only Prometheus queries through the API server service proxy.
# Traces (Tempo) and dashboard (Grafana) checks are separate subcommands below.
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"
NS=platform-observability
TENANTS=(m4free m4sub)

promq() {
  kubectl get --raw "/api/v1/namespaces/$NS/services/kps-prometheus:9090/proxy/api/v1/query?query=$(jq -rn --arg q "$1" '$q|@uri')"
}

usage() {
  echo "## memory: max_over_time(container_memory_working_set_bytes{namespace=~\"tenant-m4.*\",container!=\"\"}[10m])"
  promq 'max_over_time(container_memory_working_set_bytes{namespace=~"tenant-m4.*",container!=""}[10m])' |
    jq -r '.data.result|sort_by(.metric.namespace,.metric.pod)[]|"\(.metric.namespace)\t\(.metric.pod)\t\(.metric.container)\t\(((.value[1]|tonumber)/1048576*100|round)/100) MiB"'
  echo "## cpu: rate(container_cpu_usage_seconds_total{...}[5m]) in millicores"
  promq 'rate(container_cpu_usage_seconds_total{namespace=~"tenant-m4.*",container!=""}[5m])' |
    jq -r '.data.result|sort_by(.metric.namespace,.metric.pod)[]|"\(.metric.namespace)\t\(.metric.pod)\t\(.metric.container)\t\(((.value[1]|tonumber)*1000*100|round)/100) m"'
  echo "## max memory by (namespace, container), MiB"
  promq 'max by (namespace, container) (max_over_time(container_memory_working_set_bytes{namespace=~"tenant-m4.*",container!=""}[10m]))/1048576' |
    jq -r '.data.result|sort_by(.metric.namespace,.metric.container)[]|"\(.metric.namespace)\t\(.metric.container)\t\(((.value[1]|tonumber)*100|round)/100) MiB"'
}

targets() {
  kubectl get --raw "/api/v1/namespaces/$NS/services/kps-prometheus:9090/proxy/api/v1/targets?state=active" |
    jq -r '.data.activeTargets|map(select(.labels.namespace|test("^tenant-m4")))|
      "targets in tenant-m4*: \(length), up: \(map(select(.health=="up"))|length)",
      (group_by(.labels.namespace)[]|"  \(.[0].labels.namespace): \(length) total, \(map(select(.health=="up"))|length) up"),
      (sort_by(.labels.namespace,.labels.pod)[]|"  \(.labels.namespace)\t\(.labels.service)\t\(.labels.pod)\t\(.health)\t\(.scrapeUrl)")'
  for t in "${TENANTS[@]}"; do
    echo "## count by (service, tenant) (http_requests_total{namespace=\"tenant-$t\"})"
    promq "count by (service, tenant) (http_requests_total{namespace=\"tenant-$t\"})" |
      jq -r '.data.result|sort_by(.metric.service)[]|"  service=\(.metric.service) tenant=\(.metric.tenant) series=\(.value[1])"'
    echo "## series in tenant-$t whose tenant label is missing or not $t (expect none)"
    promq "{__name__=~\"http_request.*\",namespace=\"tenant-$t\",tenant!=\"$t\"}" | jq -c '.data.result|length'
  done
}

tempo() { kubectl get --raw "/api/v1/namespaces/$NS/services/tempo:3200/proxy/$1"; }
SERVICES=(auth workspace messaging realtime-gateway notification video-calls)

search() { # tenant -> JSON, polls up to ~60s for all 6 services
  local q out n=0
  q=$(jq -rn --arg q "{ resource.tenant = \"$1\" }" '$q|@uri')
  for _ in $(seq 13); do
    out=$(tempo "api/search?q=$q&limit=200&start=$(( $(date +%s) - 3600 ))&end=$(date +%s)")
    n=$(jq '[.traces[]?.rootServiceName]|unique|length' <<<"$out")
    [ "$n" -ge 6 ] && break
    sleep 5
  done
  echo "$out"
}

traces() {
  local out_f out_s
  out_f=$(search m4free); out_s=$(search m4sub)
  for t in "${TENANTS[@]}"; do
    local out other other_out
    if [ "$t" = m4free ]; then out=$out_f; other=m4sub; other_out=$out_s; else out=$out_s; other=m4free; other_out=$out_f; fi
    echo "## Tempo search { resource.tenant = \"$t\" }: $(jq '.traces|length' <<<"$out") traces, $(jq '[.traces[].rootServiceName]|unique|length' <<<"$out") distinct root service names"
    for s in "${SERVICES[@]}"; do
      echo "  $s: $(jq -r --arg s "$s" '[.traces[]|select(.rootServiceName==$s)|.traceID]|"\(length) traces; ids: \(.[0:3]|join(" "))"' <<<"$out")"
    done
    echo "  trace IDs shared with the $other search result: $(jq -n --argjson a "$out" --argjson b "$other_out" '[$a.traces[].traceID]-([$a.traces[].traceID]-[$b.traces[].traceID])|length') (expect 0)"
    echo "  resource attributes of every returned trace (fetched by ID): tenant values seen:"
    for id in $(jq -r '.traces[].traceID' <<<"$out"); do
      tempo "api/traces/$id" | jq -r '[(.batches // .trace.batches)[].resource.attributes[]|select(.key=="tenant")|.value.stringValue]|unique|join(",")'
    done | sort | uniq -c | sed 's/^/    /'
    echo "  per service: service.name / tenant from first trace"
    for s in "${SERVICES[@]}"; do
      id=$(jq -r --arg s "$s" '[.traces[]|select(.rootServiceName==$s)|.traceID][0]' <<<"$out")
      [ "$id" = null ] && { echo "    $s: NO TRACE"; continue; }
      tempo "api/traces/$id" | jq -r --arg id "$id" '"    \($id): "+([(.batches // .trace.batches)[].resource.attributes[]|select(.key=="tenant" or .key=="service.name")|"\(.key)=\(.value.stringValue)"]|unique|join(" "))'
    done
  done
}

dashboard() {
  local pw
  pw=$(kubectl -n "$NS" get secret kps-grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d)
  kubectl -n "$NS" port-forward svc/kps-grafana 3000:80 >/dev/null 2>&1 & pf=$!; : "${pf:?}"
  trap 'kill "$pf" 2>/dev/null || true' EXIT
  for _ in $(seq 20); do curl -fs localhost:3000/api/health >/dev/null && break; sleep 1; done
  # The password goes through a netrc file on a pipe, so it never appears in a process argument list.
  g() { curl -s --netrc-file <(printf 'machine localhost login admin password %s\n' "$pw") "$@"; }
  echo "## GET /api/search?query=Nexus"
  g "localhost:3000/api/search?query=Nexus" | jq -c '.[]|{uid,title,type}'
  echo "## dashboard panels (id, title, type, first target)"
  g localhost:3000/api/dashboards/uid/nexus-services | jq -r '.dashboard.panels[]|"  \(.id) \(.title) [\(.type)] \(.targets[0].expr // .targets[0].query // "")"'
  local ds now
  ds=$(g localhost:3000/api/datasources | jq -r '[.[]|select(.type=="prometheus")][0].uid')
  now=$(date +%s)
  runq() { # label expr
    local body r
    body=$(jq -n --arg e "$2" --arg d "$ds" --arg f "$(( (now-900)*1000 ))" --arg t "$((now*1000))" \
      '{queries:[{refId:"A",datasource:{type:"prometheus",uid:$d},expr:$e,range:true,interval:"15s",maxDataPoints:100}],from:$f,to:$t}')
    r=$(g -H 'Content-Type: application/json' -X POST localhost:3000/api/ds/query -d "$body")
    echo "## $1: $2"
    jq -r '.results.A|if .error then "  ERROR \(.error)" else "  frames (series): \(.frames|length)" end' <<<"$r"
    jq -r '.results.A.frames[]?|"  \(.schema.fields[1].labels|tostring)  points=\(.data.values[1]|length)  max=\(.data.values[1]|map(select(.!=null))|max)"' <<<"$r"
  }
  runq "request rate, tenant=m4free" 'sum by (service) (rate(http_requests_total{tenant="m4free",service=~".*"}[1m]))'
  runq "5xx rate, tenant=m4free" 'sum by (service) (rate(http_requests_total{tenant="m4free",service=~".*",code=~"5.."}[1m]))'
  echo "## templating variables"
  g localhost:3000/api/dashboards/uid/nexus-services | jq -r '.dashboard.templating.list[]|"  \(.name): \(.query.query? // .query)"'
}

"${1:?usage|targets|traces|dashboard}"
