"""Tests for scripts/plan-run.py, the planning roles' driver, against a fake launcher, a fake codebase-memory-mcp and a
local origin. The fake launcher can play the role (FAKE_ACT=1): it writes the role's output where the brief says and
runs the brief's check script, so the real gates show the outputs land where they read them."""
import copy
import fcntl
import glob
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
os.environ["DELIVERY_CLOSEDLOOP_SYNC"] = "0"  # never move real ClosedLoop issues from a test
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
SCRIPTS = os.path.join(ROOT, "scripts")
GATES = os.path.join(SCRIPTS, "gates")
sys.path.insert(0, SCRIPTS)
sys.path.insert(0, TESTS)
import sessions  # noqa: E402
import transition  # noqa: E402
from test_transition import executable  # noqa: E402

GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)


def git(cwd, *argv):
    return subprocess.run(["git", "-C", cwd, *argv], check=True, capture_output=True, text=True,
                          env=GIT_ENV).stdout.strip()


def dump(path, doc):
    with open(path, "w") as fh:
        json.dump(doc, fh, indent=2)


def load_plan_run():
    loader = importlib.machinery.SourceFileLoader("plan_run", os.path.join(SCRIPTS, "plan-run.py"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("plan_run", loader))
    loader.exec_module(mod)
    return mod


FAKE_LAUNCHER = r'''#!/usr/bin/env python3
import hashlib, json, os, subprocess, sys
sys.path.insert(0, os.environ["FAKE_TESTS"])
argv = sys.argv[1:]
log = os.environ["FAKE_LOG"]
agent = argv[argv.index("--agent") + 1]
brief = None if "--resume" in argv else json.loads(argv[-1].split("\n", 1)[1])
gate = None
if agent == "delivery:requirements-critic" and os.environ.get("FAKE_ACT"):
    from test_requirements_critique import act_critic
    act_critic(json.loads(argv[-1].split("\n", 1)[1]), argv)
elif brief and os.environ.get("FAKE_ACT"):
    if agent == "delivery:requirements-analyst":
        from test_requirements_gates import ISSUE, readiness
        os.makedirs(os.path.join(brief["out_dir"], "issues"), exist_ok=True)
        json.dump(readiness(), open(os.path.join(brief["out_dir"], "readiness.json"), "w"))
        open(os.path.join(brief["out_dir"], "issues", "ISS-2.md"), "w").write(
            ISSUE.format(blocked="none", questions="- none"))
    elif agent == "delivery:planner":
        from test_plan_gates import PLAN
        open(os.path.join(brief["out_dir"], "plan.md"), "w").write(PLAN)
        os.makedirs(os.path.join(brief["out_dir"], "records"), exist_ok=True)
        open(os.path.join(brief["out_dir"], "records", "ADR-1.md"), "w").write("# ADR: x\n\n**Status:** DRAFT\n")
        json.dump({"status": "done"}, open(os.path.join(brief["out_dir"], "verdict.json"), "w"))
    elif agent == "delivery:plan-critic":
        sha = hashlib.sha256(open(brief["plan"], encoding="utf-8").read().encode()).hexdigest()
        json.dump({"task_id": brief["task_id"], "plan": brief["plan"], "plan_sha256": sha, "summary": "s",
                   "findings": [{"id": "F-1", "grade": os.environ.get("FAKE_GRADE", "should_fix"), "kind": "scope",
                                 "where": "U2", "text": os.environ.get("FAKE_TEXT", "narrow it"), "evidence": []}]},
                  open(brief["out_file"], "w"))
    if brief.get("gates"):
        p = subprocess.run(brief["gates"], capture_output=True, text=True)
        gate = {"exit": p.returncode, "out": p.stdout + p.stderr}
env = {k: os.environ.get(k) for k in ("DELIVERY_MCP_SERVERS", "DELIVERY_CBM_CACHE_DIR", "DELIVERY_MCP_FILE",
                                      "CLOSEDLOOP_API_KEY", "GH_TOKEN")}
with open(log, "a") as fh:
    fh.write(json.dumps({"tool": "launcher", "argv": argv, "cwd": os.getcwd(), "env": env, "gate": gate}) + "\n")
n = sum(1 for line in open(log) if '"tool": "launcher"' in line)
print(json.dumps({"session_id": f"sess-{n}", "num_turns": 3, "total_cost_usd": 0.25, "duration_ms": 2000,
                  "result": "wrote it"}))
'''

FAKE_CBM = r'''#!/usr/bin/env python3
import json, os, sys
tool = sys.argv[-1]
args = json.loads(sys.stdin.read() or "{}")
cache = os.environ["CBM_CACHE_DIR"]
with open(os.environ["FAKE_LOG"], "a") as fh:
    fh.write(json.dumps({"tool": "cbm", "call": tool, "args": args, "cache": cache}) + "\n")
os.makedirs(cache, exist_ok=True)
if tool == "index_repository":
    open(os.path.join(cache, "root"), "w").write(args["repo_path"])
    print(json.dumps({"project": "plan-proj"}))
elif tool == "index_status":
    print("project: plan-proj\nroot_path: " + open(os.path.join(cache, "root")).read())
'''

FAKE_GH = "#!/bin/sh\necho '[]'\n"


class PlanRun(unittest.TestCase):
    def setUp(self):
        self.pr = load_plan_run()
        self.tmp = tempfile.TemporaryDirectory()
        t = os.path.realpath(self.tmp.name)
        self.origin = os.path.join(t, "origin.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True, env=GIT_ENV)
        seed = os.path.join(t, "seed")
        subprocess.run(["git", "clone", "-q", self.origin, seed], check=True, env=GIT_ENV, capture_output=True)
        os.makedirs(os.path.join(seed, "src"))
        open(os.path.join(seed, "src", "server.ts"), "w").write("export const x = 1\n")
        git(seed, "checkout", "-q", "-b", "main")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "one")
        git(seed, "push", "-q", "origin", "main")
        self.seed = seed
        self.repo = os.path.join(t, "repo")
        subprocess.run(["git", "clone", "-q", self.origin, self.repo], check=True, env=GIT_ENV, capture_output=True)
        self.task = os.path.join(self.repo, ".closedloop-ai", "delivery", "T1")
        with redirect_stdout(io.StringIO()):
            transition.main(["init", self.task, "--task-id", "T1", "--track", "change", "--repo-root", self.repo,
                             "--source", "PRD-1", "ISS-2"])
        prm = json.load(open(os.path.join(ROOT, "config", "params.json")))
        prm["repo"]["root"] = self.repo
        self.params = prm
        self.pr.params = lambda: copy.deepcopy(prm)
        cache = os.path.join(t, "cache")
        self.pr.WORKTREES = os.path.join(cache, "worktrees")
        self.pr.CBM_ROOT = os.path.join(cache, "cbm")
        self.pr.MCP_DIR = os.path.join(cache, "mcp")
        self.pr.LOCKS = os.path.join(cache, "locks")
        self.pr.TRANSCRIPTS = os.path.join(t, "transcripts")
        self.wt = os.path.join(self.pr.WORKTREES, "t1-plan")
        bin_dir = os.path.join(t, "bin")
        self.log = os.path.join(t, "log", "calls.jsonl")
        os.makedirs(os.path.dirname(self.log))
        self.pr.LAUNCHER = executable(os.path.join(bin_dir, "launcher"), FAKE_LAUNCHER)
        self.pr.CBM = [executable(os.path.join(bin_dir, "cbm"), FAKE_CBM)]
        self.fetched = []

        def fetch(slug):
            self.fetched.append(slug)
            return f"# {slug}\n\nThe text of {slug}.\n", 3, "f" * 64
        self.pr.fetch = fetch
        self.saved_env = dict(os.environ)
        os.environ.update(FAKE_LOG=self.log, FAKE_TESTS=TESTS, CLOSEDLOOP_API_KEY="secret", GH_TOKEN="tok",
                          DELIVERY_GH=executable(os.path.join(bin_dir, "gh"), FAKE_GH))

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved_env)
        subprocess.run(["git", "-C", self.repo, "worktree", "prune"], capture_output=True)
        self.tmp.cleanup()

    def test_the_planning_lock_holds_one_task_not_the_machine(self):
        run = self.pr.planning()

        def free(task_id):
            path = os.path.join(self.pr.LOCKS, f"{task_id.lower()}-plan.lock")
            with open(path, "w") as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
            return True
        with self.pr.plan_lock(self.task, self.st()):
            self.assertFalse(free("T1"), "a second session of the same task must wait")
            self.assertTrue(free("T2"))
            with run.lock(sessions.Workspace("/elsewhere", "T2")):  # would block for ever under one machine lock
                self.assertFalse(free("T2"))
        self.assertTrue(free("T1"))

    # helpers

    def set_state(self, **kw):
        path = os.path.join(self.task, "state.json")
        st = json.load(open(path))
        st.update(kw)
        dump(path, st)
        return st

    def st(self):
        return json.load(open(os.path.join(self.task, "state.json")))

    def run_pr(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            self.pr.main([argv[0], "--task-dir", self.task, *argv[1:]])
        return out.getvalue()

    def refused(self, contains, *argv):
        with self.assertRaises(SystemExit) as e:
            self.run_pr(*argv)
        self.assertIn(contains, str(e.exception))

    def calls(self, tool):
        if not os.path.exists(self.log):
            return []
        return [c for c in map(json.loads, open(self.log)) if c["tool"] == tool]

    def launch(self, i=-1):
        call = self.calls("launcher")[i]
        argv = call["argv"]
        allow = argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")]
        deny = argv[argv.index("--disallowedTools") + 1:argv.index("--add-dir")]
        adds = [argv[j + 1] for j, x in enumerate(argv) if x == "--add-dir"]
        brief = None if "--resume" in argv else json.loads(argv[-1].split("\n", 1)[1])
        return call, argv, allow, deny, adds, brief

    def tip(self):
        git(self.repo, "fetch", "-q", "origin")
        return git(self.repo, "rev-parse", "origin/main")

    def requirements_output(self):
        sys.path.insert(0, TESTS)
        from test_requirements_gates import ISSUE, readiness
        req = os.path.join(self.task, "requirements")
        os.makedirs(os.path.join(req, "issues"), exist_ok=True)
        dump(os.path.join(req, "readiness.json"), readiness())
        open(os.path.join(req, "issues", "ISS-2.md"), "w").write(ISSUE.format(blocked="none", questions="- none"))

    def gate(self, name):
        p = subprocess.run([os.path.join(GATES, name), "--task-dir", self.task], capture_output=True, text=True,
                           env=dict(os.environ))
        return p.returncode, p.stdout + p.stderr

    def planned(self):
        """Stage plan with the analyst's output in place, then a planner run that plays its role."""
        self.set_state(stage="requirements")
        os.environ["FAKE_ACT"] = "1"
        self.run_pr("requirements")
        self.set_state(stage="plan")
        self.run_pr("planner")

    # requirements

    def test_requirements_launch_shape(self):
        self.set_state(stage="requirements")
        os.environ["FAKE_ACT"] = "1"
        self.run_pr("requirements")
        call, argv, allow, deny, adds, brief = self.launch()
        self.assertEqual(argv[:2], ["-p", "--agent"])
        self.assertEqual(argv[2], "delivery:requirements-analyst")
        self.assertEqual(argv[argv.index("--model") + 1], self.params["models"]["opus"])
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "default")
        self.assertEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.wt))
        self.assertEqual(git(self.wt, "rev-parse", "HEAD"), self.tip())
        self.assertEqual(git(self.wt, "rev-parse", "--abbrev-ref", "HEAD"), "HEAD", "detached")
        self.assertEqual(self.fetched, ["PRD-1", "ISS-2"])
        req = os.path.join(self.task, "requirements")
        self.assertEqual(brief["sources"], [{"slug": s, "version": 3, "file": os.path.join(req, "sources", f"{s}.md")}
                                            for s in ("PRD-1", "ISS-2")])
        self.assertIn("The text of PRD-1", open(brief["sources"][0]["file"]).read())
        self.assertEqual((brief["role"], brief["mode"], brief["focus"]), ("requirements-analyst", "review", "all"))
        self.assertEqual((brief["repo_root"], brief["base_commit"], brief["cbm_project"]),
                         (self.wt, self.tip(), "plan-proj"))
        self.assertEqual(brief["out_dir"], req)
        self.assertEqual(brief["rules"], os.path.join(ROOT, "references", "requirements.md"))
        self.assertIn("spec-valid", open(brief["gates"][0]).read())
        # read-only but for its own output; no git, gh, network, interpreters, subagents or ClosedLoop
        for r in ("Read", "Grep", "Glob", "mcp__cbm", f"Bash({brief['gates'][0]})",
                  f"Write(/{req}/issues/**)", f"Edit(/{req}/issues/**)", f"Write(/{req}/readiness.json)"):
            self.assertIn(r, allow)
        self.assertNotIn("Write", allow)
        self.assertNotIn("Edit", allow)
        for r in ("Bash(git *)", "Bash(gh *)", "Bash(curl *)", "WebFetch", "WebSearch", "Bash(python3 *)", "Agent",
                  "mcp__closedloop", "mcp__cbm__index_repository", f"Read(/{self.repo}/src/**)",
                  f"Read(/{self.repo}/.git/**)", f"Read(/{self.task}/runs/**)", f"Read(/{ROOT}/evals/**)"):
            self.assertIn(r, deny)
        self.assertFalse([r for r in deny if r.startswith("Read(/") and r.endswith("/**)")
                          and (self.task + "/").startswith(r[len("Read(/"):-len("**)")])],
                         "the task dir must stay readable")
        self.assertEqual(adds, [self.task, os.path.join(ROOT, "references"), os.path.join(ROOT, "skeletons")])
        self.assertEqual(call["env"]["DELIVERY_MCP_SERVERS"], "cbm")
        self.assertEqual(call["env"]["DELIVERY_CBM_CACHE_DIR"], self.pr.CBM_ROOT)
        self.assertIsNone(call["env"]["CLOSEDLOOP_API_KEY"])
        self.assertIsNone(call["env"]["GH_TOKEN"])
        # indexed in the shared cache root the unit sessions use, recorded, and the run recorded with its cost
        (idx,) = [c for c in self.calls("cbm") if c["call"] == "index_repository"]
        self.assertEqual((idx["args"]["repo_path"], idx["cache"]), (self.wt, self.pr.CBM_ROOT))
        planning = json.load(open(os.path.join(self.task, "planning.json")))
        self.assertEqual((planning["cbm_project"], planning["indexed_head"]), ("plan-proj", self.tip()))
        runs = sorted(os.listdir(os.path.join(self.task, "runs")))
        self.assertEqual(runs, [f"001-requirements-analyst-review.{x}" for x in ("brief.json", "err", "json", "meta.json")])
        self.assertEqual(json.load(open(os.path.join(self.task, "runs", "001-requirements-analyst-review.json")))
                         ["total_cost_usd"], 0.25)

    def test_requirements_output_is_where_the_gates_read_it(self):
        self.set_state(stage="requirements")
        os.environ["FAKE_ACT"] = "1"
        self.run_pr("requirements")
        call = self.calls("launcher")[0]
        self.assertEqual(call["gate"]["exit"], 0, call["gate"]["out"])
        for g in ("spec-valid", "questions-clear"):
            code, out = self.gate(g)
            self.assertEqual(code, 0, f"{g}: {out}")

    def test_the_requirements_critic_derives_blind_then_compares_in_the_same_session(self):
        self.set_state(stage="requirements")
        self.refused("requirements/sources.json has no sources", "req-critic", "--phase", "derive")
        os.environ["FAKE_ACT"] = "1"
        self.run_pr("requirements")
        self.run_pr("req-critic", "--phase", "derive")
        call, argv, allow, deny, adds, brief = self.launch()
        req = os.path.join(self.task, "requirements")
        self.assertEqual(argv[2], "delivery:requirements-critic")
        self.assertEqual((brief["phase"], brief["production_profile"]), ("derive", None))
        self.assertEqual([s["slug"] for s in brief["sources"]], ["PRD-1", "ISS-2"])
        self.assertNotIn("readiness", brief)
        for r in (f"Read(/{req}/issues/**)", f"Read(/{req}/readiness.json)"):
            self.assertIn(r, deny, "the analyst's output is closed to the blind phase")
        self.assertIn(f"Write(/{req}/critic/expected.json)", allow)
        self.assertNotIn(f"Write(/{req}/critic/findings.json)", allow)
        self.run_pr("req-critic", "--phase", "compare")
        call, argv, allow, deny, adds, _ = self.launch()
        self.assertEqual(argv[argv.index("--resume") + 1], "sess-2", "the derive session resumes")
        self.assertNotIn(f"Read(/{req}/readiness.json)", deny)
        self.assertIn(f"Write(/{req}/critic/findings.json)", allow)
        self.assertNotIn(f"Write(/{req}/critic/expected.json)", allow, "what it expected stands as written")
        code, out = self.gate("requirements-critique")
        self.assertEqual(code, 0, out)
        # A second compare archives the first round for the re-review.
        self.run_pr("req-critic", "--phase", "compare")
        prior = json.load(open(sorted(glob.glob(os.path.join(self.task, "runs", "*compare-r2.brief.json")))[0]))
        self.assertEqual(prior["previous_round"]["round"], 1)
        self.assertTrue(os.path.exists(os.path.join(req, "critic", "findings.r1.json")))
        self.assertTrue(os.path.exists(os.path.join(req, "critic", "readiness.r1.json")))

    def test_a_blind_phase_that_touched_the_analysts_output_is_invalid(self):
        self.set_state(stage="requirements")
        os.environ["FAKE_ACT"] = "1"
        self.run_pr("requirements")
        os.environ.update(FAKE_TOUCH="1", FAKE_TRANSCRIPTS=self.pr.TRANSCRIPTS)
        self.refused("INVALID: the blind phase touched the analyst's output", "req-critic", "--phase", "derive")
        crit = os.path.join(self.task, "requirements", "critic")
        self.assertFalse(os.path.exists(os.path.join(crit, "expected.json")))
        self.assertTrue(os.path.exists(os.path.join(crit, "expected.json.invalid")))

    def test_the_analyst_answers_a_blocking_critique_within_the_round_budget(self):
        self.set_state(stage="requirements")
        os.environ["FAKE_ACT"] = "1"
        self.run_pr("requirements")
        self.refused("no requirements/critic/findings.json", "requirements", "--critique")
        self.run_pr("req-critic", "--phase", "derive")
        os.environ["FAKE_GRADE"] = "blocking"
        self.run_pr("req-critic", "--phase", "compare")
        code, out = self.gate("requirements-critique")
        self.assertEqual(code, 1)
        self.assertIn("blocking F-1", out)
        self.run_pr("requirements", "--critique")
        _, _, _, _, _, brief = self.launch()
        self.assertEqual(brief["focus"], "critique")
        self.assertEqual(brief["critique"], os.path.join(self.task, "requirements", "critic", "findings.json"))
        self.run_pr("req-critic", "--phase", "compare")
        self.run_pr("req-critic", "--phase", "compare")
        self.refused("3 critic rounds and still blocked", "requirements", "--critique")
        self.run_pr("requirements", "--critique", "--extra-rounds", "1")
        self.set_state(track="fix", source=["ISS-2"])
        self.refused("no requirements critique", "req-critic", "--phase", "derive")

    def test_requirements_answers_apply_to_the_finished_output_without_refetching(self):
        self.set_state(stage="requirements")
        answers = os.path.join(self.tmp.name, "a.md")
        open(answers, "w").write("Q-1: Link an artifact\n")
        self.refused("requirements/readiness.json does not exist", "requirements", "--answers", answers)
        os.environ["FAKE_ACT"] = "1"
        self.run_pr("requirements")
        os.environ.pop("FAKE_ACT")
        self.fetched.clear()
        self.run_pr("requirements", "--answers", answers)
        _, _, _, _, _, brief = self.launch()
        self.assertEqual(brief["focus"], "answers")
        self.assertEqual(brief["answers"], os.path.join(self.task, "answers", "requirements-1.md"))
        self.assertEqual(open(brief["answers"]).read(), "Q-1: Link an artifact\n")
        self.assertEqual(self.fetched, [])

    def test_an_existing_issue_joins_the_set_without_refetching_the_others(self):
        self.set_state(stage="requirements")
        answers = os.path.join(self.tmp.name, "a.md")
        open(answers, "w").write("ISS-77 joins\n")
        os.environ["FAKE_ACT"] = "1"
        self.run_pr("requirements")
        os.environ.pop("FAKE_ACT")
        self.fetched.clear()
        self.run_pr("requirements", "--answers", answers, "--add-issue", "iss-77")
        brief = self.launch()[-1]
        self.assertEqual(self.fetched, ["ISS-77"])
        self.assertEqual(brief["added_issues"], ["ISS-77"])
        self.assertEqual([s["slug"] for s in brief["sources"]], ["PRD-1", "ISS-2", "ISS-77"])
        self.run_pr("requirements", "--answers", answers, "--add-issue", "ISS-77")
        self.assertEqual(self.fetched, ["ISS-77"])  # already in the set
        self.run_pr("requirements")
        self.assertEqual(self.fetched[1:], ["PRD-1", "ISS-2", "ISS-77"])  # a full rerun keeps it

    # planner and critic

    def test_planner_plan_launch_and_outputs_where_the_plan_gates_read(self):
        self.planned()
        call, argv, allow, deny, adds, brief = self.launch()
        self.assertEqual(argv[2], "delivery:planner")
        self.assertEqual((brief["mode"], brief["track"], brief["out_dir"]), ("plan", "change", self.task))
        req = os.path.join(self.task, "requirements")
        self.assertEqual(brief["requirements"], [os.path.join(req, "issues", "ISS-2.md"),
                                                 os.path.join(req, "sources", "PRD-1.md")],
                         "the analyst's issues replace their raw source; the PRD stays")
        self.assertEqual(brief["limits"], {"unit_soft_lines": 2000, "unit_hard_lines": 4000, "outline_lines": 40})
        self.assertEqual(set(brief["skeletons"]), {"plan", "record", "verdict"})
        script = open(brief["gates"][0]).read()
        for g in ("set-plan", "validate-plan", "outline-length", "overlap-check"):
            self.assertIn(g, script)
        for r in (f"Write(/{self.task}/plan.md)", f"Write(/{self.task}/records/**)", f"Write(/{self.task}/verdict.json)",
                  "Bash(shasum *)"):
            self.assertIn(r, allow)
        self.assertFalse([r for r in allow if r.startswith(("Write", "Edit")) and "requirements" in r])
        # the check script recorded the plan and every gate passed on it
        self.assertEqual(call["gate"]["exit"], 0, call["gate"]["out"])
        self.assertEqual(self.st()["plan"]["path"], os.path.join(self.task, "plan.md"))
        for g in ("validate-plan", "outline-length", "overlap-check"):
            code, out = self.gate(g)
            self.assertEqual(code, 0, f"{g}: {out}")
        import importlib
        qd = importlib.import_module("question-digest")
        self.assertEqual(qd.verdict_paths(self.task, self.st()), [(os.path.join(self.task, "verdict.json"), "plan")])
        self.assertEqual(qd.record_dirs(self.task, self.st()), [os.path.join(self.task, "records")])
        self.assertTrue(os.path.exists(os.path.join(self.task, "records", "ADR-1.md")))

    def test_critic_output_is_what_critic_clear_reads(self):
        self.planned()
        os.environ["FAKE_GRADE"] = "note"
        self.run_pr("critic")
        call, argv, allow, deny, adds, brief = self.launch()
        self.assertEqual(argv[2], "delivery:plan-critic")
        self.assertEqual(brief["plan"], os.path.join(self.task, "plan.md"))
        self.assertEqual(brief["records"], os.path.join(self.task, "records"))
        self.assertEqual(brief["out_file"], os.path.join(self.task, "critic", "findings.json"))
        self.assertEqual(brief["base_commit"], json.load(open(os.path.join(self.task, "planning.json")))["base"])
        self.assertEqual([r for r in allow if r.startswith(("Write", "Edit"))],
                         [f"Write(/{brief['out_file']})", f"Edit(/{brief['out_file']})"])
        self.assertIn("Bash(shasum *)", allow)
        code, out = self.gate("critic-clear")
        self.assertEqual(code, 0, out)

    def test_should_fix_alone_is_not_worth_a_revise_round(self):
        """ISS-8 revised twice for should_fix findings; they reach the implementer in the briefs."""
        self.planned()
        os.environ["FAKE_GRADE"] = "should_fix"
        self.run_pr("critic")
        with self.assertRaises(SystemExit) as e:
            self.run_pr("planner", "--mode", "revise")
        self.assertIn("no blocking finding", str(e.exception))

    def test_revise_resumes_the_planner_and_archives_findings_per_round(self):
        self.planned()
        planner_session = "sess-2"
        os.environ["FAKE_GRADE"] = "blocking"
        self.run_pr("critic")
        self.run_pr("planner", "--mode", "revise")
        crit = os.path.join(self.task, "critic")
        self.assertEqual(json.load(open(os.path.join(crit, "findings.r1.json"))),
                         json.load(open(os.path.join(crit, "findings.json"))))
        self.assertEqual(open(os.path.join(crit, "plan.r1.md")).read(), open(os.path.join(self.task, "plan.md")).read())
        _, argv, allow, _, _, brief = self.launch()
        self.assertIsNone(brief)
        self.assertEqual(argv[argv.index("--resume") + 1], planner_session)
        self.assertIn(os.path.join(crit, "findings.r1.json"), argv[-1])
        self.assertIn(f"Write(/{self.task}/plan.md)", allow)
        meta = json.load(open(os.path.join(self.task, "runs", "004-planner-revise-r1.meta.json")))
        self.assertEqual((meta["round"], meta["resumed_session"]), (1, planner_session))
        # a rerun on the same findings keeps its round; new findings are the next round
        self.run_pr("planner", "--mode", "revise")
        self.assertEqual(sorted(glob.glob(os.path.join(crit, "findings.r*.json"))), [os.path.join(crit, "findings.r1.json")])
        os.environ["FAKE_TEXT"] = "still too wide"
        self.run_pr("critic")
        self.run_pr("planner", "--mode", "revise")
        self.assertEqual(json.load(open(os.path.join(crit, "findings.r2.json")))["findings"][0]["text"], "still too wide")
        self.assertEqual(json.load(open(os.path.join(crit, "findings.r1.json")))["findings"][0]["text"], "narrow it")
        _, argv, _, _, _, _ = self.launch()
        self.assertIn("findings.r2.json", argv[-1])
        self.assertEqual(argv[argv.index("--resume") + 1], "sess-5", "the latest planner session")

    def test_the_critic_rereads_the_last_round_and_revising_stops_at_the_budget(self):
        """ISS-6 took 10 critic rounds; the critic now diffs against the last round, and round 4 escalates."""
        self.planned()
        os.environ["FAKE_GRADE"] = "blocking"
        crit = os.path.join(self.task, "critic")
        for r in (1, 2, 3):
            os.environ["FAKE_TEXT"] = f"round {r}"
            self.run_pr("critic")
            if r > 1:
                brief = self.launch()[-1]
                self.assertEqual(brief["previous_round"], {"round": r - 1, "plan": os.path.join(crit, f"plan.r{r-1}.md"),
                                                           "findings": os.path.join(crit, f"findings.r{r-1}.json")})
            self.run_pr("planner", "--mode", "revise")
        self.assertIn("every other place the plan relies on the same belief", self.launch()[1][-1])
        os.environ["FAKE_TEXT"] = "round 4"
        self.run_pr("critic")
        self.refused("still blocked after 3 critic round(s)", "planner", "--mode", "revise")
        self.run_pr("planner", "--mode", "revise", "--extra-rounds", "1")
        self.assertTrue(os.path.exists(os.path.join(crit, "findings.r4.json")))
        # ISS-10: the budget is per recorded plan version; a re-plan's first blocking finding is its round 1.
        import time
        time.sleep(1.1)
        path = os.path.join(self.task, "state.json")
        with open(path) as fh:
            st = json.load(fh)
        st["history"].append({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "unit": None,
                              "from": "plan v1", "to": "plan v2", "gates": {}})
        with open(path, "w") as fh:
            json.dump(st, fh)
        os.environ["FAKE_TEXT"] = "round 5"
        self.run_pr("critic")
        self.run_pr("planner", "--mode", "revise")
        self.assertTrue(os.path.exists(os.path.join(crit, "findings.r5.json")))

    def test_a_refused_advance_or_replan_does_not_reset_the_critic_budget(self):
        """Only a recorded plan version or entry into stage plan starts a new round budget."""
        def entry(at, frm, to):
            return {"at": at, "unit": None, "from": frm, "to": to, "gates": {}}
        self.set_state(history=[entry("2026-12-01T10:00:00Z", "requirements", "plan"),
                                entry("2026-12-01T11:00:00Z", "plan v1", "plan v2"),
                                entry("2026-12-01T12:00:00Z", "plan", "plan"),
                                entry("2026-12-01T13:00:00Z", "plan v2", "plan v2")])
        import calendar
        self.assertEqual(self.pr.version_recorded_at(self.task), calendar.timegm((2026, 12, 1, 11, 0, 0)))

    def test_planner_answers_resume_its_session(self):
        self.planned()
        answers = os.path.join(self.tmp.name, "a.md")
        open(answers, "w").write("Q-1: yes\n")
        self.run_pr("planner", "--answers", answers)
        _, argv, _, _, _, _ = self.launch()
        self.assertEqual(argv[argv.index("--resume") + 1], "sess-2")
        self.assertIn(os.path.join(self.task, "answers", "planner-1.md"), argv[-1])

    # re-plan

    def merged_fixture(self):
        """Stage units after a plan, U1 merged with its evidence on disk, origin moved on by the merge."""
        self.planned()
        with redirect_stdout(io.StringIO()):
            for uid, deps in (("U1", []), ("U2", ["U1"])):
                transition.main(["add-unit", self.task, "--id", uid, "--title", uid] +
                                (["--depends-on", *deps] if deps else []))
        open(os.path.join(self.seed, "src", "server.ts"), "a").write("export const y = 2\n")
        git(self.seed, "commit", "-qam", "U1 (#7)")
        git(self.seed, "push", "-q", "origin", "main")
        merge = git(self.seed, "rev-parse", "HEAD")
        st = self.st()
        st["stage"] = "units"
        st["units"][0].update(status="merged", merge_commit=merge, base="c" * 40, branch="delivery/t1-u1",
                              pr="https://github.com/acme/app/pull/7", churn=640)
        st["scope_widenings"] = [{"unit": "U1", "path": "src/extra.ts", "reason": "a caller"}]
        dump(os.path.join(self.task, "state.json"), st)
        d = os.path.join(self.task, "units", "U1")
        os.makedirs(d)
        verdict = {"task_id": "T1", "unit_id": "U1", "status": "done", "commit": merge, "summary": "s",
                   "criteria": [], "deviations": [{"id": "D-1", "from": "U1 T-1.1", "what": "renamed x to xs",
                                                    "why": "a clash"}],
                   "scope_widenings": [{"path": "src/server.test.ts", "reason": "test"}], "test_edits": [],
                   "assumptions": [], "questions": [], "disputes": [], "followups": []}
        full, delta = "a" * 40, "b" * 40
        docs = {
            "verdict.json": verdict,
            "review-r1.json": {"round": 1, "commit": full, "findings": [
                {"id": "R-1", "severity": "medium", "file": "src/server.ts", "line": 3, "text": "null check",
                 "source": "bha"},
                {"id": "R-2", "severity": "low", "file": "src/server.ts", "line": 9, "text": "naming", "source": "bha"}]},
            "triage-r1.json": {"round": 1, "review_commit": full, "items": [
                {"finding": "R-1", "disposition": "fix", "reason": "real", "evidence": "e"},
                {"finding": "R-2", "disposition": "decline", "reason": "style", "evidence": "e"}]},
            "review.json": {"round": 2, "commit": delta, "findings": []},
            "triage.json": {"round": 2, "review_commit": delta, "items": [
                {"finding": "pr-thread-11", "disposition": "fix", "reason": "reviewer asked", "evidence": "e"}]},
            "pr-threads.json": {"findings": [{"id": "pr-thread-11", "severity": "high", "file": "src/server.ts",
                                               "line": 1, "text": "404 not 500"}]},
        }
        for name, doc in docs.items():
            dump(os.path.join(d, name), doc)
        return merge

    def test_replan_brief_carries_the_merged_unit_evidence_against_the_new_tip(self):
        merge = self.merged_fixture()
        old_base = json.load(open(os.path.join(self.task, "planning.json")))["base"]
        recorded = self.st()["plan"]["sha256"]
        self.run_pr("planner", "--mode", "replan", "--merged-unit", "U1")
        call, argv, allow, deny, adds, brief = self.launch()
        self.assertEqual(brief["mode"], "replan")
        self.assertNotEqual(old_base, merge)
        self.assertEqual(brief["base_commit"], merge, "the default branch after the merge")
        self.assertEqual(git(self.wt, "rev-parse", "HEAD"), merge)
        self.assertEqual([c["args"]["repo_path"] for c in self.calls("cbm") if c["call"] == "index_repository"],
                         [self.wt, self.wt], "re-indexed at the new tip")
        self.assertEqual(brief["merged_unit"]["id"], "U1")
        self.assertEqual(brief["merged_unit"]["merge_commit"], merge)
        self.assertEqual(brief["merged_unit"]["churn"], 640)
        self.assertEqual(brief["verdict"]["deviations"][0]["what"], "renamed x to xs")
        self.assertEqual([w["path"] for w in brief["verdict"]["scope_widenings"]], ["src/server.test.ts", "src/extra.ts"])
        self.assertEqual([(f["finding"], f["source"], f["severity"], f["text"]) for f in brief["triage"]["fixed"]],
                         [("R-1", "review", "medium", "null check"), ("pr-thread-11", "pr", "high", "404 not 500")])
        self.assertEqual(brief["plan"]["version"], 0)
        self.assertEqual(brief["plan"]["next_version"], 1)
        arch = os.path.join(self.task, "plan.v0.md")
        self.assertEqual(brief["plan"]["archived"], arch)
        self.assertEqual(hashlib.sha256(open(arch).read().encode()).hexdigest(), recorded)
        self.assertEqual([(u["id"], u["status"]) for u in brief["units"]], [("U1", "merged"), ("U2", "planned")])
        script = open(brief["gates"][0]).read()
        self.assertNotIn("set-plan", script, "a re-plan is recorded by plan-revised, after the critic")
        self.assertIn("overlap-check", script)
        meta = json.load(open(os.path.join(self.task, "runs", "003-planner-replan.meta.json")))
        self.assertEqual(meta["merged_unit"], "U1")

    def test_a_replan_with_answers_for_a_new_merge_is_a_new_session_not_a_resume(self):
        # ISS-10: answers given to U2's replan resumed U1's, so the tree, the evidence and the archive were missed.
        self.merged_fixture()
        answers = os.path.join(self.task, "answers-replan.md")
        with open(answers, "w") as fh:
            fh.write("Add a follow-up unit for the lock order.\n")
        self.run_pr("planner", "--mode", "replan", "--merged-unit", "U1", "--answers", answers)
        call, argv, allow, deny, adds, brief = self.launch()
        self.assertNotIn("--resume", argv)
        self.assertEqual((brief["mode"], brief["merged_unit"]["id"]), ("replan", "U1"))
        self.assertIn("answers", brief)
        self.assertTrue(os.path.exists(os.path.join(self.task, "plan.v0.md")), "the recorded plan is archived")
        self.run_pr("planner", "--mode", "replan", "--merged-unit", "U1", "--answers", answers)
        self.assertIn("--resume", self.launch()[1], "answers to this replan's own questions resume it")

    def test_a_unit_scope_check_returned_is_replanned_before_it_merges(self):
        # ISS-18 U2: replan took only a merged unit, so "return to the planner" could not be followed.
        self.merged_fixture()
        st = self.st()
        for u in st["units"]:  # nothing merged, and nothing left at planned
            u.update(status="build", merge_commit=None, pr=None)
        dump(os.path.join(self.task, "state.json"), st)
        self.refused("scope-check did not return it to the planner", "planner", "--mode", "replan",
                     "--widened-unit", "U1")
        detail = "1 problem(s): return to the planner: 6 scope widenings are past the widening limit of 5"
        st["units"][0]["gates"] = {"scope-check": {"result": "fail", "commit": "d" * 40,
                                                   "at": "2026-12-24T17:01:37Z", "detail": detail}}
        dump(os.path.join(self.task, "state.json"), st)
        self.refused("one of them", "planner", "--mode", "replan", "--widened-unit", "U1", "--merged-unit", "U1")
        self.run_pr("planner", "--mode", "replan", "--widened-unit", "U1")
        brief = self.launch()[-1]
        self.assertEqual((brief["mode"], brief["widened_unit"]["id"], brief["widened_unit"]["scope_check"]),
                         ("replan", "U1", detail))
        self.assertNotIn("merged_unit", brief)
        self.assertNotIn("size_budget", brief["widened_unit"])
        # ISS-39 U1: built and over the hard cap, "split the unit" had no command behind it either.
        over = "1 problem(s): return to the planner: churn 5448 lines is over the hard cap of 4000; split the unit"
        st["units"][0]["gates"] = {"size-budget": {"result": "fail", "commit": "d" * 40,
                                                   "at": "2026-12-30T18:42:50Z", "detail": over}}
        dump(os.path.join(self.task, "state.json"), st)
        self.run_pr("planner", "--mode", "replan", "--widened-unit", "U1")
        brief = self.launch()[-1]
        self.assertEqual(brief["widened_unit"]["size_budget"], over)
        self.assertIn("followups", brief["verdict"])
        self.assertEqual([w["path"] for w in brief["verdict"]["scope_widenings"]], ["src/server.test.ts", "src/extra.ts"])
        self.assertEqual(brief["plan"]["next_version"], 1)
        answers = os.path.join(self.task, "answers-widened.md")
        open(answers, "w").write("Q-1: yes\n")
        self.run_pr("planner", "--mode", "replan", "--widened-unit", "U1", "--answers", answers)
        self.assertIn("--resume", self.launch()[1], "answers to this replan's own questions resume it")

    def test_replan_brief_carries_the_findings_no_revise_answered(self):
        # ISS-13: a should_fix folded into a brief, not the plan, came back on the next critic round.
        self.merged_fixture()
        os.environ["FAKE_GRADE"] = "should_fix"
        self.run_pr("critic")
        self.run_pr("planner", "--mode", "replan", "--merged-unit", "U1")
        self.assertEqual([f["grade"] for f in self.launch()[5]["critic_findings"]], ["should_fix"])
        pr = load_plan_run()
        plan = os.path.join(self.tmp.name, "other.md")
        open(plan, "w").write("another text")
        self.assertEqual(pr.unfixed_findings(self.task, plan), [], "findings on an older text were answered by revise")

    def test_the_code_index_is_never_a_deferred_tool(self):
        # ISS-13 critic round 2: the cbm tools sat behind ToolSearch, and the critic never loaded them.
        bin_dir, out = os.path.join(self.tmp.name, "fakebin"), os.path.join(self.tmp.name, "mcp.json")
        os.makedirs(bin_dir)
        with open(os.path.join(bin_dir, "claude"), "w") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        os.chmod(os.path.join(bin_dir, "claude"), 0o755)
        home = os.path.join(self.tmp.name, "home")
        os.makedirs(home)
        dump(os.path.join(home, ".claude.json"), {"mcpServers": {"lc": {"command": "x"}}})
        launcher = os.path.join(ROOT, "profile",
                                "delivery-claude")
        subprocess.run([launcher], check=True, env=dict(os.environ, HOME=home, DELIVERY_MCP_SERVERS="cbm",
                                                        DELIVERY_MCP_FILE=out, PATH=bin_dir + os.pathsep +
                                                        os.environ["PATH"]))
        servers = json.load(open(out))["mcpServers"]
        self.assertEqual((list(servers), servers["cbm"]["alwaysLoad"]), (["cbm"], True))

    def test_missing_prerequisites_are_refused_before_any_session(self):
        self.refused("runs in stage requirements; task T1 is in stage intake", "requirements")
        self.refused("--mode plan runs in stage plan", "planner")
        self.set_state(stage="requirements", source=[])
        self.refused("no source slugs", "requirements")
        self.set_state(source=["PRD-1"])
        os.environ.pop("CLOSEDLOOP_API_KEY")
        self.pr.fetch = load_plan_run().fetch
        self.refused("fetching PRD-1 from ClosedLoop: CLOSEDLOOP_API_KEY is not set", "requirements")
        self.set_state(stage="plan")
        self.refused("no plan recorded in state.json", "critic")
        self.refused("no plan recorded in state.json", "planner", "--mode", "revise")
        self.assertEqual(self.calls("launcher"), [])

    def test_revise_and_replan_prerequisites(self):
        merge = self.merged_fixture()
        n = len(self.calls("launcher"))
        self.refused("needs --merged-unit", "planner", "--mode", "replan")
        self.refused("no unit U9", "planner", "--mode", "replan", "--merged-unit", "U9")
        self.refused("unit U2 is planned: a re-plan follows a merge", "planner", "--mode", "replan",
                     "--merged-unit", "U2")
        self.refused("no critic/findings.json", "planner", "--mode", "revise")
        os.makedirs(os.path.join(self.task, "critic"), exist_ok=True)
        st = self.st()
        st["units"][0]["merge_commit"] = None
        dump(os.path.join(self.task, "state.json"), st)
        self.refused("has no merge_commit", "planner", "--mode", "replan", "--merged-unit", "U1")
        st["units"][0]["merge_commit"] = merge
        dump(os.path.join(self.task, "state.json"), st)
        os.remove(os.path.join(self.task, "units", "U1", "verdict.json"))
        self.refused("no units/U1/verdict.json", "planner", "--mode", "replan", "--merged-unit", "U1")
        # a merge commit origin does not have yet
        side = os.path.join(self.tmp.name, "side")
        subprocess.run(["git", "clone", "-q", self.origin, side], check=True, env=GIT_ENV, capture_output=True)
        git(side, "commit", "-q", "--allow-empty", "-m", "unpushed")
        git(self.repo, "fetch", "-q", side, "HEAD")
        st["units"][0]["merge_commit"] = git(side, "rev-parse", "HEAD")
        dump(os.path.join(self.task, "state.json"), st)
        self.merged_verdict_back()
        self.refused("does not contain U1's merge commit", "planner", "--mode", "replan", "--merged-unit", "U1")
        # plan.md edited since it was recorded, with no archive of the recorded text
        st["units"][0]["merge_commit"] = merge
        dump(os.path.join(self.task, "state.json"), st)
        open(os.path.join(self.task, "plan.md"), "a").write("\nedited\n")
        self.refused("cannot tell which text is the recorded plan", "planner", "--mode", "replan", "--merged-unit", "U1")
        for u in st["units"]:
            u["status"] = "merged" if u["id"] == "U1" else "build"
        dump(os.path.join(self.task, "state.json"), st)
        self.refused("no unit is at planned", "planner", "--mode", "replan", "--merged-unit", "U1")
        self.assertEqual(len(self.calls("launcher")), n)

    def merged_verdict_back(self):
        json.dump({"task_id": "T1", "unit_id": "U1", "status": "done", "commit": "a" * 40, "summary": "s",
                   "criteria": [], "deviations": [], "scope_widenings": [], "test_edits": [], "assumptions": [],
                   "questions": [], "disputes": [], "followups": []},
                  open(os.path.join(self.task, "units", "U1", "verdict.json"), "w"))

    def test_revise_needs_findings_on_this_plan_with_something_to_fix(self):
        self.planned()
        os.environ["FAKE_GRADE"] = "note"
        self.run_pr("critic")
        self.refused("nothing to revise", "planner", "--mode", "revise")
        os.environ["FAKE_GRADE"] = "blocking"
        self.run_pr("critic")
        open(os.path.join(self.task, "plan.md"), "a").write("\nedited\n")
        self.refused("reviewed a different plan text", "planner", "--mode", "revise")

    def test_a_session_with_no_code_index_is_invalid(self):
        self.set_state(stage="requirements")
        d = os.path.join(self.pr.TRANSCRIPTS, re.sub(r"[^A-Za-z0-9]", "-", self.wt))
        os.makedirs(d)
        open(os.path.join(d, "sess-1.jsonl"), "w").write(json.dumps(
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Grep"}]}}) + "\n")
        self.refused("INVALID: the code index's tools were never available", "requirements")
        self.assertTrue(os.path.exists(os.path.join(self.task, "runs", "001-requirements-analyst-review.json")))

    def test_an_analyst_that_had_the_index_and_grepped_is_valid(self):
        self.set_state(stage="requirements")
        os.environ["FAKE_ACT"] = "1"
        d = os.path.join(self.pr.TRANSCRIPTS, re.sub(r"[^A-Za-z0-9]", "-", self.wt))
        os.makedirs(d)
        open(os.path.join(d, "sess-1.jsonl"), "w").write("\n".join(json.dumps(l) for l in (
            {"type": "api-request-shape", "shape": {"tools": [{"name": "mcp__cbm__search_graph"}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Grep"}]}})) + "\n")
        self.assertIn("cbm_calls=0", self.run_pr("requirements"))

    def test_teardown_only_at_close(self):
        self.set_state(stage="requirements")
        os.environ["FAKE_ACT"] = "1"
        self.run_pr("requirements")
        self.refused("stays until close", "teardown")
        self.set_state(stage="close")
        self.run_pr("teardown")
        self.assertFalse(os.path.exists(self.wt))
        (gone,) = [c for c in self.calls("cbm") if c["call"] == "delete_project"]
        self.assertEqual((gone["args"]["project"], gone["cache"]), ("plan-proj", self.pr.CBM_ROOT))
        self.assertTrue(os.path.isdir(self.pr.CBM_ROOT) or not os.path.exists(self.pr.CBM_ROOT))
        self.assertIn("torn_down_at", json.load(open(os.path.join(self.task, "planning.json"))))


class ApprovedArchitecture(unittest.TestCase):
    def test_the_analyst_gets_an_approved_architecture_and_waits_for_an_unapproved_one(self):
        for doc in ("PRD-9", "DOC-9"):
            with self.subTest(doc):
                self.check(doc)

    def check(self, doc):
        pr = load_plan_run()
        with tempfile.TemporaryDirectory() as root:
            task, ws = os.path.join(root, f"{doc.lower()}-issues"), os.path.join(root, doc.lower())
            os.makedirs(task)
            os.makedirs(ws)
            st = {"source": [doc, "ISS-1"]}
            self.assertEqual(pr.approved_architecture(task, st), [])  # no workstream: nothing to follow
            for name in ("architecture.md", "evidence.md"):
                open(os.path.join(ws, name), "w").write("x")
            with open(os.path.join(ws, "workstream.json"), "w") as fh:
                json.dump({"architecture": {}}, fh)
            with self.assertRaises(SystemExit) as e:
                pr.approved_architecture(task, st)
            self.assertIn("not approved", str(e.exception))
            with open(os.path.join(ws, "workstream.json"), "w") as fh:
                json.dump({"architecture": {"approved_at": "t"}}, fh)
            self.assertEqual(pr.approved_architecture(task, st),
                             [os.path.join(ws, "architecture.md"), os.path.join(ws, "evidence.md")])


class CbmUsage(unittest.TestCase):
    """ISS-5: the analyst had the index, grepped instead, and two valid runs were thrown away as 'no index'."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pr = load_plan_run()
        self.pr.TRANSCRIPTS = self.tmp.name
        self.wt = "/w/t1-plan"
        os.makedirs(os.path.join(self.tmp.name, "-w-t1-plan"))

    def tearDown(self):
        self.tmp.cleanup()

    def usage(self, *lines):
        with open(os.path.join(self.tmp.name, "-w-t1-plan", "s.jsonl"), "w") as fh:
            fh.writelines(json.dumps(l) + "\n" for l in lines)
        return self.pr.cbm_usage(self.wt, "s")

    def test_available_is_told_apart_from_used(self):
        shape = {"type": "api-request-shape", "shape": {"tools": [{"name": "Grep"}, {"name": "mcp__cbm__trace_path"}]}}
        self.assertEqual(self.usage(shape), (0, True))
        found = {"type": "user", "message": {"content": [{"type": "tool_result", "content": [
            {"type": "tool_reference", "tool_name": "mcp__cbm__search_graph"}]}]}}
        self.assertEqual(self.usage(found), (0, True))
        bare = {"type": "api-request-shape", "shape": {"tools": [{"name": "Grep"}]}}
        self.assertEqual(self.usage(bare), (0, False))
        call = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "mcp__cbm__trace_path"}]}}
        self.assertEqual(self.usage(bare, call, call), (2, True))
        self.assertEqual(self.pr.cbm_usage(self.wt, "missing"), (None, None))

    def test_only_the_tracing_roles_must_call_the_index(self):
        self.assertEqual(set(self.pr.MUST_CALL_CBM), {"planner", "plan-critic"})


if __name__ == "__main__":
    unittest.main()
