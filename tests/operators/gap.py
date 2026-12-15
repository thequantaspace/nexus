# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0
"""Criterion 48: Deployed=True while the pods are not Ready. We record the gap in two ways."""
import copy
import time
import traceback

from nx import (REC, Timeout, apply, cond, cr, deployed, ens_create, ens_delete, ensure_dependencies, get_cr, golden,
                instance_sel, kc, kj, wait_ready, wait_until)

TENANT = "m5t-gap"
NS = f"tenant-{TENANT}"
S = "gap"


def pods():
    return kj("-n", NS, "get", "pods", "-l", instance_sel("auth"))["items"]


def waiting_reasons():
    return sorted({cs["state"]["waiting"]["reason"] for p in pods() for cs in p["status"].get("containerStatuses", [])
                   if cs["state"].get("waiting")})


def ready_replicas():
    d = kj("-n", NS, "get", "deploy", "-l", instance_sel("auth"))["items"][0]
    return d["status"].get("readyReplicas", 0), d["spec"]["replicas"]


def run_gap():
    try:
        ens_create(TENANT, "free")
        ensure_dependencies(NS, "auth", "free", TENANT)
        good = golden("auth", "free", TENANT)

        bad = copy.deepcopy(good)
        bad["image"] = {"repository": "nexus-auth-does-not-exist", "pullPolicy": "Always"}
        t = time.monotonic()
        apply(NS, cr("auth", bad))
        wait_until(lambda: deployed(NS, "auth"), 120, "Deployed=True", interval=1)
        t_dep = time.monotonic() - t
        time.sleep(40)
        ready, want = ready_replicas()
        reasons = wait_until(waiting_reasons, 60, "a waiting reason")
        c = cond(get_cr(NS, "auth"), "Deployed")
        REC.check(S, "bad image: Deployed=True while no pod is Ready", c["status"] == "True" and ready == 0,
                  f"Deployed after {t_dep:.0f}s; 40s later readyReplicas {ready}/{want}, waiting reasons {reasons}")
        REC.log(S, f"GAP recorded: Deployed={c['status']} reason={c['reason']}, pods not Ready ({reasons})")

        apply(NS, cr("auth", good))
        t = wait_ready(NS, "auth", 120)
        REC.check(S, "bad image: fixing the CR recovers and pods become Ready", deployed(NS, "auth"), f"{t:.0f}s")

        over = copy.deepcopy(good)
        over["replicaCount"] = 24  # the free quota admits 16 pods
        apply(NS, cr("auth", over))
        wait_until(lambda: ready_replicas()[1] == 24, 60, "24 desired replicas", interval=1)
        time.sleep(30)
        ready, want = ready_replicas()
        ev = kc("-n", NS, "get", "events", "--field-selector", "reason=FailedCreate", "-o", "jsonpath={.items[*].message}").stdout
        REC.check(S, "replicas above quota: Deployed=True while ready < desired and the quota blocks the rest",
                  deployed(NS, "auth") and ready < want and "exceeded quota" in ev, f"readyReplicas {ready}/{want}")
        apply(NS, cr("auth", good))
        wait_ready(NS, "auth", 180)
        REC.check(S, "replicas above quota: fixing the CR recovers", deployed(NS, "auth"))
    except Exception:
        REC.check(S, "criterion 48 run completed", False, traceback.format_exc(limit=3).strip().replace("\n", " | ")[-500:])
    finally:
        try:
            ens_delete(TENANT)
            REC.check(S, "cleanup: ExtendedNamespace deleted", True)
        except Exception as e:
            REC.check(S, "cleanup: ExtendedNamespace deleted", False, str(e)[:300])
