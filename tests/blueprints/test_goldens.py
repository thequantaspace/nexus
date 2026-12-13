# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0
"""8.3: the resolved child CR specs are valid against the chart schema, render, and pass the generated CRD."""
import copy
import json
import subprocess

import jsonschema
import pytest
import yaml

from conftest import ROOT, dry_run
from resolver import GOLDEN, all_goldens, load, load_blueprints, render, resolve

BLUEPRINTS = load_blueprints()
GOLDENS = all_goldens()
# blueprint name -> chart directory
CHART = {"video-calls": "video"}


def chart_dir(bp_name):
    return ROOT / "charts" / CHART.get(bp_name, bp_name)


def split(name):
    bp = next(b for b in sorted(BLUEPRINTS, key=len, reverse=True) if name.startswith(b + "-"))
    return bp, name[len(bp) + 1:]


def need_chart(bp_name):
    if not (chart_dir(bp_name) / "values.schema.json").exists():
        pytest.skip(f"charts/{chart_dir(bp_name).name}/values.schema.json does not exist yet (waits on the data-store charts)")


def schema_errors(bp_name, spec):
    schema = json.loads((chart_dir(bp_name) / "values.schema.json").read_text())
    return [e.message for e in jsonschema.Draft7Validator(schema, format_checker=jsonschema.FormatChecker()).iter_errors(spec)]


def helm_template(bp_name, spec):
    cmd = ["helm", "template", bp_name, str(chart_dir(bp_name)), "-n", f"tenant-{spec['tenantName']}" if "tenantName" in spec else "tenant-t1"]
    for k, v in spec.items():
        cmd += ["--set-json", f"{k}={json.dumps(v)}"]
    return subprocess.run(cmd, capture_output=True, text=True)


def cr(bp_name, spec):
    target = BLUEPRINTS[bp_name]["spec"]["target"]
    return {"apiVersion": target["apiVersion"], "kind": target["kind"], "metadata": {"name": bp_name}, "spec": spec}


def test_goldens_on_disk_are_current():
    on_disk = {p.stem: p.read_text() for p in GOLDEN.glob("*.yaml")}
    assert on_disk == {n: render(s) for n, s in GOLDENS.items()}, "run `make goldens`"


def test_video_is_only_resolved_where_enabled():
    assert {split(n)[1] for n in GOLDENS if split(n)[0] == "video-calls"} == {"subscription-video", "subscription-video100"}
    assert GOLDENS["video-calls-subscription-video"]["maxParticipants"] == 50
    assert GOLDENS["video-calls-subscription-video100"]["maxParticipants"] == 100
    assert GOLDENS["workspace-subscription-cross"]["features"] == {"crossTenantCommunication": True}
    assert GOLDENS["workspace-free"]["features"] == {"crossTenantCommunication": False}


@pytest.mark.parametrize("name", sorted(GOLDENS))
def test_schema_and_render(name):
    bp, _ = split(name)
    need_chart(bp)
    assert schema_errors(bp, GOLDENS[name]) == []
    r = helm_template(bp, GOLDENS[name])
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("name", sorted(GOLDENS))
def test_server_dry_run_against_generated_crd(operator_crds, name):
    bp, _ = split(name)
    if not list((chart_dir(bp).parent.parent / "operators/helm" / chart_dir(bp).name / "config/crd/bases").glob("*.yaml")):
        pytest.skip(f"no generated CRD for {bp} yet (waits on charts/{chart_dir(bp).name}/values.schema.json)")
    r = dry_run(cr(bp, GOLDENS[name]), namespace="default")
    assert r.returncode == 0, r.stderr


def seeded(name, how):
    bp, fixture = split(name)
    doc = copy.deepcopy(BLUEPRINTS[bp])
    vm = doc["spec"]["valueMapping"]
    plans = copy.deepcopy(load("plans.yaml"))
    if how == "misspelled key":
        vm["replicaCout"] = vm.pop("replicaCount")
    elif how == "string for an integer":
        plans["subscription"]["replicas"] = plans["free"]["replicas"] = "two"
    elif how == "extra key in plan.pdb":
        plans["subscription"]["pdb"]["minAvailable"] = 1
        plans["free"]["pdb"]["minAvailable"] = 1
    return bp, resolve(doc, BLUEPRINTS, load("tenants.yaml")[fixture], plans)


# Every service chart that has a pdb mapping fails each seeded bad mapping, on all three checks.
SERVICE_CASES = [(n, h) for n in ("auth-subscription-cross", "workspace-subscription-cross", "messaging-subscription-cross",
                                  "realtime-gateway-subscription-cross", "notification-subscription-cross",
                                  "video-calls-subscription-video")
                 for h in ("misspelled key", "string for an integer", "extra key in plan.pdb")]


@pytest.mark.parametrize("name,how", SERVICE_CASES)
def test_seeded_bad_mappings_fail_every_check(operator_crds, name, how):
    bp, spec = seeded(name, how)
    assert schema_errors(bp, spec), f"schema accepted {how}"
    assert helm_template(bp, spec).returncode != 0, f"helm render accepted {how}"
    assert dry_run(cr(bp, spec), namespace="default").returncode != 0, f"server dry-run accepted {how}"
