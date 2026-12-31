"""Tests for the release engineer: scripts/release.py (preflight, PR body) and its unit-run.py role.
Run: python3 -m unittest discover -s tests"""
import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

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
    print(json.dumps({"body": os.environ["FAKE_PR_BODY"], "headRefOid": os.environ["FAKE_PR_HEAD"],
                      "baseRefName": os.environ.get("FAKE_PR_BASE", "main"), "state": "OPEN"}))
    sys.exit(0)
sys.exit(4)
'''


def git(cwd, *argv):
    return subprocess.run(["git", "-C", cwd, *argv], check=True, capture_output=True, text=True,
                          env=GIT_ENV).stdout.strip()


def proof_block(commit, failed=0):
    files = "[apps/api]<br>passed apps/api/a.test.ts"
    return ("<!-- targeted-test-proof:start -->\n"
            f"**Targeted test proof** for commit `{commit}`: 1 files, {1 - failed} passed, {failed} failed, 0 not run, 0 absent, "
            f"0 without a config. Fingerprint `{hashlib.sha256(files.encode()).hexdigest()}`.\n"
            "Results per config: apps/api: 1 passed.\n"
            f"<details><summary>Test files</summary><code>{files}</code></details>\n"
            "<!-- targeted-test-proof:end -->")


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
                       "history": [], "version": 1, "lease": None, "in_flight": None}, fh)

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
        self.assertIn("all 3 pass (a, b, c)", text)
        self.assertIn("Nothing: no later unit depends on this one.", text)
        self.assertFalse(text.startswith("Stacked"))

    def test_body_lists_the_requirements_the_operator_changed(self):
        self.assertNotIn("operator changed", release.body(self.task, "U1"))
        os.makedirs(os.path.join(self.task, "requirements"), exist_ok=True)
        with open(os.path.join(self.task, "requirements", "rulings.json"), "w") as fh:
            json.dump({"rulings": [{"issue": "ISS-7", "edits": [{"old": "300 ms", "new": "500 ms"}]}]}, fh)
        text = release.body(self.task, "U1")
        self.assertIn('- ISS-7: "300 ms" is now "500 ms"', text)
        self.assertEqual(release.body_problems(text), [])

    def test_findings_from_different_rounds_that_share_an_id_are_both_listed(self):
        # Finding ids restart each review round: round 1's F-1 and round 2's F-1 are different findings.
        first = "f" * 40
        r1 = dict(review_doc("U1", commit=first, findings=("high",)), verdict="changes_requested")
        r1["findings"][0].update(text="round one defect", file="old.ts")
        self.put("review-r1.json", r1)
        self.put("triage-r1.json", {"round": 1, "review_commit": first, "items": [
            {"finding": "F-1", "disposition": "fix", "reason": "real", "evidence": "old.ts:3"}]})
        review = dict(review_doc("U1", commit=self.head, findings=("low",)), verdict="approve", round=2)
        review["findings"][0].update(text="round two nit", file="a.ts")
        self.put("review.json", review)
        self.put("triage.json", {"round": 2, "review_commit": self.head, "items": [
            {"finding": "F-1", "disposition": "fix", "reason": "cheap", "evidence": "a.ts:1"}]})
        text = release.body(self.task, "U1")
        self.assertIn("- F-1 (round 1) (high, old.ts): round one defect", text)
        self.assertIn("- F-1 (round 2) (low, a.ts): round two nit", text)

    def test_accepted_findings_are_fixed_and_triages_push_backs_are_listed(self):
        # Under accept/contest, triage rules only on contests: the accepts are the fixes.
        review = dict(review_doc("U1", commit=self.head, findings=("high", "medium")), verdict="approve")
        review["findings"][0].update(text="null crashes the route", file="api.ts")
        review["findings"][1].update(text="the cache is read first", file="cache.ts")
        self.put("review.json", review)
        self.put("responses.json", {"round": 1, "review_commit": self.head, "items": [
            {"finding": "F-1", "response": "accept", "reason": "", "evidence": ""},
            {"finding": "F-2", "response": "contest", "reason": "by design", "evidence": "cache.ts:4"}]})
        self.put("triage.json", {"round": 1, "review_commit": self.head, "items": [
            {"finding": "F-2", "disposition": "push_back", "reason": "the cache is the contract", "evidence": "x"}]})
        text = release.body(self.task, "U1")
        self.assertIn("Fixed: \n- F-1 (high, api.ts): null crashes the route", text)
        self.assertIn("- F-2 (medium, cache.ts): the cache is read first Reason: the cache is the contract", text)
        self.assertIn("- F-3: handled upstream (a.ts:9)", text)
        self.assertNotIn("Pushed back: none.", text)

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
        # ISS-11 PR #20: the repo's PR Metadata Gates want its template headings and a short prefixed title.
        text = release.body(self.task, "U1")
        for section in ("## Summary", "## Breaking changes", "## UI Feature Flag", "## Test plan"):
            self.assertIn("\n" + section + "\n", "\n" + text)
        self.assertTrue(text.startswith("## Summary"))
        # ISS-13 PR #21: moved code carrying flag references needs the section answered on its own line.
        self.assertRegex(text, r"## UI Feature Flag\n\n\[ui-flag:N/A\] \S.*\n")
        code, out = self.release_cmd("title")
        self.assertEqual((code, out.strip()), (0, "T1 U1: unit U1"))
        self.set_state(self.unit(title="x" * 70))
        code, out = self.release_cmd("title")
        self.assertEqual(code, 1)
        self.assertIn("over the repo's 63", out)

    def test_breaking_changes_are_the_units_own_not_the_tasks(self):
        # ISS-6 #17: a reviewer found U5's contract changes listed in U1's PR, copied from the plan.
        def section(text):
            return text.split("## Breaking changes\n\n", 1)[1].split("\n\n", 1)[0]
        with open(os.path.join(self.dir, "verdict.json")) as fh:
            verdict = json.load(fh)
        self.set_state(self.unit(), self.unit("U2", status="planned", branch=None, worktree=None))
        self.assertIn("Not recorded for this unit", section(release.body(self.task, "U1")))
        summary = dict(verdict["pr_summary"], breaking_changes="`GET /issues` drops the `page` parameter.")
        self.put("verdict.json", dict(verdict, pr_summary=summary))
        self.assertEqual(section(release.body(self.task, "U1")), "`GET /issues` drops the `page` parameter.")
        self.put("verdict.json", dict(verdict, pr_summary=dict(summary, breaking_changes="None.")))
        self.assertEqual(section(release.body(self.task, "U1")), "None.")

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

    def test_body_lists_e2e_runs_and_corrects_a_stale_not_run_followup(self):
        # ISS-6: the repo's PR rules ask for the e2e specs run locally; the body listed only gates, and a
        # follow-up still said a Desktop spec was not run after it had passed.
        with open(os.path.join(self.dir, "verdict.json")) as fh:
            verdict = json.load(fh)
        verdict["followups"] = ["e2e/open.spec.ts was not run locally (Electron build)"]
        self.put("verdict.json", verdict)
        self.put("e2e-runs.json", {"runs": [
            {"spec": "e2e/open.spec.ts", "command": "pw e2e/open.spec.ts", "commit": self.base, "passed": 0,
             "failed": 1, "line": "1 failed", "at": "2026-12-18T10:00:00Z"},
            {"spec": "e2e/open.spec.ts", "command": "pw e2e/open.spec.ts", "commit": self.head, "passed": 3,
             "failed": 0, "line": "3 passed (1.2m)", "at": "2026-12-18T11:00:00Z"}]})
        text = release.body(self.task, "U1")
        plan = text.split("## Test plan", 1)[1].split("## Still owed", 1)[0]
        self.assertIn(f"- `e2e/open.spec.ts`: 3 passed (1.2m) at {self.head[:12]}", plan)
        self.assertNotIn("1 failed", plan)
        self.assertIn(f"was not run locally (Electron build) (since run: 3 passed (1.2m) at {self.head[:12]})", text)

    def test_the_test_plan_fits_the_repos_twenty_lines(self):
        # ISS-6 #17: 9 gate rows and 9 e2e lines made the Test plan 26 lines, and a required check failed.
        runs = [{"spec": f"e2e/s{i}.spec.ts", "command": "pw", "commit": self.head, "passed": 2, "failed": 0,
                 "line": "2 passed (3s)", "at": f"2026-12-18T10:{i:02d}:00Z"} for i in range(25)]
        runs.append({"spec": "e2e/grid.spec.ts", "command": None, "commit": self.head, "passed": 0, "failed": 0,
                     "not_run": "Clerk-gated", "line": "not run locally: Clerk-gated", "at": "2026-12-18T11:00:00Z"})
        self.put("e2e-runs.json", {"runs": runs})
        self.set_state(self.unit(gates={f"g{i}": {"result": "pass", "commit": self.head} for i in range(9)}))
        text = release.body(self.task, "U1")
        plan = text.split("## Test plan\n", 1)[1].split("\n## ", 1)[0].strip("\n").split("\n")
        self.assertLessEqual(len(plan), release.TEST_PLAN_MAX_LINES, "\n".join(plan))
        self.assertIn(f"Gates at `{self.head[:12]}`: all 9 pass", text)
        self.assertIn("`e2e/s24.spec.ts`", text)
        self.assertIn("- `e2e/grid.spec.ts`: not run locally: Clerk-gated", text)

    def test_body_records_the_head_it_describes(self):
        self.assertEqual(release.body_head(release.body(self.task, "U1")), self.head)

    def test_body_names_an_acceptance_recheck(self):
        self.put("review.json", dict(review_doc("U1", commit=self.head), mode="acceptance", prior_commit=self.head,
                                     round=2))
        self.assertIn(f"(acceptance re-check of {self.head[:12]}, unchanged since the review it returns from, round 2)",
                      release.body(self.task, "U1"))

    def test_body_refuses_without_the_records(self):
        os.remove(os.path.join(self.dir, "verdict.json"))
        code, out = self.release_cmd("body")
        self.assertEqual(code, 1)
        self.assertIn("no verdict.json", out)

    # ---- preflight ---------------------------------------------------------------------------------

    def test_preflight_clean_records_churn(self):
        code, out = self.release_cmd("preflight")
        self.assertEqual(code, 0, out)
        self.assertIn("churn 2 of", out)
        with open(os.path.join(self.task, "state.json")) as fh:
            self.assertEqual(json.load(fh)["units"][0]["churn"], 2)

    def test_preflight_takes_the_operators_waiver_of_the_size_cap(self):
        # ISS-19 U2: size-budget was waived at HEAD, and the preflight still refused the push.
        with open(os.path.join(self.wt, "a.ts"), "w") as fh:
            fh.write("x\n" * 5000)
        git(self.wt, "commit", "-qam", "large")
        self.head = git(self.wt, "rev-parse", "HEAD")
        self.set_state()
        code, out = self.release_cmd("preflight")
        self.assertEqual(code, 1)
        self.assertIn("over the hard cap", out)
        for commit, want in (("f" * 40, 1), (None, 0)):  # a waiver bound to another commit does not hold here
            with open(os.path.join(self.task, "state.json")) as fh:
                st = json.load(fh)
            st["waivers"] = [dict({"gate": "size-budget", "unit": "U1", "by": "kris", "reason": "r",
                                   "at": "2026-12-28T19:46:15Z"},
                                  **({"commit": commit} if commit else {}))]
            with open(os.path.join(self.task, "state.json"), "w") as fh:
                json.dump(st, fh)
            code, out = self.release_cmd("preflight")
            self.assertEqual(code, want, out)
        self.assertIn("which kris waived", out)

    def test_preflight_records_churn_as_the_wake_that_holds_the_lease(self):
        # The release engineer inherits the wake's DELIVERY_LEASE_HOLDER from unit-run.py; without it the churn
        # write is refused under the wake's own lease.
        took = subprocess.run([sys.executable, os.path.join(os.path.dirname(RELEASE), "transition.py"), "lease",
                               self.task, "--holder", "wake-1"], capture_output=True, text=True,
                              env=dict(GIT_ENV, DELIVERY_GATES_CONFIG=self.config))
        self.assertEqual(took.returncode, 0, took.stdout + took.stderr)
        code, out = self.release_cmd("preflight")
        self.assertEqual(code, 1)
        self.assertIn("recording churn: REFUSED leased by wake-1", out)
        code, out = self.release_cmd("preflight", DELIVERY_LEASE_HOLDER="wake-1")
        self.assertEqual(code, 0, out)

    def test_preflight_refuses_a_gate_not_passed_at_head(self):
        self.set_state(self.unit(gates={"a": {"result": "pass", "commit": self.base, "at": "2026-12-10T00:00:00Z",
                                              "detail": ""},
                                        "b": {"result": "fail", "commit": self.head, "at": "2026-12-10T00:00:00Z",
                                              "detail": ""}}))
        code, out = self.release_cmd("preflight")
        self.assertEqual(code, 1)
        for line in (f"gate a passed at {self.base[:12]}, not at HEAD", "gate b last recorded fail",
                     "gate c has no recorded result", "REFUSED"):
            self.assertIn(line, out)

    def test_preflight_refuses_an_empty_branch_and_a_unit_not_at_merge(self):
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
        subprocess.run(["git", "init", "-q", "-b", "feature", self.wt], check=True, env=GIT_ENV)
        git(self.wt, "commit", "-q", "--allow-empty", "-m", "change")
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
        with self.assertRaises(SystemExit) as e, redirect_stdout(io.StringIO()):
            self.ur.cmd_role(a)
        self.assertIn("no PR was opened or recorded", str(e.exception))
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
        with contextlib.suppress(*([] if mode else [SystemExit])), redirect_stdout(io.StringIO()):  # it opens nothing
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
        # ISS-11 PR #20: a PR Metadata Gates failure had no role that could edit the PR's title and body.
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

    def test_a_run_that_pushed_nothing_to_an_open_pr_fails(self):
        # ISS-19 U2: a refused preflight exited 0, and the shepherd and the watch ran with nothing pushed.
        self.open_pr()
        a = argparse.Namespace(task_dir=self.task, unit="U1", role="release-engineer", mode=None, round=None,
                               model=None, events=None)
        with self.assertRaises(SystemExit) as e, redirect_stdout(io.StringIO()):
            self.ur.cmd_role(a)
        self.assertIn(f"is at {'d' * 12}, not at the worktree's", str(e.exception))
        head = git(self.wt, "rev-parse", "HEAD")
        os.environ.update(FAKE_PR_HEAD=head, FAKE_PR_BODY=f"Describes head `{head}`.\n")
        with redirect_stdout(io.StringIO()):
            self.ur.cmd_role(a)

    def test_a_push_that_leaves_the_pr_body_stale_fails_the_run(self):
        # ISS-12 attempt 3: a fix pushed at merge left the open PR's body describing the older head; the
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
            calls = [c["argv"] for c in map(json.loads, fh) if c["tool"] == "gh"]
        self.assertEqual(calls[-1], ["pr", "view", "https://github.com/acme/app/pull/7", "--json", "body,headRefOid"])
        os.environ.update(FAKE_PR_BODY="## Summary\n\nno head line\n")
        with self.assertRaises(SystemExit) as e, redirect_stdout(io.StringIO()):
            self.ur.cmd_role(a)
        self.assertIn("body describes head none", str(e.exception))

    def test_a_run_keeps_the_proof_the_pr_holds_and_says_when_one_is_needed(self):
        # product-repo #22: the metadata check needs a proof per commit; regenerating the body dropped it.
        self.open_pr()
        a = argparse.Namespace(task_dir=self.task, unit="U1", role="release-engineer", mode="metadata", round=None,
                               model=None, events=None)
        head = "d" * 40
        os.environ.update(FAKE_PR_HEAD=head, FAKE_PR_BODY=f"Describes head `{head}`.\n")
        out = io.StringIO()
        with redirect_stdout(out):
            self.ur.cmd_role(a)
        self.assertIn("TEST PROOF OWED", out.getvalue())
        block = proof_block(head)
        os.environ.update(FAKE_PR_BODY=f"## Test plan\n\n{block}\n\nDescribes head `{head}`.\n")
        out = io.StringIO()
        with redirect_stdout(out):
            self.ur.cmd_role(a)
        self.assertNotIn("TEST PROOF", out.getvalue())
        with open(os.path.join(self.dir, "test-proof.json")) as fh:
            self.assertEqual(json.load(fh), {"commit": head, "block": block})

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


class PrepushLintGap(unittest.TestCase):
    """ISS-6 U2: the pre-push hook lints remote-head..HEAD, so after a rebase it lints main's files too."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name
        self.origin, self.wt = os.path.join(root, "origin.git"), os.path.join(root, "wt")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True, env=GIT_ENV)
        subprocess.run(["git", "clone", "-q", self.origin, self.wt], check=True, env=GIT_ENV, capture_output=True)
        self.g("checkout", "-q", "-b", "main")
        self.commit({"app.ts": "export const a = 1;\n"}, "init")
        self.g("push", "-q", "origin", "main")
        self.g("checkout", "-q", "-b", "unit")
        self.commit({"unit.ts": "export const u = 1;\n"}, "unit")
        self.g("push", "-q", "origin", "unit")
        self.g("checkout", "-q", "main")
        self.commit({"mainfile.ts": "BAD\n"}, "main moves")
        self.g("push", "-q", "origin", "main")
        self.g("checkout", "-q", "unit")
        self.g("rebase", "-q", "main")
        self.base = self.g("rev-parse", "main")
        fake = os.path.join(root, "biome")
        with open(fake, "w") as fh:
            fh.write("#!/bin/sh\nfor f in \"$@\"; do grep -q BAD \"$f\" 2>/dev/null && echo \"$f lint error\" && st=1; done\n"
                     "exit ${st:-0}\n")
        os.chmod(fake, 0o755)
        p = mock.patch.object(release, "BIOME", [fake])
        p.start()
        self.addCleanup(p.stop)

    def g(self, *argv):
        return subprocess.run(["git", "-C", self.wt, *argv], check=True, env=GIT_ENV, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, files, msg):
        for rel, text in files.items():
            with open(os.path.join(self.wt, rel), "w") as fh:
                fh.write(text)
        self.g("add", "-A")
        self.g("commit", "-q", "-m", msg)

    def test_a_push_after_a_rebase_onto_red_main_is_named_before_the_hook_refuses_it(self):
        gap = release.prepush_lint_gap(self.wt, self.base, "unit")
        self.assertIn("Biome fails on mainfile.ts: the push will be refused", gap or "")

    def test_nothing_to_say_when_main_is_clean_or_the_branch_is_new(self):
        self.assertIsNone(release.prepush_lint_gap(self.wt, self.base, "never-pushed"))
        self.commit({"mainfile.ts": "export const m = 1;\n"}, "fix on the unit")
        self.assertIsNone(release.prepush_lint_gap(self.wt, self.base, "unit"))


class RecordRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wt = os.path.join(self.tmp.name, "wt")
        subprocess.run(["git", "init", "-q", "-b", "main", self.wt], check=True, env=GIT_ENV)
        subprocess.run(["git", "-C", self.wt, "commit", "-q", "--allow-empty", "-m", "c"], check=True, env=GIT_ENV)
        self.task = os.path.join(self.tmp.name, "task")
        os.makedirs(os.path.join(self.task, "units", "U1"))
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump({"units": [{"id": "U1", "worktree": self.wt}]}, fh)

    def proof(self, *argv):
        p = subprocess.run([sys.executable, os.path.join(os.path.dirname(RELEASE), "e2e-proof.py"), "--task-dir",
                            self.task, "--unit", "U1", *argv], capture_output=True, text=True, env=GIT_ENV)
        return p.returncode, p.stdout + p.stderr

    def test_a_teardown_failure_is_recorded_apart_from_the_spec(self):
        # ISS-6: the [cleanup] project's teardown failed on a local Clerk 401, and every web spec read as failed.
        out = ("  1 failed\n    [cleanup] › e2e/teardown.ts:20:7 › orgless signup personas ─────────\n"
               "  11 passed (18.4s)\n")
        code, msg = self.proof("--record-run", "e2e/open.spec.ts", "--", f"echo e2e/open.spec.ts; printf '{out}'; exit 1")
        self.assertEqual(code, 0, msg)
        with open(os.path.join(self.task, "units", "U1", "e2e-runs.json")) as fh:
            run = json.load(fh)["runs"][0]
        self.assertEqual((run["passed"], run["failed"]), (11, 0))
        self.assertEqual(run["outside_failed"], ["[cleanup] e2e/teardown.ts › orgless signup personas"])
        self.assertTrue(run["line"].startswith("the spec: 0 failed; 1 failed outside it (setup or teardown"))
        spec_fail = "  1 failed\n    [chromium] › e2e/open.spec.ts:9:3 › opens ───\n  10 passed (9s)\n"
        code, msg = self.proof("--record-run", "e2e/open.spec.ts", "--", f"echo e2e/open.spec.ts; printf '{spec_fail}'; exit 1")
        self.assertEqual(code, 1, msg)

    def test_a_spec_no_local_lane_can_run_is_recorded_with_its_reason(self):
        code, msg = self.proof("--record-run", "e2e/grid.spec.ts", "--not-run", "Clerk-gated: needs the sandbox org")
        self.assertEqual(code, 0, msg)
        with open(os.path.join(self.task, "units", "U1", "e2e-runs.json")) as fh:
            run = json.load(fh)["runs"][0]
        self.assertEqual((run["spec"], run["line"]), ("e2e/grid.spec.ts", "not run locally: Clerk-gated: needs the sandbox org"))

    def test_a_run_that_booted_no_tests_is_retried_once(self):
        flag = os.path.join(self.tmp.name, "booted")
        cmd = f"echo e2e/open.spec.ts; if [ -e {flag} ]; then echo '  2 passed (3s)'; else touch {flag}; fi"
        code, msg = self.proof("--record-run", "e2e/open.spec.ts", "--", cmd)
        self.assertEqual(code, 0, msg)
        self.assertIn("retrying once", msg)

    def test_a_run_is_recorded_at_head_and_a_lane_is_refused(self):
        code, out = self.proof("--record-run", "e2e/open.spec.ts", "--", "echo e2e/open.spec.ts; echo '  2 passed (3s)'")
        self.assertEqual(code, 0, out)
        with open(os.path.join(self.task, "units", "U1", "e2e-runs.json")) as fh:
            run = json.load(fh)["runs"][0]
        self.assertEqual((run["spec"], run["passed"], run["failed"]), ("e2e/open.spec.ts", 2, 0))
        code, out = self.proof("--record-run", "e2e/open.spec.ts", "--", "pnpm test:e2e")
        self.assertEqual(code, 2)
        self.assertIn("does not name e2e/open.spec.ts", out)
