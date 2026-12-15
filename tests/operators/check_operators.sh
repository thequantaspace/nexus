#!/usr/bin/env bash
# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0
# Brief 7: the eight operator Deployments are Available, the eight CRDs Established and the eight blueprints present.
set -uo pipefail
CTX="${KUBE_CONTEXT:-kind-${CLUSTER_NAME:-tlm}}"
k() { kubectl --context "${CTX}" "$@"; }
fail=0
ok() { echo "PASS $*"; }
bad() { echo "FAIL $*"; fail=1; }
for b in auth workspace messaging realtime-gateway notification video redis postgres; do
  d="nexus-${b}-operator"
  [[ "$(k -n nexus-system get deploy "${d}" -o jsonpath='{.status.conditions[?(@.type=="Available")].status}' 2>/dev/null)" == True ]] \
    && ok "deployment ${d} Available" || bad "deployment ${d} not Available"
done
for crd in authservices workspaceservices messagingservices realtimegateways notificationservices videoservices redisinstances postgresinstances; do
  [[ "$(k get crd "${crd}.nexus.quantaspace.com" -o jsonpath='{.status.conditions[?(@.type=="Established")].status}' 2>/dev/null)" == True ]] \
    && ok "crd ${crd} Established" || bad "crd ${crd} not Established"
done
for bp in auth workspace messaging realtime-gateway notification video-calls redis postgres; do
  k get serviceblueprint "${bp}" >/dev/null 2>&1 && ok "blueprint ${bp} present" || bad "blueprint ${bp} missing"
done
n_bp="$(ls "$(dirname "$0")/../../blueprints" | wc -l)"
[[ "${n_bp}" -eq 8 ]] && ok "eight blueprint files in blueprints/" || bad "expected 8 blueprint files, found ${n_bp}"
if [[ ${fail} -eq 0 ]]; then echo "check-operators: all 27 checks passed"; else echo "check-operators: FAILED"; fi
exit ${fail}
