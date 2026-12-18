"""Tests for the review-side gates (acceptance-reconcile, review-coverage, triage-complete, ci-green,
merge-verify) and the transition.py changes they rely on. Run: python3 -m unittest discover -s tests"""
import io
import json
import os
os.environ["DELIVERY_CLOSEDLOOP_SYNC"] = "0"  # never move real ClosedLoop issues from a test
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATES = os.path.join(ROOT, "scripts", "gates")
sys.path.insert(0, os.path.join(ROOT, "scripts"))

GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

FAKE_GH = """#!/usr/bin/env python3
import os, sys
a = sys.argv[1:]
if a[:2] == ["pr", "view"]:
    print(os.environ.get("FAKE_GH_VIEW", ""))
    sys.exit(0)
if a[:2] == ["pr", "checks"]:
    if "--required" in a and os.environ.get("FAKE_GH_REQUIRED_ERR"):
        print("unknown flag: --required", file=sys.stderr)
        sys.exit(1)
    print(os.environ.get("FAKE_GH_CHECKS", ""))
    sys.exit(int(os.environ.get("FAKE_GH_CHECKS_EXIT", "0")))
sys.exit(4)
"""


def git(cwd, *argv):
    return subprocess.run(["git", "-C", cwd, *argv], check=True, capture_output=True, text=True,
                          env=GIT_ENV).stdout.strip()


def sh_patch_id(cwd, diff_cmd):
    """The patch id the way a human would compute it, independent of the gate code."""
    out = subprocess.run(f"{diff_cmd} | git patch-id --stable", shell=True, cwd=cwd, capture_output=True,
                         text=True, env=GIT_ENV, check=True).stdout.split()
    return out[0]


def write(path, doc):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        if isinstance(doc, str):
            fh.write(doc)
        else:
            json.dump(doc, fh)


def commit_file(cwd, name, text, msg):
    write(os.path.join(cwd, name), text)
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", msg)
    return git(cwd, "rev-parse", "HEAD")


class Fixture(unittest.TestCase):
    """A task dir, a bare origin, a unit worktree on branch feature with two commits over main, and a
    `merger` clone whose main has one unrelated commit. Built once per class and copied per test."""

    @classmethod
    def setUpClass(cls):
        cls.template = tempfile.mkdtemp()
        origin, wt, merger = (os.path.join(cls.template, n) for n in ("origin.git", "wt", "merger"))
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", origin], check=True, env=GIT_ENV)
        subprocess.run(["git", "clone", "-q", origin, wt], check=True, env=GIT_ENV, capture_output=True)
        git(wt, "checkout", "-q", "-b", "main")
        cls.base = commit_file(wt, "a.txt", "one\ntwo\nthree\n", "base")
        git(wt, "push", "-q", "origin", "main")
        git(wt, "checkout", "-q", "-b", "feature")
        commit_file(wt, "a.txt", "one\nTWO\nthree\n", "change a")
        cls.head = commit_file(wt, "b.txt", "new\n", "add b")
        git(wt, "push", "-q", "origin", "feature")
        cls.patch = sh_patch_id(wt, f"git diff {cls.base}...HEAD")
        subprocess.run(["git", "clone", "-q", origin, merger], check=True, env=GIT_ENV, capture_output=True)
        git(merger, "checkout", "-q", "main")
        commit_file(merger, "c.txt", "unrelated\n", "someone else's change on main")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.template, ignore_errors=True)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        shutil.copytree(self.template, root, dirs_exist_ok=True, symlinks=True)
        self.origin, self.wt, self.merger = (os.path.join(root, n) for n in ("origin.git", "wt", "merger"))
        for clone in (self.wt, self.merger):
            git(clone, "remote", "set-url", "origin", self.origin)
        self.task = os.path.join(root, "task")
        self.units = os.path.join(self.task, "units", "U1")
        os.makedirs(self.units)
        self.gh = os.path.join(root, "bin", "gh")
        write(self.gh, FAKE_GH)
        os.chmod(self.gh, os.stat(self.gh).st_mode | stat.S_IEXEC)
        self.env = dict(GIT_ENV, DELIVERY_GH=self.gh, PATH=os.path.dirname(self.gh) + os.pathsep + os.environ["PATH"])
        self.set_state()

    def tearDown(self):
        self.tmp.cleanup()
    def set_state(self, **over):
        unit = {"id": "U1", "title": "one", "status": "review", "depends_on": [], "parked_from": None,
                "branch": "feature", "worktree": self.wt, "pr": "7", "base": self.base, "head": self.head,
                "reviewed_patch": None, "merge_commit": None, "churn": 0, "rework_rounds": 0, "gates": {}}
        unit.update(over)
        write(os.path.join(self.task, "state.json"), {
            "schema_version": 1, "task_id": "T1", "repo_root": self.wt, "source": [], "track": "fix",
            "track_floor": "fix", "stage": "units", "status": "active", "records_relied_on": [],
            "units": [unit], "plan": {"path": None, "slug": None, "version": None, "sha256": None},
            "stage_gates": {}, "scope_widenings": [], "open_questions": 0, "approvals": [], "waivers": [],
            "turns_used": 0, "history": []})

    def unit_file(self, name, doc):
        write(os.path.join(self.units, name), doc)

    def drop(self, name):
        os.remove(os.path.join(self.units, name))

    def gate(self, name, **env):
        p = subprocess.run([os.path.join(GATES, name), "--task-dir", self.task, "--unit", "U1"],
                           capture_output=True, text=True, env=dict(self.env, **env))
        return p.returncode, p.stdout + p.stderr

    def assertGate(self, name, code, contains=None, **env):
        got, out = self.gate(name, **env)
        self.assertEqual(got, code, out)
        if contains:
            self.assertIn(contains, out)
        return out

    def review_doc(self, **over):
        doc = {"task_id": "T1", "unit_id": "U1", "round": 1, "commit": self.head, "base": self.base,
               "patch_id": self.patch, "cr_dir": os.path.join(self.tmp.name, "cr-00001"), "verdict": "approve",
               "mode": "full", "prior_commit": None,
               "criteria": [{"id": "AC-1", "claim": "met", "evidence": "ran the test"},
                            {"id": "AC-2", "claim": "not_applicable", "evidence": "no UI in this unit"}],
               "findings": []}
        doc.update(over)
        return doc


class AcceptanceReconcile(Fixture):
    def setUp(self):
        super().setUp()
        self.unit_file("brief.json", {
            "task_id": "T1", "unit_id": "U1", "role": "implementer", "track": "fix", "goal": "g",
            "base_commit": self.base, "acceptance_criteria": ["AC-1: returns x", "AC-2: shows x"],
            "read_first": [], "files_in_scope": ["src/**"], "out_of_scope": [], "constraints": [],
            "output_skeleton": ""})
        self.set_rows([("AC-1", "met", "test 'returns x' in src/a.test.ts passes"),
                       ("AC-2", "not_applicable", "src/a.ts:12 has no UI path")])
        self.unit_file("review.json", self.review_doc())

    def set_rows(self, rows):
        self.unit_file("verdict.json", {
            "task_id": "T1", "unit_id": "U1", "status": "done", "commit": self.head, "summary": "s",
            "criteria": [{"id": i, "claim": c, "evidence": e} for i, c, e in rows], "deviations": [],
            "scope_widenings": [], "test_edits": [], "assumptions": [], "questions": [], "disputes": [],
            "followups": []})

    def test_clean(self):
        self.assertGate("acceptance-reconcile", 0, "2 criteria")

    def test_criterion_with_no_row(self):
        self.set_rows([("AC-1", "met", "test 'returns x' passes")])
        self.assertGate("acceptance-reconcile", 1, "AC-2: no row")

    def test_row_with_no_evidence(self):
        self.set_rows([("AC-1", "met", "  "), ("AC-2", "not_applicable", "src/a.ts:12")])
        self.assertGate("acceptance-reconcile", 1, "AC-1: no evidence")

    def test_row_with_only_a_file_name(self):
        for bare in ("src/a.ts", "a.test.ts", "`src/a.ts`", "'src/a.ts'"):
            self.set_rows([("AC-1", "met", bare), ("AC-2", "not_applicable", "src/a.ts:12")])
            self.assertGate("acceptance-reconcile", 1, "bare file path")

    def test_evidence_that_names_a_line_test_or_output_passes(self):
        for ev in ("src/a.ts:12", "src/a.ts#L12", "'returns x'", "curl /health printed 200"):
            self.set_rows([("AC-1", "met", ev), ("AC-2", "not_applicable", "src/a.ts:12")])
            self.assertGate("acceptance-reconcile", 0)

    def test_rows_not_equal_to_criteria(self):
        self.set_rows([("AC-1", "met", "src/a.ts:1"), ("AC-2", "met", "src/a.ts:2"), ("AC-3", "met", "src/a.ts:3")])
        self.assertGate("acceptance-reconcile", 1, "AC-3: verdict.json row matches no brief.json criterion")
        self.set_rows([("AC-1", "met", "src/a.ts:1"), ("AC-1", "met", "src/a.ts:2"), ("AC-2", "met", "src/a.ts:3")])
        self.assertGate("acceptance-reconcile", 1, "AC-1: 2 rows")

    def test_not_met_fails(self):
        self.set_rows([("AC-1", "not_met", "src/a.ts:1 still throws"), ("AC-2", "not_applicable", "src/a.ts:12")])
        self.assertGate("acceptance-reconcile", 1, "AC-1: claimed not_met")

    def test_not_met_leaves_review_only_when_a_blocking_finding_names_it(self):
        # ISS-19 U1: the review flagged an unmet criterion, and the gate kept the unit from the rework
        # that would meet it. Leaving review, a medium+ finding naming the row routes it; toward merge, no.
        self.set_rows([("AC-1", "not_met", "e2e specs not run"), ("AC-2", "not_applicable", "src/a.ts:12")])
        finding = {"id": "F-1", "severity": "high", "file": "src/a.ts", "line": 3,
                   "text": "AC-1 is not met: the specs were never run", "source": "acceptance"}
        self.unit_file("review.json", self.review_doc(verdict="changes_requested", findings=[finding]))
        self.assertGate("acceptance-reconcile", 0)
        self.unit_file("review.json", self.review_doc(verdict="changes_requested", findings=[dict(finding, severity="low")]))
        self.assertGate("acceptance-reconcile", 1, "AC-1: claimed not_met")
        self.unit_file("review.json", self.review_doc(verdict="changes_requested", findings=[finding]))
        for status in ("triage", "polish"):
            self.set_state(status=status)
            self.assertGate("acceptance-reconcile", 1, "every criterion must be met before merge")

    def assume(self, rulings, findings=(), **over):
        path = os.path.join(self.units, "verdict.json")
        with open(path) as fh:
            doc = json.load(fh)
        doc["assumptions"] = [{"id": "A-2", "text": "no other writer touches the row", "impact": "low"}]
        self.unit_file("verdict.json", doc)
        self.unit_file("review.json", self.review_doc(assumptions=rulings, findings=list(findings), **over))

    def test_an_assumption_the_review_did_not_rule_on_fails(self):
        # ISS-15 U2: the implementer recorded the delete race as a low assumption with false reasoning, the full
        # review read it and approved, and a person found the race on the PR.
        self.assume([])
        self.assertGate("acceptance-reconcile", 1, "A-2: 0 rulings")
        doc = self.review_doc()
        doc.pop("assumptions", None)
        self.unit_file("review.json", doc)
        self.assertGate("acceptance-reconcile", 1, "A-2: 0 rulings")

    def test_an_assumption_ruling_needs_evidence_or_a_finding(self):
        ruling = {"id": "A-2", "claim": "holds", "evidence": "src/a.ts:12 is the only writer"}
        finding = {"id": "F-1", "severity": "high", "file": "src/a.ts", "line": 3,
                   "text": "A-2 is false: sync writes the row too", "source": "reviewer"}
        self.assume([ruling])
        self.assertGate("acceptance-reconcile", 0, "1 assumption")
        for bare in ("", "src/a.ts"):
            self.assume([dict(ruling, evidence=bare)])
            self.assertGate("acceptance-reconcile", 1, "without evidence")
        false = dict(ruling, claim="false")
        self.assume([false])
        self.assertGate("acceptance-reconcile", 1, "A-2: ruled false")
        self.assume([false], [dict(finding, severity="low")])
        self.assertGate("acceptance-reconcile", 1, "A-2: ruled false")
        self.assume([false], [finding], verdict="changes_requested")
        self.assertGate("acceptance-reconcile", 0)
        unproven = dict(ruling, claim="unproven")
        self.assume([unproven])
        self.assertGate("acceptance-reconcile", 1, "A-2: ruled unproven")
        self.assume([unproven], [dict(finding, severity="low")])
        self.assertGate("acceptance-reconcile", 0)
        self.assume([unproven], mode="delta", prior_commit=self.base)
        self.assertGate("acceptance-reconcile", 0)

    def test_review_must_agree_or_name_a_finding(self):
        self.unit_file("review.json", self.review_doc(criteria=[
            {"id": "AC-1", "claim": "not_met", "evidence": "x"},
            {"id": "AC-2", "claim": "not_applicable", "evidence": "y"}]))
        self.assertGate("acceptance-reconcile", 1, "review.json claims not_met")
        self.unit_file("review.json", self.review_doc(
            criteria=[{"id": "AC-1", "claim": "not_met", "evidence": "x"},
                      {"id": "AC-2", "claim": "not_applicable", "evidence": "y"}],
            findings=[{"id": "F-1", "severity": "high", "file": "src/a.ts", "line": 3,
                       "text": "AC-1 is not met: x is never returned", "source": "acceptance"}]))
        self.assertGate("acceptance-reconcile", 0)
        self.unit_file("review.json", self.review_doc(criteria=[{"id": "AC-1", "claim": "met", "evidence": "x"}]))
        self.assertGate("acceptance-reconcile", 1, "AC-2: review.json has no row")

    def test_missing_verdict_fails(self):
        self.drop("verdict.json")
        self.assertGate("acceptance-reconcile", 1, "no verdict.json")

    def test_missing_brief_is_uncomputable(self):
        self.drop("brief.json")
        self.assertGate("acceptance-reconcile", 3, "uncomputable")


class ReviewCoverage(Fixture):
    def setUp(self):
        super().setUp()
        self.cr = os.path.join(self.tmp.name, "cr-00001")
        write(os.path.join(self.cr, "review_result.json"), {"verdict": "APPROVED"})
        write(os.path.join(self.cr, "scope.json"), {"review_root": self.wt, "review_root_sha": self.head})
        self.unit_file("review.json", self.review_doc())

    def test_clean(self):
        self.assertGate("review-coverage", 0, "review covers")

    def test_reviewed_commit_is_not_head(self):
        commit_file(self.wt, "c.txt", "later\n", "after review")
        out = self.assertGate("review-coverage", 1, "review the current commit")
        self.assertIn("patch_id", out)

    def rebase_onto_moved_main(self, edit_b=None):
        """main gains an unrelated commit; feature is replayed onto it (optionally changing what it adds)."""
        git(self.wt, "checkout", "-q", "main")
        new_base = commit_file(self.wt, "c.txt", "unrelated\n", "main moved")
        git(self.wt, "checkout", "-q", "feature")
        git(self.wt, "rebase", "-q", "main")
        if edit_b:
            commit_file(self.wt, "b.txt", edit_b, "changed during the rebase")
            git(self.wt, "reset", "-q", "--soft", "HEAD~2")
            git(self.wt, "commit", "-q", "-m", "squashed")
        head = git(self.wt, "rev-parse", "HEAD")
        self.set_state(base=new_base, head=head)
        return new_base, head

    def carried(self, new_base, head):
        doc = self.review_doc(commit=head, base=new_base,
                              patch_id=sh_patch_id(self.wt, f"git diff {new_base}...HEAD"))
        doc.update(carried_from=self.head, carried_base=self.base)
        self.unit_file("review.json", doc)

    def test_a_review_carries_over_a_rebase_that_left_the_change_identical(self):
        """ISS-3: a clean rebase cost a full re-review (~15 minutes, $13)."""
        new_base, head = self.rebase_onto_moved_main()
        self.assertGate("review-coverage", 1, "review the current commit")
        self.carried(new_base, head)
        self.assertGate("review-coverage", 0, "carries over the rebase")

    def test_a_rebase_that_changed_the_change_is_reviewed_again(self):
        new_base, head = self.rebase_onto_moved_main(edit_b="new\nmore\n")
        self.carried(new_base, head)
        self.assertGate("review-coverage", 1, "the rebase changed the change")

    def test_no_review_file(self):
        self.drop("review.json")
        self.assertGate("review-coverage", 1, "no review.json")

    def test_cr_dir_without_findings_file(self):
        os.remove(os.path.join(self.cr, "review_result.json"))
        self.assertGate("review-coverage", 1, "holds no findings file")

    def test_invalid_review_fails(self):
        self.unit_file("review.json", self.review_doc(verdict="lgtm"))
        self.assertGate("review-coverage", 1, "review.json invalid")

    def test_uncovered_partition(self):
        write(os.path.join(self.cr, "partitions.json"),
              {"partitions": [{"id": 1, "files": [{"file": "a.txt"}], "total_loc": 3},
                              {"id": 2, "files": [{"file": "b.txt"}], "total_loc": 1}]})
        write(os.path.join(self.cr, "agent_bha_p1.json"), {})
        self.assertGate("review-coverage", 1, "partition 2 has no bug hunter")
        write(os.path.join(self.cr, "agent_bha_p2.json"), {})
        self.assertGate("review-coverage", 0)

    def test_scope_must_prove_the_worktree(self):
        write(os.path.join(self.cr, "scope.json"), {"review_root": self.tmp.name, "review_root_sha": self.base})
        out = self.assertGate("review-coverage", 1, "is not the unit worktree")
        self.assertIn("review_root_sha", out)
        os.remove(os.path.join(self.cr, "scope.json"))
        self.assertGate("review-coverage", 1, "no scope.json")

    def test_relative_cr_dir_resolves_in_worktree(self):
        rel = os.path.join(".closedloop-ai", "code-review", "cr-00002")
        write(os.path.join(self.wt, rel, "review_result.json"), {})
        write(os.path.join(self.wt, rel, "scope.json"), {"review_root": self.wt, "review_root_sha": self.head})
        self.unit_file("review.json", self.review_doc(cr_dir=rel))
        self.assertGate("review-coverage", 0)

    def test_no_base_is_uncomputable(self):
        self.set_state(base=None)
        self.assertGate("review-coverage", 3, "no base")

    def polish(self, **over):
        """Archive the full review of head as review-r1.json, commit a polish on top, and write its delta review."""
        self.unit_file("review-r1.json", self.review_doc())
        polished = commit_file(self.wt, "b.txt", "new\npolished\n", "polish")
        doc = self.review_doc(round=2, commit=polished, mode="delta", prior_commit=self.head,
                              patch_id=sh_patch_id(self.wt, f"git diff {self.base}...HEAD"))
        doc.update(over)
        self.unit_file("review.json", doc)
        return polished

    def test_delta_resting_on_a_full_review_passes(self):
        self.polish()
        self.assertGate("review-coverage", 0, f"over full review of {self.head[:12]}")

    def test_delta_with_a_non_ancestor_prior_fails(self):
        side = git(self.wt, "commit-tree", f"{self.head}^{{tree}}", "-p", self.base, "-m", "side")
        self.polish(prior_commit=side)
        self.unit_file("review-r1.json", self.review_doc(commit=side))
        self.assertGate("review-coverage", 1, "is not an ancestor of HEAD")

    def test_delta_needs_an_archived_full_review_of_its_prior(self):
        self.polish()
        self.drop("review-r1.json")
        self.assertGate("review-coverage", 1, "no full review of prior_commit")
        self.unit_file("review-r1.json", self.review_doc(mode="delta", prior_commit=self.base))
        self.assertGate("review-coverage", 1, "a delta must rest on a full review")

    def test_delta_prior_review_must_itself_cover_the_prior_commit(self):
        self.polish()
        self.unit_file("review-r1.json", self.review_doc(patch_id="0" * 40))
        self.assertGate("review-coverage", 1, "review-r1.json patch_id")
        self.unit_file("review-r1.json", self.review_doc())
        os.remove(os.path.join(self.cr, "scope.json"))
        self.assertGate("review-coverage", 1, "no scope.json")

    def test_delta_must_bind_head(self):
        self.polish()
        commit_file(self.wt, "c.txt", "after the delta\n", "later")
        out = self.assertGate("review-coverage", 1, "review the current commit")
        self.assertIn("patch_id", out)

    def test_delta_without_prior_commit_fails(self):
        self.polish(prior_commit=None)
        self.assertGate("review-coverage", 1, "has no prior_commit")

    def recheck(self, **over):
        """Archive the full review of head as review-r1.json and write round 2, an acceptance re-check of the same
        commit (a rework that changed only evidence)."""
        self.unit_file("review-r1.json", self.review_doc(verdict="changes_requested"))
        doc = self.review_doc(round=2, mode="acceptance", prior_commit=self.head)
        doc.update(over)
        self.unit_file("review.json", doc)

    def test_acceptance_recheck_of_an_unchanged_commit_passes(self):
        # ISS-19 U1: the second full review ($5.46) re-reviewed a patch the rework had not changed.
        self.recheck()
        self.assertGate("review-coverage", 0, "unchanged since its full review")

    def test_acceptance_recheck_covers_no_new_code(self):
        self.recheck()
        commit_file(self.wt, "c.txt", "rework code\n", "rework")
        self.assertGate("review-coverage", 1, "review the current commit")
        head = git(self.wt, "rev-parse", "HEAD")
        self.recheck(commit=head, prior_commit=self.head,
                     patch_id=sh_patch_id(self.wt, f"git diff {self.base}...HEAD"))
        self.assertGate("review-coverage", 1, "covers only an unchanged commit")

    def test_acceptance_recheck_rests_on_an_archived_full_review(self):
        self.recheck()
        self.drop("review-r1.json")
        self.assertGate("review-coverage", 1, "no full review of prior_commit")
        self.unit_file("review-r1.json", self.review_doc(mode="acceptance", prior_commit=self.head))
        self.assertGate("review-coverage", 1, "an acceptance must rest on a full review")
        self.unit_file("review-r1.json", self.review_doc())
        self.recheck(cr_dir=os.path.join(self.tmp.name, "cr-other"))
        self.assertGate("review-coverage", 1, "is not review-r1.json's")

    def test_acceptance_recheck_after_a_recheck_still_rests_on_the_full_review(self):
        self.recheck()
        self.unit_file("review-r2.json", self.review_doc(round=2, mode="acceptance", prior_commit=self.head))
        self.unit_file("review.json", self.review_doc(round=3, mode="acceptance", prior_commit=self.head))
        self.assertGate("review-coverage", 0)


class TriageComplete(Fixture):
    def setUp(self):
        super().setUp()
        findings = [{"id": "F-1", "severity": "high", "file": "src/a.ts", "line": 3, "text": "t", "source": "r"},
                    {"id": "F-2", "severity": "medium", "file": "src/a.ts", "line": 9, "text": "t", "source": "r"},
                    {"id": "F-3", "severity": "low", "file": "src/b.ts", "line": None, "text": "t", "source": "r"}]
        self.unit_file("review.json", self.review_doc(findings=findings))
        self.items = [{"finding": "F-1", "disposition": "fix", "reason": "real", "evidence": "src/a.ts:3"},
                      {"finding": "F-2", "disposition": "decline", "reason": "already guarded",
                       "evidence": "src/a.ts:5 checks null first"},
                      {"finding": "F-3", "disposition": "duplicate", "reason": "same defect", "evidence": "F-1"}]
        self.set_triage()

    def set_triage(self, items=None, review_commit=None):
        self.unit_file("triage.json", {"task_id": "T1", "unit_id": "U1", "round": 1,
                                       "review_commit": review_commit or self.head,
                                       "items": self.items if items is None else items})

    def test_clean(self):
        self.assertGate("triage-complete", 0, "3 findings")

    def test_finding_with_no_disposition(self):
        self.set_triage(self.items[:2])
        self.assertGate("triage-complete", 1, "F-3 (low): no disposition")

    def test_decline_with_no_reason(self):
        self.items[1]["reason"] = ""
        self.set_triage()
        self.assertGate("triage-complete", 1, "F-2: decline with no reason")

    def test_duplicate_with_no_evidence(self):
        self.items[2]["evidence"] = " "
        self.set_triage()
        self.assertGate("triage-complete", 1, "F-3: duplicate with no evidence")

    def test_high_declined_needs_path_or_test(self):
        self.items[0] = {"finding": "F-1", "disposition": "decline", "reason": "not worth it",
                         "evidence": "low traffic"}
        self.set_triage()
        self.assertGate("triage-complete", 1, "high finding declined without evidence")
        for ev in ("src/a.ts:3 returns early", "test 'handles null' covers it", "a.test.ts covers it"):
            self.items[0]["evidence"] = ev
            self.set_triage()
            self.assertGate("triage-complete", 0)

    def test_triage_of_another_review(self):
        self.set_triage(review_commit=self.base)
        self.assertGate("triage-complete", 1, "triage the current review")

    def test_unknown_or_repeated_finding(self):
        self.set_triage(self.items + [{"finding": "F-9", "disposition": "fix", "reason": "r", "evidence": "e"}])
        self.assertGate("triage-complete", 1, "F-9: triaged but not a finding")
        self.set_triage(self.items + [dict(self.items[0], disposition="decline")])
        self.assertGate("triage-complete", 1, "F-1: 2 dispositions")

    def test_no_review_is_uncomputable(self):
        self.drop("review.json")
        self.assertGate("triage-complete", 3, "uncomputable")


class CiGreen(Fixture):
    def checks(self, *rows, code=0):
        return {"FAKE_GH_CHECKS": json.dumps([{"name": n, "state": s, "bucket": b} for n, s, b in rows]),
                "FAKE_GH_CHECKS_EXIT": str(code), "FAKE_GH_VIEW": json.dumps({"headRefOid": self.head})}

    def test_clean(self):
        env = self.checks(("ci", "SUCCESS", "pass"), ("docs", "SKIPPED", "skipping"))
        self.assertGate("ci-green", 0, "2 required check(s) green", **env)

    def test_failing_required_check(self):
        env = self.checks(("ci", "SUCCESS", "pass"), ("lint", "FAILURE", "fail"), code=1)
        self.assertGate("ci-green", 1, "lint: FAILURE (fail)", **env)

    def test_pending_required_check(self):
        env = self.checks(("ci", "IN_PROGRESS", "pending"), code=8)
        self.assertGate("ci-green", 1, "ci: IN_PROGRESS (pending)", **env)

    def test_cancelled_required_check(self):
        env = self.checks(("ci", "CANCELLED", "cancel"), code=1)
        self.assertGate("ci-green", 1, "ci: CANCELLED (cancel)", **env)

    def test_checks_for_another_commit(self):
        env = self.checks(("ci", "SUCCESS", "pass"))
        env["FAKE_GH_VIEW"] = json.dumps({"headRefOid": self.base})
        self.assertGate("ci-green", 1, "not for this commit", **env)

    def test_required_flag_error_falls_back_to_all_checks(self):
        env = self.checks(("ci", "SUCCESS", "pass"))
        env["FAKE_GH_REQUIRED_ERR"] = "1"
        self.assertGate("ci-green", 0, "all (no required-check list)", **env)
        env = self.checks(("ci", "FAILURE", "fail"), code=1)
        env["FAKE_GH_REQUIRED_ERR"] = "1"
        self.assertGate("ci-green", 1, "ci: FAILURE", **env)

    def test_no_checks_fails(self):
        self.assertGate("ci-green", 1, "reports no checks", **self.checks())

    def test_unreadable_gh_is_uncomputable(self):
        env = self.checks(("ci", "SUCCESS", "pass"))
        env["FAKE_GH_VIEW"] = "HTTP 502"
        self.assertGate("ci-green", 3, "uncomputable", **env)
        self.assertGate("ci-green", 3, "uncomputable", **dict(self.checks(), FAKE_GH_CHECKS="boom"))

    def test_no_pr_is_uncomputable(self):
        self.set_state(pr=None)
        self.assertGate("ci-green", 3, "has no pr", **self.checks(("ci", "SUCCESS", "pass")))


class MergeVerify(Fixture):
    def setUp(self):
        super().setUp()
        self.set_state(status="merged", reviewed_patch=self.patch)
        self.unit_file("review.json", self.review_doc())
        self.unit_file("review.json", self.review_doc())

    def merge(self, kind="squash", extra=None):
        if kind == "squash":
            git(self.merger, "merge", "-q", "--squash", "origin/feature")
            if extra:
                write(os.path.join(self.merger, extra[0]), extra[1])
                git(self.merger, "add", extra[0])
            git(self.merger, "commit", "-q", "-m", "feature (#7)")
        else:
            git(self.merger, "merge", "-q", "--no-ff", "-m", "Merge #7", "origin/feature")
        git(self.merger, "push", "-q", "origin", "main")
        return git(self.merger, "rev-parse", "HEAD")

    def view(self, oid, state="MERGED"):
        return {"FAKE_GH_VIEW": json.dumps({"state": state, "mergeCommit": {"oid": oid} if oid else None,
                                            "headRefOid": self.head})}

    def test_clean_squash(self):
        mc = self.merge("squash")
        self.assertGate("merge-verify", 0, "is the reviewed one", **self.view(mc))

    def test_clean_merge_commit(self):
        mc = self.merge("merge")
        self.assertGate("merge-verify", 0, "is the reviewed one", **self.view(mc))

    def test_merged_patch_differs_from_reviewed(self):
        mc = self.merge("squash", extra=("b.txt", "new\nsneaked in\n"))
        out = self.assertGate("merge-verify", 1, "is not the reviewed patch", **self.view(mc))
        self.assertIn("b.txt: merged diff differs from the reviewed diff", out)
        self.assertNotIn("a.txt:", out)

    def test_unreviewed_file_merged(self):
        mc = self.merge("squash", extra=("d.txt", "extra\n"))
        self.assertGate("merge-verify", 1, "d.txt: merged, never reviewed", **self.view(mc))

    def test_not_merged(self):
        self.assertGate("merge-verify", 1, "is OPEN, not MERGED", **self.view(None, state="OPEN"))

    def test_merge_commit_not_on_default_branch(self):
        git(self.merger, "checkout", "-q", "-b", "other")
        git(self.merger, "merge", "-q", "--squash", "origin/feature")
        git(self.merger, "commit", "-q", "-m", "elsewhere")
        git(self.merger, "push", "-q", "origin", "other")
        git(self.wt, "fetch", "-q", "origin", "other")
        mc = git(self.merger, "rev-parse", "HEAD")
        self.assertGate("merge-verify", 1, "is not on origin/main", **self.view(mc))

    def test_recorded_merge_commit_must_match(self):
        mc = self.merge("squash")
        self.set_state(status="merged", reviewed_patch=self.patch, merge_commit=self.base)
        self.assertGate("merge-verify", 1, "is not the PR's merge commit", **self.view(mc))

    def test_no_reviewed_patch_is_uncomputable(self):
        mc = self.merge("squash")
        self.set_state(status="merged")
        self.assertGate("merge-verify", 3, "no reviewed_patch", **self.view(mc))


class TransitionChanges(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.task = os.path.join(root, "task")
        self.gates = os.path.join(root, "gates")
        os.makedirs(self.gates)
        self.config = os.path.join(root, "gates.json")
        self.set_config()
        self.write_gate("g", "exit 0")
        os.environ["DELIVERY_GATES_DIR"] = self.gates
        os.environ["DELIVERY_GATES_CONFIG"] = self.config
        import importlib
        import transition
        self.t = importlib.reload(transition)
        self.run_t("init", self.task, "--task-id", "T1", "--track", "fix", "--repo-root", root)
        self.run_t("add-unit", self.task, "--id", "U1", "--title", "one")
        self.run_t("advance", self.task, "--to", "units")

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("DELIVERY_GATES_DIR", None)
        os.environ.pop("DELIVERY_GATES_CONFIG", None)

    def set_config(self, timeouts=None):
        cfg = {"stages": {"intake": [], "units": []},
               "steps": {s: ["g"] for s in ("build", "hygiene", "review", "triage")},
               "enabled": {"g": 4}}
        if timeouts is not None:
            cfg["timeouts"] = timeouts
        write(self.config, cfg)

    def write_gate(self, name, body):
        path = os.path.join(self.gates, name)
        write(path, f"#!/bin/sh\n{body}\n")
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)

    def run_t(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = self.t.main(list(argv))
        return code, buf.getvalue()

    def unit(self):
        with open(os.path.join(self.task, "state.json")) as fh:
            return json.load(fh)["units"][0]

    def walk(self, *steps):
        for s in steps:
            code, out = self.run_t("advance", self.task, "--unit", "U1", "--to", s)
            self.assertEqual(code, 0, f"{s}: {out}")

    def test_merge_commit_is_settable(self):
        code, out = self.run_t("set-unit", self.task, "--unit", "U1", "--field", "merge_commit",
                               "--value", "abc1234")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.unit()["merge_commit"], "abc1234")
        code, out = self.run_t("set-unit", self.task, "--unit", "U1", "--field", "merge_commit", "--value", "HEAD")
        self.assertEqual(code, 1, out)

    def test_leaving_review_records_reviewed_patch(self):
        write(os.path.join(self.task, "units", "U1", "review.json"), {"patch_id": "f00d" * 10})
        self.walk("build", "hygiene", "review", "triage")
        self.assertEqual(self.unit()["reviewed_patch"], "f00d" * 10)

    def test_leaving_review_without_review_json_is_refused(self):
        self.walk("build", "hygiene", "review")
        code, out = self.run_t("advance", self.task, "--unit", "U1", "--to", "triage")
        self.assertEqual(code, 1, out)
        self.assertIn("reviewed_patch: no ", out)
        u = self.unit()
        self.assertEqual(u["status"], "review")
        self.assertIsNone(u["reviewed_patch"])

    def test_failing_review_gate_records_no_patch(self):
        write(os.path.join(self.task, "units", "U1", "review.json"), {"patch_id": "f00d" * 10})
        self.walk("build", "hygiene", "review")
        self.write_gate("g", "exit 1")
        code, out = self.run_t("advance", self.task, "--unit", "U1", "--to", "triage")
        self.assertEqual(code, 1, out)
        self.assertIsNone(self.unit()["reviewed_patch"])

    def test_per_gate_timeout(self):
        self.walk("build")
        self.write_gate("g", "exec sleep 5")
        self.set_config(timeouts={"g": 1})
        code, out = self.run_t("advance", self.task, "--unit", "U1", "--to", "hygiene")
        self.assertEqual(code, 1, out)
        self.assertIn("g: uncomputable: timed out after 1s", out)
        self.set_config(timeouts={"g": "long"})
        code, out = self.run_t("advance", self.task, "--unit", "U1", "--to", "hygiene")
        self.assertEqual(code, 1, out)
        self.assertIn("not a positive number", out)
        self.write_gate("g", "exit 0")
        self.set_config(timeouts={"other": 1})
        self.walk("hygiene")

    def test_shipped_timeouts(self):
        with open(os.path.join(ROOT, "config", "gates.json")) as fh:
            cfg = json.load(fh)
        self.assertEqual(cfg["timeouts"], {"quality": 2400, "fail-proof": 1800})


if __name__ == "__main__":
    unittest.main()
