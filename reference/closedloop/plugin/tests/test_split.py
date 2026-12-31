"""Cutting a built unit that is over the size cap (ISS-39 U1): the way back to the planner, the new unit's record of
the work it takes over, both briefs, and the operator's protected-file approvals, which follow an unchanged file only."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

os.environ["DELIVERY_CLOSEDLOOP_SYNC"] = "0"
SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, SCRIPTS)
import clearance  # noqa: E402

spec = importlib.util.spec_from_file_location("unit_run_split", os.path.join(SCRIPTS, "unit-run.py"))
unit_run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(unit_run)

CI, LINT = ".github/workflows/ci.yml", "scripts/lint/rule.ts"
OVER = "1 problem(s): return to the planner: churn 5448 lines is over the hard cap of 4000; split the unit"
PLAN = f"""# Plan

## Outline

**Units:**
- U1 — the library
- U2 — the wiring

## Acceptance Criteria

| ID | Criterion |
|---|---|
| AC-1 | it works |
| AC-2 | it is wired |

## Tasks

### U1: The library

- **Scope:** `src/lib.ts`
- **Criteria:** AC-1
- **Depends on:** none

### U2: The wiring

- **Scope:** `src/wire.ts`, `{CI}`, `{LINT}`
- **Criteria:** AC-2
- **Depends on:** U1
"""


class Split(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = os.path.realpath(self.tmp.name)
        self.task, self.repo = os.path.join(root, "task"), os.path.join(root, "repo")
        subprocess.run(["git", "init", "-q", "-b", "main", self.repo], check=True)
        for k, v in (("user.name", "t"), ("user.email", "t@t")):
            self.git("config", k, v)
        self.base = self.commit({"src/old.ts": "old\n", CI: "jobs: 1\n", LINT: "a\n"})
        self.wt1 = os.path.join(root, "u1")
        self.git("worktree", "add", "-q", "-b", "u1", self.wt1, self.base)
        self.built = self.commit({"src/lib.ts": "lib\n", "src/wire.ts": "wire\n", CI: "jobs: 2\n", LINT: "a\nb\n"}, self.wt1)
        self.run_t("init", self.task, "--task-id", "T1", "--track", "change", "--repo-root", self.repo)
        with open(os.path.join(self.task, "plan.md"), "w") as fh:
            fh.write(PLAN)
        self.run_t("add-unit", self.task, "--id", "U1", "--title", "The library")
        waiver = lambda path: {"gate": f"machinery:{path}", "unit": "U1", "by": "kris", "reason": "asked; yes",
                               "at": "2026-12-30T17:10:22Z"}
        with self.state() as st:
            st.update(stage="units", plan={"path": "plan.md", "slug": None, "version": 1, "sha256": None},
                      waivers=[waiver(CI), waiver(LINT)])
            st["units"][0].update(status="build", worktree=self.wt1, branch="u1", base=self.base, gates={
                "size-budget": {"result": "fail", "commit": self.built, "at": "2026-12-30T18:42:50Z", "detail": OVER}})

    def git(self, *argv, at=None):
        return subprocess.run(["git", "-C", at or self.repo, *argv], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files, at=None):
        for path, text in files.items():
            full = os.path.join(at or self.repo, path)
            if text is None:
                os.remove(full)
                continue
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as fh:
                fh.write(text)
        self.git("add", "-A", at=at)
        self.git("commit", "-q", "-m", "c", at=at)
        return self.git("rev-parse", "HEAD", at=at)

    def state(self):
        test, path = self, os.path.join(self.task, "state.json")

        class Edit:
            def __enter__(self):
                with open(path) as fh:
                    self.doc = json.load(fh)
                return self.doc

            def __exit__(self, *exc):
                with open(path, "w") as fh:
                    json.dump(self.doc, fh)
        return Edit()

    def run_t(self, *argv, code=0):
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "transition.py"), *argv], capture_output=True, text=True)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p.stdout

    def cut(self, *more, code=0):
        return self.run_t("add-unit", self.task, "--id", "U2", "--title", "The wiring", "--split-from", "U1", *more,
                          code=code)

    def narrowed(self):
        """U1 without U2's part, U2 recorded, and U2's worktree stacked on U1's branch."""
        self.cut("--depends-on", "U1")
        kept = self.commit({"src/wire.ts": None, CI: "jobs: 1\n", LINT: "a\n"}, self.wt1)
        wt2 = os.path.join(self.tmp.name, "u2")
        self.git("worktree", "add", "-q", "-b", "u2", wt2, kept)
        with self.state() as st:
            st["units"][0].update(head=kept, status="merge")
            st["units"][1].update(worktree=wt2, branch="u2", base=kept, status="build")
        return wt2

    def machinery(self):
        p = subprocess.run([os.path.join(SCRIPTS, "gates", "machinery-check"), "--task-dir", self.task, "--unit", "U2"],
                           capture_output=True, text=True)
        return p.returncode, p.stdout

    def test_the_new_unit_records_the_built_commit_and_a_ref_keeps_it(self):
        self.assertIn("must depend on it", self.cut(code=1))
        self.cut("--depends-on", "U1")
        with self.state() as st:
            self.assertEqual(st["units"][1]["split_from"], {"unit": "U1", "commit": self.built, "base": self.base})
        self.assertEqual(self.git("rev-parse", "refs/delivery/t1/u2-split-from"), self.built)

    def test_only_committed_work_of_a_unit_sent_back_is_split(self):
        with open(os.path.join(self.wt1, "src/lib.ts"), "a") as fh:
            fh.write("more\n")
        self.assertIn("uncommitted changes", self.cut("--depends-on", "U1", code=1))
        self.git("checkout", "-q", "--", ".", at=self.wt1)
        with self.state() as st:
            st["units"][0]["pr"] = "https://github.com/a/b/pull/1"
        self.assertIn("no gate returned it to the planner", self.cut("--depends-on", "U1", code=1))

    def test_an_approval_follows_the_file_only_as_it_was_built(self):
        wt2 = self.narrowed()
        self.git("restore", f"--source={self.built}", "--", "src/wire.ts", CI, at=wt2)
        self.commit({}, wt2)
        self.assertEqual(self.machinery()[0], 0, self.machinery()[1])
        self.commit({CI: "jobs: 3\n"}, wt2)
        code, out = self.machinery()
        self.assertEqual(code, 1, out)
        self.assertIn(CI, out)

    def test_an_approval_does_not_follow_a_file_someone_else_changed_since(self):
        # Taking the built file whole would undo a change to protected machinery that nobody was asked about.
        self.cut("--depends-on", "U1")
        main = self.commit({CI: "jobs: 1\npermissions: read\n"})
        wt2 = os.path.join(self.tmp.name, "u2")
        self.git("worktree", "add", "-q", "-b", "u2", wt2, main)
        with self.state() as st:
            st["units"][1].update(worktree=wt2, branch="u2", base=main, status="build")
        self.commit({CI: "jobs: 2\n", LINT: "a\nb\n"}, wt2)
        code, out = self.machinery()
        self.assertEqual(code, 1, out)
        self.assertIn(CI, out)
        self.assertNotIn(LINT, out)

    def test_nothing_is_carried_to_a_unit_that_was_not_cut_or_for_a_file_never_built(self):
        wt2 = self.narrowed()
        with self.state() as st:
            st["waivers"].append({"gate": "machinery:.github/other.yml", "unit": "U1", "by": "k", "reason": "r",
                                  "at": "2026-12-30T17:10:22Z"})
            self.assertEqual(set(clearance.carried_machinery(st, "U2", built=False)), {CI, LINT})
            self.assertEqual(clearance.carried_machinery(st, "U1"), {})
            del st["units"][1]["split_from"]
            self.assertEqual(clearance.carried_machinery(st, "U2", built=False), {})
        self.commit({CI: "jobs: 2\n"}, wt2)
        self.assertEqual(self.machinery()[0], 1)

    def brief(self, uid):
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "unit-run.py"), "brief", "--task-dir", self.task,
                            "--unit", uid], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(os.path.join(self.task, "units", uid, "brief.json")) as fh:
            return p.stdout, "\n".join(json.load(fh)["constraints"])

    def test_each_brief_says_what_the_split_means_for_its_unit(self):
        self.narrowed()
        out, cons = self.brief("U2")
        self.assertNotIn("ASK", out)
        self.assertIn(f"cut out of U1, which already built its work at {self.built}", cons)
        self.assertIn(f"approved for U1 exactly as built there: {CI}, {LINT}", cons)
        _, cons = self.brief("U1")
        self.assertIn("U2 (The wiring) takes over part of what is built here", cons)
        self.assertIn(f"git restore --source={self.base}", cons)
        with self.state() as st:
            self.assertEqual(unit_run.split_commits(st, "U1"), [self.base])
            self.assertEqual(unit_run.split_commits(st, "U2"), [self.built, self.base])
        allow = unit_run.permissions("implementer", self.task, "U2", self.repo, "build")[0]
        self.assertIn(f"Bash(git restore --source={self.built} *)", allow)
        self.assertFalse([r for r in unit_run.permissions("reviewer", self.task, "U2", self.repo, "full")[0]
                          if "git restore" in r])

    def test_a_partial_implementer_over_the_cap_is_sent_to_the_planner_not_rerun(self):
        verdict = os.path.join(self.task, "units", "U1", "verdict.json")
        os.makedirs(os.path.dirname(verdict), exist_ok=True)
        with open(verdict, "w") as fh:
            json.dump({"status": "partial", "summary": "all built"}, fh)
        a, run = mock.Mock(task_dir=self.task, unit="U1"), mock.Mock(wt=self.wt1)
        for cap, said in ((1, "returns the unit to the planner"), (4000, "Rerun the implementer")):
            with mock.patch.object(unit_run, "params", lambda: {"budgets": {"pr_hard_lines": cap}}), \
                    self.assertRaises(SystemExit) as e:
                unit_run.not_blocked(a, run)
            self.assertIn(said, str(e.exception))

    def test_a_stacked_units_worktree_starts_from_its_parents_branch(self):
        self.cut("--depends-on", "U1")
        with self.state() as st:
            st["units"][1]["stacked_on"] = "U1"
        self.git("remote", "add", "origin", self.repo)
        prm = {"repo": {"root": self.repo, "default_branch": "main"}}
        trees = os.path.join(self.tmp.name, "trees")
        a = mock.Mock(task_dir=self.task, unit="U2", branch=None)
        with mock.patch.object(unit_run, "params", lambda: prm), mock.patch.object(unit_run, "WORKTREES", trees), \
                mock.patch.object(unit_run, "bootstrap"), mock.patch.object(unit_run, "index"):
            with self.assertRaises(SystemExit) as e:
                unit_run.cmd_worktree(a)
            self.assertIn("U1, which is build", str(e.exception))
            with self.state() as st:
                st["units"][0]["status"] = "merge"
            unit_run.cmd_worktree(a)
        with self.state() as st:
            self.assertEqual(st["units"][1]["base"], self.built)
        self.assertEqual(self.git("rev-parse", "HEAD", at=os.path.join(trees, "t1-u2")), self.built)


if __name__ == "__main__":
    unittest.main()
