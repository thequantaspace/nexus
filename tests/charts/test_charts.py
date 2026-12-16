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
"""Render tests: one set of assertions run against all seven charts (no library chart, so this holds them aligned)."""
import copy
import pathlib
import subprocess

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
VALUES = pathlib.Path(__file__).parent / "values"

# chart -> blueprint, language, has HPA, has PDB
CHARTS = {
    "auth": dict(bp="auth", lang="go", hpa=True, pdb=True),
    "workspace": dict(bp="workspace", lang="py", hpa=True, pdb=True),
    "messaging": dict(bp="messaging", lang="go", hpa=True, pdb=True),
    "realtime-gateway": dict(bp="realtime-gateway", lang="rust", hpa=True, pdb=True),
    "notification": dict(bp="notification", lang="py", hpa=False, pdb=True),
    "video": dict(bp="video-calls", lang="rust", hpa=True, pdb=True),
    # Milestone 10: the optional blueprint in blueprints/extra/. No database Secret (owner answer Q1-A).
    "search": dict(bp="search", lang="go", hpa=True, pdb=True),
}
DB_ENV = {"STORE_BACKEND", "DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD", "DB_SSLMODE"}
REDIS_ENV = {"STORE_BACKEND", "REDIS_HOST", "REDIS_PORT", "REDIS_PASSWORD"}
ENV = {
    "auth": {"JWT_SECRET", "JWT_TTL", "SETUP_TOKEN_TTL", "INTERNAL_CLIENTS", "PASSWORD_BCRYPT_COST", "GOMEMLIMIT"} | DB_ENV,
    "workspace": {"JWT_SECRET"} | DB_ENV,
    "messaging": {"REALTIME_URL", "WORKSPACE_URL", "INTERNAL_CLIENTS", "JWT_SECRET"} | DB_ENV,
    "realtime-gateway": {"INTERNAL_CLIENTS", "JWT_SECRET"} | REDIS_ENV,
    "notification": {"SMTP_HOST", "SMTP_PORT", "PRODUCT_NAME", "MAIL_FROM", "INTERNAL_CLIENTS"} | REDIS_ENV,
    "video": {"MAX_PARTICIPANTS", "JWT_SECRET"} | REDIS_ENV,
    "search": {"JWT_SECRET", "MESSAGING_URL"},
}
# Addendum A: the data-store Secret each chart reads, and the backend that reads it.
PG_SECRET = {"auth": "pg-auth-app", "workspace": "pg-workspace-app", "messaging": "pg-messaging-app"}
REDIS_CHARTS = {"realtime-gateway", "notification", "video"}
COMMON_ENV = {"TENANT_NAME", "PORT", "ADMIN_PORT", "OTEL_EXPORTER_OTLP_ENDPOINT"}


def helm(chart, values=None, sets=(), namespace="tenant-t1", name=None, check=True):
    """Renders a chart and returns (returncode, stdout, stderr). Only keys the chart declares are passed."""
    declared = yaml.safe_load((ROOT / "charts" / chart / "values.yaml").read_text())
    cmd = ["helm", "template", name or CHARTS[chart]["bp"], str(ROOT / "charts" / chart), "-n", namespace]
    if values:
        data = yaml.safe_load((VALUES / values).read_text())
        data = {k: v for k, v in data.items() if k in declared or k == "tenantName"}
        tmp = VALUES / f".{chart}-{values}"
        tmp.write_text(yaml.safe_dump(data))
        cmd += ["-f", str(tmp)]
    for s in sets:
        cmd += ["--set", s]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True)
    finally:
        if values:
            tmp.unlink(missing_ok=True)
    return r


def render(chart, values):
    r = helm(chart, values)
    assert r.returncode == 0, r.stderr
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    return {d["kind"]: d for d in docs}, docs


@pytest.fixture(params=sorted(CHARTS))
def chart(request):
    return request.param


def test_identity_and_names(chart):
    bp = CHARTS[chart]["bp"]
    objs, docs = render(chart, "free.yaml")
    pod = objs["Deployment"]["spec"]["template"]["spec"]
    assert objs["Deployment"]["metadata"]["name"] == bp
    assert objs["Service"]["metadata"]["name"] == bp
    assert pod["serviceAccountName"] == bp
    assert pod["automountServiceAccountToken"] is False
    kinds = {d["kind"] for d in docs}
    assert not kinds & {"ServiceAccount", "Role", "RoleBinding", "Secret"}
    assert not any(d["metadata"]["name"] == "otel-collector" for d in docs)
    tls = next(v for v in pod["volumes"] if v["name"] == "tls")
    assert tls["secret"]["secretName"] == f"{bp}-tls"
    mount = next(m for m in pod["containers"][0]["volumeMounts"] if m["name"] == "tls")
    assert mount["mountPath"] == "/etc/nexus/tls" and mount["readOnly"] is True


def test_pod_security_and_resources(chart):
    objs, _ = render(chart, "free.yaml")
    pod = objs["Deployment"]["spec"]["template"]["spec"]
    sc = pod["securityContext"]
    assert sc["runAsNonRoot"] is True
    assert sc["runAsUser"] == 65532 and sc["runAsGroup"] == 65532 and sc["fsGroup"] == 65532
    assert sc["seccompProfile"] == {"type": "RuntimeDefault"}
    c = pod["containers"][0]
    assert c["securityContext"]["allowPrivilegeEscalation"] is False
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert c["securityContext"]["capabilities"] == {"drop": ["ALL"]}
    cpu = lambda s: int(s[:-1]) if s.endswith("m") else int(float(s) * 1000)
    mem = lambda s: int(s[:-2])
    assert cpu(c["resources"]["limits"]["cpu"]) <= 500 and mem(c["resources"]["limits"]["memory"]) <= 512
    assert cpu(c["resources"]["requests"]["cpu"]) <= cpu(c["resources"]["limits"]["cpu"])
    assert pod["terminationGracePeriodSeconds"] == 30
    assert "affinity" not in pod, "free plan renders no anti-affinity"


def test_probes_on_metrics_port(chart):
    objs, _ = render(chart, "free.yaml")
    c = objs["Deployment"]["spec"]["template"]["spec"]["containers"][0]
    assert c["livenessProbe"]["httpGet"] == {"path": "/healthz", "port": "metrics"}
    assert c["readinessProbe"]["httpGet"] == {"path": "/readyz", "port": "metrics"}
    assert {p["name"]: p["containerPort"] for p in c["ports"]} == {"https": 8443, "metrics": 9090}


def test_service_ports_and_selector_labels(chart):
    bp = CHARTS[chart]["bp"]
    objs, _ = render(chart, "free.yaml")
    svc = objs["Service"]
    assert {p["name"]: p["port"] for p in svc["spec"]["ports"]} == {"https": 8443, "metrics": 9090}
    sel = {"app.kubernetes.io/name": bp, "app.kubernetes.io/instance": bp}
    assert svc["spec"]["selector"] == sel
    assert objs["Deployment"]["spec"]["selector"]["matchLabels"] == sel
    assert sel.items() <= svc["metadata"]["labels"].items()


def test_service_label_on_pods_but_not_selectors(chart):
    # Brief section 1.5: TLM's NetworkPolicies select pods by tlm.quantaspace.com/service. Selectors are
    # immutable, so the label stays out of them.
    bp = CHARTS[chart]["bp"]
    objs, _ = render(chart, "subscription.yaml")
    dep = objs["Deployment"]
    assert dep["metadata"]["labels"]["tlm.quantaspace.com/service"] == bp
    assert dep["spec"]["template"]["metadata"]["labels"]["tlm.quantaspace.com/service"] == bp
    assert "tlm.quantaspace.com/service" not in dep["spec"]["selector"]["matchLabels"]
    assert "tlm.quantaspace.com/service" not in objs["Service"]["spec"]["selector"]


@pytest.mark.parametrize("chart", sorted(PG_SECRET))
def test_memory_backend_needs_no_database(chart):
    r = helm(chart, "free.yaml", sets=["storeBackend=memory"])
    assert r.returncode == 0, r.stderr
    dep = next(d for d in yaml.safe_load_all(r.stdout) if d and d["kind"] == "Deployment")
    names = {e["name"] for e in dep["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert "STORE_BACKEND" in names and not any(n.startswith("DB_") for n in names)
    assert PG_SECRET[chart] not in r.stdout


@pytest.mark.parametrize("chart", sorted(REDIS_CHARTS))
def test_memory_backend_reads_no_redis_secret(chart):
    r = helm(chart, "free.yaml", sets=["storeBackend=memory"])
    assert r.returncode == 0, r.stderr
    assert "REDIS_" not in r.stdout and "redis-auth" not in r.stdout


def test_secrets_reach_pods_only_through_secret_key_refs(chart):
    # Addendum A: the JWT key, database and Redis passwords come from Secrets the platform creates.
    # No value or default carries one, and nothing renders a literal value for a secret env.
    objs, _ = render(chart, "subscription.yaml")
    for e in objs["Deployment"]["spec"]["template"]["spec"]["containers"][0]["env"]:
        if e["name"] in {"JWT_SECRET", "DB_PASSWORD", "REDIS_PASSWORD", "DB_USER", "DB_HOST", "REDIS_HOST"}:
            assert set(e) == {"name", "valueFrom"} and set(e["valueFrom"]) == {"secretKeyRef"}, e["name"]
    # Values name Secrets; they never hold secret material.
    def leaves(node, path=()):
        if isinstance(node, dict):
            for k, v in node.items():
                yield from leaves(v, path + (k,))
        else:
            yield path
    values = yaml.safe_load((ROOT / "charts" / chart / "values.yaml").read_text())
    for path in leaves(values):
        assert not path[-1].lower().endswith(("password", "token", "secret")), path


@pytest.mark.parametrize("bad", [
    "bcryptCost=9", "bcryptCost=15", "postgres.sslMode=disable", "setupTokenTTL=3 days", "storeBackend=redis",
    "internalClients[0]=Not_A_Label", "internalClients[0]=a..b", "internalClients[0]=ends-with-dot.",
    "postgres.secretName=",
])
def test_auth_schema_rejects(bad):
    assert helm("auth", "free.yaml", sets=[bad]).returncode != 0, bad


@pytest.mark.parametrize("chart,bad", [
    ("auth", "jwtTTL=1 hour"), ("workspace", "storeBackend=redis"), ("workspace", "postgres.sslMode=disable"),
    ("workspace", "jwtSecret.name="), ("messaging", "storeBackend=redis"), ("messaging", "workspaceUrl=not a url"),
    ("messaging", "internalClients[0]=Not_A_Label"), ("messaging", "notifyUrl=https://notification:8443"),
    ("realtime-gateway", "storeBackend=postgres"), ("realtime-gateway", "redis.secretName="),
    ("video", "storeBackend=postgres"), ("video", "jwtSecret.key="), ("video", "authUrl=https://auth:8443"), ("workspace", "authUrl=https://auth:8443"),
    ("messaging", "authUrl=https://auth:8443"), ("realtime-gateway", "authUrl=https://auth:8443"), ("search", "messagingUrl=not a url"),
    ("search", "storeBackend=memory"),
])
def test_addendum_a_schema_rejects(chart, bad):
    assert helm(chart, "free.yaml", sets=[bad]).returncode != 0, bad


@pytest.mark.parametrize("bad", ["productName=", "mailFrom=nobody", "internalClients[0]=Not_A_Label",
                                 "internalClients[0]=a..b", "storeBackend=postgres", "redis.secretName="])
def test_notification_schema_rejects(bad):
    assert helm("notification", "free.yaml", sets=[bad]).returncode != 0, bad


def test_tenant_label_everywhere(chart):
    for values in ("free.yaml", "subscription.yaml"):
        _, docs = render(chart, values)
        for d in docs:
            assert d["metadata"]["labels"]["tlm.quantaspace.com/tenant"] == "t1", d["kind"]
            if d["kind"] == "Deployment":
                assert d["spec"]["template"]["metadata"]["labels"]["tlm.quantaspace.com/tenant"] == "t1"


def test_free_plan_shape(chart):
    objs, _ = render(chart, "free.yaml")
    assert objs["Deployment"]["spec"]["replicas"] == 1
    assert "HorizontalPodAutoscaler" not in objs
    assert "PodDisruptionBudget" not in objs


def test_subscription_plan_shape(chart):
    spec = CHARTS[chart]
    objs, _ = render(chart, "subscription.yaml")
    if spec["hpa"]:
        assert "replicas" not in objs["Deployment"]["spec"]
        hpa = objs["HorizontalPodAutoscaler"]
        assert hpa["apiVersion"] == "autoscaling/v2"
        assert hpa["spec"]["scaleTargetRef"]["name"] == spec["bp"]
        assert hpa["spec"]["minReplicas"] == 2 and hpa["spec"]["maxReplicas"] == 10
    else:
        assert objs["Deployment"]["spec"]["replicas"] == 2
        assert "HorizontalPodAutoscaler" not in objs
    assert ("PodDisruptionBudget" in objs) == spec["pdb"]


def test_servicemonitor_targets_metrics_port(chart):
    objs, _ = render(chart, "free.yaml")
    sm = objs["ServiceMonitor"]
    assert [e["port"] for e in sm["spec"]["endpoints"]] == ["metrics"]
    assert sm["spec"]["selector"]["matchLabels"] == objs["Service"]["spec"]["selector"]


def test_env_matches_contract(chart):
    objs, _ = render(chart, "free.yaml")
    env = {e["name"]: e for e in objs["Deployment"]["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert set(env) == COMMON_ENV | ENV[chart]
    assert env["TENANT_NAME"]["value"] == "t1"
    assert env["PORT"]["value"] == "8443" and env["ADMIN_PORT"]["value"] == "9090"
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"]["value"] == "http://otel-collector:4318"
    if "JWT_SECRET" in env:
        assert env["JWT_SECRET"] == {"name": "JWT_SECRET", "valueFrom": {"secretKeyRef": {
            "name": "auth-jwt", "key": "JWT_SECRET", "optional": False}}}
    if chart in PG_SECRET:
        assert env["STORE_BACKEND"]["value"] == "postgres" and env["DB_SSLMODE"]["value"] == "require"
        for name, key in {"DB_HOST": "host", "DB_PORT": "port", "DB_NAME": "database", "DB_USER": "username",
                          "DB_PASSWORD": "password"}.items():
            assert env[name] == {"name": name, "valueFrom": {"secretKeyRef": {"name": PG_SECRET[chart], "key": key}}}
    if chart in REDIS_CHARTS:
        assert env["STORE_BACKEND"]["value"] == "redis"
        for name, key in {"REDIS_HOST": "host", "REDIS_PORT": "port", "REDIS_PASSWORD": "password"}.items():
            assert env[name] == {"name": name, "valueFrom": {"secretKeyRef": {"name": "redis-auth", "key": key}}}
    if chart == "auth":
        assert env["SETUP_TOKEN_TTL"]["value"] == "72h" and env["JWT_TTL"]["value"] == "1h"
        assert env["INTERNAL_CLIENTS"]["value"] == "tlm-tenant-operator.tlm-system.svc"
        assert env["PASSWORD_BCRYPT_COST"]["value"] == "10"
        assert env["GOMEMLIMIT"]["valueFrom"] == {"resourceFieldRef": {"resource": "limits.memory"}}
    if chart == "messaging":
        assert env["WORKSPACE_URL"]["value"] == "https://workspace:8443"
        assert env["REALTIME_URL"]["value"] == "https://realtime-gateway:8443"
        assert env["INTERNAL_CLIENTS"]["value"] == "search"
    if chart == "realtime-gateway":
        assert env["INTERNAL_CLIENTS"]["value"] == "messaging"
    if chart == "search":
        assert env["MESSAGING_URL"]["value"] == "https://messaging:8443"
    if chart == "video":
        assert env["MAX_PARTICIPANTS"]["value"] == "50"
    if chart == "notification":
        assert env["SMTP_PORT"]["value"] == "1025"
        assert env["PRODUCT_NAME"]["value"] == "Nexus" and env["MAIL_FROM"]["value"] == "no-reply@example.com"
        assert env["INTERNAL_CLIENTS"]["value"] == "tlm-tenant-operator.tlm-system.svc"


def test_python_charts_get_tmp(chart):
    objs, _ = render(chart, "free.yaml")
    pod = objs["Deployment"]["spec"]["template"]["spec"]
    tmp = [v for v in pod["volumes"] if v["name"] == "tmp"]
    assert bool(tmp) == (CHARTS[chart]["lang"] == "py")


# Decision 30: chart -> (cpu request, memory request, cpu limit, memory limit)
RESOURCES = {
    "auth": ("10m", "16Mi", "100m", "64Mi"),
    "messaging": ("10m", "16Mi", "100m", "64Mi"),
    "realtime-gateway": ("10m", "16Mi", "100m", "64Mi"),
    "video": ("10m", "16Mi", "100m", "64Mi"),
    "search": ("10m", "16Mi", "100m", "64Mi"),
    "workspace": ("10m", "64Mi", "150m", "160Mi"),
    "notification": ("10m", "64Mi", "150m", "160Mi"),
}


def test_resources_follow_decision_30(chart):
    objs, _ = render(chart, "free.yaml")
    r = objs["Deployment"]["spec"]["template"]["spec"]["containers"][0]["resources"]
    got = (r["requests"]["cpu"], r["requests"]["memory"], r["limits"]["cpu"], r["limits"]["memory"])
    assert got == RESOURCES[chart], chart


def test_pdb_and_anti_affinity_follow_decision_32(chart):
    objs, _ = render(chart, "subscription.yaml")
    sel = objs["Deployment"]["spec"]["selector"]["matchLabels"]
    pdb = objs["PodDisruptionBudget"]
    assert pdb["spec"]["minAvailable"] == 1 and pdb["spec"]["selector"]["matchLabels"] == sel
    terms = objs["Deployment"]["spec"]["template"]["spec"]["affinity"]["podAntiAffinity"]
    assert set(terms) == {"preferredDuringSchedulingIgnoredDuringExecution"}
    (term,) = terms["preferredDuringSchedulingIgnoredDuringExecution"]
    assert term["weight"] == 100
    assert term["podAffinityTerm"] == {"topologyKey": "kubernetes.io/hostname", "labelSelector": {"matchLabels": sel}}


def test_pdb_and_anti_affinity_are_independent_switches(chart):
    r = helm(chart, "subscription.yaml", sets=["podAntiAffinity.enabled=false"])
    assert r.returncode == 0, r.stderr
    kinds = {d["kind"] for d in yaml.safe_load_all(r.stdout) if d}
    assert "PodDisruptionBudget" in kinds and "affinity:" not in r.stdout
    r = helm(chart, "subscription.yaml", sets=["podDisruptionBudget.enabled=false"])
    assert "PodDisruptionBudget" not in r.stdout and "affinity:" in r.stdout


def test_pod_anti_affinity_schema_is_closed(chart):
    r = helm(chart, "subscription.yaml", sets=["podAntiAffinity.minAvailable=1"])
    assert r.returncode != 0 and "podAntiAffinity" in r.stderr


@pytest.mark.parametrize("chart", ["workspace", "messaging", "search"])
def test_no_features_contract(chart):
    # Decision 36: the features file is gone, so the chart renders no ConfigMap and the schema rejects `features`.
    objs, _ = render(chart, "free.yaml")
    assert "ConfigMap" not in objs
    pod = objs["Deployment"]["spec"]["template"]["spec"]
    assert "config" not in {v["name"] for v in pod["volumes"]}
    assert "FEATURES_FILE" not in {e["name"] for e in pod["containers"][0].get("env", [])}
    r = helm(chart, "free.yaml", sets=["features.enabled=true"], check=False)
    assert r.returncode != 0


def test_free_plan_totals_fit_quota():
    cpu_req = mem_req = cpu_lim = mem_lim = 0
    for chart in CHARTS:
        objs, _ = render(chart, "free.yaml")
        r = objs["Deployment"]["spec"]["template"]["spec"]["containers"][0]["resources"]
        cpu_req += int(r["requests"]["cpu"][:-1]); mem_req += int(r["requests"]["memory"][:-2])
        cpu_lim += int(r["limits"]["cpu"][:-1]); mem_lim += int(r["limits"]["memory"][:-2])
    # Every service chart, search included (it is optOut on free once registered).
    assert (cpu_req, mem_req, cpu_lim, mem_lim) == (70, 208, 800, 640)
    assert cpu_req <= 1000 and mem_req <= 1536 and cpu_lim <= 2000 and mem_lim <= 3072


def test_video_values_are_documented_defaults():
    docs = {c: yaml.safe_load((ROOT / "charts" / c / "values.yaml").read_text()) for c in CHARTS}
    assert docs["video"]["maxParticipants"] == 50
    assert docs["auth"]["jwtSecret"] == {"name": "auth-jwt", "key": "JWT_SECRET"}
    assert docs["auth"]["postgres"] == {"secretName": "pg-auth-app", "sslMode": "require"}
    assert (docs["auth"]["storeBackend"], docs["auth"]["setupTokenTTL"], docs["auth"]["bcryptCost"]) == ("postgres", "72h", 10)
    assert docs["auth"]["internalClients"] == docs["notification"]["internalClients"] == ["tlm-tenant-operator.tlm-system.svc"]
    assert (docs["notification"]["productName"], docs["notification"]["mailFrom"]) == ("Nexus", "no-reply@example.com")
    assert docs["notification"]["smtp"] == {"host": "mailpit.platform-mail.svc.cluster.local.", "port": 1025}
    assert docs["notification"]["redis"] == {"secretName": "redis-auth"}
    assert docs["auth"]["jwtTTL"] == "1h"
    for c in ("workspace", "messaging", "realtime-gateway", "video", "search"):
        assert docs[c]["jwtSecret"] == docs["auth"]["jwtSecret"], c
    for c in ("workspace", "messaging"):
        assert docs[c]["storeBackend"] == "postgres" and docs[c]["postgres"] == {"secretName": f"pg-{c}-app", "sslMode": "require"}
    for c in ("realtime-gateway", "video"):
        assert docs[c]["storeBackend"] == "redis" and docs[c]["redis"] == docs["notification"]["redis"]
    assert docs["messaging"]["internalClients"] == ["search"] and docs["realtime-gateway"]["internalClients"] == ["messaging"]
    assert docs["realtime-gateway"]["websocket"]["timeouts"] == {"request": "0s", "backendRequest": "0s"}
    for c, v in docs.items():
        assert v["tenantName"] == "" and v["replicaCount"] == 1
        assert v["image"] == {"repository": f"nexus-{c}", "tag": "", "pullPolicy": "IfNotPresent"}
        assert v["otel"] == {"endpoint": "http://otel-collector:4318"}
        if CHARTS[c]["hpa"]:
            assert v["autoscaling"]["enabled"] is False


def test_no_secret_material_in_charts():
    for path in (ROOT / "charts").rglob("*"):
        if path.is_file() and "BEGIN" in path.read_text():
            pytest.fail(f"{path} contains key material")


def test_failures(chart):
    bp = CHARTS[chart]["bp"]
    assert helm(chart, sets=[]).returncode != 0, "missing tenantName must fail"
    r = helm(chart, "free.yaml", namespace="tenant-other")
    assert r.returncode != 0 and "tenant-t1" in r.stderr
    r = helm(chart, "free.yaml", sets=["bogusKey=1"])
    assert r.returncode != 0, "unknown top-level key must fail"
    assert helm(chart, "free.yaml", sets=["tenantName=Bad_Name"], name=bp).returncode != 0
    assert helm(chart, "free.yaml", sets=["replicaCount=0"]).returncode != 0


def test_video_rejects_small_participant_cap():
    assert helm("video", "free.yaml", sets=["maxParticipants=1"]).returncode != 0
    assert helm("video", "free.yaml", sets=["maxParticipants=2"]).returncode == 0


def test_search_mounts_no_database_secret():
    # Owner answer QA1-A: search queries messaging and reads no pg-*-app or redis Secret, only the JWT key.
    r = helm("search", "subscription.yaml")
    assert r.returncode == 0, r.stderr
    pod = yaml.safe_load_all(r.stdout)
    deploy = next(d for d in pod if d and d["kind"] == "Deployment")
    assert [v["secret"]["secretName"] for v in deploy["spec"]["template"]["spec"]["volumes"]] == ["search-tls"]
    assert "pg-" not in r.stdout and "redis-auth" not in r.stdout
    assert r.stdout.count("secretKeyRef") == 1
