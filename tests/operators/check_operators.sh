#!/usr/bin/env bash
# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0
# Brief 7, extended in milestone 10: the nine operator Deployments are Available and the nine CRDs Established;
# the eight default blueprints are present; blueprints/ holds eight files plus the optional extra/search.yaml;
# and search is not registered, because it is registered on demand only.
set -uo pipefail
CTX="${KUBE_CONTEXT:-kind-${CLUSTER_NAME:-tlm}}"
k() { kubectl --context "${CTX}" "$@"; }
fail=0
n=0
ok() { echo "PASS $*"; n=$((n + 1)); }
bad() { echo "FAIL $*"; fail=1; n=$((n + 1)); }
for b in auth workspace messaging realtime-gateway notification video search redis postgres; do
  d="nexus-${b}-operator"
  [[ "$(k -n nexus-system get deploy "${d}" -o jsonpath='{.status.conditions[?(@.type=="Available")].status}' 2>/dev/null)" == True ]] \
    && ok "deployment ${d} Available" || bad "deployment ${d} not Available"
done
for crd in authservices workspaceservices messagingservices realtimegateways notificationservices videoservices searchservices \
  redisinstances postgresinstances; do
  [[ "$(k get crd "${crd}.nexus.quantaspace.com" -o jsonpath='{.status.conditions[?(@.type=="Established")].status}' 2>/dev/null)" == True ]] \
    && ok "crd ${crd} Established" || bad "crd ${crd} not Established"
done
for bp in auth workspace messaging realtime-gateway notification video-calls redis postgres; do
  k get serviceblueprint "${bp}" >/dev/null 2>&1 && ok "blueprint ${bp} present" || bad "blueprint ${bp} missing"
done
bp_dir="$(dirname "$0")/../../blueprints"
n_bp="$(find "${bp_dir}" -maxdepth 1 -name '*.yaml' | wc -l)"
[[ "${n_bp}" -eq 8 ]] && ok "eight blueprint files in blueprints/" || bad "expected 8 blueprint files in blueprints/, found ${n_bp}"
[[ -f "${bp_dir}/extra/search.yaml" ]] && ok "optional blueprint blueprints/extra/search.yaml present" \
  || bad "blueprints/extra/search.yaml missing"
# --ignore-not-found keeps "absent" (exit 0, no output) apart from "cannot ask" (non-zero exit).
if registered="$(k get serviceblueprint search --ignore-not-found -o name 2>/dev/null)"; then
  [[ -z "${registered}" ]] && ok "blueprint search not registered" \
    || bad "blueprint search is registered; it is registered on demand only"
else
  bad "cannot list serviceblueprints"
fi
if [[ ${fail} -eq 0 ]]; then echo "check-operators: all ${n} checks passed"; else echo "check-operators: FAILED"; fi
exit ${fail}
