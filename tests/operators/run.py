# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0
"""Kind-based operator suite (brief 8.1). Run through the Makefile:

    make operator-test    per-kind lifecycle for all nine kinds, criterion 48, the install rerun, the log scan
    make tenant-run       free and subscription tenants with all CRs, quota, rolling update, PDB and anti-affinity
    make check-operators  nine Deployments Available, nine CRDs Established, the eight default blueprints present

Needs the kind cluster `tlm` with the operators and blueprints installed (make install-operators install-blueprints).
Env: KUBE_CONTEXT (kind-tlm), KINDS=auth,redis (subset), IDEMPOTENCY_SECONDS (130), SKIP_INSTALL_RERUN=1.
"""
import os
import sys
from concurrent.futures import ThreadPoolExecutor

import gap
import hygiene
import lifecycle
import nx
import tenant
from nx import REC


def preflight():
    nx.kc("get", "crd", "extendednamespaces.tlm.quantaspace.com")
    missing = [b for b in nx.BLUEPRINTS if nx.kc("get", "serviceblueprint", b, check=False).returncode != 0]
    if missing:
        raise SystemExit(f"blueprints missing: {missing}; run make install-blueprints")
    nx.sweep_stale()


def parallel(jobs):
    with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        for f in [ex.submit(j) for j in jobs]:
            f.result()


def main(argv) -> int:
    mode = argv[1]
    only = set(filter(None, os.environ.get("KINDS", "").split(",")))
    preflight()
    if mode == "lifecycle":
        kinds = [k for k in lifecycle.KINDS if not only or k.bp in only]
        jobs = [lambda k=k: lifecycle.run_kind(k) for k in kinds]
        if not only:
            jobs.append(gap.run_gap)
        parallel(jobs)
        hygiene.check_install_rerun()
    elif mode == "tenant":
        parallel([lambda p=p: tenant.run_tenant(p) for p in ("free", "subscription")])
    else:
        raise SystemExit(f"unknown mode {mode}")
    hygiene.check_logs(require=not only or bool(only & {'redis', 'postgres'}))
    hygiene.check_output()
    hygiene.check_scripts()
    return REC.summary(f"operator suite ({mode})")


if __name__ == "__main__":
    sys.exit(main(sys.argv))
