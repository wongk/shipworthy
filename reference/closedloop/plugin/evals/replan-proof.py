#!/usr/bin/env python3
"""Step 2 proof: re-plan a merged issue from the code before it landed, then score the plan.

Usage:
  replan-proof.py setup  --issue ISS-n --campaign <id> --prs 1,2,3 --track T --model M [--parent PRD-n]
  replan-proof.py run    --issue ISS-n [--role planner|plan-critic|both]
  replan-proof.py score  --issue ISS-n
  replan-proof.py clean  --issue ISS-n

Everything lives under ~/.cache/delivery/proof/<issue>/: the base-commit worktree,
requirements, briefs, the task dir and outputs. `score` copies the results into
evals/results/step-2/<issue>/. `clean` removes the worktree and its CBM index.
"""
import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(PLUGIN, "scripts"))
import closedloop  # noqa: E402
import plan as P  # noqa: E402

REPO = os.path.expanduser("~/Dev/product-repo")
GH_REPO = "closedloop-ai/product-repo"
CAMPAIGNS = os.path.join(REPO, ".closedloop-ai", "campaigns")
PROOF = os.path.expanduser("~/.cache/delivery/proof")
CBM = ["npx", "-y", "codebase-memory-mcp@0.12.1"]
LAUNCHER = os.path.join(PLUGIN, "profile", "delivery-claude")
# Bar 2 excludes tests, stories, fixtures, snapshots and generated files; documentation is not production code.
NOT_PROD = re.compile(r"(\.test|\.spec|\.stories)\.[cm]?[tj]sx?$|__tests__/|/test/|/tests/|^e2e/|/e2e/|"
                      r"fixtures?/|(^|/)[^/]*fixture[^/]*$|__snapshots__/|\.snap$|/generated/|\.generated\.|"
                      r"pnpm-lock\.yaml$|\.md$")


def sh(*cmd, cwd=None, env=None, check=True):
    p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    if check and p.returncode != 0:
        sys.exit(f"failed: {' '.join(cmd)}\n{p.stderr[-2000:]}")
    return p.stdout


def home(issue):
    return os.path.join(PROOF, issue.lower())


def meta(issue):
    with open(os.path.join(home(issue), "meta.json")) as fh:
        return json.load(fh)


def version_before(cl, slug, when):
    """Text of the latest version of slug created at or before when."""
    items = cl.call("list-document-versions", documentId=slug, limit=100)["items"]
    eligible = [i for i in items if i["createdAt"] <= when]
    if not eligible:
        sys.exit(f"{slug} has no version before {when}")
    v = max(i["version"] for i in eligible)
    text, version, _ = cl.content(slug, v)
    return text, version


def cmd_setup(a):
    h = home(a.issue)
    if os.path.exists(h):
        sys.exit(f"{h} exists; run clean first")
    with open(os.path.join(CAMPAIGNS, a.campaign, "campaign.json")) as fh:
        camp = json.load(fh)
    created = camp["created_at"]
    when = datetime.datetime.fromisoformat(created).astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sh("git", "-C", REPO, "fetch", "-q", "origin", "main")
    base = sh("git", "-C", REPO, "rev-list", "-1", "--first-parent", f"--before={when}", "origin/main").strip()
    os.makedirs(os.path.join(h, "requirements"))
    os.makedirs(os.path.join(h, "out", "records"))
    wt = os.path.join(h, "repo")
    sh("git", "-C", REPO, "worktree", "add", "--detach", wt, base)

    cl = closedloop.Client()
    req_files = []
    for slug in [a.issue] + ([a.parent] if a.parent else []):
        text, v = version_before(cl, slug, when)
        path = os.path.join(h, "requirements", f"{slug}.md")
        with open(path, "w") as fh:
            fh.write(f"<!-- {slug} v{v}, the latest version before {when} -->\n\n{text}")
        req_files.append(path)

    env = dict(os.environ, CBM_CACHE_DIR=os.path.join(h, "cbm"))
    idx = subprocess.run(CBM + ["cli", "--quiet", "index_repository"], input=json.dumps({"repo_path": wt}),
                         env=env, capture_output=True, text=True)
    if idx.returncode != 0:
        sys.exit(f"index failed: {idx.stderr[-2000:]}")
    project = json.loads(idx.stdout)["project"]

    task = os.path.join(h, "task")
    sh(sys.executable, os.path.join(PLUGIN, "scripts", "transition.py"), "init", task, "--task-id", a.issue,
       "--track", a.track, "--repo-root", wt, "--source", a.issue)
    m = {"issue": a.issue, "campaign": a.campaign, "prs": [int(x) for x in a.prs.split(",")], "track": a.track,
         "model": a.model, "base": base, "when": when, "worktree": wt, "cbm_project": project,
         "requirements": req_files, "task": task}
    with open(os.path.join(h, "meta.json"), "w") as fh:
        json.dump(m, fh, indent=2)
    print(json.dumps(m, indent=2))


def check_script(m, plan_path):
    """One wrapper the planner may run: record the plan, then run the plan gates it can pass."""
    path = os.path.join(home(m["issue"]), "briefs", "check-plan.sh")
    t = os.path.join(PLUGIN, "scripts", "transition.py")
    g = os.path.join(PLUGIN, "scripts", "gates")
    with open(path, "w") as fh:
        fh.write(f"#!/bin/sh\npython3 -I {t} set-plan {m['task']} --path {plan_path} || exit 2\n"
                 f"rc=0\n{g}/validate-plan --task-dir {m['task']} || rc=1\n"
                 f"{g}/outline-length --task-dir {m['task']} || rc=1\nexit $rc\n")
    os.chmod(path, 0o755)
    return path


# Isolation: the role sees the base-commit worktree, the requirements snapshot, its own
# brief and outputs, and the plugin's rules and skeletons. It cannot reach git history
# past the base commit, GitHub, ClosedLoop, the live repository, gen-1 transcripts, or
# this harness's answer key.
SECRET_ENV = ("CLOSEDLOOP_API_KEY", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN")
DENY = ["Bash(git *)", "Bash(gh *)", "Bash(curl *)", "Bash(wget *)", "Bash(python3 *)", "Bash(python *)",
        "Bash(node *)", "Bash(npx *)", "Bash(uv *)", "WebFetch", "WebSearch", "Agent",
        "mcp__cbm__delete_project", "mcp__cbm__index_repository", "mcp__cbm__manage_adr", "mcp__cbm__ingest_traces",
        f"Read(/{REPO}/**)", "Read(~/.claude/projects/**)", f"Read(/{HERE}/**)", f"Read(/{PROOF}/*/meta.json)",
        f"Read(/{PROOF}/*/run-*)", "Read(~/.claude/plugins/**)"]


def run_role(m, role, brief, model, resume_prompt=None):
    h = home(m["issue"])
    bdir = os.path.join(h, "briefs")
    bpath = os.path.join(bdir, f"{role}.json")
    with open(bpath, "w") as fh:
        json.dump(brief, fh, indent=2)
    env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
    env.update(DELIVERY_MCP_SERVERS="cbm", DELIVERY_CBM_CACHE_DIR=os.path.join(h, "cbm"),
               DELIVERY_MCP_FILE=os.path.join(h, "mcp.json"), MCP_TIMEOUT="180000")  # a 2 GB index loads slowly
    allowed = ["Read", "Grep", "Glob", "Write", "Edit", "mcp__cbm", "Bash(shasum *)", "Bash(ls *)", "Bash(wc *)",
               f"Bash({os.path.join(bdir, 'check-plan.sh')})"]
    cmd = [LAUNCHER, "-p", "--agent", f"delivery:{role}", "--model", model, "--output-format", "json",
           "--permission-mode", "default", "--allowedTools", *allowed, "--disallowedTools", *DENY]
    for d in ("out", "requirements", "task", "briefs"):
        cmd += ["--add-dir", os.path.join(h, d)]
    cmd += ["--add-dir", os.path.join(PLUGIN, "references"), "--add-dir", os.path.join(PLUGIN, "skeletons")]
    prev = os.path.join(h, f"run-{role}.json")
    if resume_prompt:
        cmd += ["--resume", json.load(open(prev))["session_id"], resume_prompt]
    else:
        cmd += ["--", f"Your brief is the JSON file {bpath}. Read it and do the work it describes."]
    # codebase-memory-mcp runs one daemon per machine and refuses a second cache root, and each
    # proof has its own root, so roles run one at a time.
    import fcntl
    with open(os.path.join(PROOF, ".cbm.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        p = subprocess.run(cmd, cwd=m["worktree"], env=env, capture_output=True, text=True)
    if os.path.exists(prev):  # keep every run's record, not only the last
        os.rename(prev, prev.replace(".json", f".{int(os.path.getmtime(prev))}.json"))
    with open(os.path.join(h, f"run-{role}.json"), "w") as fh:
        fh.write(p.stdout)
    with open(os.path.join(h, f"run-{role}.err"), "w") as fh:
        fh.write(p.stderr)
    try:
        r = json.loads(p.stdout)
        calls = cbm_calls(m["worktree"], r.get("session_id"))
        print(f"{role}: turns={r.get('num_turns')} cost=${r.get('total_cost_usd') or 0:.2f} "
              f"secs={(r.get('duration_ms') or 0) // 1000} models={list((r.get('modelUsage') or {}).keys())} "
              f"cbm_calls={calls}{' INVALID: ran without the code index' if not calls else ''} "
              f"result={str(r.get('result'))[:300]}")
    except ValueError:
        print(f"{role}: exit {p.returncode}; see run-{role}.err")


def cbm_calls(worktree, session_id):
    """codebase-memory-mcp tool calls in a session's transcript; 0 means the run had no code index."""
    path = os.path.join(os.path.expanduser("~/.claude/projects"), re.sub(r"[^A-Za-z0-9]", "-", worktree),
                        f"{session_id}.jsonl")
    if not session_id or not os.path.exists(path):
        return None
    n = 0
    for line in open(path):
        d = json.loads(line)
        content = (d.get("message") or {}).get("content") if d.get("type") == "assistant" else None
        for b in content if isinstance(content, list) else []:
            if b.get("type") == "tool_use" and b.get("name", "").startswith("mcp__cbm__"):
                n += 1
    return n


def cmd_run(a):
    m = meta(a.issue)
    h = home(a.issue)
    common = {"task_id": m["issue"], "track": m["track"], "repo_root": m["worktree"], "base_commit": m["base"],
              "cbm_project": m["cbm_project"], "requirements": m["requirements"],
              "rules": os.path.join(PLUGIN, "references", "planning.md")}
    plan_path = os.path.join(h, "out", "plan.md")
    os.makedirs(os.path.join(h, "briefs"), exist_ok=True)
    if a.role in ("planner", "both"):
        brief = dict(common, role="planner", out_dir=os.path.join(h, "out"),
                     skeletons={k: os.path.join(PLUGIN, "skeletons", f) for k, f in
                                (("plan", "plan.md"), ("record", "record.md"), ("verdict", "verdict.json"))},
                     limits={"unit_soft_lines": 4000, "unit_hard_lines": 5000, "outline_lines": 40},
                     gates=[check_script(m, plan_path)])
        resume = None
        if a.answers:
            brief["answers"] = os.path.join(h, "requirements", "answers.md")
            shutil.copy(a.answers, brief["answers"])
            if os.path.exists(os.path.join(h, "run-planner.json")):
                resume = (f"The human answered your questions in {brief['answers']}. Treat the answers as "
                          "requirements, finish the plan, run the gates, and write the verdict again.")
        run_role(m, "planner", brief, m["model"], resume)
    if a.role == "revise":
        findings = os.path.join(m["task"], "critic", "findings.json")
        rnd = len([f for f in os.listdir(os.path.join(m["task"], "critic")) if f.startswith("findings.r")]) + 1
        kept = os.path.join(m["task"], "critic", f"findings.r{rnd}.json")
        shutil.copy(findings, kept)
        shutil.copy(kept, os.path.join(h, "out", f"critic-findings.r{rnd}.json"))
        shutil.copy(os.path.join(h, "out", "plan.md"), os.path.join(h, "out", f"plan.r{rnd}.md"))
        brief = json.load(open(os.path.join(h, "briefs", "planner.json")))
        run_role(m, "planner", brief, m["model"],
                 f"The plan critic reviewed your plan. Its findings are in {os.path.join(h, 'out', f'critic-findings.r{rnd}.json')}. "
                 "Fix every blocking and should_fix finding in plan.md, or dispute it by id in the verdict's "
                 "disputes with evidence. Run the gates again and rewrite the verdict.")
    if a.role in ("plan-critic", "both"):
        os.makedirs(os.path.join(m["task"], "critic"), exist_ok=True)
        brief = dict(common, role="plan-critic", plan=plan_path, records=os.path.join(h, "out", "records"),
                     skeletons={"findings": os.path.join(PLUGIN, "skeletons", "findings.json")},
                     out_file=os.path.join(m["task"], "critic", "findings.json"))
        run_role(m, "plan-critic", brief, m["model"])


def glob_re(g):
    g = g.rstrip("/")
    out, i = "", 0
    while i < len(g):
        if g.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif g.startswith("**", i):
            out, i = out + ".*", i + 2
        elif g[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif g[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(g[i]), i + 1
    return re.compile("^" + out + "(?:/.*)?$")


def cmd_score(a):
    m = meta(a.issue)
    h = home(a.issue)
    with open(os.path.join(h, "out", "plan.md")) as fh:
        text = fh.read()
    units = P.units(text)
    pats = [(u["id"], glob_re(g)) for u in units for g in u["scope"]]

    changed = {}
    for pr in m["prs"]:
        files = json.loads(sh("gh", "pr", "view", str(pr), "-R", GH_REPO, "--json", "files"))["files"]
        for f in files:
            changed.setdefault(f["path"], set()).add(pr)
    base_tree = set(sh("git", "-C", REPO, "ls-tree", "-r", "--name-only", m["base"]).split("\n")) - {""}
    prod = sorted(p for p in changed if not NOT_PROD.search(p))
    missed = [p for p in prod if not any(r.match(p) for _, r in pats)]
    matched_base = {p for p in base_tree if any(r.match(p) for _, r in pats)}
    changed_existing = {p for p in changed if p in base_tree}
    precision_hit = matched_base & changed_existing

    gates = {}
    for name in ("validate-plan", "outline-length", "critic-clear"):
        p = subprocess.run([os.path.join(PLUGIN, "scripts", "gates", name), "--task-dir", m["task"]],
                           capture_output=True, text=True)
        gates[name] = {"exit": p.returncode, "output": p.stdout.strip().splitlines()[-12:]}
    findings_path = os.path.join(m["task"], "critic", "findings.json")
    findings = json.load(open(findings_path)) if os.path.exists(findings_path) else {"findings": []}
    usage = {}
    for role in ("planner", "plan-critic"):
        try:
            r = json.load(open(os.path.join(h, f"run-{role}.json")))
            usage[role] = {"turns": r.get("num_turns"), "cost_usd": r.get("total_cost_usd"),
                           "seconds": (r.get("duration_ms") or 0) // 1000,
                           "cbm_calls": cbm_calls(m["worktree"], r.get("session_id"))}
        except (OSError, ValueError):
            usage[role] = None
    score = {
        "issue": m["issue"], "base": m["base"], "units": [u["id"] for u in units],
        "coverage": {"prod_files_changed": len(prod), "missed": missed,
                     "pass": not missed},
        "precision": {"base_files_matched": len(matched_base), "of_which_changed": len(precision_hit),
                      "ratio": round(len(precision_hit) / len(matched_base), 3) if matched_base else None,
                      "pass": bool(matched_base) and len(precision_hit) / len(matched_base) >= 1 / 3},
        "gates": gates,
        "findings_by_grade": {g: sum(1 for f in findings["findings"] if f["grade"] == g)
                              for g in ("blocking", "should_fix", "note")},
        "records": sorted(os.listdir(os.path.join(h, "out", "records"))),
        "decisions": P.decisions(text),
        "usage": usage,
    }
    dest = os.path.join(HERE, "results", "step-2", m["issue"].lower(), a.label)
    os.makedirs(dest, exist_ok=True)
    shutil.copytree(os.path.join(h, "out"), dest, dirs_exist_ok=True)
    shutil.copy(os.path.join(h, "meta.json"), dest)
    if os.path.exists(findings_path):
        shutil.copy(findings_path, os.path.join(dest, "findings.json"))
    with open(os.path.join(dest, "score.json"), "w") as fh:
        json.dump(score, fh, indent=2)
    print(json.dumps(score, indent=2))


def cmd_clean(a):
    m = meta(a.issue)
    sh("git", "-C", REPO, "worktree", "remove", "--force", m["worktree"], check=False)
    shutil.rmtree(home(a.issue), ignore_errors=True)
    print(f"removed {home(a.issue)}, its worktree and its index")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", choices=("setup", "run", "score", "clean"))
    p.add_argument("--issue", required=True)
    p.add_argument("--campaign")
    p.add_argument("--prs")
    p.add_argument("--track", default="change")
    p.add_argument("--model", default="opus")
    p.add_argument("--parent")
    p.add_argument("--role", default="both", choices=("planner", "plan-critic", "both", "revise"))
    p.add_argument("--label", default="latest", help="score: results subfolder, e.g. attempt-1-draft")
    p.add_argument("--answers", help="file of the operator's planning-time rulings, given only after the planner asks")
    a = p.parse_args()
    {"setup": cmd_setup, "run": cmd_run, "score": cmd_score, "clean": cmd_clean}[a.cmd](a)


if __name__ == "__main__":
    main()
