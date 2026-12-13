# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0
"""8.2: every blueprint passes a server-side dry-run, the negative controls fail, and D32/D33 hold."""
import copy
import re

import pytest
import yaml

from conftest import ROOT, dry_run
from resolver import load, load_blueprints

FILES = sorted((ROOT / "blueprints").glob("*.yaml"))
EXPECTED = {"postgres", "redis", "auth", "workspace", "messaging", "realtime-gateway", "notification", "video-calls"}
SERVICES = EXPECTED - {"postgres", "redis"}

# D33: the only routes. Everything else (auth POST /users and GET /validate, realtime-gateway
# POST /publish, all of notification, the 9090 port) has none.
ROUTES = {
    "auth": [("/login", "Exact"), ("/setup", "Exact")],
    "workspace": [("/channels", "Exact"), ("/channels/[^/]+/members", "RegularExpression"), ("/members", "Exact")],
    "messaging": [("/messages", "Exact"), ("/channels/[^/]+/messages", "RegularExpression")],
    "realtime-gateway": [("/ws", "Exact")],
    "video-calls": [("/rooms", "PathPrefix")],
}


def test_the_eight_files_exist():
    assert {p.stem for p in FILES} == EXPECTED
    assert {d["metadata"]["name"] for d in load_blueprints().values()} == EXPECTED


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.stem)
def test_server_dry_run_accepts(blueprint_crd, path):
    r = dry_run(yaml.safe_load(path.read_text()))
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.stem)
def test_apache_header_and_file_name(path):
    assert path.read_text().startswith("# Copyright 2026 The Nexus Authors\n# SPDX-License-Identifier: Apache-2.0\n")
    assert yaml.safe_load(path.read_text())["metadata"]["name"] == path.stem


def mutated(name, edit):
    doc = copy.deepcopy(load_blueprints()[name])
    # A new name makes the apply a create: against an installed blueprint, apply would merge the
    # mutation into the live object and accept a removed field.
    doc["metadata"]["name"] = "negative-control"
    edit(doc)
    return doc


NEGATIVE = {
    "regex path starting with ^": lambda d: d["spec"]["ingress"].__setitem__(1, {"path": "^/channels/[^/]+/members", "pathType": "RegularExpression", "servicePort": 8443}),
    "unknown pathType": lambda d: d["spec"]["ingress"][0].__setitem__("pathType", "Glob"),
    "missing readiness": lambda d: d["spec"].pop("readiness"),
}


@pytest.mark.parametrize("control", NEGATIVE)
def test_negative_controls_fail(blueprint_crd, control):
    r = dry_run(mutated("workspace", NEGATIVE[control]))
    assert r.returncode != 0, f"{control} was accepted"


def test_control_baseline_is_accepted(blueprint_crd):
    assert dry_run(mutated("workspace", lambda d: None)).returncode == 0


def test_routes_follow_decision_33():
    blueprints = load_blueprints()
    for name, bp in blueprints.items():
        got = [(i["path"], i["pathType"]) for i in bp["spec"].get("ingress", [])]
        assert got == ROUTES.get(name, []), name
        assert all(i["servicePort"] == 8443 for i in bp["spec"].get("ingress", [])), name
        for path, kind in got:
            assert path.startswith("/")
            assert (kind == "RegularExpression") == ("[" in path), name


def test_pdb_and_anti_affinity_map_from_plan_pdb():
    blueprints = load_blueprints()
    for name in SERVICES:
        vm = blueprints[name]["spec"]["valueMapping"]
        assert vm["podDisruptionBudget"] == "plan.pdb" and vm["podAntiAffinity"] == "plan.pdb", name
    assert "autoscaling" not in blueprints["notification"]["spec"]["valueMapping"]


def test_plan_table_keys_are_the_chart_keys():
    plans = load("plans.yaml")
    for plan, row in plans.items():
        assert set(row["pdb"]) == {"enabled"}, plan
    assert set(plans["subscription"]["autoscaling"]) == {"enabled", "minReplicas", "maxReplicas", "targetCPUUtilizationPercentage"}


def test_dependency_graph_is_acyclic_and_known():
    blueprints = load_blueprints()
    seen: dict[str, int] = {}

    def visit(n):
        assert seen.get(n) != 1, f"cycle at {n}"
        if n in seen:
            return
        seen[n] = 1
        for d in blueprints[n]["spec"].get("dependsOn", []):
            assert d in blueprints, f"{n} depends on unknown {d}"
            visit(d)
        seen[n] = 2

    for n in blueprints:
        visit(n)


def test_no_secret_material():
    for p in FILES:
        assert not re.search(r"BEGIN|password:", p.read_text())
