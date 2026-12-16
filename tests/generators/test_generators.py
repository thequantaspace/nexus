# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0
"""8.4: the CRD and RBAC generators, their drift checks, and RBAC coverage of every rendered kind.

Seeded failures run in a scratch copy of the repo pieces the generators read, so the repo stays untouched.
The RBAC tests need the cluster `tlm` (kind -> resource mapping and the ServiceMonitor CRD).
"""
import json
import os
import pathlib
import shutil
import subprocess

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
CTX = os.environ.get("KUBE_CONTEXT", "kind-tlm")
OPERATORS = ["auth", "workspace", "messaging", "realtime-gateway", "notification", "video", "search", "redis", "postgres"]
PRESENT = [o for o in OPERATORS if (ROOT / "charts" / o / "values.schema.json").exists()]
VERBS = ["create", "delete", "get", "list", "patch", "update", "watch"]


def run(*cmd, cwd=None):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


@pytest.fixture
def scratch(tmp_path):
    """A copy of hack/ and charts/auth, plus its generated CRD and role, laid out like the repo."""
    shutil.copytree(ROOT / "hack", tmp_path / "hack")
    shutil.copytree(ROOT / "charts" / "auth", tmp_path / "charts" / "auth")
    shutil.copytree(ROOT / "operators/helm/auth", tmp_path / "operators/helm/auth")
    return tmp_path


def test_crd_check_is_clean_on_the_repo():
    r = run(str(ROOT / "hack/gen-crds.py"), "--check")
    assert r.returncode == 0, r.stdout


def test_crd_check_fails_after_a_schema_change_without_regeneration(scratch):
    gen = str(scratch / "hack/gen-crds.py")
    assert run(gen, "--check").returncode == 0
    schema = scratch / "charts/auth/values.schema.json"
    doc = json.loads(schema.read_text())
    doc["properties"]["newKnob"] = {"type": "integer"}
    schema.write_text(json.dumps(doc))
    r = run(gen, "--check")
    assert r.returncode == 1 and "DRIFT" in r.stdout
    assert run(gen).returncode == 0 and run(gen, "--check").returncode == 0, "regenerating must clear the drift"


@pytest.mark.parametrize("name", [o for o in PRESENT])
def test_crd_shape(name):
    path = next((ROOT / "operators/helm" / name / "config/crd/bases").glob("nexus.quantaspace.com_*.yaml"))
    crd = yaml.safe_load(path.read_text())
    version = crd["spec"]["versions"][0]
    assert crd["spec"]["group"] == "nexus.quantaspace.com" and crd["spec"]["scope"] == "Namespaced"
    assert version["name"] == "v1alpha1" and version["subresources"] == {"status": {}}
    assert [c["name"] for c in version["additionalPrinterColumns"]] == ["Deployed", "Reason"]
    props = version["schema"]["openAPIV3Schema"]["properties"]
    assert props["status"]["x-kubernetes-preserve-unknown-fields"] is True

    def walk(node, where):
        assert not {"additionalProperties", "uniqueItems", "$schema"} & set(node), where
        if node.get("type") == "object":
            assert "properties" in node or node.get("x-kubernetes-preserve-unknown-fields"), where
        for k, v in node.get("properties", {}).items():
            walk(v, f"{where}.{k}")
        if "items" in node:
            walk(node["items"], where + "[]")

    walk(props["spec"], "spec")


def kind_resources(chart_dir, name):
    """(group, kind) of every document the chart renders with free and with subscription-shaped values."""
    kinds = set()
    for extra in ([], ["--set", "replicas=3"] if name == "redis" else ["--set", "instances=3"] if name == "postgres" else
                  ["--set", "replicaCount=2", "--set", "podDisruptionBudget.enabled=true", "--set", "podAntiAffinity.enabled=true"]
                  + ([] if name == "notification" else ["--set", "autoscaling.enabled=true"])):
        r = run("helm", "template", name, str(chart_dir), "-n", "tenant-t1", "--set", "tenantName=t1", *extra)
        assert r.returncode == 0, r.stderr
        for doc in yaml.safe_load_all(r.stdout):
            if doc:
                group = doc["apiVersion"].split("/")[0] if "/" in doc["apiVersion"] else ""
                kinds.add((group, doc["kind"]))
    return kinds


def resource_of(group, kind):
    r = run("kubectl", "--context", CTX, "api-resources", f"--api-group={group}", "--no-headers")
    assert r.returncode == 0, r.stderr
    for line in r.stdout.splitlines():
        cols = line.split()
        if cols[-1] == kind:
            return cols[0]
    pytest.fail(f"no resource for {kind} in group {group!r} on {CTX}")


def uncovered(role, chart_dir, name):
    rules = {(g, r): set(rule["verbs"]) for rule in role["rules"] for g in rule["apiGroups"] for r in rule["resources"]}
    out = []
    for group, kind in sorted(kind_resources(chart_dir, name)):
        res = resource_of(group, kind)
        if not set(VERBS) <= rules.get((group, res), set()):
            out.append(f"{group or 'core'}/{res}")
    return out


@pytest.mark.parametrize("name", PRESENT)
def test_every_rendered_kind_has_a_rule(name):
    role = yaml.safe_load((ROOT / "operators/helm" / name / "config/rbac/role.yaml").read_text())
    assert uncovered(role, ROOT / "charts" / name, name) == []


@pytest.mark.parametrize("name", PRESENT)
def test_role_grants_nothing_beyond_the_rendered_kinds_and_the_base(name):
    role = yaml.safe_load((ROOT / "operators/helm" / name / "config/rbac/role.yaml").read_text())
    granted = {(g, r) for rule in role["rules"] for g in rule["apiGroups"] for r in rule["resources"]}
    base = {("", "namespaces"), ("", "events"), ("", "secrets")}
    own = {(g, r) for g, r in granted if g == "nexus.quantaspace.com"}
    rendered = {(g, resource_of(g, k)) for g, k in kind_resources(ROOT / "charts" / name, name)}
    assert granted - base - own - rendered == set()


@pytest.mark.parametrize("name", PRESENT)
def test_role_is_minimal(name):
    role = yaml.safe_load((ROOT / "operators/helm" / name / "config/rbac/role.yaml").read_text())
    pairs = {(g, r) for rule in role["rules"] for g in rule["apiGroups"] for r in rule["resources"]}
    assert not {r for _, r in pairs} & {"pods", "persistentvolumeclaims", "daemonsets", "replicasets", "services/finalizers"}
    assert all("*" not in rule[k][i] for rule in role["rules"] for k in ("apiGroups", "resources", "verbs") for i in range(len(rule[k])))
    assert ("", "secrets") in pairs and ("", "namespaces") in pairs and ("", "events") in pairs
    cnpg = {g for g, _ in pairs if g == "postgresql.cnpg.io"}
    assert bool(cnpg) == (name == "postgres")
    kind_rule = [r for r in role["rules"] if "nexus.quantaspace.com" in r["apiGroups"]]
    assert len(kind_rule) == 1 and len(kind_rule[0]["resources"]) == 3


def test_rbac_check_is_clean_on_the_repo():
    for name in PRESENT:
        r = run(str(ROOT / "hack/gen-operator-rbac.sh"), "--check", name)
        assert r.returncode == 0, r.stdout + r.stderr


def test_a_template_kind_without_a_rule_is_caught(scratch):
    """Seeded failure: a new rendered kind with no rule fails coverage and the drift check."""
    extra = scratch / "charts/auth/templates/extra.yaml"
    extra.write_text(
        "apiVersion: v1\nkind: PersistentVolumeClaim\nmetadata:\n  name: x\n"
        "  labels:\n    tlm.quantaspace.com/tenant: t1\nspec:\n  accessModes: [ReadWriteOnce]\n  resources:\n    requests:\n      storage: 1Mi\n")
    role = yaml.safe_load((scratch / "operators/helm/auth/config/rbac/role.yaml").read_text())
    assert uncovered(role, scratch / "charts/auth", "auth") == ["core/persistentvolumeclaims"]
    r = run(str(scratch / "hack/gen-operator-rbac.sh"), "--check", "auth")
    assert r.returncode == 1 and "DRIFT" in r.stderr
