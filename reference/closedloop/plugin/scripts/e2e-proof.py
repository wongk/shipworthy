#!/usr/bin/env python3
"""Record an end-to-end (Playwright) fail-proof once, for the fail-proof gate to accept without re-running it.

  e2e-proof.py --task-dir DIR --unit U [--test-name NAME]
  e2e-proof.py --task-dir DIR --unit U --record-run SPEC -- COMMAND...
  e2e-proof.py --task-dir DIR --unit U --record-run SPEC --not-run REASON

--record-run runs one spec at HEAD on a clean tree (the command must name it) and appends the outcome to
units/<U>/e2e-runs.json (spec, command, commit, passed, failed, Playwright's closing counts), so the PR body's Test
plan can list e2e specs run locally (the repo's PR rules ask for them; ISS-6 put them in PR comments instead).
A failure Playwright lists in another file (a [setup] or [cleanup] project's teardown) is recorded apart from the
spec's own result, and a run that boots no tests is retried once. --not-run records a spec the change touches that
no local lane can run (Clerk-gated, say) with the reason, so the Test plan names it instead of leaving it out.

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
import re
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
    if not os.path.isfile(path):
        return f"{who}: mutation file {m['file']} does not exist"
    if not m["original"].strip():
        return f"{who}: the proof's original is blank: name the guarded code"
    with open(path, "rb") as fh:
        original = fh.read()
    try:
        lines = original.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        return f"{who}: mutation file {m['file']} is not UTF-8 text"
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
    if fp.c.dirty(wt):
        return f"{who}: the tree is not clean after the proof: {fp.c.dirty(wt)[0]}"
    if isinstance(after, str):
        return f"{who}: mutated run {after}"
    if after[1] < 1:
        return f"{who}: stays green with {m['file']} mutated: `{after[2]}`"
    if not fp.ASSERTION_FAILED.search(fp.ANSI.sub("", out)):
        # As the vitest proofs: a mutation that breaks the build or the boot fails every spec on a timeout,
        # proving nothing about what this one checks.
        return (f"{who}: the mutated run fails, but not on an assertion (no assertion failure in its output): make "
                f"the mutation a plausible defect the spec's expect catches\n{fp.tail(out)}")
    rec = {"test_file": proof["test_file"], "test_name": proof["test_name"], "command": proof["command"],
           "commit": fp.c.git(wt, "rev-parse", "HEAD").strip(), "blobs": fp.blobs(wt, proof),
           "before": list(before), "after": list(after),
           "at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "logs": [f"{key}.before.log", f"{key}.after.log"]}
    with open(os.path.join(logs, key + ".json"), "w") as fh:
        json.dump(rec, fh, indent=2)
    return None


RUNS = "e2e-runs.json"
PW_TEST = re.compile(r"^\s+(?:\[([^\]]+)\] › )?(\S+?):\d+:\d+ › (.+?)\s*(?:─+)?\s*$")


def failed_tests(out):
    """[(project, file, title)] Playwright lists under its closing `N failed` and `N flaky` counts."""
    rows, listing = [], False
    for line in fp.ANSI.sub("", out).splitlines():
        m = fp.PW_COUNT.match(line)
        if m:
            listing = m.group(2) in ("failed", "flaky")
            continue
        t = PW_TEST.match(line) if listing else None
        if t:
            rows.append((t.group(1) or "", t.group(2), t.group(3)))
        elif listing and line.strip():
            listing = False
    return rows


def append_run(task_dir, unit, row):
    path = os.path.join(task_dir, "units", unit, RUNS)
    try:
        with open(path) as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        doc = {"runs": []}
    doc["runs"].append(dict(row, at=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
    with open(path, "w") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")


def record_run(task_dir, unit, wt, spec, command):
    """Run one spec and append its outcome to units/<U>/e2e-runs.json; (exit code, message)."""
    if spec not in command:
        return 2, f"the command does not name {spec}: one spec per run, never a lane"
    code, out = run(command, wt)
    res = fp.outcome(code, out, e2e=True)
    if isinstance(res, str) and code is not None:
        # A run that boots no tests (ISS-6: once, beside a Desktop build) is retried once before it counts.
        print(f"{spec}: {res.splitlines()[0]}; retrying once")
        code, out = run(command, wt)
        res = fp.outcome(code, out, e2e=True)
    if isinstance(res, str):
        return 1, f"{spec}: {res}"
    passed, failed, line = res
    # A failure in another file (the [cleanup] project's e2e/teardown.ts, a [setup] project) is not the spec's
    # (ISS-6: a local Clerk 401 in teardown recorded every web spec as failed): recorded apart, and named.
    listed = failed_tests(out)
    outside = [f"[{p}] {f} › {t}" if p else f"{f} › {t}" for p, f, t in listed if not spec.endswith(f)
               and not f.endswith(spec)]
    if outside and len(listed) == failed:
        failed -= len(outside)
        line = (f"the spec: {failed} failed; {len(outside)} failed outside it (setup or teardown: "
                f"{'; '.join(outside[:3])}); Playwright: {line}")
    else:
        outside = []
    commit = fp.c.git(wt, "rev-parse", "HEAD").strip()
    append_run(task_dir, unit, {"spec": spec, "command": command, "commit": commit, "passed": passed, "failed": failed,
                                "outside_failed": outside, "line": line})
    return (0 if failed == 0 and passed > 0 else 1), f"recorded {spec}: {line} at {commit[:12]}"


def main():
    argv = sys.argv[1:]
    command = None
    if "--" in argv:
        i = argv.index("--")
        argv, command = argv[:i], " ".join(argv[i + 1:])
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--task-dir", required=True)
    ap.add_argument("--unit", required=True)
    ap.add_argument("--test-name")
    ap.add_argument("--record-run", metavar="SPEC")
    ap.add_argument("--not-run", metavar="REASON", help="with --record-run: no local lane can run SPEC, and why")
    a = ap.parse_args(argv)
    with open(os.path.join(a.task_dir, "state.json")) as fh:
        u = next(x for x in json.load(fh)["units"] if x["id"] == a.unit)
    wt = u["worktree"]
    if fp.c.dirty(wt):
        sys.exit(f"{fp.c.dirty(wt)[0]}: proofs run only on a clean tree")
    if a.record_run and a.not_run is not None:
        if command or not a.not_run.strip():
            sys.exit("--not-run takes the reason no local lane can run the spec, and no command")
        commit = fp.c.git(wt, "rev-parse", "HEAD").strip()
        append_run(a.task_dir, a.unit, {"spec": a.record_run, "command": None, "commit": commit, "passed": 0,
                                        "failed": 0, "not_run": a.not_run.strip(),
                                        "line": f"not run locally: {a.not_run.strip()}"})
        print(f"OK recorded {a.record_run}: not run locally at {commit[:12]}")
        sys.exit(0)
    if a.record_run:
        if not command:
            sys.exit("--record-run needs the command after --")
        code, msg = record_run(a.task_dir, a.unit, wt, a.record_run, command)
        print(("OK " if code == 0 else "FAIL ") + msg)
        sys.exit(code)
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
