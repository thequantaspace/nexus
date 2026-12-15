# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0
import json
import os
import pathlib
import subprocess

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
CTX = os.environ.get("KUBE_CONTEXT", "kind-tlm")


def kubectl(*args, stdin=None):
    return subprocess.run(["kubectl", "--context", CTX, *args], input=stdin, capture_output=True, text=True)


def dry_run(doc: dict, namespace: str | None = None):
    """Server-side, strict dry-run of one object. Returns the CompletedProcess."""
    ns = ["-n", namespace] if namespace else []
    return kubectl("apply", "--dry-run=server", "--validate=strict", *ns, "-f", "-", stdin=yaml.safe_dump(doc))


@pytest.fixture(scope="session")
def blueprint_crd():
    """A missing CRD is an error, never a pass."""
    r = kubectl("get", "crd", "serviceblueprints.tlm.quantaspace.com", "-o", "name")
    if r.returncode != 0:
        pytest.fail(f"ServiceBlueprint CRD is not installed on context {CTX}: {r.stderr.strip()}")


@pytest.fixture(scope="session")
def operator_crds():
    """Ensures the generated nexus CRDs exist so CRs can be dry-run against them.

    The CRDs are generated files, so applying them here installs exactly what `make install-operators`
    installs. Nothing is deleted afterwards: another run may be using them.
    """
    files = sorted(ROOT.glob("operators/helm/*/config/crd/bases/*.yaml"))
    assert files, "no generated CRDs: run `make crds`"
    args = [a for f in files for a in ("-f", str(f))]
    r = kubectl("apply", "--server-side", "--force-conflicts", "--field-manager=nexus-tests", *args)
    if r.returncode != 0:
        pytest.fail(f"cannot install generated CRDs on {CTX}: {r.stderr.strip()}")
    return files
