# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0
"""Review finding 4: no hook password in operator logs or in anything the suite writes, and no script prints the
release record. Plus the brief 8.1 step 7 rerun of hack/install-operators.sh."""
import os
import pathlib
import re
import subprocess

from nx import OPERATORS, OPERATOR_NS, REC, ROOT, SECRETS, kc, kj

S = "hygiene"
EVIDENCE = ROOT / ".verification" / "m05-helm-operators"
# The commands that print a release's hooks or everything. Built in pieces so this file does not match itself.
PRINTS_RELEASE = re.compile(r"helm\b[^\n|;]*\bget\s+(" + "hooks" + "|" + "all" + r")\b")


def leaks_in_text(text: str) -> int:
    return sum(text.count(v) for v in SECRETS.values)


def check_logs(require=True):
    n = len(SECRETS.values)
    if n == 0 and not require:
        return
    if n == 0:
        REC.check(S, "hook passwords collected for the scan", False, "none read; the scan would prove nothing")
        return
    bad, size = [], 0
    targets = [(OPERATOR_NS, d) for d in OPERATORS.values()] + [("cnpg-system", "cnpg-controller-manager")]
    for ns, d in targets:
        p = kc("-n", ns, "logs", f"deploy/{d}", "--all-containers", check=False)
        size += len(p.stdout)
        if leaks_in_text(p.stdout):
            bad.append(d)
    REC.check(S, f"no hook password in operator logs ({len(OPERATORS)} operators and cnpg, {size} bytes, {n} passwords)", not bad, ",".join(bad))


def check_output():
    text = "\n".join(REC.lines)
    REC.check(S, "no hook password in the suite's own output", not leaks_in_text(text), f"{len(text)} bytes scanned")
    bad = [p.name for p in EVIDENCE.glob("*") if p.is_file() and leaks_in_text(p.read_text(errors="ignore"))]
    REC.check(S, "no hook password in the evidence files", not bad, ",".join(bad))


def check_scripts():
    files = [p for d in ("tests", "hack") for p in (ROOT / d).rglob("*")
             if p.is_file() and not {".venv", "__pycache__", "node_modules"} & set(p.parts)
             and p.suffix in (".py", ".sh", ".txt", ".md", ".yaml", "")] + [ROOT / "Makefile"]
    own = {pathlib.Path(__file__).resolve()}
    hits = [f"{p.relative_to(ROOT)}:{i}" for p in files if p.resolve() not in own for i, l in enumerate(p.read_text(errors="ignore").splitlines(), 1)
            if PRINTS_RELEASE.search(l)]
    # Evidence logs record each command we ran as a line starting with "$ ". Only those lines count: upstream
    # chart notes (for example Envoy Gateway's indented "  $ helm get all eg") suggest commands nobody ran,
    # and check_output already proves no password value reached the evidence.
    hits += [f"evidence/{p.name}:{i}" for p in EVIDENCE.glob("*.txt") for i, l in enumerate(p.read_text(errors="ignore").splitlines(), 1)
             if l.startswith("$ ") and PRINTS_RELEASE.search(l)]
    REC.check(S, f"no script or evidence prints the release hooks ({len(files)} files scanned)", not hits, ",".join(hits[:8]))


def operator_state() -> dict:
    out = {}
    for d in OPERATORS.values():
        rs = kj("-n", OPERATOR_NS, "get", "rs")["items"]
        out[d] = sorted(o["metadata"]["uid"] for o in rs if o["metadata"]["name"].startswith(d + "-"))
        dep = kj("-n", OPERATOR_NS, "get", "deploy", d)["metadata"]
        out[d + "/generation"] = dep["generation"]
    return out


def check_install_rerun():
    if os.environ.get("SKIP_INSTALL_RERUN"):
        REC.log(S, "install-operators rerun skipped (SKIP_INSTALL_RERUN)")
        return
    before = operator_state()
    p = subprocess.run([str(ROOT / "hack" / "install-operators.sh")], capture_output=True, text=True, timeout=1500)
    REC.log(S, "install-operators.sh rerun tail: " + " | ".join(p.stdout.strip().splitlines()[-3:] + p.stderr.strip().splitlines()[-2:])[:400])
    after = operator_state()
    REC.check(S, "hack/install-operators.sh rerun exits 0", p.returncode == 0, f"rc={p.returncode}")
    for d in OPERATORS.values():
        REC.check(S, f"install rerun changes nothing: {d}", before[d] == after[d] and before[d + "/generation"] == after[d + "/generation"],
                  f"ReplicaSets {len(before[d])} -> {len(after[d])}")
