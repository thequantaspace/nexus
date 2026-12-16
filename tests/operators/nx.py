# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0
"""Shared helpers for the operator kind tests: kubectl and helm wrappers, waits, the result recorder."""
import base64
import copy
import hashlib
import json
import os
import pathlib
import secrets
import subprocess
import sys
import threading
import time

import yaml

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[1]
GOLDEN = ROOT / "tests" / "blueprints" / "golden"
CTX = os.environ.get("KUBE_CONTEXT", f"kind-{os.environ.get('CLUSTER_NAME', 'tlm')}")
FIELD_MANAGER = "nexus-operator-test"
SUITE_LABEL = "nexus.quantaspace.com/suite"
API = "nexus.quantaspace.com/v1alpha1"
IDEMPOTENCY_SECONDS = int(os.environ.get("IDEMPOTENCY_SECONDS", "130"))
OPERATOR_NS = "nexus-system"
T0 = time.monotonic()

# blueprint name -> (kind, resource)
KIND_OF = {
    "auth": ("AuthService", "authservices"),
    "workspace": ("WorkspaceService", "workspaceservices"),
    "messaging": ("MessagingService", "messagingservices"),
    "realtime-gateway": ("RealtimeGateway", "realtimegateways"),
    "notification": ("NotificationService", "notificationservices"),
    "video-calls": ("VideoService", "videoservices"),
    "search": ("SearchService", "searchservices"),
    "redis": ("RedisInstance", "redisinstances"),
    "postgres": ("PostgresInstance", "postgresinstances"),
}
# Optional blueprints live in blueprints/extra/ and are registered on demand (milestone 10), so the suite
# never expects them in the cluster. Their operators and kinds are installed and tested like the rest.
EXTRA = {"search"}
# The default catalog: what `make install-blueprints` registers and what a tenant-shaped run deploys.
BLUEPRINTS = [b for b in KIND_OF if b not in EXTRA]
SERVICES = [b for b in BLUEPRINTS if b not in ("redis", "postgres")]
OPERATORS = {b: f"nexus-{'video' if b == 'video-calls' else b}-operator" for b in KIND_OF}
# Hook Secrets that survive uninstall, per kind.
HOOK_SECRETS = {"redis": ["redis-auth"], "postgres": ["pg-auth-app", "pg-workspace-app", "pg-messaging-app"]}


def resource(bp: str) -> str:
    return f"{KIND_OF[bp][1]}.nexus.quantaspace.com"


class Timeout(Exception):
    pass


class Recorder:
    """Thread-safe PASS/FAIL recorder. Everything it prints is kept so the hygiene check can scan it."""

    def __init__(self):
        self.lock = threading.Lock()
        self.results: list[tuple[str, str, bool, str]] = []
        self.lines: list[str] = []

    def log(self, scope: str, msg: str):
        line = f"[{time.monotonic() - T0:6.0f}s] [{scope}] {msg}"
        with self.lock:
            self.lines.append(line)
            print(line, flush=True)

    def check(self, scope: str, name: str, ok: bool, detail: str = ""):
        ok = bool(ok)
        with self.lock:
            self.results.append((scope, name, ok, detail))
        self.log(scope, f"{'PASS' if ok else 'FAIL'} {name}" + (f" -- {detail}" if detail else ""))
        return ok

    def summary(self, title: str) -> int:
        scopes: dict[str, list] = {}
        for r in self.results:
            scopes.setdefault(r[0], []).append(r)
        out = [f"\n== {title}: per-scope summary =="]
        for scope, rs in scopes.items():
            p = sum(1 for r in rs if r[2])
            out.append(f"{scope:<24} {p}/{len(rs)} PASS" + ("" if p == len(rs) else "   <-- FAIL"))
        failed = [r for r in self.results if not r[2]]
        for scope, name, _, detail in failed:
            out.append(f"FAIL [{scope}] {name} -- {detail}")
        total = len(self.results)
        out.append(f"TOTAL {total} checks, {total - len(failed)} PASS, {len(failed)} FAIL, "
                   f"runtime {time.monotonic() - T0:.0f}s")
        text = "\n".join(out)
        print(text, flush=True)
        self.lines.append(text)
        return 1 if failed else 0


REC = Recorder()


class Secrets:
    """Hook passwords seen during the run. They are held in memory only, never printed or written."""

    def __init__(self):
        self.values: set[str] = set()
        self.lock = threading.Lock()

    def add(self, v: str):
        if v and len(v) >= 12:
            with self.lock:
                self.values.add(v)


SECRETS = Secrets()


def run(cmd: list[str], input: str | None = None, check: bool = True, timeout: int = 180):
    p = subprocess.run(cmd, input=input, capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:6])} failed rc={p.returncode}: {(p.stderr or p.stdout).strip()[:600]}")
    return p


def kc(*args, input=None, check=True, timeout=180):
    return run(["kubectl", "--context", CTX, *args], input=input, check=check, timeout=timeout)


def kj(*args, timeout=180):
    return json.loads(kc(*args, "-o", "json", timeout=timeout).stdout)


def helm(*args, check=True):
    return run(["helm", "--kube-context", CTX, *args], check=check)


def apply(ns: str | None, obj: dict, validate: str = "strict", check=True):
    args = ["apply", "--server-side", f"--validate={validate}", f"--field-manager={FIELD_MANAGER}", "-f", "-"]
    if ns:
        args = ["-n", ns, *args]
    return kc(*args, input=json.dumps(obj), check=check)


def wait_until(fn, timeout: float, what: str, interval: float = 2.0):
    """Polls fn until it returns a truthy value. The deadline uses the monotonic clock: a wall-clock jump (the
    host VM suspended and resumed) must not expire every wait at once while the cluster was frozen with us."""
    end, last = time.monotonic() + timeout, None
    while True:
        try:
            last = fn()
            if last:
                return last
        except (RuntimeError, subprocess.TimeoutExpired, KeyError, IndexError, TypeError) as e:
            last = f"error: {e}"
        if time.monotonic() > end:
            raise Timeout(f"timed out after {timeout:.0f}s waiting for {what} (last: {str(last)[:300]})")
        time.sleep(interval)


# ---- golden specs ----

def golden(bp: str, fixture: str, tenant: str) -> dict:
    """The golden spec for a blueprint and tenant fixture, with tenantName set to the real tenant."""
    path = GOLDEN / f"{bp}-{fixture}.yaml"
    if path.exists():
        spec = yaml.safe_load(path.read_text())
    elif bp in EXTRA:  # optional blueprints have no goldens: resolve against the same fixture and plan table
        sys.path.insert(0, str(ROOT / "tests" / "blueprints"))
        import resolver
        bps = resolver.load_blueprints() | {bp: {"spec": blueprint_spec(bp)}}
        spec = resolver.resolve(bps[bp], bps, resolver.load("tenants.yaml")[fixture], resolver.load("plans.yaml"))
    else:  # no golden for this pair (video-calls on free): resolve it with the same resolver
        sys.path.insert(0, str(ROOT / "tests" / "blueprints"))
        import resolver
        tenants = {"free": {"name": "t1", "plan": "free", "features": {"video-calls": {"enabled": True}}}}
        bps, plans = resolver.load_blueprints(), resolver.load("plans.yaml")
        spec = resolver.resolve(bps[bp], bps, tenants[fixture], plans)
    spec = copy.deepcopy(spec)
    assert spec["tenantName"] == "t1", spec
    spec["tenantName"] = tenant
    return spec


def cr(bp: str, spec: dict) -> dict:
    return {"apiVersion": API, "kind": KIND_OF[bp][0], "metadata": {"name": bp}, "spec": spec}


# ---- ExtendedNamespace ----

def ens_create(name: str, plan: str):
    apply(None, {"apiVersion": "tlm.quantaspace.com/v1alpha1", "kind": "ExtendedNamespace",
                 "metadata": {"name": name, "labels": {SUITE_LABEL: "operator-test"}},
                 "spec": {"tenantName": name, "plan": plan, "services": list(KIND_OF)}})
    ns = f"tenant-{name}"
    wait_until(lambda: kj("get", "extendednamespace", name)["status"]["conditions"][0]["status"] == "True",
               90, f"ExtendedNamespace {name} Ready")
    wait_until(lambda: all(kc("-n", ns, "get", "secret", f"{b}-tls", check=False).returncode == 0 for b in KIND_OF),
               90, f"{ns} TLS Secrets")
    for b in KIND_OF:
        ensure_generated_secrets(ns, b)
    return ns


# ---- what TLM's tenant operator does before it creates a service CR ----

def blueprint_spec(bp: str) -> dict:
    path = ROOT / "blueprints" / ("extra" if bp in EXTRA else "") / f"{bp}.yaml"
    return yaml.safe_load(path.read_text())["spec"]


def ensure_generated_secrets(ns: str, bp: str):
    """Creates the blueprint's generatedSecrets as TLM does: 32 random bytes, base64url, once.

    These tests create service CRs without TLM, so without this a chart that requires such a Secret
    (auth's auth-jwt) never starts. An existing Secret is kept, as TLM keeps it.
    """
    for gs in blueprint_spec(bp).get("generatedSecrets", []):
        if kc("-n", ns, "get", "secret", gs["name"], check=False).returncode == 0:
            continue
        value = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
        SECRETS.add(value)
        apply(ns, {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                   "metadata": {"name": gs["name"], "labels": {"tlm.quantaspace.com/generated-for": bp,
                                                               SUITE_LABEL: "operator-test"}},
                   "data": {gs["key"]: base64.b64encode(value.encode()).decode()}})


# Blueprints whose CRs we create only after their dependsOn chain is Ready, as TLM orders them (Addendum A):
# every service now reads a pg-<app>-app or redis-auth hook Secret, or calls a service that does. The data
# stores have no dependencies. This makes `make operator-test` slower (risk R5).
NEEDS_DEPENDENCIES = {bp for bp in KIND_OF if bp not in HOOK_SECRETS}


def dependency_order(bp: str) -> list[str]:
    """bp's dependsOn closure, dependencies first, as TLM orders a tenant's CRs."""
    order: list[str] = []

    def visit(b: str):
        for dep in blueprint_spec(b).get("dependsOn", []):
            if dep not in order:
                visit(dep)
                order.append(dep)

    visit(bp)
    return order


def ensure_dependencies(ns: str, bp: str, fixture: str, tenant: str, timeout: float = 420):
    """Creates bp's dependency CRs from their goldens, each after its own dependencies are Ready."""
    if bp not in NEEDS_DEPENDENCIES:
        return
    for dep in dependency_order(bp):
        apply(ns, cr(dep, golden(dep, fixture, tenant)))
        wait_until(lambda d=dep: deployed(ns, d), 120, f"{dep} Deployed=True in {ns}", interval=2)
        wait_ready(ns, dep, timeout)


def ens_delete(name: str):
    """Deletes the CRs first so each operator uninstalls its release, then the ExtendedNamespace."""
    ns = f"tenant-{name}"
    if kc("get", "ns", ns, check=False).returncode == 0:
        kc("-n", ns, "delete", ",".join(resource(b) for b in KIND_OF), "--all", "--timeout=180s",
           "--ignore-not-found", check=False, timeout=240)
    kc("delete", "extendednamespace", name, "--ignore-not-found", "--timeout=240s", check=False, timeout=300)
    wait_until(lambda: kc("get", "ns", ns, check=False).returncode != 0, 240, f"namespace {ns} gone", interval=3)


def sweep_stale():
    """Removes ExtendedNamespaces a crashed earlier run left behind."""
    out = kc("get", "extendednamespace", "-l", f"{SUITE_LABEL}=operator-test", "-o", "name", check=False).stdout.split()
    for o in out:
        REC.log("setup", f"removing stale {o}")
        ens_delete(o.split("/")[1])


# ---- CR and release state ----

def cond(obj: dict, typ: str) -> dict | None:
    return next((c for c in obj.get("status", {}).get("conditions", []) if c["type"] == typ), None)


def get_cr(ns: str, bp: str) -> dict:
    return kj("-n", ns, "get", resource(bp), bp)


def deployed(ns: str, bp: str) -> bool:
    c = cond(get_cr(ns, bp), "Deployed")
    return bool(c and c["status"] == "True")


def release(ns: str, name: str) -> dict | None:
    p = helm("-n", ns, "status", name, "-o", "json", check=False)
    return json.loads(p.stdout) if p.returncode == 0 else None


def revision(ns: str, name: str) -> int:
    r = release(ns, name)
    return r["version"] if r else 0


def manifest_hash(ns: str, name: str) -> str:
    # `helm get manifest` excludes hooks, so it cannot print a hook password.
    return hashlib.sha256(helm("-n", ns, "get", "manifest", name).stdout.encode()).hexdigest()[:12]


def instance_sel(bp: str) -> str:
    return f"app.kubernetes.io/instance={bp}"


def workload_state(ns: str, bp: str) -> tuple[bool, str]:
    """Ready means every Deployment, StatefulSet and CNPG Cluster of the instance has rolled out and is Ready."""
    items = kj("-n", ns, "get", "deploy,sts,cluster.postgresql.cnpg.io,pods", "-l", instance_sel(bp))["items"]
    owners = lambda o: {r["kind"] for r in o["metadata"].get("ownerReferences", [])}
    notes, found = [], 0
    for o in items:
        k, st, sp, n = o["kind"], o.get("status", {}), o["spec"], o["metadata"]["name"]
        if k == "Deployment":
            found += 1
            want = sp["replicas"]
            ok = (st.get("observedGeneration", 0) >= o["metadata"]["generation"] and st.get("updatedReplicas", 0) == want
                  and st.get("readyReplicas", 0) == want and st.get("replicas", 0) == want)
            notes.append(f"deploy/{n} {st.get('readyReplicas', 0)}/{want}") if not ok else None
        elif k == "StatefulSet":
            found += 1
            want = sp["replicas"]
            ok = (st.get("observedGeneration", 0) >= o["metadata"]["generation"] and st.get("readyReplicas", 0) == want
                  and st.get("updatedReplicas", 0) == want and st.get("currentRevision") == st.get("updateRevision"))
            notes.append(f"sts/{n} {st.get('readyReplicas', 0)}/{want}") if not ok else None
        elif k == "Cluster":
            found += 1
            c = cond(o, "Ready")
            ok = bool(c and c["status"] == "True" and st.get("readyInstances") == sp["instances"])
            notes.append(f"cluster/{n} ready {st.get('readyInstances', 0)}/{sp['instances']}") if not ok else None
        elif k == "Pod" and not owners(o) & {"ReplicaSet", "StatefulSet"}:
            if o["status"].get("phase") == "Succeeded":
                continue
            ok = any(c["type"] == "Ready" and c["status"] == "True" for c in o["status"].get("conditions", []))
            notes.append(f"pod/{n} not Ready") if not ok else None
    if not found:
        notes.append("no workload found")
    return (not notes), "; ".join(notes)


def wait_ready(ns: str, bp: str, timeout: float) -> float:
    t = time.monotonic()
    wait_until(lambda: workload_state(ns, bp)[0] or False, timeout, f"{bp} workloads Ready in {ns}")
    return time.monotonic() - t


STABLE_KINDS = "deploy,sts,svc,sa,cm,secret,pdb,hpa,servicemonitor,cluster.postgresql.cnpg.io,database.postgresql.cnpg.io"
GENERATION_ONLY = {"HorizontalPodAutoscaler", "Cluster", "Database"}  # status churns without a spec change


def snapshot(ns: str, bp: str) -> dict:
    """resourceVersion of every child (generation for kinds whose status changes on its own)."""
    out = {}
    for o in kj("-n", ns, "get", STABLE_KINDS, "-l", instance_sel(bp))["items"]:
        m = o["metadata"]
        out[f"{o['kind']}/{m['name']}"] = f"gen{m.get('generation')}" if o["kind"] in GENERATION_ONLY else m["resourceVersion"]
    return out


def secret_value(ns: str, name: str, key: str = "password") -> str:
    import base64
    d = kj("-n", ns, "get", "secret", name)["data"]
    v = base64.b64decode(d[key]).decode()
    SECRETS.add(v)
    return v


def sha(v: str) -> str:
    return hashlib.sha256(v.encode()).hexdigest()[:12]
