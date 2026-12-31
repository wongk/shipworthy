#!/usr/bin/env python3
"""Drive a task's planning roles: the requirements analyst, the planner and the plan critic.

Usage:
  plan-run.py requirements --task-dir DIR [--answers FILE [--add-issue ISS-n ...]] [--model TIER]
      Stage requirements. Fetches every state.json `source` slug from ClosedLoop into requirements/sources/
      (index: requirements/sources.json), then runs the analyst in review mode over them. It writes
      requirements/readiness.json and requirements/issues/, which spec-valid and questions-clear read.
      --answers: the operator's answers, applied to the finished output (focus `answers`); no refetch.
      --add-issue: an existing issue that joins the set now; only it is fetched, and the others stay at the version
      the analyst read. Goes with --answers or --critique.
  plan-run.py planner --task-dir DIR [--mode plan|revise|replan] [--merged-unit U | --widened-unit U]
                       [--answers FILE] [--model TIER]
      plan    stage plan: writes plan.md, records/ and verdict.json in the task dir; its gates run set-plan,
              validate-plan, outline-length and overlap-check
      revise  resumes the last planner session against critic/findings.json, archived first as
              critic/findings.r<n>.json, with the plan it reviewed as critic/plan.r<n>.md
      replan  stage units, after --merged-unit U merged: moves the planning worktree to the current
              origin/<default> tip (which must contain U's merge commit), keeps the recorded plan as
              plan.v<N>.md, and passes U's merge commit, verdict deviations, scope widenings and fixed review
              findings. Then: the critic, and `transition.py plan-revised --version N+1`
              With --widened-unit U instead: U is in work and scope-check or size-budget returned it to the planner; its
              verdict's widenings and the gate's reason are the input, and its own section is re-planned
      --answers (plan, replan): the operator's planning rulings; resumes the last planner session if any
  plan-run.py critic    --task-dir DIR [--model TIER]   writes critic/findings.json, which critic-clear reads
  plan-run.py req-critic --task-dir DIR --phase derive|compare|reconcile [--model TIER]
      The requirements critic (Revision 5.1 chunk 4; PRD sets and params requirements_critique.tracks).
      derive     stage requirements: from the sources alone, requirements/critic/expected.json; the analyst's
                 issues and readiness are denied to it, and a run whose transcript touched them is invalid
      compare    resumes that session with the analyst's output open: requirements/critic/findings.json, which
                 the requirements-critique gate reads (the last round's archived as findings.r<n>.json)
      reconcile  stage close, a standalone task: requirements/critic/reconcile.json, one row per requirement,
                 which the requirements-reconcile gate reads
  plan-run.py requirements --task-dir DIR --critique [--extra-rounds N]
      The analyst answers the critic's findings.json (focus `critique`); then req-critic --phase compare again.
      Refused after budgets.critic_rounds rounds still blocked, unless the operator grants --extra-rounds.
  plan-run.py teardown  --task-dir DIR                  at close: remove the planning worktree and its index

Every role reads the task's planning worktree, a detached checkout of origin/<default branch> at
~/.cache/delivery/worktrees/<task>-plan, indexed by codebase-memory-mcp in the cache root every
delivery session shares; planning.json in the task dir records it. A task's sessions run one at a time under the
task's own lock; other tasks plan side by side. Each run leaves
runs/<nnn>-<role>-<mode>[-r<n>].{meta.json,brief.json,json,err} in the task dir.
State moves only through transition.py; this script never advances the task.
"""
import argparse
import glob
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
import sessions  # noqa: E402
import support  # noqa: E402
import unit_records  # noqa: E402
from support import plugin_params as params, read_json_or_exit as read_json, same_sha, write_json  # noqa: E402
from schemas import validate  # noqa: E402
from sessions import (check_script, gate_cmd, keep_answers, last_session, need, now, outputs,  # noqa: E402
                      planning_path, rule, runs_dir, sha256)

LAUNCHER = sessions.LAUNCHER
TRANSITION = sessions.TRANSITION
GATES = sessions.GATES
REFERENCES = sessions.REFERENCES
SKELETONS = sessions.SKELETONS
WORKTREES = sessions.WORKTREES
# The planning worktree is indexed into the shared params code_intelligence.cache_dir, as unit worktrees are: one
# daemon per machine refuses a second cache root (params _one_cache_root), and a re-plan runs while units are in
# flight. Teardown deletes the planning project from it, not the directory.
CBM_ROOT = None  # None: params code_intelligence.cache_dir
MCP_DIR = sessions.MCP_DIR
LOCKS = sessions.PLAN_LOCKS
TRANSCRIPTS = sessions.TRANSCRIPTS
CBM = None  # the codebase-memory-mcp command; None: npx at params code_intelligence.version
ROLES = {"requirements": "requirements-analyst", "planner": "planner", "critic": "plan-critic",
         "req-critic": "requirements-critic"}
ROLE_TIER = {"requirements-analyst": "opus", "requirements-critic": "opus", "planner": "opus", "plan-critic": "opus"}
# Roles whose rules rest on the index's traces (planning.md §2: trace_path for every caller), so a run that never
# called it is invalid. The analyst checks the issue's claims, often literal line references a text search settles:
# its run is valid when the index was there to use (ISS-5: two analyst runs had it and grepped instead).
MUST_CALL_CBM = ("planner", "plan-critic")
# No planning role talks to GitHub or ClosedLoop: the driver fetches what they need (sessions.SECRET_ENV). Their
# isolation is sessions.PLANNING_ALLOW and PLANNING_DENY.


def planning():
    """The planning-session runner, from this module's settings as they are at the call (tests point them at a
    sandbox)."""
    return sessions.Planning(sessions.Roles(ROLE_TIER, MUST_CALL_CBM), params=params, worktrees=WORKTREES,
                             cbm_root=CBM_ROOT, mcp_dir=MCP_DIR, locks=LOCKS, transcripts=TRANSCRIPTS,
                             launcher=LAUNCHER, cbm=CBM)


def workspace(task_dir, st):
    return sessions.Workspace(task_dir, st.get("task_id"))


def state(task_dir):
    st = read_json(os.path.join(task_dir, "state.json"))
    need(st is not None, f"{task_dir} has no state.json: run transition.py init first")
    return st


def plan_lock(task_dir, st):
    return planning().lock(workspace(task_dir, st))


def prepare(task_dir, st, tip=None):
    return planning().prepare(workspace(task_dir, st), tip)


def launch(task_dir, st, rec, role, mode, **kw):
    """Run one headless session of `role` in the planning worktree (call under plan_lock); return its result."""
    return planning().launch(workspace(task_dir, st), rec, role, mode, **kw)


def cbm_usage(worktree_path, session_id):
    return sessions.cbm_usage(TRANSCRIPTS, worktree_path, session_id)


# Inputs

def fetch(slug):
    """(text, version, sha256) of a ClosedLoop document's latest version."""
    import closedloop
    return closedloop.Client().content(slug)


def added_issues(task_dir):
    """The issues that joined the set after its sources were first fetched (--add-issue)."""
    doc = read_json(os.path.join(task_dir, "requirements", "sources.json")) or {"sources": []}
    return [s["slug"] for s in doc["sources"] if s.get("added")]


def add_issues(task_dir, st, slugs):
    """Fetch each issue in `slugs` that the snapshot lacks and add it; the other sources keep their version."""
    path = os.path.join(task_dir, "requirements", "sources.json")
    doc = read_json(path)
    need(doc is not None, "requirements/sources.json does not exist: run requirements first")
    for slug in slugs:
        if slug in {s["slug"] for s in doc["sources"]}:
            print(f"{slug} is already in the set's sources")
            continue
        doc["sources"].append(dict(fetch_source(task_dir, slug), added=True))
        write_json(path, doc)
        print(f"fetched {slug} v{doc['sources'][-1]['version']} into requirements/sources/")


def fetch_source(task_dir, slug):
    try:
        text, version, sha = fetch(slug)
    except (RuntimeError, OSError, ValueError) as e:
        sys.exit(f"fetching {slug} from ClosedLoop: {e}")
    path = os.path.join(task_dir, "requirements", "sources", f"{slug}.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return {"slug": slug, "version": version, "sha256": sha, "file": os.path.abspath(path)}


def fetch_sources(task_dir, st):
    """Snapshot every source slug into requirements/sources/; return the analyst's `sources`."""
    d = os.path.join(task_dir, "requirements", "sources")
    os.makedirs(d, exist_ok=True)
    snap = [fetch_source(task_dir, slug) for slug in st["source"]]
    snap += [dict(fetch_source(task_dir, slug), added=True) for slug in added_issues(task_dir)
             if slug not in st["source"]]
    write_json(os.path.join(task_dir, "requirements", "sources.json"), {"fetched_at": now(), "sources": snap})
    print("fetched " + ", ".join(f"{s['slug']} v{s['version']}" for s in snap) + " into requirements/sources/")
    return [{k: s[k] for k in ("slug", "version", "file")} for s in snap]


def snapshot(task_dir, st):
    doc = read_json(os.path.join(task_dir, "requirements", "sources.json")) or {"sources": []}
    have = {s["slug"]: s for s in doc["sources"] if os.path.isfile(s["file"])}
    missing = [s for s in st["source"] if s not in have]
    need(not missing, f"requirements/sources.json has no snapshot of {', '.join(missing)}: run requirements without "
                      "--answers first")
    return [{k: have[s][k] for k in ("slug", "version", "file")}
            for s in st["source"] + [x for x in added_issues(task_dir) if x not in st["source"]]]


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


def plan_checks(task_dir, record):
    """Plan gates the planner can pass itself (critic-clear and record-immutable come after it). In stage plan
    it records the plan first; a re-plan is recorded by the orchestrator with plan-revised, after the critic."""
    task = os.path.abspath(task_dir)
    cmds = []
    if record:
        cmds.append(f"python3 -I {shlex.quote(TRANSITION)} set-plan {shlex.quote(task)} --path "
                    f"{shlex.quote(os.path.join(task, 'plan.md'))} || exit 2")
    return cmds + [gate_cmd(g, task_dir) for g in ("validate-plan", "outline-length", "overlap-check")]


def last_replan_of(task_dir):
    """(merged unit, widened unit) of the latest planner run when it was a replan (or answers resuming one), else
    None."""
    for meta in sorted(glob.glob(os.path.join(runs_dir(task_dir), "*.meta.json")), reverse=True):
        m = read_json(meta) or {}
        if m.get("role") == "planner":
            return (m.get("merged_unit"), m.get("widened_unit")) if str(m.get("mode", "")).startswith("replan") \
                else None
    return None


# Subcommands

def approved_architecture(task_dir, st):
    """[architecture.md, evidence.md?] of each source document's approved workstream (arch-run.py), beside the task dir in
    the delivery root. A document (a PRD or any other) whose workstream exists but is not approved stops the analyst: issues are split along
    the approved architecture, never ahead of it."""
    root = os.path.dirname(os.path.abspath(task_dir))
    files = []
    for slug in st["source"]:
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
    critique = None
    if a.critique:
        need(os.path.exists(os.path.join(out, "readiness.json")), "--critique revises a finished output, and "
             "requirements/readiness.json does not exist: run requirements first")
        critique = critique_round_allowed(a.task_dir, a.extra_rounds or 0)
        add_issues(a.task_dir, st, a.add_issue)
        sources = snapshot(a.task_dir, st)
    elif a.answers:
        need(os.path.exists(os.path.join(out, "readiness.json")),
             "--answers applies to a finished output, and requirements/readiness.json does not exist: run "
             "requirements first")
        add_issues(a.task_dir, st, a.add_issue)
        sources = snapshot(a.task_dir, st)
        answers = keep_answers(a.task_dir, "requirements", a.answers)
    else:
        sources = fetch_sources(a.task_dir, st)
    architecture = approved_architecture(a.task_dir, st)
    os.makedirs(os.path.join(out, "issues"), exist_ok=True)
    check = check_script(a.task_dir, "requirements", [gate_cmd("spec-valid", a.task_dir)])
    with plan_lock(a.task_dir, st):
        rec = prepare(a.task_dir, st)
        brief = {"task_id": st["task_id"], "role": "requirements-analyst", "mode": "review",
                 "focus": "critique" if critique else "answers" if a.answers else "all", "sources": sources,
                 "repo_root": rec["worktree"],
                 "base_commit": rec["base"], "cbm_project": rec["cbm_project"],
                 "rules": os.path.join(REFERENCES, "requirements.md"),
                 "skeletons": {"issue": os.path.join(SKELETONS, "issue.md"),
                               "readiness": os.path.join(SKELETONS, "readiness.json")},
                 "out_dir": out, "gates": [check]}
        if a.answers:
            brief["answers"] = answers
        if critique:
            brief["critique"] = critique
        if a.add_issue:
            brief["added_issues"] = a.add_issue
        if architecture:
            brief["architecture"] = architecture
        launch(a.task_dir, st, rec, "requirements-analyst",
               "critique" if critique else "answers" if a.answers else "review", brief=brief,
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
            "limits": {"unit_soft_lines": p["pr_target_lines"][1], "unit_hard_lines": p["pr_hard_lines"],
                       "outline_lines": p["outline_lines"]},
            "gates": [check]}


def unfixed_findings(task_dir, plan):
    """The critic's blocking and should_fix findings on this exact plan text: no revise answered them, so a re-plan
    must (ISS-13: one folded into a brief, not the plan, came back on the next critic round)."""
    doc = read_json(os.path.join(task_dir, "critic", "findings.json"))
    if not doc or validate("findings", doc)[0] or doc["plan_sha256"] != sha256(plan):
        return []
    return [f for f in doc["findings"] if f["grade"] in ("blocking", "should_fix")]


def planner_writes(task_dir):
    t = os.path.abspath(task_dir)
    return [(os.path.join(t, "plan.md"), False), (os.path.join(t, "records"), True),
            (os.path.join(t, "verdict.json"), False)]


def fixed_findings(task_dir, uid):
    """Review and PR findings that triage marked fix, over every round, each with what the finding said."""
    d = os.path.join(task_dir, "units", uid)
    reviews = unit_records.distinct_rounds(d, "review")
    pr = {f["id"]: f for f in (read_json(os.path.join(d, "pr-threads.json")) or {}).get("findings") or []}
    out = []
    for t in unit_records.distinct_rounds(d, "triage"):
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


def verdict_evidence(task_dir, st, uid):
    """The re-planned unit's deviations and scope widenings, from its verdict and the task record."""
    rel = f"units/{uid}/verdict.json"
    verdict = read_json(os.path.join(task_dir, rel))
    need(verdict is not None, f"no {rel}: the unit's deviations and widenings are the re-plan's input")
    errors, _ = validate("verdict", verdict)
    need(not errors, f"{rel} is invalid ({errors[0] if errors else ''})")
    widenings = list(verdict["scope_widenings"])
    for w in st["scope_widenings"]:
        if w["unit"] == uid and w["path"] not in {x["path"] for x in widenings}:
            widenings.append({"path": w["path"], "reason": w["reason"]})
    return {"path": os.path.abspath(os.path.join(task_dir, rel)), "status": verdict["status"],
            "deviations": verdict["deviations"], "scope_widenings": widenings}


def widened_evidence(task_dir, st, uid):
    """The replan brief's `widened_unit` and `verdict` for a unit scope-check or size-budget returned to the planner."""
    u = next((x for x in st["units"] if x["id"] == uid), None)
    need(u, f"no unit {uid} in state.json")
    back = unit_records.returned_to_planner(u)
    need(back, f"unit {uid} is {u['status']} and scope-check did not return it to the planner, nor did size-budget: "
         "--widened-unit re-plans only a unit in work, without a PR, whose recorded gate says so (retry its advance to "
         "record it)")
    verdict = verdict_evidence(task_dir, st, uid)
    if "size-budget" in back:
        verdict["followups"] = read_json(verdict["path"]).get("followups") or []  # where the implementer would cut it
    return {"widened_unit": dict({"id": uid, "title": u["title"], "status": u["status"], "base": u.get("base"),
                                  "branch": u.get("branch"), "head": u.get("head"), "worktree": u.get("worktree")},
                                 **{g.replace("-", "_"): detail for g, detail in back.items()}),
            "verdict": verdict}


def merged_evidence(task_dir, st, uid):
    """The replan brief's `merged_unit`, `verdict` and `triage` for a merged unit."""
    u = next((x for x in st["units"] if x["id"] == uid), None)
    need(u, f"no unit {uid} in state.json")
    need(u["status"] in ("merged", "reconciled"), f"unit {uid} is {u['status']}: a re-plan follows a merge")
    need(u.get("merge_commit"), f"unit {uid} has no merge_commit: record it (transition.py set-unit --field "
                                "merge_commit) before re-planning")
    d = os.path.join(task_dir, "units", uid)
    triage_files = unit_records.archives(d, "triage") + glob.glob(unit_records.current(d, "triage"))
    return {"merged_unit": {"id": uid, "title": u["title"], "merge_commit": u["merge_commit"], "base": u.get("base"),
                            "branch": u.get("branch"), "pr": u.get("pr"), "churn": u.get("churn")},
            "verdict": verdict_evidence(task_dir, st, uid),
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


def version_recorded_at(task_dir):
    """Epoch seconds when the task's plan was last recorded or the task entered stage plan (state history), else 0."""
    import calendar
    st = state(task_dir)
    # A refused advance or plan-revised is logged with `to` equal to `from`: it recorded nothing, so it starts no
    # new budget.
    at = [h.get("at") or "" for h in st.get("history") or [] if h.get("unit") is None
          and str(h.get("to", "")).startswith("plan") and h.get("to") != h.get("from")]
    if not at:
        return 0
    try:
        return calendar.timegm(time.strptime(max(at)[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return 0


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
    # implementer in the units' briefs (unit-run.py brief). ISS-8 revised twice for should_fix findings alone.
    need(any(f["grade"] == "blocking" for f in doc["findings"]),
         "nothing to revise: the critic's findings hold no blocking finding; its should_fix findings go to the "
         "units' briefs (unit-run.py brief), so the plan proceeds as it is")
    kept = sessions.archived_round(d, doc)
    if kept:
        return kept
    n = sessions.critic_rounds(d) + 1
    # A plan still blocked after this many rounds is not converging, and another revise rarely makes it: ISS-6
    # took 10 rounds (~$65, 90 minutes), most of them on false claims each revision added. Escalate instead.
    # The budget is per plan version: rounds archived since the plan (or its last re-plan) was last recorded. Counted
    # across the task, one blocking finding on ISS-10's second re-plan spent it.
    cap = sessions.critic_budget(params)
    since = version_recorded_at(task_dir)
    used = sum(1 for f in glob.glob(os.path.join(d, "findings.r*.json")) if os.path.getmtime(f) >= since) + 1
    need(used <= cap + extra_rounds, f"the plan is still blocked after {used - 1} critic round(s) on this version "
         f"(budget {cap}): do not "
         "revise again. Escalate in the digest (orchestrator.md, plan does not converge): what each round's blocking "
         "findings were about, and the choices: narrow or split the issue, send the open design to the architect, or "
         "grant more rounds (planner --mode revise --extra-rounds N, on the operator's word only)")
    return sessions.keep_critic_round(d, n, plan, "plan")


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
                       "previous revision added unchecked (ISS-6: 10 rounds). "
                       f"Run the gates again ({check}) and rewrite the verdict.")
    elif a.answers and last_session(a.task_dir, "planner") and (a.mode != "replan" or
                                                               last_replan_of(a.task_dir) ==
                                                               (a.merged_unit, a.widened_unit)):
        # Answers to the questions the last session asked. A replan for a newly merged unit is a new session (with
        # the answers in its brief): resuming U1's replan for U2 skipped the new tip, U2's evidence and the archive
        # of the recorded plan (ISS-10).
        answers = keep_answers(a.task_dir, "planner", a.answers)
        resume = (last_session(a.task_dir, "planner"),
                  f"The human answered your questions in {answers}. Treat the answers as requirements, finish the "
                  f"plan, run the gates again ({check}), and write the verdict again.")
    elif a.mode == "replan":
        need(bool(a.merged_unit) != bool(a.widened_unit),
             "planner --mode replan needs --merged-unit U (the unit whose merge prompts it) or --widened-unit U (the "
             "unit scope-check or size-budget returned to the planner), one of them")
        plan = local_plan(a.task_dir, st)
        planned = [u["id"] for u in st["units"] if u["status"] == "planned"]
        need(planned or a.widened_unit, "no unit is at planned: nothing to re-plan")
        extra = (widened_evidence(a.task_dir, st, a.widened_unit) if a.widened_unit
                 else merged_evidence(a.task_dir, st, a.merged_unit))
        tip = planning().origin_tip()
        if a.merged_unit:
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
    meta = {k: v for k, v in (("merged_unit", a.merged_unit), ("widened_unit", a.widened_unit)) if v} or None
    with plan_lock(a.task_dir, st):
        rec = prepare(a.task_dir, st, tip)
        if resume:
            launch(a.task_dir, st, rec, "planner", a.mode if a.mode == "revise" else f"{a.mode}-answers",
                   writes=writes, check=check, model=a.model, resume=resume, rnd=rnd,
                   meta=meta)
        else:
            brief = dict(planner_brief(a.task_dir, st, rec, a.mode, check, reqs), **extra)
            if a.answers:
                brief["answers"] = keep_answers(a.task_dir, "planner", a.answers)
            launch(a.task_dir, st, rec, "planner", a.mode, writes=writes, check=check, model=a.model, brief=brief,
                   meta=meta)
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
    with plan_lock(a.task_dir, st):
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


def critique_applies(st):
    """True for a document split into issues (support.document_of) and for a task on a params requirements_critique track."""
    cfg = params().get("requirements_critique") or {}
    return support.document_of(st) is not None or \
        st.get("track") in (cfg.get("tracks") or [])


def critic_dir(task_dir):
    d = os.path.join(task_dir, "requirements", "critic")
    os.makedirs(d, exist_ok=True)
    return d


def critique_rounds(task_dir):
    """The compare rounds the critic has finished: the archived ones plus the current findings.json."""
    d = os.path.join(task_dir, "requirements", "critic")
    return len(glob.glob(os.path.join(d, "findings.r*.json"))) + int(os.path.exists(os.path.join(d, "findings.json")))


def critique_round_allowed(task_dir, extra_rounds):
    """The findings file the analyst answers; refuses with nothing blocking, or past the round budget."""
    path = os.path.abspath(os.path.join(task_dir, "requirements", "critic", "findings.json"))
    doc = read_json(path)
    need(doc is not None, "no requirements/critic/findings.json: run req-critic --phase compare first")
    open_ = [f for f in doc.get("findings") or [] if f.get("grade") in ("blocking", "should_fix")]
    need(open_, "the critic's findings have nothing blocking or should_fix to answer")
    budget_ = params()["budgets"].get("critic_rounds", 3) + extra_rounds
    blocked = any(f.get("grade") == "blocking" for f in open_)
    need(not blocked or critique_rounds(task_dir) < budget_,
         f"{critique_rounds(task_dir)} critic rounds and still blocked (budgets.critic_rounds {budget_}): put it to "
         "the operator in the digest as one question, with what each round's blocking findings were about, and the "
         "choices: narrow or split the work, the operator settles the open point, or more rounds (--extra-rounds N)")
    return path


def source_shas(task_dir):
    doc = read_json(os.path.join(task_dir, "requirements", "sources.json")) or {"sources": []}
    return [{k: s[k] for k in ("slug", "version", "file", "sha256")} for s in doc["sources"]]


def cmd_req_critic(a):
    st = state(a.task_dir)
    need(critique_applies(st), f"task {st['task_id']} is on track {st['track']} and names no PRD: no requirements "
                               "critique (params requirements_critique.tracks)")
    want = "close" if a.phase == "reconcile" else "requirements"
    need(st["stage"] == want, f"req-critic --phase {a.phase} runs in stage {want}; task {st['task_id']} is in stage "
                              f"{st['stage']}")
    req = os.path.abspath(os.path.join(a.task_dir, "requirements"))
    d = os.path.abspath(critic_dir(a.task_dir))
    expected, findings = os.path.join(d, "expected.json"), os.path.join(d, "findings.json")
    readiness, issues = os.path.join(req, "readiness.json"), os.path.join(req, "issues")
    cfg = params().get("requirements_critique") or {}
    common = {"task_id": st["task_id"], "role": "requirements-critic", "phase": a.phase,
              "rules": os.path.join(REFERENCES, "requirements-critique.md"),
              "escalation": os.path.join(REFERENCES, "escalation.md"),
              "production_profile": cfg.get("production_profile"), "expected_file": expected}
    if a.phase == "derive":
        sources = source_shas(a.task_dir)
        need(sources, "requirements/sources.json has no sources: run requirements first (it fetches them)")
        with plan_lock(a.task_dir, st):
            rec = prepare(a.task_dir, st)
            brief = dict(common, sources=sources, repo_root=rec["worktree"], base_commit=rec["base"],
                         cbm_project=rec["cbm_project"],
                         skeletons={"expected": os.path.join(SKELETONS, "req-expected.json")})
            blind = [rule("Read", issues, tree=True), rule("Read", readiness)]
            r = launch(a.task_dir, st, rec, "requirements-critic", "derive", writes=[(expected, False)], check=None,
                       model=a.model, brief=brief, deny=blind)
        seen = sessions.touched(TRANSCRIPTS, rec["worktree"], r.get("session_id"),
                                [readiness, issues + os.sep, "readiness.json"])
        if seen:
            if os.path.exists(expected):
                os.rename(expected, expected + ".invalid")
            sys.exit(f"requirements-critic derive: INVALID: the blind phase touched the analyst's output ({', '.join(seen)}); "
                     "its expected.json was set aside as expected.json.invalid; rerun the phase")
        outputs(a.task_dir, "requirements/critic/expected.json")
        return
    if a.phase == "compare":
        need(os.path.exists(expected), "no requirements/critic/expected.json: run req-critic --phase derive first")
        need(os.path.exists(readiness), "no requirements/readiness.json: the analyst has not run")
        prior = None
        if os.path.exists(findings):
            n = len(glob.glob(os.path.join(d, "findings.r*.json"))) + 1
            os.rename(findings, os.path.join(d, f"findings.r{n}.json"))
            reviewed = os.path.join(d, "reviewed-readiness.json")
            if os.path.exists(reviewed):
                os.rename(reviewed, os.path.join(d, f"readiness.r{n}.json"))
            prior = {"round": n, "findings": os.path.join(d, f"findings.r{n}.json"),
                     "readiness": os.path.join(d, f"readiness.r{n}.json")}
        with plan_lock(a.task_dir, st):
            rec = prepare(a.task_dir, st)
            brief = dict(common, readiness=readiness, issues_dir=issues, findings_file=findings,
                         skeletons={"findings": os.path.join(SKELETONS, "req-findings.json")})
            if prior:
                brief["previous_round"] = prior
            sid = last_session(a.task_dir, "requirements-critic")
            prompt = "Phase compare. Your task:\n" + json.dumps(brief, indent=2)
            launch(a.task_dir, st, rec, "requirements-critic", "compare", writes=[(findings, False)], check=None,
                   model=a.model, brief=brief, resume=(sid, prompt) if sid else None,
                   rnd=(prior or {}).get("round", 0) + 1)
        outputs(a.task_dir, "requirements/critic/findings.json")
        shutil.copy(readiness, os.path.join(d, "reviewed-readiness.json"))
        need((read_json(findings) or {}).get("readiness_sha256") == sha256(readiness),
             "requirements/critic/findings.json carries a readiness_sha256 that is not readiness.json's: the gate "
             "will refuse it; rerun the compare")
        return
    need(os.path.exists(expected), "no requirements/critic/expected.json: this task had no requirements critique")
    out = os.path.join(d, "reconcile.json")
    with plan_lock(a.task_dir, st):
        rec = prepare(a.task_dir, st)
        brief = dict(common, findings_file=findings, units=os.path.abspath(os.path.join(a.task_dir, "units")),
                     reconcile_file=out, repo_root=rec["worktree"], cbm_project=rec["cbm_project"],
                     skeletons={"reconcile": os.path.join(SKELETONS, "req-reconcile.json")})
        launch(a.task_dir, st, rec, "requirements-critic", "reconcile", writes=[(out, False)], check=None,
               model=a.model, brief=brief)
    outputs(a.task_dir, "requirements/critic/reconcile.json")


def cmd_teardown(a):
    st = state(a.task_dir)
    need(st["stage"] in ("close", "closed") or st["status"] == "abandoned",
         f"task {st['task_id']} is in stage {st['stage']}: the planning worktree stays until close (re-plans use it)")
    planning().teardown(workspace(a.task_dir, st), "removed the planning index {project} from {cache}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("requirements", "planner", "critic", "req-critic", "teardown"))
    ap.add_argument("--phase", choices=("derive", "compare", "reconcile"), help="req-critic only")
    ap.add_argument("--critique", action="store_true", help="requirements: the analyst answers the critic's findings")
    ap.add_argument("--task-dir", required=True)
    ap.add_argument("--mode", choices=("plan", "revise", "replan"), help="planner only; default plan")
    ap.add_argument("--answers", help="requirements, planner plan|replan: a file of the operator's answers")
    ap.add_argument("--add-issue", nargs="+", default=[], metavar="ISS-n", type=str.upper,
                    help="requirements --answers|--critique: existing issues that join the set now")
    ap.add_argument("--extra-rounds", type=int, help="planner revise, requirements --critique: critic rounds past the "
                                                     "budget, granted by the operator")
    ap.add_argument("--merged-unit", help="planner --mode replan: the unit that merged")
    ap.add_argument("--widened-unit", help="planner --mode replan: the unit in work that scope-check or size-budget returned")
    ap.add_argument("--model", choices=("haiku", "sonnet", "opus", "fable"))
    a = ap.parse_args(argv)
    if a.mode and a.cmd != "planner":
        ap.error("--mode is the planner's")
    a.mode = a.mode or "plan"
    if (a.merged_unit or a.widened_unit) and not (a.cmd == "planner" and a.mode == "replan"):
        ap.error("--merged-unit and --widened-unit go with planner --mode replan")
    if a.answers and not (a.cmd == "requirements" or (a.cmd == "planner" and a.mode != "revise")):
        ap.error("--answers goes with requirements, or planner --mode plan|replan")
    if (a.cmd == "req-critic") != bool(a.phase):
        ap.error("--phase goes with req-critic, and req-critic needs it")
    if a.critique and (a.cmd != "requirements" or a.answers):
        ap.error("--critique goes with requirements, without --answers")
    if a.add_issue and not (a.cmd == "requirements" and (a.answers or a.critique)):
        ap.error("--add-issue goes with requirements --answers or --critique")
    if any(not support.ISSUE_SLUG.match(s) for s in a.add_issue):
        ap.error("--add-issue takes issue slugs (ISS-n)")
    if a.model and a.cmd == "teardown":
        ap.error("--model does not apply to teardown")
    {"requirements": cmd_requirements, "planner": cmd_planner, "critic": cmd_critic, "req-critic": cmd_req_critic,
     "teardown": cmd_teardown}[a.cmd](a)


if __name__ == "__main__":
    main()
