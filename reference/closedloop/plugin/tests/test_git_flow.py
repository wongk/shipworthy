"""Tests for the git-flow gate against real git repositories and a fake gh.
Run: python3 -m unittest discover -s tests"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATE = os.path.join(ROOT, "scripts", "gates", "git-flow")
GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

# Answers `gh api graphql` with $FAKE_GH_PULL as the pullRequest; FAKE_GH_EXIT fails it.
FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
if a[:2] == ["api", "graphql"]:
    if os.environ.get("FAKE_GH_EXIT"):
        print("HTTP 502", file=sys.stderr)
        sys.exit(int(os.environ["FAKE_GH_EXIT"]))
    q = next(x for x in a if x.startswith("query="))
    pull = json.loads(os.environ["FAKE_GH_PULL"])
    if "stack" not in q:
        pull.pop("stack", None)
    print(json.dumps(os.environ.get("FAKE_GH_RAW") and json.loads(os.environ["FAKE_GH_RAW"]) or
                     {"data": {"repository": {"pullRequest": pull}}}))
    sys.exit(0)
sys.exit(4)
'''


def git(cwd, *argv):
    return subprocess.run(["git", "-C", cwd, *argv], check=True, capture_output=True, text=True,
                          env=GIT_ENV).stdout.strip()


def commit(cwd, name, text, msg):
    with open(os.path.join(cwd, name), "w") as fh:
        fh.write(text)
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", msg)
    return git(cwd, "rev-parse", "HEAD")


class GitFlow(unittest.TestCase):
    """origin with main; unit U0 on branch dep (one commit over main); unit U1 on feature, cut from main
    (unstacked) or from dep (stacked). Built once per class, copied per test."""

    @classmethod
    def setUpClass(cls):
        cls.template = tempfile.mkdtemp()
        origin, wt = os.path.join(cls.template, "origin.git"), os.path.join(cls.template, "wt")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", origin], check=True, env=GIT_ENV)
        subprocess.run(["git", "clone", "-q", origin, wt], check=True, env=GIT_ENV, capture_output=True)
        git(wt, "checkout", "-q", "-b", "main")
        cls.base = commit(wt, "a.txt", "one\n", "base")
        git(wt, "push", "-q", "origin", "main")
        git(wt, "checkout", "-q", "-b", "dep")
        commit(wt, "d.txt", "dep\n", "dep change")
        git(wt, "push", "-q", "origin", "dep")
        git(wt, "checkout", "-q", "-b", "stacked")
        commit(wt, "s.txt", "s\n", "stacked change")
        git(wt, "push", "-q", "origin", "stacked")
        git(wt, "checkout", "-q", "-b", "feature", "main")
        commit(wt, "b.txt", "b\n", "feature change")
        git(wt, "push", "-q", "origin", "feature")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.template, ignore_errors=True)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        shutil.copytree(self.template, root, dirs_exist_ok=True, symlinks=True)
        self.origin, self.wt = os.path.join(root, "origin.git"), os.path.join(root, "wt")
        git(self.wt, "remote", "set-url", "origin", self.origin)
        self.task = os.path.join(root, "task")
        os.makedirs(self.task)
        self.gh = os.path.join(root, "bin", "gh")
        os.makedirs(os.path.dirname(self.gh))
        with open(self.gh, "w") as fh:
            fh.write(FAKE_GH)
        os.chmod(self.gh, os.stat(self.gh).st_mode | stat.S_IEXEC)
        self.state()

    def tearDown(self):
        self.tmp.cleanup()

    def state(self, u1=None, u0=None, extra=()):
        units = [dict({"id": "U0", "title": "dep", "status": "reconciled", "depends_on": [], "branch": "dep",
                       "worktree": None, "pr": "https://github.com/acme/app/pull/6"}, **(u0 or {})),
                 dict({"id": "U1", "title": "feature", "status": "merge", "depends_on": [], "branch": "feature",
                       "worktree": self.wt, "pr": "https://github.com/acme/app/pull/7"}, **(u1 or {}))]
        units += list(extra)
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump({"task_id": "T1", "units": units}, fh)

    def stacked(self):
        """U1 on branch stacked (over dep), U0 still open at merge."""
        git(self.wt, "checkout", "-q", "stacked")
        self.state(u1={"branch": "stacked", "depends_on": ["U0"]}, u0={"status": "merge"})

    def run_gate(self, base="main", head="feature", stack=None, **env):
        pull = {"number": 7, "baseRefName": base, "headRefName": head, "state": "OPEN", "stack": stack}
        p = subprocess.run([GATE, "--task-dir", self.task, "--unit", "U1"], capture_output=True, text=True,
                           env=dict(GIT_ENV, DELIVERY_GH=self.gh, FAKE_GH_PULL=json.dumps(pull), **env))
        return p.returncode, p.stdout + p.stderr

    def assertGate(self, code, contains=None, **kw):
        got, out = self.run_gate(**kw)
        self.assertEqual(got, code, out)
        if contains:
            self.assertIn(contains, out)
        return out

    @staticmethod
    def stack(*numbers):
        return {"number": 3, "entries": {"pageInfo": {"hasNextPage": False}, "nodes": [
            {"position": i + 1, "pullRequest": {"number": n}} for i, n in enumerate(numbers)]}}

    def test_clean_unstacked(self):
        self.assertGate(0, "on origin/main, no merge commits")

    def test_dependency_merged_means_main(self):
        self.state(u1={"depends_on": ["U0"]})
        self.assertGate(0)
        self.assertGate(1, "its dependencies have merged, so its base is main", base="dep")

    def test_a_parent_abandoned_after_the_child_started_leaves_it_on_main(self):
        # The rebase already falls back to main; the PR base followed the dead parent, whose branch never merges.
        self.state(u1={"depends_on": ["U0"]}, u0={"status": "abandoned"})
        self.assertGate(0)
        self.assertGate(1, "its dependencies are merged or closed, so its base is main", base="dep")
        sys.path.insert(0, os.path.join(os.path.dirname(GATE), ".."))
        import stacking
        st = {"units": [{"id": "U0", "status": "superseded", "branch": "dep"},
                        {"id": "U1", "status": "merge", "depends_on": ["U0"], "branch": "feature"}]}
        self.assertEqual(stacking.pr_base(st, st["units"][1], "main"), "main")

    def test_main_moving_on_is_not_a_failure(self):
        other = os.path.join(self.tmp.name, "other")
        subprocess.run(["git", "clone", "-q", self.origin, other], check=True, env=GIT_ENV, capture_output=True)
        commit(other, "c.txt", "moved\n", "main moved on")
        git(other, "push", "-q", "origin", "main")
        self.assertGate(0)

    def test_branch_cut_from_another_units_unmerged_branch(self):
        git(self.wt, "checkout", "-q", "stacked")
        self.state(u1={"branch": "stacked"}, u0={"status": "merge"})
        self.assertGate(1, "of unit U0's unmerged branch dep", head="stacked")

    def test_a_stack_parent_is_not_failed_for_its_childs_commits(self):
        git(self.wt, "checkout", "-q", "dep")
        child = {"id": "U2", "title": "child", "status": "build", "depends_on": ["U1"], "branch": "stacked",
                 "worktree": None, "pr": None}
        self.state(u1={"branch": "dep"}, u0={"status": "abandoned"}, extra=[child])
        self.assertGate(0, head="dep")

    def test_merge_commit_on_the_branch(self):
        git(self.wt, "checkout", "-q", "-b", "side", "main")
        commit(self.wt, "x.txt", "x\n", "side")
        git(self.wt, "checkout", "-q", "feature")
        git(self.wt, "merge", "-q", "--no-ff", "-m", "merge side", "side")
        self.assertGate(1, "1 merge commit(s) on branch feature")

    def test_two_units_on_one_branch_or_pr(self):
        twin = {"id": "U2", "title": "twin", "status": "build", "depends_on": [], "branch": "feature",
                "worktree": None, "pr": None}
        self.state(extra=[twin])
        self.assertGate(1, "unit U2 is on the same branch feature")
        self.state(extra=[dict(twin, branch="elsewhere", pr="7")])
        self.assertGate(1, "unit U2 has the same PR")
        self.state(extra=[dict(twin, status="abandoned")])
        self.assertGate(0)

    def test_pr_base_disagrees_with_depends_on(self):
        self.assertGate(1, "it depends on nothing, so its base is main", base="dep")
        self.stacked()
        self.assertGate(1, "stacked on unmerged U0, so its base is dep", base="main", head="stacked",
                        stack=self.stack(6, 7))

    def test_pr_head_is_not_the_branch(self):
        self.assertGate(1, "PR #7 head is other", head="other")

    def test_clean_stacked(self):
        self.stacked()
        self.assertGate(0, "stacked on U0 (dep)", base="dep", head="stacked", stack=self.stack(6, 7))

    def test_stacked_pr_not_registered_with_gh_stack(self):
        self.stacked()
        self.assertGate(1, "not registered with gh-stack: gh stack link 6 7", base="dep", head="stacked", stack=None)
        self.assertGate(1, "does not hold #6 (U0) directly below #7", base="dep", head="stacked",
                        stack=self.stack(7, 6))
        self.assertGate(1, "does not hold #6", base="dep", head="stacked", stack=self.stack(5, 7))

    def test_stacked_branch_not_on_its_parents_head(self):
        self.stacked()
        other = os.path.join(self.tmp.name, "other")
        subprocess.run(["git", "clone", "-q", "-b", "dep", self.origin, other], check=True, env=GIT_ENV,
                       capture_output=True)
        commit(other, "d2.txt", "more\n", "dep moved on")
        git(other, "push", "-q", "origin", "dep")
        self.assertGate(1, "is not based on the head of U0's branch dep", base="dep", head="stacked",
                        stack=self.stack(6, 7))

    def test_two_unmerged_dependencies(self):
        self.stacked()
        third = {"id": "U2", "title": "x", "status": "review", "depends_on": [], "branch": "x", "worktree": None,
                 "pr": None}
        self.state(u1={"branch": "stacked", "depends_on": ["U0", "U2"]}, u0={"status": "merge"}, extra=[third])
        self.assertGate(1, "a stack has one parent", base="dep", head="stacked", stack=self.stack(6, 7))

    def test_unreadable_github_is_uncomputable(self):
        self.assertGate(3, "uncomputable", FAKE_GH_EXIT="1")
        self.stacked()
        raw = json.dumps({"errors": [{"message": "Field 'stack' doesn't exist on type 'PullRequest'"}]})
        self.assertGate(3, "uncomputable", base="dep", head="stacked", FAKE_GH_RAW=raw)

    def test_missing_inputs_are_uncomputable(self):
        self.state(u1={"pr": None})
        self.assertGate(3, "has no pr")
        self.state(u1={"branch": "stacked", "depends_on": ["U0"]}, u0={"status": "merge", "pr": None})
        self.assertGate(3, "which has no pr")


if __name__ == "__main__":
    unittest.main()
