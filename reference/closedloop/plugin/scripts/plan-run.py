#!/usr/bin/env python3
"""Drive a task's planning roles: the requirements analyst, the planner and the plan critic.

Usage:
  plan-run.py requirements --task-dir DIR [--answers FILE] [--model TIER]
      Stage requirements. Fetches every state.json `source` slug from ClosedLoop into requirements/sources/
      (index: requirements/sources.json), then runs the analyst in review mode over them. It writes
      requirements/readiness.json and requirements/issues/, which spec-valid and questions-clear read.
      --answers: the operator's answers, applied to the finished output (focus `answers`); no refetch.
  plan-run.py planner --task-dir DIR [--mode plan|revise|replan] [--merged-unit U] [--answers FILE] [--model TIER]
      plan    stage plan: writes plan.md, records/ and verdict.json in the task dir; its gates run set-plan,
              validate-plan, outline-length and overlap-check
      revise  resumes the last planner session against critic/findings.json, archived first as
              critic/findings.r<n>.json, with the plan it reviewed as critic/plan.r<n>.md
      replan  stage units, after --merged-unit U merged: moves the planning worktree to the current
              origin/<default> tip (which must contain U's merge commit), keeps the recorded plan as
              plan.v<N>.md, and passes U's merge commit, verdict deviations, scope widenings and fixed review
              findings. Then: the critic, and `transition.py plan-revised --version N+1`
      --answers (plan, replan): the operator's planning rulings; resumes the last planner session if any
  plan-run.py critic    --task-dir DIR [--model TIER]   writes critic/findings.json, which critic-clear reads
  plan-run.py teardown  --task-dir DIR                  at close: remove the planning worktree and its index

Every role reads the task's planning worktree, a detached checkout of origin/<default branch> at
~/.cache/delivery/worktrees/<task>-plan, indexed by codebase-memory-mcp in the task's own cache root
(~/.cache/delivery/cbm/<task>); planning.json in the task dir records it. Sessions run one at a time under one
lock. Each run leaves runs/<nnn>-<role>-<mode>[-r<n>].{meta.json,brief.json,json,err} in the task dir.
State moves only through transition.py; this script never advances the task.
"""
import argparse
import contextlib
import fcntl
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from schemas import validate  # noqa: E402

PLUGIN = os.path.dirname(HERE)
LAUNCHER = os.path.join(PLUGIN, "profile", "delivery-claude")
TRANSITION = os.path.join(HERE, "transition.py")
GATES = os.path.join(HERE, "gates")
REFERENCES = os.path.join(PLUGIN, "references")
SKELETONS = os.path.join(PLUGIN, "skeletons")
WORKTREES = os.path.expanduser("~/.cache/delivery/worktrees")
# The planning worktree is indexed into the shared params code_intelligence.cache_dir, as unit worktrees are: one
# daemon per machine refuses a second cache root (params _one_cache_root), and a re-plan runs while units are in
# flight. Teardown deletes the planning project from it, not the directory.
CBM_ROOT = None  # None: params code_intelligence.cache_dir
MCP_DIR = os.path.expanduser("~/.cache/delivery/mcp")
LOCK = os.path.expanduser("~/.cache/delivery/plan-cbm.lock")
TRANSCRIPTS = os.path.expanduser("~/.claude/projects")
CBM = None  # the codebase-memory-mcp command; None: npx at params code_intelligence.version
ROLES = {"requirements": "requirements-analyst", "planner": "planner", "critic": "plan-critic"}
ROLE_TIER = {"requirements-analyst": "opus", "planner": "opus", "plan-critic": "opus"}
# No planning role talks to GitHub or ClosedLoop: the driver fetches what they need.
SECRET_ENV = ("CLOSEDLOOP_API_KEY", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN")
# Isolation as in evals/replan-proof.py: the role reads the planning worktree, the task dir, and the plugin's rules
# and skeletons; no git, gh, network, interpreters, subagents or ClosedLoop. It writes only its own outputs.
ALLOW = ["Read", "Grep", "Glob", "mcp__cbm", "Bash(shasum *)", "Bash(ls *)", "Bash(wc *)"]
DENY = ["Bash(git *)", "Bash(gh *)", "Bash(curl *)", "Bash(wget *)", "Bash(python3 *)", "Bash(python *)",
        "Bash(node *)", "Bash(npx *)", "Bash(uv *)", "WebFetch", "WebSearch", "Agent", "Task",
        "mcp__closedloop", "mcp__closedloop-graph",
        "mcp__cbm__delete_project", "mcp__cbm__index_repository", "mcp__cbm__manage_adr", "mcp__cbm__ingest_traces",
        "Read(~/.claude/projects/**)", "Read(~/.claude/plugins/**)", f"Read(/{os.path.join(PLUGIN, 'evals')}/**)",
        # A headless role that parks itself never exits (unit-run.py DENY).
        "ScheduleWakeup", "Monitor", "CronCreate", "RemoteTrigger"]
ROLE_TIMEOUT = 75 * 60


def params():
    with open(os.path.join(PLUGIN, "config", "params.json")) as fh:
        return json.load(fh)


def sh(*cmd, cwd=None, env=None, check=True, inp=None):
    p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, input=inp)
    if check and p.returncode != 0:
        sys.exit(f"{' '.join(cmd)}: {p.stderr.strip()[-1500:] or p.stdout.strip()[-1500:]}")
    return p.stdout.strip()


def need(ok, msg):
    if not ok:
        sys.exit(msg)


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def read_json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None
    except ValueError as e:
        sys.exit(f"{path} is not JSON: {e}")


def write_json(path, doc):
    with open(path, "w") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")


def sha256(path):
    with open(path, encoding="utf-8") as fh:
        return hashlib.sha256(fh.read().encode()).hexdigest()


def state(task_dir):
    st = read_json(os.path.join(task_dir, "state.json"))
    need(st is not None, f"{task_dir} has no state.json: run transition.py init first")
    return st


def rule(tool, path, tree=False):
    """A permission rule on an absolute path (`//abs/path`, or `//abs/path/**` for a tree)."""
    return f"{tool}(/{os.path.abspath(path)}{'/**' if tree else ''})"


def task_key(st):
    return st["task_id"].lower()


def cache_dir(st):
    return CBM_ROOT or os.path.expanduser(params()["code_intelligence"]["cache_dir"])


def planning_path(task_dir):
    return os.path.join(task_dir, "planning.json")


# The planning worktree and its index

def origin_tip():
    p = params()["repo"]
    repo = os.path.expanduser(p["root"])
    sh("git", "-C", repo, "fetch", "-q", "origin", p["default_branch"])
    return sh("git", "-C", repo, "rev-parse", f"origin/{p['default_branch']}")


def worktree(st, tip=None):
    """(path, HEAD) of the task's planning worktree: a detached checkout of origin/<default>, created at the
    current tip when missing, moved to `tip` when one is given, and otherwise left where it is."""
    repo = os.path.expanduser(params()["repo"]["root"])
    wt = os.path.join(WORKTREES, f"{task_key(st)}-plan")
    if os.path.isdir(wt):
        if tip:
            sh("git", "-C", wt, "checkout", "-q", "--detach", tip)
        return wt, sh("git", "-C", wt, "rev-parse", "HEAD")
    tip = tip or origin_tip()
    os.makedirs(WORKTREES, exist_ok=True)
    sh("git", "-C", repo, "worktree", "add", "-q", "--detach", wt, tip)
    return wt, tip


def cbm(st, tool, args):
    cmd = CBM or ["npx", "-y", f"codebase-memory-mcp@{params()['code_intelligence']['version']}"]
    out = sh(*cmd, "cli", "--quiet", tool, env=dict(os.environ, CBM_CACHE_DIR=cache_dir(st)), inp=json.dumps(args))
    try:
        return json.loads(out)
    except ValueError:
        return out


def index(task_dir, st, wt, head):
    """planning.json, after (re)indexing the worktree in the task's cache root when its HEAD moved."""
    rec = read_json(planning_path(task_dir)) or {}
    if rec.get("worktree") == wt and rec.get("indexed_head") == head and rec.get("cbm_project"):
        return rec
    t = time.monotonic()
    project = cbm(st, "index_repository", {"repo_path": wt})["project"]
    status = cbm(st, "index_status", {"project": project})
    text = status if isinstance(status, str) else json.dumps(status)
    root = next((line.split("root_path: ", 1)[1].strip().strip('",') for line in text.splitlines()
                 if "root_path: " in line), None)
    need(os.path.realpath(root or "") == os.path.realpath(wt),
         f"index root {root!r} is not the planning worktree {wt}: refusing to let roles query it")
    rec.update(worktree=wt, base=head, default_branch=params()["repo"]["default_branch"], cbm_cache_dir=cache_dir(st),
               cbm_project=project, indexed_head=head, indexed_at=now(), index_secs=round(time.monotonic() - t, 1))
    write_json(planning_path(task_dir), rec)
    print(f"indexed {wt} at {head[:12]} as {project} in {rec['index_secs']}s")
    return rec


@contextlib.contextmanager
def cbm_lock():
    """One planning session (and index) at a time: each task has its own cache root, and one daemon per machine
    serves only one root."""
    os.makedirs(os.path.dirname(LOCK), exist_ok=True)
    with open(LOCK, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"waiting for {LOCK}: another planning session is running", flush=True)
            fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def prepare(task_dir, st, tip=None):
    wt, head = worktree(st, tip)
    return index(task_dir, st, wt, head)


# Inputs

def fetch(slug):
    """(text, version, sha256) of a ClosedLoop document's latest version."""
    import closedloop
    return closedloop.Client().content(slug)


def fetch_sources(task_dir, st):
    """Snapshot every source slug into requirements/sources/; return the analyst's `sources`."""
    d = os.path.join(task_dir, "requirements", "sources")
    os.makedirs(d, exist_ok=True)
    snap = []
    for slug in st["source"]:
        try:
            text, version, sha = fetch(slug)
        except (RuntimeError, OSError, ValueError) as e:
            sys.exit(f"fetching {slug} from ClosedLoop: {e}")
        path = os.path.join(d, f"{slug}.md")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        snap.append({"slug": slug, "version": version, "sha256": sha, "file": os.path.abspath(path)})
    write_json(os.path.join(task_dir, "requirements", "sources.json"), {"fetched_at": now(), "sources": snap})
    print("fetched " + ", ".join(f"{s['slug']} v{s['version']}" for s in snap) + " into requirements/sources/")
    return [{k: s[k] for k in ("slug", "version", "file")} for s in snap]


def snapshot(task_dir, st):
    doc = read_json(os.path.join(task_dir, "requirements", "sources.json")) or {"sources": []}
    have = {s["slug"]: s for s in doc["sources"] if os.path.isfile(s["file"])}
    missing = [s for s in st["source"] if s not in have]
    need(not missing, f"requirements/sources.json has no snapshot of {', '.join(missing)}: run requirements without "
                      "--answers first")
    return [{k: have[s][k] for k in ("slug", "version", "file")} for s in st["source"]]


def requirement_files(task_dir, st):
    """The planner's and critic's `requirements`: the analyst's issues, plus each source it did not rewrite (the
    PRD). A task that skipped the requirements stage plans from the source snapshot, fetched when missing."""
    req = os.path.join(task_dir, "requirements")
    r = read_json(os.path.join(req, "readiness.json"))
    if r is None and read_json(os.path.join(req, "sources.json")) is None:
        need(st["source"], "state.json has no source slugs and requirements/ holds no issues: nothing to plan from")
        fetch_sources(task_dir, st)
    files, keys = [], set()
    if r is not None:
        files += [os.path.abspath(os.path.join(req, i["file"])) for i in r.get("issues", [])]
        keys = {i["key"] for i in r.get("issues", [])}
    snap = read_json(os.path.join(req, "sources.json")) or {"sources": []}
    files += [s["file"] for s in snap["sources"] if s["slug"] not in keys]
    missing = [f for f in files if not os.path.isfile(f)]
    need(files and not missing, f"requirements are missing: {', '.join(missing) or 'no issue or source file'}")
    return files


def keep_answers(task_dir, role, src):
    need(os.path.isfile(src), f"--answers {src}: no such file")
    d = os.path.join(task_dir, "answers")
    os.makedirs(d, exist_ok=True)
    n = len(glob.glob(os.path.join(d, f"{role}-*.md"))) + 1
    dest = os.path.join(d, f"{role}-{n}.md")
    shutil.copy(src, dest)
    return os.path.abspath(dest)


def check_script(task_dir, name, commands):
    """The one command a role runs to check its output: each gate in turn. Exit 1 when any fails; 3 when none fails
    but one could not be computed in this session (no credentials or network here; the orchestrator runs it again)."""
    d = os.path.join(task_dir, "briefs")
    os.makedirs(d, exist_ok=True)
    path = os.path.abspath(os.path.join(d, f"check-{name}.sh"))
    lines = ["#!/bin/sh", "# Written by plan-run.py: the gates this role runs on its own output.", "rc=0", "unc=0",
             "gate() {", '  "$@"; c=$?', '  if [ $c -eq 3 ]; then unc=1; echo "UNCOMPUTABLE $(basename "$1"): fix it if the '
             'message names your output; otherwise the orchestrator reruns it"; elif [ $c -ne 0 ]; then rc=1; fi', "}"]
    for cmd in commands:
        lines.append(cmd if cmd.startswith("python3 ") else "gate " + cmd)
    lines += ['[ $rc -ne 0 ] && exit 1', '[ $unc -ne 0 ] && exit 3', "exit 0"]
    with open(path, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(path, 0o755)
    return path


def gate_cmd(name, task_dir):
    return f"{shlex.quote(os.path.join(GATES, name))} --task-dir {shlex.quote(os.path.abspath(task_dir))}"


def plan_checks(task_dir, record):
    """Plan gates the planner can pass itself (critic-clear and record-immutable come after it). In stage plan
    it records the plan first; a re-plan is recorded by the orchestrator with plan-revised, after the critic."""
    task = os.path.abspath(task_dir)
    cmds = []
    if record:
        cmds.append(f"python3 -I {shlex.quote(TRANSITION)} set-plan {shlex.quote(task)} --path "
                    f"{shlex.quote(os.path.join(task, 'plan.md'))} || exit 2")
    return cmds + [gate_cmd(g, task_dir) for g in ("validate-plan", "outline-length", "overlap-check")]


# Permissions and the session

def repo_denies(task_dir):
    """Read denies for the live checkout, which is not what the roles plan against: every top-level entry but the one
    holding the task dir (`<repo>/.closedloop-ai/delivery/<task>`), which they must read."""
    repo = os.path.abspath(os.path.expanduser(params()["repo"]["root"]))
    if not os.path.isdir(repo):
        return []
    real, task = os.path.realpath(repo), os.path.realpath(task_dir)
    if not task.startswith(real + os.sep):
        return [rule("Read", repo, tree=True)]
    keep = os.path.relpath(task, real).split(os.sep)[0]
    return [rule("Read", os.path.join(repo, e), tree=os.path.isdir(os.path.join(repo, e)))
            for e in sorted(os.listdir(repo)) if e != keep]


def permissions(task_dir, writes, check):
    """(allowed, disallowed): read-only but for `writes` [(path, is_tree)], plus the role's check script."""
    allow = list(ALLOW)
    for path, tree in writes:
        allow += [rule("Write", path, tree), rule("Edit", path, tree)]
    if check:
        allow.append(f"Bash({check})")
    return allow, DENY + [rule("Read", os.path.join(task_dir, "runs"), tree=True)] + repo_denies(task_dir)


# Roles whose rules rest on the index's traces (planning.md §2: trace_path for every caller), so a run that never
# called it is invalid. The analyst checks the issue's claims, often literal line references a text search settles:
# its run is valid when the index was there to use (ISS-1: two analyst runs had it and grepped instead).
MUST_CALL_CBM = ("planner", "plan-critic")


def cbm_usage(worktree_path, session_id):
    """(codebase-memory-mcp calls, whether its tools were available) from a session's transcript, or (None, None)
    when there is no transcript. Available: a request offered an mcp__cbm__ tool, or ToolSearch returned one."""
    path = os.path.join(TRANSCRIPTS, re.sub(r"[^A-Za-z0-9]", "-", worktree_path), f"{session_id}.jsonl")
    if not session_id or not os.path.exists(path):
        return None, None
    n, available = 0, False
    with open(path) as fh:
        for line in fh:
            d = json.loads(line)
            if d.get("type") == "api-request-shape":
                tools = (d.get("shape") or {}).get("tools") or []
                available = available or any(str(t.get("name", "")).startswith("mcp__cbm__") for t in tools)
                continue
            content = (d.get("message") or {}).get("content")
            for b in content if isinstance(content, list) else []:
                if d.get("type") == "assistant" and b.get("type") == "tool_use" and \
                        b.get("name", "").startswith("mcp__cbm__"):
                    n += 1
                if b.get("type") == "tool_result" and isinstance(b.get("content"), list):
                    available = available or any(r.get("type") == "tool_reference" and
                                                 str(r.get("tool_name", "")).startswith("mcp__cbm__")
                                                 for r in b["content"] if isinstance(r, dict))
    return n, available or n > 0


def runs_dir(task_dir):
    d = os.path.join(task_dir, "runs")
    os.makedirs(d, exist_ok=True)
    return d


def last_session(task_dir, role):
    """The session id of the role's latest run that has one, or None."""
    for meta in sorted(glob.glob(os.path.join(runs_dir(task_dir), "*.meta.json")), reverse=True):
        if (read_json(meta) or {}).get("role") != role:
            continue
        try:
            with open(meta[:-len(".meta.json")] + ".json") as fh:
                sid = json.load(fh).get("session_id")
        except (OSError, ValueError, AttributeError):
            continue
        if sid:
            return sid
    return None


def launch(task_dir, st, rec, role, mode, *, writes, check, model=None, brief=None, resume=None, rnd=None, meta=None):
    """Run one headless session of `role` in the planning worktree (call under cbm_lock); return its result."""
    p = params()
    tier = model or ROLE_TIER[role]
    runs = runs_dir(task_dir)
    n = len(glob.glob(os.path.join(runs, "*.meta.json"))) + 1
    stem = f"{n:03d}-{role}-{mode}" + (f"-r{rnd}" if rnd else "")
    env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
    os.makedirs(MCP_DIR, exist_ok=True)
    env.update(DELIVERY_MCP_SERVERS="cbm", DELIVERY_CBM_CACHE_DIR=cache_dir(st), MCP_TIMEOUT="180000",
               DELIVERY_MCP_FILE=os.path.join(MCP_DIR, f"{task_key(st)}-plan.json"))
    allow, deny = permissions(task_dir, writes, check)
    cmd = [LAUNCHER, "-p", "--agent", f"delivery:{role}", "--model", p["models"][tier], "--output-format", "json",
           "--permission-mode", "default", "--allowedTools", *allow, "--disallowedTools", *deny,
           "--add-dir", os.path.abspath(task_dir), "--add-dir", REFERENCES, "--add-dir", SKELETONS]
    if resume:
        cmd += ["--resume", resume[0], "--", resume[1]]
    else:
        cmd += ["--", "Your task:\n" + json.dumps(brief, indent=2)]
        write_json(os.path.join(runs, stem + ".brief.json"), brief)
    write_json(os.path.join(runs, stem + ".meta.json"), dict(
        {"role": role, "mode": mode, "tier": tier, "model": p["models"][tier], "round": rnd, "started_at": now(),
         "base": rec["base"], "cbm_project": rec["cbm_project"], "resumed_session": resume[0] if resume else None},
        **(meta or {})))
    print(f"{role} {mode} ({tier}) in {rec['worktree']} at {rec['base'][:12]}", flush=True)
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, cwd=rec["worktree"], env=env, capture_output=True, text=True, timeout=ROLE_TIMEOUT)
    except subprocess.TimeoutExpired:
        sys.exit(f"{role}: killed after {ROLE_TIMEOUT // 60} minutes; rerun it")
    with open(os.path.join(runs, stem + ".json"), "w") as fh:
        fh.write(proc.stdout)
    with open(os.path.join(runs, stem + ".err"), "w") as fh:
        fh.write(proc.stderr)
    try:
        r = json.loads(proc.stdout)
    except ValueError:
        sys.exit(f"{role}: exit {proc.returncode}; see runs/{stem}.err")
    calls, available = cbm_usage(rec["worktree"], r.get("session_id"))
    print(f"{role}: turns={r.get('num_turns')} cost=${r.get('total_cost_usd') or 0:.2f} "
          f"secs={int(time.time() - t0)} models={list((r.get('modelUsage') or {}).keys())} "
          f"cbm_calls={'unknown' if calls is None else calls} result={str(r.get('result'))[:400]}")
    if role in MUST_CALL_CBM:
        need(calls != 0, f"{role}: INVALID: the session made no codebase-memory-mcp call, so its traces did not "
                         f"come from the code index; see runs/{stem}.json and rerun")
    else:
        need(available is not False, f"{role}: INVALID: the code index's tools were never available to the session "
                                     f"(they did not connect); see runs/{stem}.json and rerun")
    return r


def outputs(task_dir, *rels):
    missing = [r for r in rels if not os.path.exists(os.path.join(task_dir, r))]
    need(not missing, f"the session wrote no {', '.join(missing)}; see the run's record in runs/")


# Subcommands

def approved_architecture(task_dir, st):
    """[architecture.md, evidence.md?] of each source PRD's approved workstream (arch-run.py), beside the task dir in
    the delivery root. A PRD whose workstream exists but is not approved stops the analyst: issues are split along
    the approved architecture, never ahead of it."""
    root = os.path.dirname(os.path.abspath(task_dir))
    files = []
    for slug in st["source"]:
        if not slug.upper().startswith("PRD-"):
            continue
        d = os.path.join(root, slug.lower())
        ws = read_json(os.path.join(d, "workstream.json"))
        if ws is None:
            continue
        arch = ws.get("architecture") or {}
        need(arch.get("approved_at"), f"{slug}'s architecture ({d}) is not approved: the human approves it "
                                      "(arch-run.py approve) before its issues are written")
        files += [p for p in (os.path.join(d, "architecture.md"), os.path.join(d, "evidence.md")) if os.path.exists(p)]
    return files


def cmd_requirements(a):
    st = state(a.task_dir)
    need(st["stage"] == "requirements", f"the analyst runs in stage requirements; task {st['task_id']} is in stage "
                                         f"{st['stage']}")
    need(st["source"], "state.json has no source slugs: nothing to review (transition.py init --source SLUG)")
    out = os.path.abspath(os.path.join(a.task_dir, "requirements"))
    if a.answers:
        need(os.path.exists(os.path.join(out, "readiness.json")),
             "--answers applies to a finished output, and requirements/readiness.json does not exist: run "
             "requirements first")
        sources = snapshot(a.task_dir, st)
        answers = keep_answers(a.task_dir, "requirements", a.answers)
    else:
        sources = fetch_sources(a.task_dir, st)
    architecture = approved_architecture(a.task_dir, st)
    os.makedirs(os.path.join(out, "issues"), exist_ok=True)
    check = check_script(a.task_dir, "requirements", [gate_cmd("spec-valid", a.task_dir)])
    with cbm_lock():
        rec = prepare(a.task_dir, st)
        brief = {"task_id": st["task_id"], "role": "requirements-analyst", "mode": "review",
                 "focus": "answers" if a.answers else "all", "sources": sources, "repo_root": rec["worktree"],
                 "base_commit": rec["base"], "cbm_project": rec["cbm_project"],
                 "rules": os.path.join(REFERENCES, "requirements.md"),
                 "skeletons": {"issue": os.path.join(SKELETONS, "issue.md"),
                               "readiness": os.path.join(SKELETONS, "readiness.json")},
                 "out_dir": out, "gates": [check]}
        if a.answers:
            brief["answers"] = answers
        if architecture:
            brief["architecture"] = architecture
        launch(a.task_dir, st, rec, "requirements-analyst", "answers" if a.answers else "review", brief=brief,
               check=check, model=a.model,
               writes=[(os.path.join(out, "issues"), True), (os.path.join(out, "readiness.json"), False)])
    outputs(a.task_dir, "requirements/readiness.json")


def local_plan(task_dir, st):
    """<task>/plan.md when state.json records it as the plan; exits otherwise."""
    path = os.path.abspath(os.path.join(task_dir, "plan.md"))
    plan = st["plan"]
    need(plan.get("path") or plan.get("slug"), "no plan recorded in state.json: run the planner (its gates run "
                                                "set-plan) first")
    need(not plan.get("slug"), f"the plan is {plan.get('slug')} in ClosedLoop; this driver works on <task>/plan.md")
    rec = plan["path"] if os.path.isabs(plan["path"]) else os.path.join(task_dir, plan["path"])
    need(os.path.realpath(rec) == os.path.realpath(path), f"the recorded plan is {rec}, not {path}")
    need(os.path.isfile(path), f"{path} is recorded as the plan and does not exist")
    return path


def planner_brief(task_dir, st, rec, mode, check, reqs):
    p = params()["budgets"]
    return {"task_id": st["task_id"], "role": "planner", "mode": mode, "track": st["track"],
            "requirements": reqs, "repo_root": rec["worktree"], "base_commit": rec["base"],
            "cbm_project": rec["cbm_project"], "rules": os.path.join(REFERENCES, "planning.md"),
            "skeletons": {k: os.path.join(SKELETONS, f) for k, f in
                          (("plan", "plan.md"), ("record", "record.md"), ("verdict", "verdict.json"))},
            "out_dir": os.path.abspath(task_dir),
            "limits": {"unit_soft_lines": p["pr_soft_lines"], "unit_hard_lines": p["pr_hard_lines"],
                       "outline_lines": p["outline_lines"]},
            "gates": [check]}


def unfixed_findings(task_dir, plan):
    """The critic's blocking and should_fix findings on this exact plan text: no revise answered them, so a re-plan
    must (ISS-14: one folded into a brief, not the plan, came back on the next critic round)."""
    doc = read_json(os.path.join(task_dir, "critic", "findings.json"))
    if not doc or validate("findings", doc)[0] or doc["plan_sha256"] != sha256(plan):
        return []
    return [f for f in doc["findings"] if f["grade"] in ("blocking", "should_fix")]


def planner_writes(task_dir):
    t = os.path.abspath(task_dir)
    return [(os.path.join(t, "plan.md"), False), (os.path.join(t, "records"), True),
            (os.path.join(t, "verdict.json"), False)]


def same_sha(x, y):
    x, y = (x or "").lower(), (y or "").lower()
    return min(len(x), len(y)) >= 7 and (x.startswith(y) or y.startswith(x))


def rounds(d, kind):
    """Every round of a unit's review.json or triage.json: the r<n> archives, then the current one."""
    docs = [read_json(p) for p in sorted(glob.glob(os.path.join(d, f"{kind}-r*.json")))]
    docs.append(read_json(os.path.join(d, f"{kind}.json")))
    out = []
    for doc in docs:
        if doc and doc not in out:
            out.append(doc)
    return out


def fixed_findings(task_dir, uid):
    """Review and PR findings that triage marked fix, over every round, each with what the finding said."""
    d = os.path.join(task_dir, "units", uid)
    reviews = rounds(d, "review")
    pr = {f["id"]: f for f in (read_json(os.path.join(d, "pr-threads.json")) or {}).get("findings") or []}
    out = []
    for t in rounds(d, "triage"):
        review = next((r for r in reviews if same_sha(r.get("commit"), t.get("review_commit"))), None)
        found = {f["id"]: f for f in (review or {}).get("findings", [])}
        for item in t.get("items", []):
            if item.get("disposition") != "fix":
                continue
            f, source = (found[item["finding"]], "review") if item["finding"] in found else (
                (pr[item["finding"]], "pr") if item["finding"] in pr else ({}, "unknown"))
            out.append({"round": t.get("round"), "finding": item["finding"], "source": source,
                        "severity": f.get("severity"), "file": f.get("file"), "line": f.get("line"),
                        "text": f.get("text"), "fix": item.get("reason")})
    return out


def merged_evidence(task_dir, st, uid):
    """The replan brief's `merged_unit`, `verdict` and `triage` for a merged unit."""
    u = next((x for x in st["units"] if x["id"] == uid), None)
    need(u, f"no unit {uid} in state.json")
    need(u["status"] in ("merged", "reconciled"), f"unit {uid} is {u['status']}: a re-plan follows a merge")
    need(u.get("merge_commit"), f"unit {uid} has no merge_commit: record it (transition.py set-unit --field "
                                "merge_commit) before re-planning")
    rel = f"units/{uid}/verdict.json"
    verdict = read_json(os.path.join(task_dir, rel))
    need(verdict is not None, f"no {rel}: the merged unit's deviations and widenings are the re-plan's input")
    errors, _ = validate("verdict", verdict)
    need(not errors, f"{rel} is invalid ({errors[0] if errors else ''})")
    widenings = list(verdict["scope_widenings"])
    for w in st["scope_widenings"]:
        if w["unit"] == uid and w["path"] not in {x["path"] for x in widenings}:
            widenings.append({"path": w["path"], "reason": w["reason"]})
    d = os.path.join(task_dir, "units", uid)
    triage_files = sorted(glob.glob(os.path.join(d, "triage-r*.json"))) + glob.glob(os.path.join(d, "triage.json"))
    return {"merged_unit": {"id": uid, "title": u["title"], "merge_commit": u["merge_commit"], "base": u.get("base"),
                            "branch": u.get("branch"), "pr": u.get("pr"), "churn": u.get("churn")},
            "verdict": {"path": os.path.abspath(os.path.join(task_dir, rel)), "status": verdict["status"],
                        "deviations": verdict["deviations"], "scope_widenings": widenings},
            "triage": {"paths": [os.path.abspath(p) for p in triage_files],
                       "fixed": fixed_findings(task_dir, uid)}}


def keep_recorded_plan(task_dir, st, path):
    """Archive the recorded plan as plan.v<N>.md before a re-plan rewrites plan.md; return (N, archive)."""
    version = st["plan"]["version"] or 0
    arch = os.path.abspath(os.path.join(task_dir, f"plan.v{version}.md"))
    recorded = st["plan"]["sha256"]
    if os.path.exists(arch):
        need(sha256(arch) == recorded, f"{arch} is not the recorded plan v{version} (sha256 {str(recorded)[:12]})")
    else:
        need(sha256(path) == recorded, f"plan.md changed since plan v{version} was recorded, and there is no "
                                       f"plan.v{version}.md: cannot tell which text is the recorded plan")
        shutil.copy(path, arch)
    return version, arch


def critic_round(task_dir, plan, extra_rounds=0):
    """Archive critic/findings.json as findings.r<n>.json, with the plan it reviewed as plan.r<n>.md; return n.
    Findings already archived (a revise rerun) keep their round."""
    d = os.path.join(task_dir, "critic")
    path = os.path.join(d, "findings.json")
    doc = read_json(path)
    need(doc is not None, "no critic/findings.json: run the critic before revising")
    errors, _ = validate("findings", doc)
    need(not errors, f"critic/findings.json is invalid ({errors[0] if errors else ''})")
    need(doc["plan_sha256"] == sha256(plan), "critic/findings.json reviewed a different plan text: run the critic on "
                                            "the current plan first")
    # Only a blocking finding is worth a planner and critic round (15-20 minutes): should_fix findings go to the
    # implementer in the units' briefs (unit-run.py brief). ISS-3 revised twice for should_fix findings alone.
    need(any(f["grade"] == "blocking" for f in doc["findings"]),
         "nothing to revise: the critic's findings hold no blocking finding; its should_fix findings go to the "
         "units' briefs (unit-run.py brief), so the plan proceeds as it is")
    n = len(glob.glob(os.path.join(d, "findings.r*.json")))
    if n and read_json(os.path.join(d, f"findings.r{n}.json")) == doc:
        return n
    n += 1
    # A plan still blocked after this many rounds is not converging, and another revise rarely makes it: ISS-2
    # took 10 rounds (~$65, 90 minutes), most of them on false claims each revision added. Escalate instead.
    cap = params()["budgets"].get("critic_rounds", 3)
    need(n <= cap + extra_rounds, f"the plan is still blocked after {n - 1} critic round(s) (budget {cap}): do not "
         "revise again. Escalate in the digest (orchestrator.md, plan does not converge): what each round's blocking "
         "findings were about, and the choices: narrow or split the issue, send the open design to the architect, or "
         "grant more rounds (planner --mode revise --extra-rounds N, on the operator's word only)")
    shutil.copy(path, os.path.join(d, f"findings.r{n}.json"))
    shutil.copy(plan, os.path.join(d, f"plan.r{n}.md"))
    return n


def cmd_planner(a):
    st = state(a.task_dir)
    task = os.path.abspath(a.task_dir)
    stages = {"plan": ("plan",), "revise": ("plan", "units"), "replan": ("units",)}[a.mode]
    need(st["stage"] in stages, f"planner --mode {a.mode} runs in stage {' or '.join(stages)}; task {st['task_id']} "
                                f"is in stage {st['stage']}")
    writes = planner_writes(a.task_dir)
    check = check_script(a.task_dir, f"planner-{a.mode}", plan_checks(a.task_dir, record=st["stage"] == "plan"))
    resume, rnd, tip, extra = None, None, None, {}
    if a.mode == "revise":
        plan = local_plan(a.task_dir, st)
        sid = last_session(a.task_dir, "planner")
        need(sid, "no planner session to resume: run planner --mode plan (or replan) first")
        rnd = critic_round(a.task_dir, plan, a.extra_rounds or 0)
        findings = os.path.join(task, "critic", f"findings.r{rnd}.json")
        resume = (sid, f"The plan critic reviewed your plan (round {rnd}). Its findings are in {findings}. Fix every "
                       "blocking finding in plan.md (a should_fix one only if it is a small edit; the rest reach the "
                       "implementer in the briefs), or dispute it by id in the verdict's disputes with evidence. "
                       "A finding names one place a false belief shows: find every other place the plan relies on the "
                       "same belief and fix those too. Every sentence your revision adds or changes is a new claim "
                       "about the code: before you write it, check it with codebase-memory-mcp as you would in a first "
                       "plan (callers traced, 'as today' behaviour read in the code, never assumed). A new mechanism "
                       "or field defines its full shape in the unit that produces it, and every unit that reads it is "
                       "checked against that shape. Most blocking findings in long critic loops were about text the "
                       "previous revision added unchecked (ISS-2: 10 rounds). "
                       f"Run the gates again ({check}) and rewrite the verdict.")
    elif a.answers and last_session(a.task_dir, "planner"):
        answers = keep_answers(a.task_dir, "planner", a.answers)
        resume = (last_session(a.task_dir, "planner"),
                  f"The human answered your questions in {answers}. Treat the answers as requirements, finish the "
                  f"plan, run the gates again ({check}), and write the verdict again.")
    elif a.mode == "replan":
        need(a.merged_unit, "planner --mode replan needs --merged-unit U: the unit whose merge prompts it")
        plan = local_plan(a.task_dir, st)
        planned = [u["id"] for u in st["units"] if u["status"] == "planned"]
        need(planned, "no unit is at planned: nothing to re-plan")
        extra = merged_evidence(a.task_dir, st, a.merged_unit)
        tip = origin_tip()
        merge = extra["merged_unit"]["merge_commit"]
        repo = os.path.expanduser(params()["repo"]["root"])
        anc = subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", merge, tip], capture_output=True)
        need(anc.returncode == 0, f"origin/{params()['repo']['default_branch']} at {tip[:12]} does not contain "
                                  f"{a.merged_unit}'s merge commit {merge[:12]}: re-plan once the merge has landed")
        version, arch = keep_recorded_plan(a.task_dir, st, plan)
        extra.update(plan={"path": plan, "version": version, "sha256": st["plan"]["sha256"], "archived": arch,
                           "next_version": version + 1},
                     critic_findings=unfixed_findings(a.task_dir, arch),
                     units=[{"id": u["id"], "title": u["title"], "status": u["status"], "depends_on": u["depends_on"]}
                            for u in st["units"]])
    reqs = None if resume else requirement_files(a.task_dir, st)
    with cbm_lock():
        rec = prepare(a.task_dir, st, tip)
        if resume:
            launch(a.task_dir, st, rec, "planner", a.mode if a.mode == "revise" else f"{a.mode}-answers",
                   writes=writes, check=check, model=a.model, resume=resume, rnd=rnd)
        else:
            brief = dict(planner_brief(a.task_dir, st, rec, a.mode, check, reqs), **extra)
            if a.answers:
                brief["answers"] = keep_answers(a.task_dir, "planner", a.answers)
            launch(a.task_dir, st, rec, "planner", a.mode, writes=writes, check=check, model=a.model, brief=brief,
                   meta={"merged_unit": a.merged_unit} if a.merged_unit else None)
    outputs(a.task_dir, "plan.md", "verdict.json")
    if a.mode == "replan" or (a.mode == "revise" and st["stage"] == "units"):
        v = (st["plan"]["version"] or 0) + 1
        print(f"next: plan-run.py critic --task-dir {task}; then transition.py plan-revised {task} --version {v} "
              f"--sha256 {sha256(os.path.join(task, 'plan.md'))}")


def cmd_critic(a):
    st = state(a.task_dir)
    need(st["stage"] in ("plan", "units"), f"the critic runs in stage plan or units (a re-plan); task {st['task_id']} "
                                         f"is in stage {st['stage']}")
    plan = local_plan(a.task_dir, st)
    need(read_json(planning_path(a.task_dir)), "no planning.json: the planner has not planned this task")
    os.makedirs(os.path.join(a.task_dir, "critic"), exist_ok=True)
    out = os.path.abspath(os.path.join(a.task_dir, "critic", "findings.json"))
    reqs = requirement_files(a.task_dir, st)
    with cbm_lock():
        rec = prepare(a.task_dir, st)
        brief = {"task_id": st["task_id"], "role": "plan-critic", "plan": plan,
                 "records": os.path.join(os.path.dirname(plan), "records"),
                 "requirements": reqs, "repo_root": rec["worktree"],
                 "base_commit": rec["base"], "cbm_project": rec["cbm_project"],
                 "rules": os.path.join(REFERENCES, "planning.md"),
                 "skeletons": {"findings": os.path.join(SKELETONS, "findings.json")}, "out_file": out}
        prior = sorted(glob.glob(os.path.join(a.task_dir, "critic", "plan.r*.md")),
                       key=lambda p: int(re.search(r"plan\.r(\d+)\.md$", p).group(1)))
        if prior:
            n = re.search(r"plan\.r(\d+)\.md$", prior[-1]).group(1)
            brief["previous_round"] = {"round": int(n), "plan": os.path.abspath(prior[-1]),
                                       "findings": os.path.abspath(os.path.join(a.task_dir, "critic",
                                                                                f"findings.r{n}.json"))}
        launch(a.task_dir, st, rec, "plan-critic", "review", writes=[(out, False)], check=None, model=a.model,
               brief=brief)
    outputs(a.task_dir, "critic/findings.json")
    shutil.copy(plan, os.path.join(os.path.dirname(out), "reviewed-plan.md"))  # critic-clear: bookkeeping edits
    need((read_json(out) or {}).get("plan_sha256") == sha256(plan),
         "critic/findings.json carries a plan_sha256 that is not plan.md's: critic-clear will refuse it; rerun the critic")


def cmd_teardown(a):
    st = state(a.task_dir)
    need(st["stage"] in ("close", "closed") or st["status"] == "abandoned",
         f"task {st['task_id']} is in stage {st['stage']}: the planning worktree stays until close (re-plans use it)")
    rec = read_json(planning_path(a.task_dir)) or {}
    wt = os.path.join(WORKTREES, f"{task_key(st)}-plan")
    if os.path.isdir(wt):
        sh("git", "-C", os.path.expanduser(params()["repo"]["root"]), "worktree", "remove", "--force", wt)
        print(f"removed {wt}")
    if rec.get("cbm_project"):
        cbm(st, "delete_project", {"project": rec["cbm_project"]})
        print(f"removed the planning index {rec['cbm_project']} from {cache_dir(st)}")
    mcp = os.path.join(MCP_DIR, f"{task_key(st)}-plan.json")
    if os.path.exists(mcp):
        os.remove(mcp)
    if rec:
        rec["torn_down_at"] = now()
        write_json(planning_path(a.task_dir), rec)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("requirements", "planner", "critic", "teardown"))
    ap.add_argument("--task-dir", required=True)
    ap.add_argument("--mode", choices=("plan", "revise", "replan"), help="planner only; default plan")
    ap.add_argument("--answers", help="requirements, planner plan|replan: a file of the operator's answers")
    ap.add_argument("--extra-rounds", type=int, help="planner revise: critic rounds past the budget, granted by the "
                                                     "operator")
    ap.add_argument("--merged-unit", help="planner --mode replan: the unit that merged")
    ap.add_argument("--model", choices=("haiku", "sonnet", "opus", "fable"))
    a = ap.parse_args(argv)
    if a.mode and a.cmd != "planner":
        ap.error("--mode is the planner's")
    a.mode = a.mode or "plan"
    if a.merged_unit and not (a.cmd == "planner" and a.mode == "replan"):
        ap.error("--merged-unit goes with planner --mode replan")
    if a.answers and not (a.cmd == "requirements" or (a.cmd == "planner" and a.mode != "revise")):
        ap.error("--answers goes with requirements, or planner --mode plan|replan")
    if a.model and a.cmd == "teardown":
        ap.error("--model does not apply to teardown")
    {"requirements": cmd_requirements, "planner": cmd_planner, "critic": cmd_critic,
     "teardown": cmd_teardown}[a.cmd](a)


if __name__ == "__main__":
    main()
