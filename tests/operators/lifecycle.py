# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0
"""Brief 8.1: the per-kind lifecycle on the kind cluster. One tenant namespace per kind, kinds in parallel."""
import copy
import time
import traceback
from dataclasses import dataclass
from typing import Callable

from nx import (BLUEPRINTS, HOOK_SECRETS, IDEMPOTENCY_SECONDS, REC, Timeout, apply, cond, cr, deployed, ens_create,
                ensure_dependencies,
                ens_delete, get_cr, golden, helm, instance_sel, kc, kj, manifest_hash, release, resource, revision,
                secret_value, sha, snapshot, wait_ready, wait_until, workload_state)


@dataclass
class Kind:
    bp: str
    plan: str
    fixture: str
    update: Callable[[dict], dict]          # golden spec -> updated spec
    updated: Callable[[str], bool]          # the rendered object carries the update
    what: str
    ready_timeout: int = 240

    @property
    def tenant(self) -> str:
        return "m5t-" + self.bp.removesuffix("-calls").removesuffix("-gateway")


def _set(path, value):
    def f(spec):
        s = copy.deepcopy(spec)
        d = s
        for k in path[:-1]:
            d = d.setdefault(k, {})
        d[path[-1]] = value
        return s
    return f


def _deploy_replicas(bp, n):
    return lambda ns: kj("-n", ns, "get", "deploy", "-l", instance_sel(bp))["items"][0]["spec"]["replicas"] == n


def _video_100(ns):
    d = kj("-n", ns, "get", "deploy", "-l", instance_sel("video-calls"))["items"][0]
    return any(e.get("value") == "100" for e in d["spec"]["template"]["spec"]["containers"][0].get("env", []))


KINDS = [Kind(b, "free", "free", _set(["replicaCount"], 2), _deploy_replicas(b, 2), "replicaCount 1 -> 2")
         for b in ("auth", "workspace", "messaging", "realtime-gateway", "notification", "search")]
KINDS += [
    # video-calls has no free golden; the subscription golden, then the 100 participants golden.
    Kind("video-calls", "subscription", "subscription-video", _set(["maxParticipants"], 100), _video_100,
         "maxParticipants 50 -> 100"),
    Kind("redis", "free", "free", _set(["replicas"], 2),
         lambda ns: kj("-n", ns, "get", "sts", "-l", instance_sel("redis"))["items"][0]["spec"]["replicas"] == 2,
         "replicas 1 -> 2"),
    Kind("postgres", "subscription", "subscription", _set(["instances"], 2),
         lambda ns: kj("-n", ns, "get", "cluster.postgresql.cnpg.io", "postgres-db")["spec"]["instances"] == 2,
         "instances 3 -> 2", ready_timeout=600),
]


class Lifecycle:
    def __init__(self, k: Kind):
        self.k, self.bp = k, k.bp
        self.ns = f"tenant-{k.tenant}"
        self.scope = k.bp
        self.spec = golden(k.bp, k.fixture, k.tenant)
        self.hook_hashes: dict[str, str] = {}

    def chk(self, name, ok, detail=""):
        return REC.check(self.scope, name, ok, detail)

    def log(self, msg):
        REC.log(self.scope, msg)

    # -- helpers --
    def apply_spec(self, spec, validate="strict"):
        return apply(self.ns, cr(self.bp, spec), validate=validate)

    def hook_state(self) -> dict[str, str]:
        return {s: sha(secret_value(self.ns, s)) for s in HOOK_SECRETS.get(self.bp, [])}

    def ready(self):
        return wait_ready(self.ns, self.bp, self.k.ready_timeout)

    # -- steps --
    def create(self):
        t = time.monotonic()
        self.apply_spec(self.spec)
        wait_until(lambda: deployed(self.ns, self.bp), 120, "Deployed=True", interval=1)
        t_dep = time.monotonic() - t
        rel = release(self.ns, self.bp)
        self.chk("create: Deployed=True, release deployed, name equals CR name",
                 rel and rel["info"]["status"] == "deployed" and rel["name"] == self.bp,
                 f"Deployed after {t_dep:.0f}s, helm revision {rel and rel['version']}")
        ready, why = workload_state(self.ns, self.bp)
        t_rdy = self.ready()
        self.log(f"readiness gap: Deployed at {t_dep:.0f}s, workloads Ready at {t_dep + t_rdy:.0f}s "
                 f"(at Deployed: {'Ready' if ready else why})")
        self.chk("create: workloads Ready", True, f"{t_dep + t_rdy:.0f}s after apply")
        if self.bp in HOOK_SECRETS:
            self.hook_hashes = self.hook_state()
            keys = {"redis": {"host", "password", "port"}}.get(self.bp, {"host", "port", "database", "username", "password"})
            ok = all(set(kj("-n", self.ns, "get", "secret", s)["data"]) >= keys for s in HOOK_SECRETS[self.bp])
            self.chk("create: hook Secrets exist with the expected keys", ok, ",".join(HOOK_SECRETS[self.bp]))

    def update(self):
        rev0, h0 = revision(self.ns, self.bp), manifest_hash(self.ns, self.bp)
        self.apply_spec(self.k.update(self.spec))
        wait_until(lambda: revision(self.ns, self.bp) > rev0 and deployed(self.ns, self.bp), 120, "new revision", interval=1)
        t = self.ready()
        rev1 = revision(self.ns, self.bp)
        self.chk(f"update ({self.k.what}): revision +1", rev1 == rev0 + 1, f"{rev0} -> {rev1}")
        self.chk("update: rendered manifest changed and carries the new value",
                 manifest_hash(self.ns, self.bp) != h0 and self.k.updated(self.ns), "")
        self.chk("update: rollout done", True, f"{t:.0f}s")
        if self.hook_hashes:
            self.chk("update: hook passwords unchanged", self.hook_state() == self.hook_hashes)
        self.spec = self.k.update(self.spec)

    def settled(self, quiet=10, limit=90):
        """Waits until the children's resourceVersions stop moving (rollout status and PDB status still settle)."""
        end, last, since = time.monotonic() + limit, snapshot(self.ns, self.bp), time.monotonic()
        while time.monotonic() < end and time.monotonic() - since < quiet:
            time.sleep(2)
            cur = snapshot(self.ns, self.bp)
            if cur != last:
                last, since = cur, time.monotonic()
        return last

    def idempotent(self):
        snap = self.settled()
        rev = revision(self.ns, self.bp)
        c0 = cond(get_cr(self.ns, self.bp), "Deployed")["lastTransitionTime"]
        self.log(f"idempotency: watching {len(snap)} children for {IDEMPOTENCY_SECONDS}s")
        time.sleep(IDEMPOTENCY_SECONDS)
        rev2, snap2 = revision(self.ns, self.bp), snapshot(self.ns, self.bp)
        diff = sorted(k for k in set(snap) | set(snap2) if snap.get(k) != snap2.get(k))
        self.chk(f"idempotent: helm revision unchanged over {IDEMPOTENCY_SECONDS}s", rev == rev2, f"{rev} -> {rev2}")
        self.chk(f"idempotent: child resourceVersions unchanged ({len(snap)} children)", not diff, ",".join(diff))
        self.chk("idempotent: Deployed condition not re-written",
                 cond(get_cr(self.ns, self.bp), "Deployed")["lastTransitionTime"] == c0)
        if self.hook_hashes:
            self.chk("idempotent: hook passwords unchanged", self.hook_state() == self.hook_hashes)

    def main_workload(self):
        """The object to delete and edit: the Deployment or StatefulSet; for postgres a Database."""
        if self.bp == "postgres":
            return "database.postgresql.cnpg.io", "postgres-db-auth"
        o = kj("-n", self.ns, "get", "deploy,sts", "-l", instance_sel(self.bp))["items"][0]
        return o["kind"].lower().replace("deployment", "deploy").replace("statefulset", "sts"), o["metadata"]["name"]

    def drift(self):
        kind, name = self.main_workload()
        uid = kj("-n", self.ns, "get", kind, name)["metadata"]["uid"]
        t = time.monotonic()
        kc("-n", self.ns, "delete", kind, name, "--wait=false", "--timeout=60s")
        try:
            wait_until(lambda: kj("-n", self.ns, "get", kind, name)["metadata"]["uid"] != uid, 60, f"{kind}/{name} recreated")
            self.chk(f"drift: deleted {kind}/{name} restored within 60s", True, f"{time.monotonic() - t:.0f}s")
        except Timeout as e:
            self.chk(f"drift: deleted {kind}/{name} restored within 60s", False, str(e))
        self.ready()
        if self.bp == "postgres":
            return  # CNPG owns the Cluster's pods; the Database delete is the drift we can cause safely
        path = ("spec/template/spec/containers/0/resources/limits/cpu", "400m")
        orig = kj("-n", self.ns, "get", kind, name)["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["cpu"]
        kc("-n", self.ns, "patch", kind, name, "--type=json",
           "-p", f'[{{"op":"replace","path":"/{path[0]}","value":"{path[1]}"}}]')
        t = time.monotonic()
        cur = lambda: kj("-n", self.ns, "get", kind, name)["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["cpu"]
        try:
            wait_until(lambda: cur() == orig, 150, f"{kind}/{name} limits.cpu restored", interval=2)
            self.chk(f"drift: edited {kind}/{name} limits.cpu restored", True, f"{time.monotonic() - t:.0f}s")
        except Timeout as e:
            self.chk(f"drift: edited {kind}/{name} limits.cpu restored", False, str(e))
        self.ready()

    def invalid(self):
        bogus = copy.deepcopy(self.spec)
        bogus["bogusKey"] = 1
        p = apply(self.ns, cr(self.bp, bogus), check=False)
        self.chk("invalid: unknown key rejected by --validate=strict", p.returncode != 0 and "bogusKey" in p.stderr,
                 p.stderr.strip()[:160])
        # Server-side apply refuses unknown fields whatever the validate flag says; a merge patch reaches the pruning.
        kc("-n", self.ns, "patch", resource(self.bp), self.bp, "--type=merge", "-p", '{"spec":{"bogusKey":1}}')
        self.chk("invalid: unknown key pruned by the structural schema (no validation)", "bogusKey" not in get_cr(self.ns, self.bp)["spec"])
        rev0 = revision(self.ns, self.bp)
        bad = copy.deepcopy(self.spec)
        bad["tenantName"] = "not-this-tenant"
        self.apply_spec(bad)
        failing = lambda: [c for t in ("ReleaseFailed", "Irreconcilable") if (c := cond(get_cr(self.ns, self.bp), t)) and c["status"] == "True"]
        try:
            c = wait_until(failing, 90, "ReleaseFailed or Irreconcilable", interval=2)[0]
            msg = c.get("message", "").replace("\n", " ")
            self.chk("invalid: chart-invalid tenantName gives a failed condition with Helm's message",
                     "must be tenant-" in msg, f"{c['type']}={c['status']} ({c.get('reason')}), Deployed still "
                     f"{cond(get_cr(self.ns, self.bp), 'Deployed')['status']}: {msg[:120]}")
        except Timeout as e:
            self.chk("invalid: chart-invalid tenantName gives a failed condition with Helm's message", False, str(e))
        self.apply_spec(self.spec)
        try:
            wait_until(lambda: deployed(self.ns, self.bp) and not failing(), 90, "recovery", interval=2)
            self.ready()
            rel = release(self.ns, self.bp)
            self.chk("invalid: fixing the CR recovers (no failed condition, workloads Ready, no manual helm)",
                     rel["info"]["status"] == "deployed", f"revision {rev0} -> {rel['version']}")
        except Timeout as e:
            self.chk("invalid: fixing the CR recovers", False, str(e))

    def leftovers(self):
        kinds = "deploy,sts,svc,sa,cm,pdb,hpa,servicemonitor,pvc,pods,cluster.postgresql.cnpg.io,database.postgresql.cnpg.io,secret"
        keep = set(HOOK_SECRETS.get(self.bp, []))
        items = kj("-n", self.ns, "get", kinds, "-l", instance_sel(self.bp))["items"]
        return sorted(f"{o['kind']}/{o['metadata']['name']}" for o in items
                      if not (o["kind"] == "Secret" and o["metadata"]["name"] in keep))

    def delete(self, label="delete"):
        t = time.monotonic()
        kc("-n", self.ns, "delete", resource(self.bp), self.bp, "--wait=false")
        try:
            wait_until(lambda: kc("-n", self.ns, "get", resource(self.bp), self.bp, check=False).returncode != 0,
                       120 if self.bp == "postgres" else 60, "CR gone (finalizer removed)")
            self.chk(f"{label}: CR and finalizer gone", True, f"{time.monotonic() - t:.0f}s")
        except Timeout as e:
            self.chk(f"{label}: CR and finalizer gone", False, str(e))
        self.chk(f"{label}: Helm release gone", release(self.ns, self.bp) is None)
        try:
            left = wait_until(lambda: not self.leftovers() or False, 120, "instance objects gone")
            self.chk(f"{label}: every instance-labelled object gone", True)
        except Timeout:
            self.chk(f"{label}: every instance-labelled object gone", False, ",".join(self.leftovers()))
        if self.bp in HOOK_SECRETS:
            self.chk(f"{label}: hook Secrets kept", all(
                kc("-n", self.ns, "get", "secret", s, check=False).returncode == 0 for s in HOOK_SECRETS[self.bp]))

    def recreate(self):
        self.apply_spec(self.spec)
        wait_until(lambda: deployed(self.ns, self.bp), 120, "Deployed=True again", interval=1)
        self.ready()
        self.chk("re-create: hook passwords unchanged after delete and re-create", self.hook_state() == self.hook_hashes)

    def step(self, name, fn):
        try:
            fn()
            return True
        except Exception:  # fail loudly, then let cleanup run
            self.chk(f"{name}: step completed", False, traceback.format_exc(limit=3).strip().replace("\n", " | ")[-500:])
            return False

    def run(self):
        k = self.k
        try:
            ens_create(k.tenant, k.plan)
            ensure_dependencies(self.ns, self.bp, k.fixture, k.tenant)
            self.log(f"namespace {self.ns} ({k.plan}) ready")
            steps = [("create", self.create), ("update", self.update), ("idempotent", self.idempotent),
                     ("drift", self.drift), ("invalid", self.invalid), ("delete", self.delete)]
            if self.bp in HOOK_SECRETS:
                steps += [("re-create", self.recreate), ("delete again", lambda: self.delete("delete again"))]
            for name, fn in steps:
                if not self.step(name, fn) and name == "create":
                    break
        except Exception:
            self.chk("setup: namespace", False, traceback.format_exc(limit=3).strip().replace("\n", " | ")[-500:])
        finally:
            try:
                ens_delete(k.tenant)
                self.chk("cleanup: ExtendedNamespace deleted", True)
            except Exception as e:
                self.chk("cleanup: ExtendedNamespace deleted", False, str(e)[:300])


def run_kind(k: Kind):
    Lifecycle(k).run()
