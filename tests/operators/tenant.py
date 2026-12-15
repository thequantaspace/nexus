# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0
"""Brief 8.1 tenant-shaped run: all CRs of a free and of a subscription tenant, in dependsOn order."""
import time
import traceback

import yaml

from nx import (BLUEPRINTS, REC, ROOT, SERVICES, Timeout, apply, cr, deployed, ens_create, ens_delete, golden, helm,
                instance_sel, kj, resource, revision, secret_value, wait_ready, wait_until, workload_state)

# Brief 5.7 sums (inferred from chart values): pods, requests.cpu (m), limits.cpu (m), requests.memory (Mi), limits.memory (Mi)
TABLE = {"free": (8, 195, 1350, 496, 1184), "subscription": (18, 525, 3350, 1296, 2970)}
FIXTURE = {"free": "free", "subscription": "subscription-video"}
NAME = {"free": "m5t-free", "subscription": "m5t-sub"}


def milli(q: str) -> float:
    return float(q[:-1]) if q.endswith("m") else float(q) * 1000


def mi(q: str) -> float:
    units = {"Ki": 1 / 1024, "Mi": 1, "Gi": 1024}
    for u, f in units.items():
        if q.endswith(u):
            return float(q[:-2]) * f
    return float(q) / 2**20


def quota(ns):
    q = kj("-n", ns, "get", "resourcequota", "tenant-quota")["status"]
    u, h = q["used"], q["hard"]
    cols = [("pods", float, "pods"), ("requests.cpu", milli, "m"), ("limits.cpu", milli, "m"),
            ("requests.memory", mi, "Mi"), ("limits.memory", mi, "Mi")]
    return [(n, f(u.get(n, "0")), f(h[n]), unit) for n, f, unit in cols], u, h


def deps():
    return {b: yaml.safe_load((ROOT / "blueprints" / f"{b}.yaml").read_text())["spec"].get("dependsOn", []) for b in BLUEPRINTS}


class Tenant:
    def __init__(self, plan):
        self.plan, self.name = plan, NAME[plan]
        self.ns, self.s = f"tenant-{self.name}", self.name
        self.specs = {b: golden(b, FIXTURE[plan], self.name) for b in BLUEPRINTS}

    def chk(self, n, ok, d=""):
        return REC.check(self.s, n, ok, d)

    def create_all(self):
        deps_of, applied, t0 = deps(), set(), time.monotonic()
        order = []
        while len(applied) < len(BLUEPRINTS):
            for b in BLUEPRINTS:
                if b not in applied and all(d in applied and deployed(self.ns, d) and workload_state(self.ns, d)[0]
                                            for d in deps_of[b]):
                    apply(self.ns, cr(b, self.specs[b]))
                    applied.add(b)
                    order.append(b)
            if time.monotonic() - t0 > 900:
                raise Timeout(f"dependsOn order stuck, applied {order}")
            time.sleep(2)
        REC.log(self.s, f"applied in dependsOn order: {order}")
        for b in BLUEPRINTS:
            wait_until(lambda: deployed(self.ns, b), 120, f"{b} Deployed", interval=1)
        bad = {}
        for b in BLUEPRINTS:
            try:
                wait_ready(self.ns, b, 420)
            except Timeout as e:
                bad[b] = str(e)
        self.chk("all eight CRs Deployed=True and workloads Ready", not bad, f"{time.monotonic() - t0:.0f}s " + str(bad))

    def quota_check(self, label, table_check=True):
        rows, used, hard = quota(self.ns)
        table = TABLE[self.plan]
        text = "; ".join(f"{n} {u:g}{unit}/{h:g}{unit}" for n, u, h, unit in rows)
        self.chk(f"{label}: quota usage under the hard limits", all(u <= h for _, u, h, _ in rows), text)
        over = [f"{n} {u:g}>{p}" for (n, u, h, unit), p in zip(rows, table) if u > p * 1.01]  # the table rounds 2.9Gi
        if table_check:
            self.chk(f"{label}: usage within the 5.7 table (pods {table[0]}, {table[1]}m/{table[2]}m cpu, "
                     f"{table[3]}Mi/{table[4]}Mi, 1% rounding)", not over, ",".join(over) or text)
        pvc = int(used.get("persistentvolumeclaims", "0"))
        self.chk(f"{label}: PVCs under the limit", pvc <= int(hard["persistentvolumeclaims"]), f"{pvc}/{hard['persistentvolumeclaims']}")

    def pdb_affinity(self):
        # CNPG makes its own PDBs for the Cluster on every plan; only the six services' PDBs are in question.
        pdbs = {o["metadata"]["labels"].get("app.kubernetes.io/instance") for o in kj("-n", self.ns, "get", "pdb")["items"]} & set(SERVICES)
        deploys = {o["metadata"]["labels"]["app.kubernetes.io/instance"]: o for o in kj("-n", self.ns, "get", "deploy")["items"]}
        hpas = len(kj("-n", self.ns, "get", "hpa")["items"])
        want_hpa = len(SERVICES) - 1  # notification has no autoscaling values
        pref = {}
        for b in SERVICES:
            aff = deploys[b]["spec"]["template"]["spec"].get("affinity", {}).get("podAntiAffinity", {})
            pref[b] = (bool(aff.get("preferredDuringSchedulingIgnoredDuringExecution"))
                       and not aff.get("requiredDuringSchedulingIgnoredDuringExecution")
                       and aff["preferredDuringSchedulingIgnoredDuringExecution"][0]["podAffinityTerm"]["topologyKey"] == "kubernetes.io/hostname"
                       if aff else False)
        if self.plan == "subscription":
            self.chk("subscription: a PDB exists for every service", set(SERVICES) <= pdbs, f"missing {sorted(set(SERVICES) - pdbs)}")
            self.chk("subscription: preferred hostname anti-affinity on every service", all(pref.values()),
                     f"missing {[b for b, v in pref.items() if not v]}")
            two = {b: deploys[b]["status"].get("readyReplicas") for b in SERVICES}
            nodes = {p["spec"]["nodeName"] for p in kj("-n", self.ns, "get", "pods")["items"] if p["status"]["phase"] == "Running"}
            self.chk("subscription: every service has 2 Ready replicas on the single node", all(v == 2 for v in two.values()) and len(nodes) == 1,
                     f"ready {two}, nodes {sorted(nodes)}")
            self.chk("subscription: autoscalers present", hpas == want_hpa, f"{hpas} HPAs, want {want_hpa} (all but notification)")
        else:
            self.chk("free: no PDB and no anti-affinity on any service", not pdbs and not any(pref.values()) and hpas == 0,
                     f"pdbs {sorted(pdbs)}, anti-affinity {[b for b, v in pref.items() if v]}, hpas {hpas}")

    def rolling_update(self):
        b = "messaging"
        # Flipping podAntiAffinity changes the pod template, so the Deployment rolls out a new ReplicaSet.
        spec = dict(self.specs[b], podAntiAffinity={"enabled": not self.specs[b]["podAntiAffinity"]["enabled"]})
        rev0 = revision(self.ns, b)
        rs0 = {o["metadata"]["name"] for o in kj("-n", self.ns, "get", "rs", "-l", instance_sel(b))["items"]}
        apply(self.ns, cr(b, spec))
        t, peak_ok, peak = time.monotonic(), True, 0
        wait_until(lambda: revision(self.ns, b) > rev0, 120, "new revision", interval=1)
        while time.monotonic() - t < 240:
            rows, _, _ = quota(self.ns)
            peak = max(peak, rows[0][1])
            peak_ok &= all(u <= h for _, u, h, _ in rows)
            if workload_state(self.ns, b)[0] and len({o["metadata"]["name"] for o in kj("-n", self.ns, "get", "rs", "-l", instance_sel(b))["items"]} - rs0) >= 1:
                break
            time.sleep(1)
        rs1 = {o["metadata"]["name"] for o in kj("-n", self.ns, "get", "rs", "-l", instance_sel(b))["items"]}
        ev = kj("-n", self.ns, "get", "events")["items"]
        quota_ev = [e["message"][:100] for e in ev if "exceeded quota" in e.get("message", "")]
        self.chk("rolling update (messaging podAntiAffinity): new ReplicaSet, rollout done under quota",
                 workload_state(self.ns, b)[0] and rs1 - rs0 and peak_ok and not quota_ev,
                 f"{time.monotonic() - t:.0f}s, peak pods {peak:g}, revision {rev0} -> {revision(self.ns, b)}, quota events {quota_ev}")
        self.quota_check("after rolling update", table_check=False)

    def run(self):
        try:
            ens_create(self.name, self.plan)
            self.create_all()
            time.sleep(20)  # the Succeeded initdb pod and the HPA settle
            self.quota_check("steady state")
            self.pdb_affinity()
            self.rolling_update()
            for s in (["redis-auth"] + [f"pg-{a}-app" for a in ("auth", "workspace", "messaging")]):
                secret_value(self.ns, s)  # registers the passwords for the hygiene scan
        except Exception:
            self.chk("tenant-shaped run completed", False, traceback.format_exc(limit=3).strip().replace("\n", " | ")[-500:])
        finally:
            try:
                ens_delete(self.name)
                self.chk("cleanup: ExtendedNamespace deleted", True)
            except Exception as e:
                self.chk("cleanup: ExtendedNamespace deleted", False, str(e)[:300])


def run_tenant(plan):
    Tenant(plan).run()
