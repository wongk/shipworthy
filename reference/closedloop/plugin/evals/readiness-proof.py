#!/usr/bin/env python3
"""Step 3 proof: replay PRD-4's requirements as they stood before delivery, through the analyst.

Usage:
  readiness-proof.py setup
  readiness-proof.py run   --run r1|r2|r3 [--answers FILE]
  readiness-proof.py score --run r1|r2|r3 --label LABEL
  readiness-proof.py clean

Everything lives under ~/.cache/delivery/proof/prd-4/: the base-commit worktree, the requirement
snapshots, one task dir per run, briefs and run records. `score` copies a run's output into
evals/results/step-3/<run>/<label>/. Judging against the answer key in step-3-requirements.md is manual.
"""
import argparse
import fcntl
import importlib.util
import json
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(PLUGIN, "scripts"))
import closedloop  # noqa: E402

_spec = importlib.util.spec_from_file_location("replan", os.path.join(HERE, "replan-proof.py"))
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)

NAME = "prd-4"
CUTOFF = "2026-10-21T17:30:00Z"  # creation of iss-15-20261021, the first PRD-4 campaign
PRD = "PRD-4"
ISSUES = ["ISS-15", "ISS-16", "ISS-17", "ISS-18", "ISS-19", "ISS-20", "ISS-21", "ISS-22",
          "ISS-23"]
RUNS = {
    "r1": {"mode": "review", "sources": [PRD] + ISSUES},
    "r2": {"mode": "review", "sources": [PRD, "ISS-20"]},
    "r3": {"mode": "author", "sources": [PRD]},
}
H = os.path.join(R.PROOF, NAME)


def meta():
    with open(os.path.join(H, "meta.json")) as fh:
        return json.load(fh)


def cmd_setup(a):
    if os.path.exists(H):
        sys.exit(f"{H} exists; run clean first")
    R.sh("git", "-C", R.REPO, "fetch", "-q", "origin", "main")
    base = R.sh("git", "-C", R.REPO, "rev-list", "-1", "--first-parent", f"--before={CUTOFF}", "origin/main").strip()
    os.makedirs(os.path.join(H, "requirements"))
    wt = os.path.join(H, "repo")
    R.sh("git", "-C", R.REPO, "worktree", "add", "--detach", wt, base)
    cl = closedloop.Client()
    sources = {}
    for slug in [PRD] + ISSUES:
        text, v = R.version_before(cl, slug, CUTOFF)
        path = os.path.join(H, "requirements", f"{slug}.md")
        with open(path, "w") as fh:
            fh.write(text)
        sources[slug] = {"slug": slug, "version": v, "file": path}
    env = dict(os.environ, CBM_CACHE_DIR=os.path.join(H, "cbm"))
    idx = subprocess.run(R.CBM + ["cli", "--quiet", "index_repository"], input=json.dumps({"repo_path": wt}),
                         env=env, capture_output=True, text=True)
    if idx.returncode != 0:
        sys.exit(f"index failed: {idx.stderr[-2000:]}")
    m = {"base": base, "cutoff": CUTOFF, "worktree": wt, "cbm_project": json.loads(idx.stdout)["project"],
         "sources": sources}
    with open(os.path.join(H, "meta.json"), "w") as fh:
        json.dump(m, fh, indent=2)
    print(json.dumps(m, indent=2))


def check_script(name, task):
    path = os.path.join(H, "briefs", f"check-{name}.sh")
    with open(path, "w") as fh:
        fh.write(f"#!/bin/sh\nexec {os.path.join(PLUGIN, 'scripts', 'gates', 'spec-valid')} --task-dir {task}\n")
    os.chmod(path, 0o755)
    return path


def brief_for(m, name, mode, focus, sources, task, **extra):
    """Write the brief for one analyst session whose output goes to <task>/requirements."""
    out = os.path.join(task, "requirements")
    os.makedirs(os.path.join(out, "issues"), exist_ok=True)
    os.makedirs(os.path.join(H, "briefs"), exist_ok=True)
    b = {"task_id": f"{NAME}-{name}", "role": "requirements-analyst", "mode": mode, "focus": focus,
         "sources": sources, "repo_root": m["worktree"], "base_commit": m["base"],
         "cbm_project": m["cbm_project"], "rules": os.path.join(PLUGIN, "references", "requirements.md"),
         "skeletons": {k: os.path.join(PLUGIN, "skeletons", f) for k, f in
                       (("issue", "issue.md"), ("readiness", "readiness.json"))},
         "out_dir": out, "gates": [check_script(name, task)], **extra}
    path = os.path.join(H, "briefs", f"{name}.json")
    with open(path, "w") as fh:
        json.dump(b, fh, indent=2)
    return path, b


def session(m, name, bpath, b, extra_dirs=()):
    """Run one headless analyst session; return its summary line."""
    env = {k: v for k, v in os.environ.items() if k not in R.SECRET_ENV}
    env.update(DELIVERY_MCP_SERVERS="cbm", DELIVERY_CBM_CACHE_DIR=os.path.join(H, "cbm"),
               DELIVERY_MCP_FILE=os.path.join(H, "mcp.json"), MCP_TIMEOUT="180000")
    allowed = ["Read", "Grep", "Glob", "Write", "Edit", "mcp__cbm", "Bash(ls *)", "Bash(wc *)", f"Bash({b['gates'][0]})"]
    cmd = [R.LAUNCHER, "-p", "--agent", "delivery:requirements-analyst", "--model", "opus",
           "--output-format", "json", "--permission-mode", "default",
           "--allowedTools", *allowed, "--disallowedTools", *R.DENY]
    for d in (os.path.dirname(b["out_dir"]), os.path.join(H, "requirements"), os.path.join(H, "briefs"),
              os.path.join(PLUGIN, "references"), os.path.join(PLUGIN, "skeletons"), *extra_dirs):
        cmd += ["--add-dir", d]
    cmd += ["--", f"Your brief is the JSON file {bpath}. Read it and do the work it describes."]
    p = subprocess.run(cmd, cwd=m["worktree"], env=env, capture_output=True, text=True)
    record = os.path.join(H, f"run-{name}.json")
    if os.path.exists(record):
        os.rename(record, record.replace(".json", f".{int(os.path.getmtime(record))}.json"))
    with open(record, "w") as fh:
        fh.write(p.stdout)
    with open(record.replace(".json", ".err"), "w") as fh:
        fh.write(p.stderr)
    try:
        r = json.loads(p.stdout)
        return (f"{name}: turns={r.get('num_turns')} cost=${r.get('total_cost_usd') or 0:.2f} "
                f"secs={(r.get('duration_ms') or 0) // 1000} cbm_calls={R.cbm_calls(m['worktree'], r.get('session_id'))} "
                f"result={str(r.get('result'))[:200]}")
    except ValueError:
        return f"{name}: exit {p.returncode}; see {record.replace('.json', '.err')}"


def fan_out(m, run, keys, sources_for, mode="review"):
    """Per-issue reviews in parallel, a mechanical merge, then one set pass."""
    from concurrent.futures import ThreadPoolExecutor
    task = os.path.join(H, run)
    jobs = []
    for k in keys:
        name = f"{run}-{k.lower()}"
        bpath, b = brief_for(m, name, mode, k, sources_for(k), os.path.join(task, "parts", k),
                             id_prefix=k.split("-")[1])
        jobs.append((name, bpath, b))
    extra = tuple(d for d in (os.path.join(task, "author"),) if os.path.isdir(d))
    with ThreadPoolExecutor(max_workers=5) as pool:
        for line in pool.map(lambda j: session(m, *j, extra_dirs=extra), jobs):
            print(line, flush=True)
    out = os.path.join(task, "requirements")
    if os.path.exists(out):
        shutil.rmtree(out)
    R.sh(sys.executable, os.path.join(PLUGIN, "scripts", "merge-readiness.py"), "--out", out,
         *[f"{os.path.join(task, 'parts', k, 'requirements')}@{k}" for k in keys])
    bpath, b = brief_for(m, f"{run}-set", mode, "set", sources_for(None), task)
    print(session(m, f"{run}-set", bpath, b), flush=True)


def cmd_run(a):
    m = meta()
    task = os.path.join(H, a.run)
    with open(os.path.join(R.PROOF, ".cbm.lock"), "w") as lock:
        # one index root for every session here, so they may run side by side (one daemon per root)
        fcntl.flock(lock, fcntl.LOCK_EX)
        if a.answers:
            dest = os.path.join(task, "answers.md")
            shutil.copy(a.answers, dest)
            srcs = [m["sources"][s] for s in RUNS[a.run]["sources"]]
            bpath, b = brief_for(m, f"{a.run}-answers", RUNS[a.run]["mode"], "answers", srcs, task, answers=dest)
            print(session(m, f"{a.run}-answers", bpath, b))
            return
        if a.run == "r2":
            srcs = [m["sources"][s] for s in RUNS["r2"]["sources"]]
            bpath, b = brief_for(m, "r2", "review", RUNS["r2"]["sources"][1], srcs, task,
                                id_prefix=RUNS["r2"]["sources"][1].split("-")[1])
            print(session(m, "r2", bpath, b))
        elif a.run == "r1":
            every = [m["sources"][s] for s in RUNS["r1"]["sources"]]
            if a.fan_out:
                fan_out(m, "r1", ISSUES, lambda k: every)
            else:
                bpath, b = brief_for(m, "r1", "review", "all", every, task)
                print(session(m, "r1", bpath, b))
        else:
            author = os.path.join(task, "author")
            bpath, b = brief_for(m, "r3-author", "author", "all", [m["sources"][PRD]], author)
            print(session(m, "r3-author", bpath, b), flush=True)
            with open(os.path.join(author, "requirements", "readiness.json")) as fh:
                drafted = json.load(fh)["issues"]
            new = [{"slug": i["key"], "version": 0, "file": os.path.join(author, "requirements", i["file"])}
                   for i in drafted]
            if a.fan_out:
                fan_out(m, "r3", [i["key"] for i in drafted], lambda k: [m["sources"][PRD]] + new)
            else:
                bpath, b = brief_for(m, "r3", "review", "all", [m["sources"][PRD]] + new, task)
                print(session(m, "r3", bpath, b, extra_dirs=(author,)), flush=True)




def cmd_score(a):
    m = meta()
    task = os.path.join(H, a.run)
    gates = {}
    for name in ("spec-valid", "questions-clear"):
        p = subprocess.run([os.path.join(PLUGIN, "scripts", "gates", name), "--task-dir", task],
                           capture_output=True, text=True)
        gates[name] = {"exit": p.returncode, "output": p.stdout.strip().splitlines()[-15:]}
    out = os.path.join(task, "requirements")
    r = json.load(open(os.path.join(out, "readiness.json"))) if os.path.exists(os.path.join(out, "readiness.json")) else {}
    usage = []
    for f in sorted(os.listdir(H)):
        if f.startswith(f"run-{a.run}") and f.endswith(".json"):
            try:
                j = json.load(open(os.path.join(H, f)))
                usage.append({"record": f, "turns": j.get("num_turns"), "cost_usd": j.get("total_cost_usd"),
                              "seconds": (j.get("duration_ms") or 0) // 1000,
                              "cbm_calls": R.cbm_calls(m["worktree"], j.get("session_id"))})
            except ValueError:
                usage.append({"record": f, "error": "unreadable"})
    issues = r.get("issues", [])
    score = {"run": a.run, "mode": RUNS[a.run]["mode"], "base": m["base"], "gates": gates,
             "issues": len(issues), "ready": sum(1 for i in issues if i.get("ready")),
             "questions": len(r.get("questions", [])),
             "questions_by_issue": {k: sum(1 for q in r.get("questions", []) if q.get("issue") == k)
                                    for k in [i["key"] for i in issues] + ["set"]},
             "gaps_by_resolution": {x: sum(1 for g in r.get("gaps", []) if g.get("resolution") == x)
                                    for x in ("fill", "assumption", "question")},
             "usage": usage}
    dest = os.path.join(HERE, "results", "step-3", a.run, a.label)
    if os.path.exists(dest):
        shutil.rmtree(dest)
    shutil.copytree(out, dest)
    for f in ("answers.md",):
        if os.path.exists(os.path.join(task, f)):
            shutil.copy(os.path.join(task, f), dest)
    with open(os.path.join(dest, "score.json"), "w") as fh:
        json.dump(score, fh, indent=2)
    print(json.dumps(score, indent=2))


def cmd_clean(a):
    m = meta()
    R.sh("git", "-C", R.REPO, "worktree", "remove", "--force", m["worktree"], check=False)
    shutil.rmtree(H, ignore_errors=True)
    print(f"removed {H}, its worktree and its index")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", choices=("setup", "run", "score", "clean"))
    p.add_argument("--run", choices=sorted(RUNS))
    p.add_argument("--answers")
    # lc-debt: one-session default rests on one PRD (attempt 3 vs 4); rerun both modes over 5+ PRDs
    p.add_argument("--fan-out", action="store_true", help="r1/r3: per-issue reviews, merge, set pass")
    p.add_argument("--label", default="latest")
    a = p.parse_args()
    {"setup": cmd_setup, "run": cmd_run, "score": cmd_score, "clean": cmd_clean}[a.cmd](a)


if __name__ == "__main__":
    main()
