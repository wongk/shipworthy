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
import json, os, sys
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
if a[:1] == ["api"]:
    kind = "RUNS" if "/check-runs" in a[1] else "STATUS"
    key = "check_runs" if kind == "RUNS" else "statuses"
    rows = json.loads(os.environ.get(f"FAKE_GH_API_{kind}", "{}")).get(key, [])
    # like GitHub: 100 rows a page, and only the first one without --paginate
    pages = [{"total_count": len(rows), key: rows[i:i + 100]} for i in range(0, max(len(rows), 1), 100)]
    if "--paginate" not in a:
        pages = pages[:1]
    fail = bool(os.environ.get("FAKE_GH_API_LATE_ERR"))
    if fail:
        pages = pages[:1]
        print("HTTP 502", file=sys.stderr)
    print(json.dumps(pages) if "--slurp" in a else "".join(json.dumps(g) for g in pages))
    sys.exit(1 if fail else 0)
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


def sh_patch_hash(cwd, a, b):
    """The verbatim patch hash the way a human would compute it: sha256 of the full-index binary diff."""
    out = subprocess.run(f"git diff --no-color --no-ext-diff --no-renames --full-index --binary {a}...{b} | shasum -a 256",
                         shell=True, cwd=cwd, capture_output=True, text=True, env=GIT_ENV, check=True).stdout.split()
    return "sha256:" + out[0]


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
        cls.hash = sh_patch_hash(wt, cls.base, cls.head)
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

    def waive(self, gate, review_commit=None):
        """Record the human's waiver `gate` for U1, as transition.py waive does (a rebuttal waiver is bound to the
        review of HEAD unless review_commit names another)."""
        path = os.path.join(self.task, "state.json")
        with open(path) as fh:
            st = json.load(fh)
        w = {"gate": gate, "unit": "U1", "by": "human", "reason": "r", "at": "2026-12-18T00:00:00Z"}
        if gate.startswith("rebuttal:"):
            w["review_commit"] = review_commit or self.head
        st["waivers"].append(w)
        write(path, st)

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
               "patch_hash": self.hash, "cr_dir": os.path.join(self.tmp.name, "cr-00001"), "verdict": "approve",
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
        # ISS-11 U1: the review flagged an unmet criterion, and the gate kept the unit from the rework
        # that would meet it. Leaving review, a blocking finding naming the row routes it (Revision 5.1: an unmet
        # criterion is a blocking finding, which triage cannot decline); toward merge, no.
        self.set_rows([("AC-1", "not_met", "e2e specs not run"), ("AC-2", "not_applicable", "src/a.ts:12")])
        finding = {"id": "F-1", "severity": "blocking", "file": "src/a.ts", "line": 3,
                   "text": "AC-1 is not met: the specs were never run", "source": "acceptance"}
        self.unit_file("review.json", self.review_doc(verdict="changes_requested", findings=[finding]))
        self.assertGate("acceptance-reconcile", 0)
        for weaker in ("high", "low"):
            self.unit_file("review.json", self.review_doc(verdict="changes_requested",
                                                          findings=[dict(finding, severity=weaker)]))
            self.assertGate("acceptance-reconcile", 1, "AC-1: claimed not_met, and no blocking finding names it")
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
        # ISS-12 U2: the implementer recorded the delete race as a low assumption with false reasoning, the full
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
        self.assertGate("acceptance-reconcile", 1, "AC-1: the reviewer finds it not met, and no blocking finding")
        self.unit_file("review.json", self.review_doc(
            criteria=[{"id": "AC-1", "claim": "not_met", "evidence": "x"},
                      {"id": "AC-2", "claim": "not_applicable", "evidence": "y"}],
            findings=[{"id": "F-1", "severity": "blocking", "file": "src/a.ts", "line": 3,
                       "text": "AC-1 is not met: x is never returned", "source": "acceptance"}]))
        self.assertGate("acceptance-reconcile", 0)
        self.set_rows([("AC-1", "met", "src/a.ts:1"), ("AC-2", "met", "src/a.ts:12")])
        self.unit_file("review.json", self.review_doc(criteria=[{"id": "AC-1", "claim": "met", "evidence": "x"}]))
        self.assertGate("acceptance-reconcile", 1, "AC-2: review.json has no row")

    def test_missing_verdict_fails(self):
        self.drop("verdict.json")
        self.assertGate("acceptance-reconcile", 1, "no verdict.json")

    def verdict_rows(self, rows, commit=None):
        self.unit_file("verdict.json", {
            "task_id": "T1", "unit_id": "U1", "status": "done", "commit": commit or self.head, "summary": "s",
            "criteria": rows, "deviations": [], "scope_widenings": [], "test_edits": [], "assumptions": [],
            "questions": [], "disputes": [], "followups": []})

    def test_an_unmet_criterion_is_stopped_before_merge(self):
        # Revision 5.1 done-when: a seeded unmet criterion is stopped before merge. Leaving review it is a blocking
        # finding (so it goes to rework, and triage cannot decline it); at merge, nothing unmet passes.
        self.set_rows([("AC-1", "not_met", "e2e specs not run"), ("AC-2", "not_applicable", "src/a.ts:12")])
        finding = {"id": "F-1", "severity": "blocking", "file": "src/a.ts", "line": 3,
                   "text": "AC-1 is not met", "source": "acceptance"}
        self.unit_file("review.json", self.review_doc(verdict="changes_requested", findings=[finding]))
        self.assertGate("acceptance-reconcile", 0)
        self.set_state(status="merge")
        self.assertGate("acceptance-reconcile", 1, "AC-1: claimed not_met: every criterion must be met before merge")
        self.set_rows([("AC-1", "met", "test 'returns x' passes"), ("AC-2", "not_applicable", "src/a.ts:12")])
        self.unit_file("review.json", self.review_doc(criteria=[
            {"id": "AC-1", "claim": "not_met", "evidence": "x is never returned"},
            {"id": "AC-2", "claim": "not_applicable", "evidence": "no UI"}]))
        self.assertGate("acceptance-reconcile", 1, "AC-1: the reviewer finds it not met: every criterion must be met")

    def test_not_applicable_needs_a_reason(self):
        self.verdict_rows([{"id": "AC-1", "claim": "met", "evidence": "test 'returns x' passes"},
                           {"id": "AC-2", "claim": "not_applicable", "evidence": ""}])
        self.assertGate("acceptance-reconcile", 1, "AC-2: not_applicable with no recorded reason")
        self.verdict_rows([{"id": "AC-1", "claim": "met", "evidence": "test 'returns x' passes"},
                           {"id": "AC-2", "claim": "not_applicable", "evidence": "", "reason": "src/a.ts"}])
        self.assertGate("acceptance-reconcile", 1, "AC-2: not_applicable reason 'src/a.ts' is a bare file path")
        self.verdict_rows([{"id": "AC-1", "claim": "met", "evidence": "test 'returns x' passes"},
                           {"id": "AC-2", "claim": "not_applicable", "evidence": "",
                            "reason": "this unit adds no UI; U2 renders it"}])
        self.assertGate("acceptance-reconcile", 0)

    def test_the_reviewer_confirms_or_rejects_not_applicable(self):
        self.unit_file("review.json", self.review_doc(criteria=[{"id": "AC-1", "claim": "met", "evidence": "x"}]))
        self.assertGate("acceptance-reconcile", 1, "AC-2: not_applicable, and the reviewer has not confirmed or rejected")
        rejected = [{"id": "AC-1", "claim": "met", "evidence": "x"},
                    {"id": "AC-2", "claim": "not_met", "evidence": "the settings page shows x and does not"}]
        self.unit_file("review.json", self.review_doc(criteria=rejected))
        self.assertGate("acceptance-reconcile", 1, "AC-2: the reviewer rejects the not_applicable claim, and no "
                                                   "blocking finding names it")
        finding = {"id": "F-1", "severity": "blocking", "file": "src/a.ts", "line": 3,
                   "text": "AC-2 applies: the settings page shows x", "source": "acceptance"}
        self.unit_file("review.json", self.review_doc(criteria=rejected, findings=[finding],
                                                      verdict="changes_requested"))
        self.assertGate("acceptance-reconcile", 0)

    def test_any_other_reviewer_claim_rejects_not_applicable(self):
        # The reviewer says AC-2 applies and is met: the implementer's not_applicable is still rejected, so the
        # criterion is unmet and a finding that is not blocking does not let it through.
        rejected = [{"id": "AC-1", "claim": "met", "evidence": "x"},
                    {"id": "AC-2", "claim": "met", "evidence": "the settings page shows x"}]
        low = {"id": "F-1", "severity": "low", "file": "src/a.ts", "line": 3, "text": "AC-2 does apply",
               "source": "acceptance"}
        self.unit_file("review.json", self.review_doc(criteria=rejected, findings=[low]))
        self.assertGate("acceptance-reconcile", 1, "AC-2: the reviewer rejects the not_applicable claim (it claims "
                                                   "met), and no blocking finding names it")
        self.set_state(status="merge")
        self.assertGate("acceptance-reconcile", 1, "every criterion must be met before merge")

    def test_a_dropped_requirement_needs_the_humans_approval(self):
        criteria = [{"id": "AC-1", "claim": "met", "evidence": "x"},
                    {"id": "AC-2", "claim": "not_applicable", "evidence": "no UI", "drops_requirement": True}]
        self.unit_file("review.json", self.review_doc(criteria=criteria))
        self.assertGate("acceptance-reconcile", 1, "waive --gate drop-requirement:AC-2")
        self.waive("drop-requirement:AC-2")
        self.assertGate("acceptance-reconcile", 0)

    def test_evidence_binds_to_head(self):
        later = commit_file(self.wt, "c.txt", "hygiene test\n", "test engineer")
        self.set_state(head=later)
        self.unit_file("review.json", self.review_doc(commit=later))
        self.assertGate("acceptance-reconcile", 0)  # the ledger is older, and the review of HEAD confirms it
        self.unit_file("review.json", self.review_doc())
        self.assertGate("acceptance-reconcile", 1, "AC-1: evidence was produced at")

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
        self.assertIn("patch_hash", out)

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
                              patch_hash=sh_patch_hash(self.wt, new_base, head))
        doc.update(carried_from=self.head, carried_base=self.base)
        self.unit_file("review.json", doc)

    def test_a_review_carries_over_a_rebase_that_left_the_change_identical(self):
        """ISS-8: a clean rebase cost a full re-review (~15 minutes, $13)."""
        new_base, head = self.rebase_onto_moved_main()
        self.assertGate("review-coverage", 1, "review the current commit")
        self.carried(new_base, head)
        self.assertGate("review-coverage", 0, "carries over the rebase")

    def test_a_carry_holds_when_main_changed_a_file_the_unit_touches(self):
        # What a new base breaks is for the build gates, CI and the merge queue; it cost a full review each time.
        git(self.wt, "checkout", "-q", "main")
        new_base = commit_file(self.wt, "a.txt", "zero\none\ntwo\nthree\n", "main edits a.txt")
        git(self.wt, "checkout", "-q", "feature")
        git(self.wt, "rebase", "-q", "main")
        head = git(self.wt, "rev-parse", "HEAD")
        self.set_state(base=new_base, head=head)
        self.carried(new_base, head)
        self.assertGate("review-coverage", 0, "carries over the rebase")

    def test_a_carry_holds_when_main_already_has_part_of_the_change(self):
        # ISS-34 U1: main had taken some of its lines, so the change shrank, and it got a full review of nothing.
        git(self.wt, "checkout", "-q", "main")
        new_base = commit_file(self.wt, "b.txt", "new\n", "main takes b.txt too")
        git(self.wt, "checkout", "-q", "feature")
        git(self.wt, "rebase", "-q", "main")
        head = git(self.wt, "rev-parse", "HEAD")
        sys.path.insert(0, os.path.dirname(GATES))
        import patches
        self.assertFalse(patches.same_change(self.wt, self.base, self.head, new_base, head))
        self.set_state(base=new_base, head=head)
        self.carried(new_base, head)
        self.assertGate("review-coverage", 0, "carries over the rebase")

    def test_a_delta_over_a_rebase_rests_on_the_review_of_the_old_base(self):
        new_base, head = self.rebase_onto_moved_main(edit_b="new\nrepaired\n")
        self.unit_file("review-r1.json", self.review_doc())
        delta = dict(self.review_doc(round=2, commit=head, base=new_base, mode="delta", prior_commit=self.head,
                                     patch_hash=sh_patch_hash(self.wt, new_base, head)), prior_base=self.base)
        self.unit_file("review.json", delta)
        self.assertGate("review-coverage", 0, f"over full review of {self.head[:12]}")
        self.unit_file("review.json", {k: v for k, v in delta.items() if k != "prior_base"})
        self.assertGate("review-coverage", 1, "is not an ancestor of HEAD")
        self.unit_file("review.json", dict(delta, prior_base=new_base))
        self.assertGate("review-coverage", 1, "no rebase explains")
        # A base the prior was not reviewed on gives no patch, or another than the one its review recorded.
        self.unit_file("review.json", dict(delta, prior_base=self.head))
        self.assertGate("review-coverage", 3, "empty diff")

    def test_a_rebase_that_changed_the_change_is_reviewed_again(self):
        new_base, head = self.rebase_onto_moved_main(edit_b="new\nmore\n")
        self.carried(new_base, head)
        self.assertGate("review-coverage", 1, "the rebase changed the change")

    def test_a_rebase_that_only_reindented_the_change_is_reviewed_again(self):
        # Indentation is code in YAML and Python: a review of `new` does not cover `  new`.
        new_base, head = self.rebase_onto_moved_main(edit_b="  new\n")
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
                              patch_hash=sh_patch_hash(self.wt, self.base, polished))
        doc.update(over)
        self.unit_file("review.json", doc)
        return polished

    def test_delta_resting_on_a_full_review_passes(self):
        self.polish()
        self.assertGate("review-coverage", 0, f"over full review of {self.head[:12]}")

    def test_a_delta_after_a_carried_review_rests_on_the_carry(self):
        # ISS-6 U1: a polish after a clean rebase got a delta over the carried review, and the gate refused it.
        new_base, head = self.rebase_onto_moved_main()
        self.carried(new_base, head)
        os.rename(os.path.join(self.task, "units", "U1", "review.json"),
                  os.path.join(self.task, "units", "U1", f"review-r1-{head[:12]}.json"))
        polished = commit_file(self.wt, "b.txt", "new\npolished\n", "polish")
        self.set_state(base=new_base, head=polished)
        self.unit_file("review.json", self.review_doc(round=2, commit=polished, base=new_base, mode="delta",
                                                      prior_commit=head,
                                                      patch_hash=sh_patch_hash(self.wt, new_base, polished)))
        self.assertGate("review-coverage", 0, f"over full review of {head[:12]}")
        self.unit_file(f"review-r1-{head[:12]}.json", dict(self.review_doc(commit=head, base=new_base),
                                                          carried_from=self.base, carried_base=self.base))
        self.assertGate("review-coverage", 1, "but the change there is not the one reviewed")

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
        self.unit_file("review-r1.json", self.review_doc(patch_hash="sha256:" + "0" * 64))
        self.assertGate("review-coverage", 1, "review-r1.json patch_hash")
        self.unit_file("review-r1.json", self.review_doc())
        os.remove(os.path.join(self.cr, "scope.json"))
        self.assertGate("review-coverage", 1, "no scope.json")

    def test_delta_must_bind_head(self):
        self.polish()
        commit_file(self.wt, "c.txt", "after the delta\n", "later")
        out = self.assertGate("review-coverage", 1, "review the current commit")
        self.assertIn("patch_hash", out)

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
        # ISS-11 U1: the second full review ($5.46) re-reviewed a patch the rework had not changed.
        self.recheck()
        self.assertGate("review-coverage", 0, "unchanged since the review it returns from")

    def test_acceptance_recheck_covers_no_new_code(self):
        self.recheck()
        commit_file(self.wt, "c.txt", "rework code\n", "rework")
        self.assertGate("review-coverage", 1, "review the current commit")
        head = git(self.wt, "rev-parse", "HEAD")
        self.recheck(commit=head, prior_commit=self.head,
                     patch_hash=sh_patch_hash(self.wt, self.base, head))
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


    def recheck_over_delta(self, **over):
        """The polish/rework delta (round 2) archived, and round 3 an acceptance re-check of its commit."""
        reworked = self.polish()
        units = os.path.join(self.task, "units", "U1")
        os.rename(os.path.join(units, "review.json"), os.path.join(units, "review-r2.json"))
        doc = self.review_doc(round=3, commit=reworked, mode="acceptance", prior_commit=reworked,
                              patch_hash=sh_patch_hash(self.wt, self.base, reworked))
        doc.update(over)
        self.unit_file("review.json", doc)
        return reworked, doc

    def test_acceptance_recheck_of_a_delta_reviewed_commit_rests_on_both_reviews(self):
        # ISS-18 U2: a delta review's one finding was the operator's to decide; no code changed after it.
        reworked, doc = self.recheck_over_delta()
        self.assertGate("review-coverage", 0, "acceptance re-check covers")
        self.unit_file("review-r3.json", doc)
        self.unit_file("review.json", dict(doc, round=4))
        self.assertGate("review-coverage", 0)
        self.drop("review-r1.json")
        self.assertGate("review-coverage", 1, f"no full review of prior_commit {self.head[:12]}")

    def test_acceptance_recheck_over_a_delta_checks_that_delta(self):
        reworked, _ = self.recheck_over_delta()
        good = self.review_doc(round=2, commit=reworked, mode="delta", prior_commit=self.head,
                               patch_hash=sh_patch_hash(self.wt, self.base, reworked))
        self.unit_file("review-r2.json", dict(good, patch_hash="sha256:" + "0" * 64))
        self.assertGate("review-coverage", 1, "review-r2.json patch_hash")
        self.unit_file("review-r2.json", dict(good, prior_commit=reworked))
        self.assertGate("review-coverage", 1, "a delta must rest on a full review")
        self.unit_file("review-r2.json", good)
        self.recheck_doc = self.review_doc(round=3, commit=reworked, mode="acceptance", prior_commit=reworked,
                                           patch_hash=good["patch_hash"], cr_dir=os.path.join(self.tmp.name, "cr-x"))
        self.unit_file("review.json", self.recheck_doc)
        self.assertGate("review-coverage", 1, "is not review-r2.json's")

    def test_a_delta_still_never_rests_on_a_delta(self):
        reworked, _ = self.recheck_over_delta()
        head = commit_file(self.wt, "c.txt", "more\n", "more")
        self.unit_file("review.json", self.review_doc(round=4, commit=head, mode="delta", prior_commit=reworked,
                                                      patch_hash=sh_patch_hash(self.wt, self.base, head)))
        self.assertGate("review-coverage", 1, "a delta must rest on a full review")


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


class TriageContested(Fixture):
    """Revision 5.1: the implementer accepts or contests each finding (responses.json); triage rules only on the
    contested ones, and never declines a blocking one."""

    def setUp(self):
        super().setUp()
        findings = [{"id": "F-1", "severity": "blocking", "file": "src/a.ts", "line": 3, "text": "t", "source": "r"},
                    {"id": "F-2", "severity": "medium", "file": "src/a.ts", "line": 9, "text": "t", "source": "r"},
                    {"id": "F-3", "severity": "low", "file": "src/b.ts", "line": None, "text": "t", "source": "r"}]
        self.unit_file("review.json", self.review_doc(findings=findings, verdict="changes_requested"))
        self.respond({"F-1": "accept", "F-2": "contest", "F-3": "accept"})
        self.rule([{"finding": "F-2", "disposition": "decline", "reason": "already guarded",
                    "evidence": "src/a.ts:5 checks null first"}])

    def respond(self, answers, **over):
        items = [{"finding": f, "response": r, "reason": "" if r == "accept" else "it is guarded",
                  "evidence": "" if r == "accept" else "src/a.ts:5 checks null first"} for f, r in answers.items()]
        doc = {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": self.head, "items": items}
        doc.update(over)
        self.unit_file("responses.json", doc)

    def rule(self, items):
        self.unit_file("triage.json", {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": self.head,
                                       "items": items})

    def rebut(self, ruling):
        self.unit_file("rebuttals.json", {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": self.head,
                                          "items": [{"finding": "F-1", "ruling": ruling, "reason": "r"}]})

    def test_triage_rules_only_on_contested_findings(self):
        # Revision 5.1 done-when: triage runs only on contested findings.
        self.assertGate("triage-complete", 0, "2 accepted, 1 contested")
        self.rule([{"finding": "F-2", "disposition": "decline", "reason": "r", "evidence": "src/a.ts:5"},
                   {"finding": "F-1", "disposition": "fix", "reason": "r", "evidence": "e"}])
        self.assertGate("triage-complete", 1, "F-1: triage ruled on a finding the implementer did not contest")
        self.rule([])
        self.assertGate("triage-complete", 1, "F-2: contested, and 0 triage rulings")
        self.respond({"F-1": "accept", "F-2": "accept", "F-3": "accept"})
        self.assertGate("triage-complete", 0, "3 accepted, 0 contested")

    def test_every_finding_is_answered_once_and_a_contest_is_argued(self):
        self.respond({"F-1": "accept", "F-2": "contest"})
        self.assertGate("triage-complete", 1, "F-3 (low): 0 responses")
        self.respond({"F-1": "accept", "F-2": "contest", "F-3": "accept"})
        doc = json.load(open(os.path.join(self.units, "responses.json")))
        doc["items"][1]["evidence"] = " "
        self.unit_file("responses.json", doc)
        self.assertGate("triage-complete", 1, "F-2: contested without a reason and evidence")
        self.respond({"F-1": "accept", "F-2": "contest", "F-3": "accept"}, review_commit=self.base)
        self.assertGate("triage-complete", 1, "the implementer answers the current review")

    def test_a_blocking_finding_is_never_declined(self):
        self.respond({"F-1": "contest", "F-2": "accept", "F-3": "accept"})
        self.rule([{"finding": "F-1", "disposition": "decline", "reason": "not worth it", "evidence": "src/a.ts:3"}])
        self.assertGate("triage-complete", 1, "F-1: a blocking finding is never declined")

    def test_a_blocking_push_back_goes_to_the_reviewer_once_then_the_human(self):
        self.respond({"F-1": "contest", "F-2": "accept", "F-3": "accept"})
        self.rule([{"finding": "F-1", "disposition": "push_back", "reason": "the caller validates first",
                    "evidence": "src/api.ts:40 rejects null"}])
        self.assertGate("triage-complete", 1, "F-1: push-back on a blocking finding goes back to the reviewer once")
        self.rebut("withdrawn")
        self.assertGate("triage-complete", 0, "1 push back")
        self.rebut("upheld")
        self.assertGate("triage-complete", 1, "F-1: the reviewer upholds the blocking finding")
        self.waive("rebuttal:F-1")
        self.assertGate("triage-complete", 0)

    def test_push_back_needs_the_contract(self):
        self.drop("responses.json")
        self.rule([{"finding": f, "disposition": "push_back", "reason": "r", "evidence": "src/a.ts:3"}
                   for f in ("F-1", "F-2", "F-3")])
        self.assertGate("triage-complete", 1, "push_back is a ruling on a contest")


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

    def merged(self, runs=(), up_to_date=False):
        """The PR merged as mc: onto main that moved (the merger's extra commit), or onto the unit's own base."""
        if up_to_date:
            mc = git(self.wt, "commit-tree", f"{self.head}^{{tree}}", "-p", self.base, "-m", "squash (#7)")
        else:
            git(self.merger, "merge", "-q", "--squash", "origin/feature")
            git(self.merger, "commit", "-q", "-m", "feature (#7)")
            git(self.merger, "push", "-q", "origin", "main")
            git(self.wt, "fetch", "-q", "origin", "main")
            mc = git(self.merger, "rev-parse", "HEAD")
        env = self.checks(("ci", "SUCCESS", "pass"))
        env["FAKE_GH_VIEW"] = json.dumps({"headRefOid": self.head, "state": "MERGED", "mergeCommit": {"oid": mc}})
        env["FAKE_GH_API_RUNS"] = json.dumps({"check_runs": [
            {"name": n, "status": "completed", "conclusion": c} for n, c in runs]})
        return mc, env

    def test_ci_must_pass_on_the_merge_candidate(self):
        # Revision 5.1 Merge exit: CI green on the merge candidate. A merge queue tests the merge group commit, which
        # becomes the merge commit; its required checks must have passed there, not only on the PR head.
        mc, env = self.merged(runs=[("ci", "failure")])
        self.assertGate("ci-green", 1, f"ci on the merge candidate {mc[:12]}: completed/failure", **env)
        env["FAKE_GH_API_RUNS"] = json.dumps({"check_runs": [
            {"name": "ci", "status": "completed", "conclusion": c} for c in ("failure", "success")]})
        self.assertGate("ci-green", 0, f"on the merge candidate {mc[:12]}", **env)

    def test_required_checks_past_the_first_page_of_the_merge_commit_are_read(self):
        # ISS-45: 237 check runs on the merge commit, with the required ones past the first 100.
        noise = [(f"ejection-{i}", "skipped") for i in range(230)]
        mc, env = self.merged(runs=[*noise, ("ci", "success")])
        self.assertGate("ci-green", 0, f"on the merge candidate {mc[:12]}", **env)
        self.assertGate("ci-green", 3, "HTTP 502", **dict(env, FAKE_GH_API_LATE_ERR="1"))

    def test_a_failure_past_the_first_page_is_seen(self):
        noise = [(f"ejection-{i}", "skipped") for i in range(230)]
        mc, env = self.merged(runs=[*noise, ("ci", "failure")], up_to_date=True)
        self.assertGate("ci-green", 1, f"ci on the merge candidate {mc[:12]}: completed/failure", **env)

    def test_a_failed_status_past_the_first_page_is_seen(self):
        mc, env = self.merged(up_to_date=True)
        env["FAKE_GH_API_STATUS"] = json.dumps({"statuses": [
            *({"context": f"s{i}", "state": "success"} for i in range(120)), {"context": "ci", "state": "failure"}]})
        self.assertGate("ci-green", 1, f"ci on the merge candidate {mc[:12]}: failure", **env)

    def test_no_ci_on_what_merged_fails_unless_the_head_was_the_merge_result(self):
        _, env = self.merged()
        self.assertGate("ci-green", 1, "CI never ran on what merged", **env)
        _, env = self.merged(up_to_date=True)
        self.assertGate("ci-green", 0, **env)


class BlockingResolved(Fixture):
    """Revision 5.1 Rework exit: the reviewer confirms each accepted blocking finding resolved; and no blocking
    finding is open at merge."""

    F1 = {"id": "F-1", "severity": "blocking", "file": "a.txt", "line": 2, "text": "two is wrong", "source": "r"}

    def setUp(self):
        super().setUp()
        self.unit_file("review-r1.json", self.review_doc(findings=[self.F1], verdict="changes_requested"))
        self.unit_file("triage-r1.json", {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": self.head,
                                          "items": [{"finding": "F-1", "disposition": "fix", "reason": "real",
                                                     "evidence": "a.txt:2"}]})

    def round2(self, resolutions=None, findings=()):
        doc = self.review_doc(round=2, findings=list(findings))
        if resolutions is not None:
            doc["resolutions"] = resolutions
        self.unit_file("review.json", doc)

    def test_each_blocking_finding_sent_to_fix_is_confirmed_resolved(self):
        self.round2()
        self.assertGate("blocking-resolved", 1, "r1:F-1: blocking finding sent to fix in round 1, and 0 resolution")
        self.round2([{"finding": "r1:F-1", "resolved": True, "evidence": "a.txt:2 now reads TWO"}])
        self.assertGate("blocking-resolved", 0, "1 blocking finding(s) of the previous round confirmed resolved")
        self.round2([{"finding": "r1:F-1", "resolved": True, "evidence": "a.txt"}])
        self.assertGate("blocking-resolved", 1, "marked resolved without evidence")

    def test_an_unresolved_one_is_raised_again(self):
        self.round2([{"finding": "r1:F-1", "resolved": False, "evidence": "still lowercase"}])
        self.assertGate("blocking-resolved", 1, "r1:F-1: not resolved, and no blocking finding")
        again = dict(self.F1, id="F-1", text="r1:F-1 is still open: two is still wrong")
        self.round2([{"finding": "r1:F-1", "resolved": False, "evidence": "still lowercase"}], findings=[again])
        self.assertGate("blocking-resolved", 0)

    def test_an_acceptance_recheck_cannot_drop_a_fix_that_was_never_made(self):
        medium = dict(self.F1, id="F-2", severity="medium")
        self.unit_file("review-r1.json", self.review_doc(findings=[medium], verdict="changes_requested"))
        self.unit_file("triage-r1.json", {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": self.head,
                                          "items": [{"finding": "F-2", "disposition": "fix", "reason": "real",
                                                     "evidence": "a.txt:2"}]})
        doc = self.review_doc(round=2, mode="acceptance", prior_commit=self.head)
        self.unit_file("review.json", doc)
        self.assertGate("blocking-resolved", 1, "r1:F-2: sent to fix in round 1, and no code changed since")
        self.unit_file("review.json", dict(doc, findings=[medium]))
        self.assertGate("blocking-resolved", 0)
        self.unit_file("review.json", dict(doc, resolutions=[
            {"finding": "r1:F-2", "resolved": True, "evidence": "the operator accepted it, inbox/answered/U1-q.json"}]))
        self.assertGate("blocking-resolved", 0)
        self.round2()
        self.assertGate("blocking-resolved", 0)

    def test_an_accepted_finding_counts_as_sent_to_fix(self):
        self.unit_file("triage-r1.json", {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": self.head,
                                          "items": []})
        self.round2()
        self.assertGate("blocking-resolved", 0)
        self.unit_file("responses-r1.json", {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": self.head,
                                             "items": [{"finding": "F-1", "response": "accept", "reason": "",
                                                        "evidence": ""}]})
        self.assertGate("blocking-resolved", 1, "r1:F-1")

    def test_the_rounds_valid_answers_count_wherever_they_are_kept(self):
        # ISS-33 U1: a rejected respond run held responses-r1.json, the valid rerun was still responses.json.
        self.unit_file("triage-r1.json", {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": self.head,
                                          "items": []})
        good = {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": self.head, "items": [
            {"finding": "F-1", "response": "accept", "reason": "", "evidence": ""}]}
        bad = dict(good, items=[{"finding": "F-1", "response": "accept", "reason": ""}])
        self.unit_file("responses-r1.json", bad)
        self.round2()
        self.assertGate("blocking-resolved", 3, "responses-r1.json invalid")
        self.unit_file("responses.json", good)
        self.assertGate("blocking-resolved", 1, "r1:F-1: blocking finding sent to fix")
        self.drop("responses.json")
        self.unit_file(f"responses-r1-{self.head[:12]}.json", good)
        self.unit_file("responses.json", dict(good, round=2, review_commit="b" * 40, items=[]))
        self.assertGate("blocking-resolved", 1, "r1:F-1: blocking finding sent to fix")
        self.round2([{"finding": "r1:F-1", "resolved": True, "evidence": "a.txt:2 now reads TWO"}])
        self.assertGate("blocking-resolved", 0, "1 blocking finding(s)")

    def test_no_blocking_finding_is_open_at_merge(self):
        self.drop("review-r1.json")
        self.set_state(status="merge")
        self.unit_file("review.json", self.review_doc(findings=[self.F1]))
        self.assertGate("blocking-resolved", 1, "F-1: a blocking finding of the review of HEAD is still open")
        self.unit_file("triage.json", {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": self.head,
                                       "items": [{"finding": "F-1", "disposition": "push_back", "reason": "r",
                                                  "evidence": "a.txt:1"}]})
        self.assertGate("blocking-resolved", 1, "still open (push_back)")
        self.unit_file("rebuttals.json", {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": self.head,
                                          "items": [{"finding": "F-1", "ruling": "withdrawn", "reason": "r"}]})
        self.assertGate("blocking-resolved", 0)

    def test_the_humans_side_settles_only_the_review_it_was_asked_about(self):
        # Finding ids restart every round: siding with round 1's F-1 does not settle round 2's F-1.
        self.drop("review-r1.json")
        self.set_state(status="merge")
        self.unit_file("review.json", self.review_doc(findings=[self.F1]))
        self.unit_file("triage.json", {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": self.head,
                                       "items": [{"finding": "F-1", "disposition": "push_back", "reason": "r",
                                                  "evidence": "a.txt:1"}]})
        self.unit_file("rebuttals.json", {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": self.head,
                                          "items": [{"finding": "F-1", "ruling": "upheld", "reason": "r"}]})
        self.waive("rebuttal:F-1", review_commit=self.base)
        self.assertGate("blocking-resolved", 1, "F-1: a blocking finding of the review of HEAD is still open")
        self.waive("rebuttal:F-1")
        self.assertGate("blocking-resolved", 0)


class MergeVerify(Fixture):
    def setUp(self):
        super().setUp()
        self.set_state(status="merged", reviewed_patch=self.hash)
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

    def test_main_moved_under_the_merge_but_the_edit_is_the_reviewed_one(self):
        # A merge queue lands the PR on a main that moved: the context around the edit changed, so the verbatim
        # hash differs, but the merged diff makes exactly the reviewed edit.
        commit_file(self.merger, "a.txt", "one\ntwo\nthree\nfour\n", "main moved under the queue")
        mc = self.merge("squash")
        self.assertGate("merge-verify", 0, "main moved under the merge", **self.view(mc))

    def test_a_whitespace_change_merged_is_not_the_reviewed_patch(self):
        # The old patch-id comparison ignored whitespace; the verbatim hash does not.
        mc = self.merge("squash", extra=("b.txt", "new \n"))
        out = self.assertGate("merge-verify", 1, "is not the reviewed patch", **self.view(mc))
        self.assertIn("b.txt: merged diff differs from the reviewed diff", out)

    def test_a_legacy_patch_id_is_compared_only_with_a_patch_id(self):
        # A unit that left review before Revision 5.1 recorded a patch id: never compared with a hash.
        self.set_state(status="merged", reviewed_patch=self.patch)
        mc = self.merge("squash")
        self.assertGate("merge-verify", 0, f"patch {self.patch[:12]} is the reviewed one", **self.view(mc))
        self.set_state(status="merged", reviewed_patch="0" * 40)
        self.assertGate("merge-verify", 1, "is not the reviewed patch", **self.view(mc))

    def test_an_edit_main_made_first_is_not_a_difference(self):
        # ISS-10 U2: another PR landed one of the unit's edits first, so the squash lacked it.
        commit_file(self.merger, "a.txt", "one\nTWO\nthree\n", "main makes the same edit first")
        mc = self.merge("squash")
        self.assertGate("merge-verify", 0, "less what was already on main", **self.view(mc))
        self.set_state(status="merged", reviewed_patch=self.patch)  # a legacy patch id, as U2's was
        self.assertGate("merge-verify", 0, "less what was already on main", **self.view(mc))

    def test_a_reviewed_edit_the_merge_dropped_and_main_never_made_fails(self):
        mc = self.merge("squash", extra=("a.txt", "one\ntwo\nthree\n"))
        self.assertIn("a.txt: reviewed, not merged",
                      self.assertGate("merge-verify", 1, "is not the reviewed patch", **self.view(mc)))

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
        self.set_state(status="merged", reviewed_patch=self.hash, merge_commit=self.base)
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

    def test_leaving_review_records_the_verbatim_hash_over_a_legacy_id(self):
        h = "sha256:" + "ab" * 32
        write(os.path.join(self.task, "units", "U1", "review.json"), {"patch_hash": h, "patch_id": "f00d" * 10})
        self.walk("build", "hygiene", "review", "triage")
        self.assertEqual(self.unit()["reviewed_patch"], h)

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
        self.assertEqual(cfg["timeouts"], {"quality": 7200, "fail-proof": 1800})


if __name__ == "__main__":
    unittest.main()
