"""Tests for the release engineer: scripts/release.py (preflight, PR body) and its unit-run.py role.
Run: python3 -m unittest discover -s tests"""
import argparse
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RELEASE = os.path.join(ROOT, "scripts", "release.py")
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import release  # noqa: E402
from test_transition import FAKE_LAUNCHER, FAKE_PNPM, executable, load_unit_run, review_doc  # noqa: E402

GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
GATES = {"build": ["a"], "hygiene": ["b"], "review": ["c"], "merge": ["m"]}


# Fake gh for the driver's own read of the open PR after a release engineer run: its body and head from the env.
FAKE_GH_VIEW = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as fh:
    fh.write(json.dumps({"tool": "gh", "argv": a}) + "\n")
if a[:2] == ["pr", "view"]:
    print(json.dumps({"body": os.environ["FAKE_PR_BODY"], "headRefOid": os.environ["FAKE_PR_HEAD"]}))
    sys.exit(0)
sys.exit(4)
'''


def git(cwd, *argv):
    return subprocess.run(["git", "-C", cwd, *argv], check=True, capture_output=True, text=True,
                          env=GIT_ENV).stdout.strip()


class Release(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.wt = os.path.join(root, "wt")
        subprocess.run(["git", "init", "-q", "-b", "main", self.wt], check=True, env=GIT_ENV)
        git(self.wt, "commit", "-q", "--allow-empty", "-m", "base")
        self.base = git(self.wt, "rev-parse", "HEAD")
        git(self.wt, "checkout", "-q", "-b", "feature")
        with open(os.path.join(self.wt, "a.ts"), "w") as fh:
            fh.write("one\ntwo\n")
        git(self.wt, "add", "a.ts")
        git(self.wt, "commit", "-q", "-m", "change")
        self.head = git(self.wt, "rev-parse", "HEAD")
        self.task = os.path.join(root, "task")
        self.dir = os.path.join(self.task, "units", "U1")
        os.makedirs(self.dir)
        self.config = os.path.join(root, "gates.json")
        with open(self.config, "w") as fh:
            json.dump({"steps": GATES, "enabled": {g: 4 for g in ("a", "b", "c", "m")}}, fh)
        self.set_state()
        self.records()

    def tearDown(self):
        self.tmp.cleanup()

    def unit(self, uid="U1", **over):
        gates = {g: {"result": "pass", "commit": self.head, "at": "2026-12-10T00:00:00Z", "detail": "ok"}
                 for g in ("a", "b", "c")}
        u = {"id": uid, "title": f"unit {uid}", "status": "merge", "depends_on": [], "parked_from": None,
             "branch": "feature", "worktree": self.wt, "pr": None, "base": self.base, "head": self.head,
             "reviewed_patch": None, "merge_commit": None, "churn": 0, "rework_rounds": 0, "gates": gates}
        u.update(over)
        return u

    def set_state(self, *units):
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump({"schema_version": 1, "task_id": "T1", "repo_root": self.wt, "source": [], "track": "change",
                       "track_floor": "change", "stage": "units", "status": "active", "records_relied_on": [],
                       "units": list(units) or [self.unit()],
                       "plan": {"path": None, "slug": None, "version": None, "sha256": None}, "stage_gates": {},
                       "scope_widenings": [], "open_questions": 0, "approvals": [], "waivers": [], "turns_used": 0,
                       "history": []}, fh)

    def put(self, name, doc):
        with open(os.path.join(self.dir, name), "w") as fh:
            json.dump(doc, fh)

    def records(self):
        self.put("brief.json", {"goal": "Search returns 404 for a missing org.",
                                "acceptance_criteria": ["AC-1: a missing org returns 404", "AC-2: the UI shows it"]})
        self.put("verdict.json", {
            "criteria": [{"id": "AC-1", "claim": "met", "evidence": "search.test.ts 'returns 404'"},
                         {"id": "AC-2", "claim": "not_applicable", "evidence": "no UI in this unit"}],
            "deviations": [{"id": "D-1", "from": "plan step 2", "what": "kept the old helper", "why": "two callers"}],
            "scope_widenings": [], "disputes": [{"finding": "F-3", "reason": "handled upstream", "evidence": "a.ts:9"}],
            "followups": [],
            "pr_summary": {"why": "Searching a deleted org showed a blank page.",
                           "highlights": ["Search answers 404 for a missing org", "The UI shows a not-found state"],
                           "review_focus": ["the org lookup now runs before the cache"]}})
        self.put("review.json", dict(review_doc("U1", commit=self.head, findings=("low", "medium")), verdict="approve"))
        self.put("triage.json", {"items": [
            {"finding": "F-1", "disposition": "fix", "reason": "cheap", "evidence": "a.ts:1"},
            {"finding": "F-2", "disposition": "decline", "reason": "no rule behind it", "evidence": "style"}]})

    def release_cmd(self, *argv, **env):
        p = subprocess.run([sys.executable, RELEASE, *argv, "--task-dir", self.task, "--unit", "U1"],
                           capture_output=True, text=True, env=dict(GIT_ENV, DELIVERY_GATES_CONFIG=self.config, **env))
        return p.returncode, p.stdout + p.stderr

    # ---- body ---------------------------------------------------------------------------------------

    def test_body_carries_the_ledger_verdict_deviations_and_triage(self):
        text = release.body(self.task, "U1")
        self.assertEqual(release.body_problems(text), [])
        self.assertIn("1 of 2 met, 1 not applicable, 0 not met.", text)
        self.assertIn("| AC-1: a missing org returns 404 | met | search.test.ts 'returns 404' |", text)
        self.assertIn("- D-1 (from plan step 2): kept the old helper. Why: two callers", text)
        self.assertIn("Verdict: **approve**", text)
        self.assertIn("- F-1 (low, a.ts)", text)
        self.assertIn("Reason: no rule behind it", text)
        self.assertIn("- F-3: handled upstream (a.ts:9)", text)
        self.assertIn("| a | pass |", text)
        self.assertIn("Nothing: no later unit depends on this one.", text)
        self.assertFalse(text.startswith("Stacked"))

    def test_the_summary_is_written_for_a_reviewer(self):
        text = release.body(self.task, "U1")
        self.assertTrue(text.startswith("## Summary\n\nSearching a deleted org showed a blank page.\n\n"
                                        "- Search answers 404 for a missing org\n- The UI shows a not-found state\n\n"
                                        "**Review focus:**\n- the org lookup now runs before the cache\n"), text)
        self.assertEqual(release.body_head(text), self.head)
        self.assertNotIn("Search returns 404 for a missing org.", text, "not the plan's unit goal")
        with open(os.path.join(self.dir, "verdict.json")) as fh:
            verdict = json.load(fh)
        del verdict["pr_summary"]
        self.put("verdict.json", verdict)
        with self.assertRaises(release.Refused) as e:
            release.body(self.task, "U1")
        self.assertIn("no pr_summary", str(e.exception))

    def test_body_lists_each_assumption_with_the_reviewers_ruling(self):
        self.assertIn("## Assumptions\n\nNone.", release.body(self.task, "U1"))
        with open(os.path.join(self.dir, "verdict.json")) as fh:
            verdict = json.load(fh)
        self.put("verdict.json", dict(verdict, assumptions=[{"id": "A-1", "text": "ids are unique", "impact": "low"},
                                                            {"id": "A-2", "text": "no other writer", "impact": "low"}]))
        self.put("review.json", dict(review_doc("U1", commit=self.head), verdict="approve",
                                     assumptions=[{"id": "A-1", "claim": "holds", "evidence": "schema.prisma:9 @unique"}]))
        text = release.body(self.task, "U1")
        self.assertIn("- A-1: ids are unique Review: **holds**, schema.prisma:9 @unique", text)
        self.assertIn("- A-2: no other writer Review: not checked", text)

    def test_body_carries_the_repo_template_and_the_title_fits(self):
        # ISS-19 PR #4: the repo's PR Metadata Gates want its template headings and a short prefixed title.
        text = release.body(self.task, "U1")
        for section in ("## Summary", "## Breaking changes", "## UI Feature Flag", "## Test plan"):
            self.assertIn("\n" + section + "\n", "\n" + text)
        self.assertTrue(text.startswith("## Summary"))
        # ISS-14 PR #5: moved code carrying flag references needs the section answered on its own line.
        self.assertRegex(text, r"## UI Feature Flag\n\n\[ui-flag:N/A\] \S.*\n")
        code, out = self.release_cmd("title")
        self.assertEqual((code, out.strip()), (0, "T1 U1: unit U1"))
        self.set_state(self.unit(title="x" * 70))
        code, out = self.release_cmd("title")
        self.assertEqual(code, 1)
        self.assertIn("over the repo's 63", out)

    def test_body_problems_name_what_is_missing(self):
        text = release.body(self.task, "U1")
        for section in ("## Acceptance ledger", "## Deviations", "## Review", "## Summary", "## Test plan"):
            self.assertEqual(release.body_problems(text.replace(section, "## Other")),
                             [f"the PR body has no {section!r} section"])

    def test_stacked_body_names_its_base_first_and_later_units_are_owed(self):
        self.set_state(self.unit(depends_on=["U0"]),
                       self.unit("U0", branch="dep", pr="https://github.com/acme/app/pull/6", worktree=None),
                       self.unit("U2", status="planned", depends_on=["U1"], branch=None, worktree=None))
        text = release.body(self.task, "U1")
        self.assertTrue(text.startswith("Stacked on https://github.com/acme/app/pull/6 (`dep`, unit U0)"), text[:120])
        self.assertEqual(release.body_problems(text, "dep"), [])
        self.assertIn("- U2 (planned): unit U2", text)
        self.assertTrue(release.body_problems(text.split("\n", 2)[2], "dep"))

    def test_body_records_the_head_it_describes(self):
        self.assertEqual(release.body_head(release.body(self.task, "U1")), self.head)

    def test_body_names_an_acceptance_recheck(self):
        self.put("review.json", dict(review_doc("U1", commit=self.head), mode="acceptance", prior_commit=self.head,
                                     round=2))
        self.assertIn(f"(acceptance re-check of {self.head[:12]}, unchanged since its full review, round 2)",
                      release.body(self.task, "U1"))

    def test_body_refuses_without_the_records(self):
        os.remove(os.path.join(self.dir, "verdict.json"))
        code, out = self.release_cmd("body")
        self.assertEqual(code, 1)
        self.assertIn("no verdict.json", out)

    # ---- preflight ---------------------------------------------------------------------------------

    def mark(self):
        subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "related-tests.py"), "mark"], cwd=self.wt,
                       check=True, capture_output=True, env=GIT_ENV)

    def test_preflight_clean_records_churn(self):
        self.mark()
        code, out = self.release_cmd("preflight")
        self.assertEqual(code, 0, out)
        self.assertIn("churn 2 of", out)
        with open(os.path.join(self.task, "state.json")) as fh:
            self.assertEqual(json.load(fh)["units"][0]["churn"], 2)

    def test_preflight_refuses_a_gate_not_passed_at_head(self):
        self.mark()
        self.set_state(self.unit(gates={"a": {"result": "pass", "commit": self.base, "at": "2026-12-10T00:00:00Z",
                                              "detail": ""},
                                        "b": {"result": "fail", "commit": self.head, "at": "2026-12-10T00:00:00Z",
                                              "detail": ""}}))
        code, out = self.release_cmd("preflight")
        self.assertEqual(code, 1)
        for line in (f"gate a passed at {self.base[:12]}, not at HEAD", "gate b last recorded fail",
                     "gate c has no recorded result", "REFUSED"):
            self.assertIn(line, out)

    def test_preflight_refuses_unverified_tests_an_empty_branch_and_a_unit_not_at_merge(self):
        code, out = self.release_cmd("preflight")
        self.assertEqual(code, 1)
        self.assertIn("related-tests.py check: NOT VERIFIED", out)
        self.mark()
        self.set_state(self.unit(base=self.head, status="triage"))
        code, out = self.release_cmd("preflight")
        self.assertEqual(code, 1)
        self.assertIn("has no commits over its base", out)
        self.assertIn("is at triage", out)

    def test_churn_is_settable_only_as_a_count(self):
        t = os.path.join(ROOT, "scripts", "transition.py")
        p = subprocess.run([sys.executable, t, "set-unit", self.task, "--unit", "U1", "--field", "churn", "--value",
                            "lots"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn("count of lines", p.stdout)


class ReleaseRole(unittest.TestCase):
    def setUp(self):
        self.ur = load_unit_run()
        self.tmp = tempfile.TemporaryDirectory()
        self.task = os.path.join(self.tmp.name, "task")
        self.dir = os.path.join(self.task, "units", "U1")
        os.makedirs(self.dir)
        self.wt = os.path.join(self.tmp.name, "wt")
        os.makedirs(os.path.join(self.wt, "packages", "database"))
        bin_dir = os.path.join(self.tmp.name, "bin")
        self.log = os.path.join(self.tmp.name, "log", "calls.jsonl")
        os.makedirs(os.path.dirname(self.log))
        executable(os.path.join(bin_dir, "pnpm"), FAKE_PNPM)
        self.ur.LAUNCHER = executable(os.path.join(bin_dir, "launcher"), FAKE_LAUNCHER)
        self.saved_env = dict(os.environ)
        os.environ.update(PATH=bin_dir + os.pathsep + os.environ["PATH"], FAKE_LOG=self.log,
                          DELIVERY_GH=executable(os.path.join(bin_dir, "gh"), FAKE_GH_VIEW),
                          FAKE_PR_HEAD="d" * 40, FAKE_PR_BODY=f"## Summary\n\nDescribes head `{'d' * 40}`.\n")
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump({"task_id": "T1", "units": [
                {"id": "U0", "status": "merge", "branch": "dep", "pr": "https://github.com/acme/app/pull/6"},
                {"id": "U1", "status": "merge", "worktree": self.wt, "base": "c" * 40, "pr": None,
                 "branch": "feature", "depends_on": ["U0"]}]}, fh)
        for name, doc in (("review.json", review_doc("U1")), ("index.json", {"cbm_project": "p", "indexed_head": "x"}),
                          ("database.json", {"name": "delivery_t1_u1", "env_files": []})):
            with open(os.path.join(self.dir, name), "w") as fh:
                json.dump(doc, fh)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved_env)
        self.tmp.cleanup()

    def test_release_engineer_launch(self):
        a = argparse.Namespace(task_dir=self.task, unit="U1", role="release-engineer", mode=None, round=None,
                               model=None, events=None)
        with redirect_stdout(io.StringIO()):
            self.ur.cmd_role(a)
        with open(self.log) as fh:
            (call,) = [c for c in map(json.loads, fh) if c["tool"] == "launcher"]
        argv = call["argv"]
        allow = argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")]
        deny = argv[argv.index("--disallowedTools") + 1:argv.index("--add-dir")]
        msg = json.loads(argv[-1].split("\n", 1)[1])
        self.assertEqual(argv[argv.index("--model") + 1], self.ur.params()["models"]["haiku"])
        self.assertEqual(msg["depends_on"], [{"id": "U0", "status": "merge", "branch": "dep",
                                              "pr": "https://github.com/acme/app/pull/6"}])
        for rule in ("Bash(git push *)", "Bash(gh pr create *)", "Bash(gh pr view*)", "Bash(gh stack *)"):
            self.assertIn(rule, allow)
        self.assertFalse([r for r in allow if r.startswith("Bash(gh") and r not in self.ur.GH_ALLOW["release-engineer"]])
        for rule in ("Bash(gh pr merge*)", "Bash(git push --force)", "Bash(git push * --force *)", "Bash(git push -f*)",
                     "Bash(gh stack merge*)", "Bash(git reset*)",
                     "Bash(git rebase*)", "Bash(curl *)", "WebFetch"):
            self.assertIn(rule, deny)
        self.assertNotIn("Bash(git push*)", deny)
        self.assertNotIn("Bash(gh *)", deny)

    def launch(self, mode):
        a = argparse.Namespace(task_dir=self.task, unit="U1", role="release-engineer", mode=mode, round=None,
                               model=None, events=None)
        with redirect_stdout(io.StringIO()):
            self.ur.cmd_role(a)
        with open(self.log) as fh:
            (call,) = [c for c in map(json.loads, fh) if c["tool"] == "launcher"]
        argv = call["argv"]
        return (argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")],
                argv[argv.index("--disallowedTools") + 1:argv.index("--add-dir")], json.loads(argv[-1].split("\n", 1)[1]))

    def test_open_mode_cannot_edit_the_pr(self):
        allow, deny, msg = self.launch(None)
        self.assertEqual(msg["mode"], "open")
        self.assertIn("Bash(gh pr edit*)", deny)
        self.assertFalse([r for r in allow if r.startswith("Bash(gh pr edit")])

    def test_metadata_mode_may_only_edit_the_title_and_body(self):
        # ISS-19 PR #4: a PR Metadata Gates failure had no role that could edit the PR's title and body.
        with open(os.path.join(self.task, "state.json")) as fh:
            st = json.load(fh)
        st["units"][1]["pr"] = "https://github.com/acme/app/pull/7"
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(st, fh)
        allow, deny, msg = self.launch("metadata")
        self.assertEqual((msg["mode"], msg["pr"]), ("metadata", "https://github.com/acme/app/pull/7"))
        self.assertEqual(sorted(r for r in allow if r.startswith("Bash(gh") or r.startswith("Bash(git push")),
                         ["Bash(gh pr edit * --title * --body-file *)", "Bash(gh pr view*)"])
        for rule in ("Bash(git push*)", "Bash(gh pr merge*)", "Bash(gh pr edit *--add-*)", "Bash(gh pr edit *--base*)"):
            self.assertIn(rule, deny)
        self.assertNotIn("Bash(gh *)", deny)

    def open_pr(self):
        with open(os.path.join(self.task, "state.json")) as fh:
            st = json.load(fh)
        st["units"][1]["pr"] = "https://github.com/acme/app/pull/7"
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(st, fh)

    def test_a_push_to_an_open_pr_may_reapply_its_title_and_body(self):
        self.open_pr()
        allow, deny, msg = self.launch(None)
        self.assertEqual((msg["mode"], msg["pr"]), ("open", "https://github.com/acme/app/pull/7"))
        self.assertIn("Bash(gh pr edit * --title * --body-file *)", allow)
        self.assertIn("Bash(git push *)", allow)
        self.assertNotIn("Bash(gh pr edit*)", deny)
        for rule in ("Bash(gh pr edit *--add-*)", "Bash(gh pr edit *--base*)", "Bash(gh pr edit * --body *)",
                     "Bash(gh pr merge*)", "Bash(git push -f*)"):
            self.assertIn(rule, deny)

    def test_a_push_that_leaves_the_pr_body_stale_fails_the_run(self):
        # ISS-15 attempt 3: a fix pushed at merge left the open PR's body describing the older head; the
        # operator refreshed it by hand with --mode metadata. The session here pushes and edits nothing.
        self.open_pr()
        os.environ.update(FAKE_PR_HEAD="e" * 40)
        a = argparse.Namespace(task_dir=self.task, unit="U1", role="release-engineer", mode=None, round=None,
                               model=None, events=None)
        with self.assertRaises(SystemExit) as e, redirect_stdout(io.StringIO()):
            self.ur.cmd_role(a)
        self.assertIn(f"body describes head {'d' * 12}, but the PR's head is {'e' * 12}", str(e.exception))
        self.assertIn("--mode metadata", str(e.exception))
        with open(self.log) as fh:
            (call,) = [c for c in map(json.loads, fh) if c["tool"] == "gh"]
        self.assertEqual(call["argv"], ["pr", "view", "https://github.com/acme/app/pull/7", "--json", "body,headRefOid"])
        os.environ.update(FAKE_PR_BODY="## Summary\n\nno head line\n")
        with self.assertRaises(SystemExit) as e, redirect_stdout(io.StringIO()):
            self.ur.cmd_role(a)
        self.assertIn("body describes head none", str(e.exception))

    def test_metadata_mode_needs_an_open_pr(self):
        a = argparse.Namespace(task_dir=self.task, unit="U1", role="release-engineer", mode="metadata", round=None,
                               model=None, events=None)
        with self.assertRaises(SystemExit) as e, redirect_stdout(io.StringIO()):
            self.ur.cmd_role(a)
        self.assertIn("edits an open PR", str(e.exception))

    def test_other_roles_keep_every_deny(self):
        for role in ("implementer", "test-engineer", "reviewer", "triage"):
            allow, deny = self.ur.permissions(role, self.task, "U1", self.wt)
            self.assertEqual(deny, self.ur.with_worktree_forms([], self.ur.DENY, self.wt)[1], role)
            self.assertFalse([r for r in allow if r.startswith("Bash(gh") or re.match(r"Bash\(git (-C \S+ )?push", r)],
                             role)
        self.assertEqual((self.ur.ROLE_TIER["pr-shepherd"], self.ur.ROLE_TIER["release-engineer"]), ("sonnet", "haiku"))


if __name__ == "__main__":
    unittest.main()
