#!/usr/bin/env python3
"""Record an end-to-end (Playwright) fail-proof once, for the fail-proof gate to accept without re-running it.

  e2e-proof.py --task-dir DIR --unit U [--test-name NAME]

For each Playwright proof in units/<U>/proofs.json (all, or the one named) whose record is missing or stale:
run its command at HEAD on a clean tree (it must report 1 passed, 0 failed), apply the mutation, run it again
(it must report a failure), restore the file byte for byte, and write units/<U>/e2e-proofs/<key>.json with both
outcomes, the commit, and the git blobs of the spec and the mutated file. The gate re-checks those blobs at HEAD.
A run may take most of an hour (the stack boots in Docker): run it detached. The command names one spec and
filters to one test (`-g`); never a whole suite.
"""
import argparse
import datetime
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "gates"))
_loader = importlib.machinery.SourceFileLoader("fail_proof", os.path.join(HERE, "gates", "fail-proof"))
_spec = importlib.util.spec_from_loader("fail_proof", _loader)
fp = importlib.util.module_from_spec(_spec)
_loader.exec_module(fp)
E2E_TIMEOUT = 3600


def run(cmd, wt):
    fp.TIMEOUT = E2E_TIMEOUT
    code, out = fp.execute(["bash", "-c", cmd], wt)
    return code, out


def record(task_dir, unit, wt, proof, logs):
    who = f"{proof['test_file']} `{proof['test_name']}`"
    _, why = fp.bad_command(proof)
    if why:
        return f"{who}: {why}"
    m = proof["mutation"]
    path = os.path.join(wt, m["file"])
    with open(path, "rb") as fh:
        original = fh.read()
    lines = original.decode("utf-8").split("\n")
    at = fp.spans(lines, m["original"].split("\n"))
    if len(at) != 1:
        return f"{who}: the proof's original occurs {len(at)} times in {m['file']}: it must occur exactly once"
    key = fp.record_key(proof)
    if "e2e:host" in proof["command"]:
        try:
            with open(os.path.join(wt, "package.json")) as fh:
                has_host = "e2e:host" in (json.load(fh).get("scripts") or {})
        except (OSError, ValueError):
            has_host = False
        if not has_host:
            return (f"{who}: this worktree's base predates the host runner (no `e2e:host` script in package.json): "
                    "use the containerized command, or rebase the unit onto a newer base")
    code, out = run(proof["command"], wt)
    with open(os.path.join(logs, f"{key}.before.log"), "w") as fh:
        fh.write(out)
    if code == 2 and "e2e:host" in proof["command"]:
        # The host runner refuses what it cannot serve (a Clerk-gated or visual project, a missing prerequisite,
        # another host run from this worktree) with exit 2 and the containerized command for the same arguments.
        return (f"{who}: the host runner refused it (exit 2); use the containerized command it names, or covered_by "
                f"when no local lane can run it:\n{fp.tail(out)}")
    before = fp.outcome(code, out, e2e=True)
    if isinstance(before, str) or before[:2] != (1, 0):
        return f"{who}: unmutated run must report 1 passed and 0 failed: {before if isinstance(before, str) else before[2]}"
    idx, span = at[0], m["original"].split("\n")
    cr = "\r" if lines[idx].endswith("\r") else ""
    lines[idx:idx + len(span)] = [r + cr for r in m["replacement"].split("\n")]
    try:
        with open(path, "wb") as fh:
            fh.write("\n".join(lines).encode("utf-8"))
        code, out = run(proof["command"], wt)
    finally:
        with open(path, "wb") as fh:
            fh.write(original)
    with open(os.path.join(logs, f"{key}.after.log"), "w") as fh:
        fh.write(out)
    after = fp.outcome(code, out, e2e=True)
    if fp.dirty(wt):
        return f"{who}: the tree is not clean after the proof: {fp.dirty(wt)[0]}"
    if isinstance(after, str):
        return f"{who}: mutated run {after}"
    if after[1] < 1:
        return f"{who}: stays green with {m['file']} mutated: `{after[2]}`"
    rec = {"test_file": proof["test_file"], "test_name": proof["test_name"], "command": proof["command"],
           "commit": fp.git(wt, "rev-parse", "HEAD").strip(), "blobs": fp.blobs(wt, proof),
           "before": list(before), "after": list(after),
           "at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "logs": [f"{key}.before.log", f"{key}.after.log"]}
    with open(os.path.join(logs, key + ".json"), "w") as fh:
        json.dump(rec, fh, indent=2)
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--task-dir", required=True)
    ap.add_argument("--unit", required=True)
    ap.add_argument("--test-name")
    a = ap.parse_args()
    with open(os.path.join(a.task_dir, "state.json")) as fh:
        u = next(x for x in json.load(fh)["units"] if x["id"] == a.unit)
    wt = u["worktree"]
    if fp.dirty(wt):
        sys.exit(f"{fp.dirty(wt)[0]}: proofs run only on a clean tree")
    with open(os.path.join(a.task_dir, "units", a.unit, "proofs.json")) as fh:
        proofs = [p for p in json.load(fh)["proofs"] if fp.is_e2e(p)]
    if a.test_name:
        proofs = [p for p in proofs if p["test_name"] == a.test_name]
    if not proofs:
        sys.exit("no end-to-end proof in proofs.json" + (f" named {a.test_name!r}" if a.test_name else ""))
    logs = os.path.join(a.task_dir, "units", a.unit, fp.RECORDS)
    os.makedirs(logs, exist_ok=True)
    failed = 0
    for p in proofs:
        if not fp.check_record(a.task_dir, a.unit, wt, p):
            print(f"current {p['test_file']} `{p['test_name']}`")
            continue
        why = record(a.task_dir, a.unit, wt, p, logs)
        failed += bool(why)
        print(f"FAIL {why}" if why else f"OK recorded {p['test_file']} `{p['test_name']}`")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
