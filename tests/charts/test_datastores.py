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
"""Render tests for the two data-store charts (redis, postgres): what a tenant namespace would receive."""
import pathlib
import subprocess

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
STORES = {"redis": "redis", "postgres": "postgres"}
TENANT_LABEL = "tlm.quantaspace.com/tenant"
APPS = ["auth", "workspace", "messaging"]
SECRET_KEYS = {"username", "password", "host", "port", "database"}


def helm(chart, sets=(), namespace="tenant-t1", tenant="t1"):
    cmd = ["helm", "template", chart, str(ROOT / "charts" / chart), "-n", namespace]
    if tenant:
        cmd += ["--set", f"tenantName={tenant}"]
    for s in sets:
        cmd += ["--set", s]
    return subprocess.run(cmd, capture_output=True, text=True)


def render(chart, sets=()):
    r = helm(chart, sets)
    assert r.returncode == 0, r.stderr
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def of_kind(docs, kind):
    return {d["metadata"]["name"]: d for d in docs if d["kind"] == kind}


def hook_secrets(docs):
    return of_kind(docs, "Secret")


@pytest.mark.parametrize("chart", STORES)
def test_every_secret_is_a_kept_pre_install_hook(chart):
    secrets = hook_secrets(render(chart))
    assert secrets
    for name, s in secrets.items():
        a = s["metadata"]["annotations"]
        assert a["helm.sh/hook"] == "pre-install", name
        assert a["helm.sh/resource-policy"] == "keep", name


@pytest.mark.parametrize("chart", STORES)
def test_tenant_and_instance_labels_on_every_object(chart):
    for d in render(chart):
        labels = d["metadata"]["labels"]
        assert labels[TENANT_LABEL] == "t1", d["kind"]
        assert labels["app.kubernetes.io/instance"] == chart, d["kind"]


@pytest.mark.parametrize("chart", STORES)
def test_failures(chart):
    assert helm(chart, tenant=None).returncode != 0, "missing tenantName must fail"
    r = helm(chart, namespace="tenant-other")
    assert r.returncode != 0 and "tenant-t1" in r.stderr
    assert helm(chart, sets=["bogusKey=1"]).returncode != 0, "unknown key must fail"
    assert helm(chart, sets=["tenantName=Bad_Name"]).returncode != 0


# redis

def redis_sts(sets=()):
    docs = render("redis", sets)
    return of_kind(docs, "StatefulSet")["redis"], docs


def test_redis_secret_has_password_host_port():
    s = hook_secrets(render("redis"))["redis-auth"]
    assert set(s["stringData"]) == {"password", "host", "port"}
    assert s["stringData"]["host"] == "redis" and s["stringData"]["port"] == "6379"
    assert len(s["stringData"]["password"]) >= 32


def test_redis_secret_name_follows_values():
    assert set(hook_secrets(render("redis", ["auth.existingSecret=my-auth"]))) == {"my-auth"}


def test_redis_serves_tls_only():
    docs = render("redis")
    conf = of_kind(docs, "ConfigMap")["redis-config"]["data"]
    text = "\n".join(conf.values())
    assert "port 0" in text and "tls-port 6379" in text
    assert "tls-auth-clients yes" in text and "tls-replication yes" in text
    assert "appendonly no" in text and "maxmemory-policy noeviction" in text
    svc = of_kind(docs, "Service")
    assert [p["port"] for p in svc["redis"]["spec"]["ports"]] == [6379]


def test_redis_has_no_pvc_and_no_plaintext_password():
    sts, docs = redis_sts()
    assert "volumeClaimTemplates" not in sts["spec"]
    assert "PersistentVolumeClaim" not in {d["kind"] for d in docs}
    c = sts["spec"]["template"]["spec"]["containers"]
    for container in c:
        assert "password" not in " ".join(container.get("args", []) + container.get("command", [])).lower().replace("redis_password", "")
        for e in container.get("env", []):
            assert "value" not in e, f"{e['name']} must come from the Secret"


def test_redis_exporter_sidecar():
    sts, _ = redis_sts()
    names = [c["name"] for c in sts["spec"]["template"]["spec"]["containers"]]
    assert names == ["redis", "exporter"]
    exporter = sts["spec"]["template"]["spec"]["containers"][1]
    assert exporter["ports"] == [{"name": "metrics", "containerPort": 9121}]
    assert "@sha256:" in exporter["image"]


def test_redis_pod_security_is_restricted():
    sts, _ = redis_sts()
    pod = sts["spec"]["template"]["spec"]
    sc = pod["securityContext"]
    assert sc["runAsNonRoot"] is True and sc["runAsUser"] == 999 and sc["seccompProfile"] == {"type": "RuntimeDefault"}
    assert pod["automountServiceAccountToken"] is False and pod["serviceAccountName"] == "redis"
    for c in pod["containers"]:
        cs = c["securityContext"]
        assert cs["allowPrivilegeEscalation"] is False and cs["readOnlyRootFilesystem"] is True
        assert cs["capabilities"] == {"drop": ["ALL"]}
        assert c["resources"]["limits"]["memory"] and c["resources"]["requests"]["cpu"]
        assert "@sha256:" in c["image"]
    assert "hostNetwork" not in pod and "privileged" not in str(pod)


@pytest.mark.parametrize("n", [1, 3])
def test_redis_replicas_and_primary_service(n):
    sts, docs = redis_sts([f"replicas={n}"])
    assert sts["spec"]["replicas"] == n
    svc = of_kind(docs, "Service")
    assert svc["redis"]["spec"]["selector"]["statefulset.kubernetes.io/pod-name"] == "redis-0"
    head = svc["redis-headless"]["spec"]
    assert head["clusterIP"] == "None" and head["publishNotReadyAddresses"] is True
    assert {p["port"] for p in head["ports"]} == {6379, 9121}


def test_redis_servicemonitor_scrapes_exporter_with_tenant():
    docs = render("redis")
    sm = of_kind(docs, "ServiceMonitor")["redis"]
    assert [e["port"] for e in sm["spec"]["endpoints"]] == ["metrics"]
    rel = sm["spec"]["endpoints"][0]["relabelings"]
    assert {"sourceLabels": ["__meta_kubernetes_pod_label_tlm_quantaspace_com_tenant"], "targetLabel": "tenant"} in rel
    head = of_kind(docs, "Service")["redis-headless"]
    assert sm["spec"]["selector"]["matchLabels"].items() <= head["metadata"]["labels"].items()
    assert "metrics" in {p["name"] for p in head["spec"]["ports"]}
    assert helm("redis", tenant=None).returncode != 0


@pytest.mark.parametrize("bad", ["replicas=0", "replicas=6", "auth.existingSecret=Bad_Name"])
def test_redis_schema_rejects(bad):
    assert helm("redis", sets=[bad]).returncode != 0


# postgres

def test_postgres_objects():
    docs = render("postgres")
    assert sorted(d["kind"] for d in docs) == ["Cluster"] + ["Database"] * 3 + ["Secret"] * 3
    assert set(of_kind(docs, "Cluster")) == {"postgres-db"}, "the Cluster must not be named postgres (5.4)"


def test_postgres_secrets():
    secrets = hook_secrets(render("postgres"))
    assert set(secrets) == {f"pg-{a}-app" for a in APPS}
    for app, name in zip(APPS, sorted(secrets, key=lambda n: APPS.index(n[3:-4]))):
        s = secrets[name]
        assert s["type"] == "kubernetes.io/basic-auth"
        assert set(s["stringData"]) == SECRET_KEYS
        d = s["stringData"]
        assert d["username"] == app and d["database"] == app
        assert d["host"] == "postgres-db-rw" and d["port"] == "5432"
        assert len(d["password"]) >= 32
        assert s["metadata"]["labels"]["cnpg.io/reload"] == "true"
        assert s["metadata"]["annotations"]["helm.sh/hook-weight"] == "-10"
    assert len({s["stringData"]["password"] for s in secrets.values()}) == 3


def cluster(sets=()):
    return of_kind(render("postgres", sets), "Cluster")["postgres-db"]["spec"]


def test_postgres_managed_roles_reference_the_secrets():
    roles = cluster()["managed"]["roles"]
    assert roles == [{"name": a, "ensure": "present", "login": True, "passwordSecret": {"name": f"pg-{a}-app"}} for a in APPS]


def test_postgres_pg_hba_isolates_each_app():
    hba = cluster()["postgresql"]["pg_hba"]
    expected = []
    for a in APPS:
        expected += [f"hostssl {a} {a} all scram-sha-256", f"host {a} all all reject"]
    assert hba == expected


def test_postgres_inherited_metadata_carries_tenant_and_instance():
    labels = cluster()["inheritedMetadata"]["labels"]
    assert labels == {TENANT_LABEL: "t1", "app.kubernetes.io/instance": "postgres", "app.kubernetes.io/name": "postgres"}


def test_postgres_cluster_sizing_and_security_surface():
    c = cluster(["instances=3"])
    assert c["instances"] == 3 and c["storage"]["size"] == "1Gi"
    assert "@sha256:" in c["imageName"]
    assert c["resources"]["requests"] and c["resources"]["limits"]
    assert "walStorage" not in c, "a WAL volume would double the PVC count"
    assert "enableSuperuserAccess" not in c or c["enableSuperuserAccess"] is False


def test_postgres_databases_are_owned_and_retained():
    dbs = of_kind(render("postgres"), "Database")
    assert set(dbs) == {f"postgres-db-{a}" for a in APPS}
    for a in APPS:
        s = dbs[f"postgres-db-{a}"]["spec"]
        assert s["cluster"] == {"name": "postgres-db"} and s["name"] == a and s["owner"] == a
        assert s["databaseReclaimPolicy"] == "retain"


def test_postgres_apps_drive_the_lists():
    docs = render("postgres", ["apps={auth,billing}"])
    assert set(hook_secrets(docs)) == {"pg-auth-app", "pg-billing-app"}
    assert set(of_kind(docs, "Database")) == {"postgres-db-auth", "postgres-db-billing"}
    spec = of_kind(docs, "Cluster")["postgres-db"]["spec"]
    assert [r["name"] for r in spec["managed"]["roles"]] == ["auth", "billing"]
    assert len(spec["postgresql"]["pg_hba"]) == 4


@pytest.mark.parametrize("apps", ["{auth,auth}", "{Bad}", "{}", "{a,b,c,d,e,f,g,h,i}"])
def test_postgres_rejects_bad_apps(apps):
    assert helm("postgres", sets=[f"apps={apps}"]).returncode != 0


@pytest.mark.parametrize("bad", ["instances=0", "instances=4", "storage.size=1GB", "sharedBuffers=64", "image=postgres:19"])
def test_postgres_schema_rejects(bad):
    assert helm("postgres", sets=[bad]).returncode != 0


def test_redis_pods_carry_the_service_label_outside_the_selector():
    sts, _ = redis_sts()
    assert sts["spec"]["template"]["metadata"]["labels"]["tlm.quantaspace.com/service"] == "redis"
    assert "tlm.quantaspace.com/service" not in sts["spec"]["selector"]["matchLabels"]


# Addendum A: the service charts read these Secrets only through secretKeyRefs.

SERVICE_CHARTS = {"auth": "auth", "workspace": "workspace", "messaging": "messaging",
                  "realtime-gateway": "realtime-gateway", "notification": "notification", "video": "video-calls",
                  "search": "search"}


def secret_refs(chart, release):
    cmd = ["helm", "template", release, str(ROOT / "charts" / chart), "-n", "tenant-t1", "--set", "tenantName=t1"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    dep = next(d for d in yaml.safe_load_all(r.stdout) if d and d["kind"] == "Deployment")
    env = dep["spec"]["template"]["spec"]["containers"][0]["env"]
    return {(e["valueFrom"]["secretKeyRef"]["name"], e["valueFrom"]["secretKeyRef"]["key"])
            for e in env if "secretKeyRef" in e.get("valueFrom", {})}


def test_service_secret_refs_match_the_store_secrets():
    created = {(name, key) for chart in STORES for name, s in hook_secrets(render(chart)).items() for key in s["stringData"]}
    created.add(("auth-jwt", "JWT_SECRET"))  # the tenant operator creates it from auth's generatedSecrets
    for chart, release in SERVICE_CHARTS.items():
        refs = secret_refs(chart, release)
        assert refs <= created, (chart, refs - created)
        if chart not in {"notification"}:
            assert ("auth-jwt", "JWT_SECRET") in refs, chart
    assert {n for n, _ in secret_refs("workspace", "workspace")} == {"auth-jwt", "pg-workspace-app"}
    assert {n for n, _ in secret_refs("messaging", "messaging")} == {"auth-jwt", "pg-messaging-app"}
    assert {n for n, _ in secret_refs("video", "video-calls")} == {"auth-jwt", "redis-auth"}
    assert {n for n, _ in secret_refs("search", "search")} == {"auth-jwt"}
