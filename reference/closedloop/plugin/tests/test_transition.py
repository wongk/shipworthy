"""Tests for transition.py and schemas.py. Run: python3 -m unittest discover -s tests"""
import io
import json
import os
os.environ["DELIVERY_CLOSEDLOOP_SYNC"] = "0"  # never move real ClosedLoop issues from a test
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from contextlib import redirect_stdout

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, SCRIPTS)
import schemas  # noqa: E402


def write_gate(gates_dir, name, code, out=""):
    path = os.path.join(gates_dir, name)
    with open(path, "w") as fh:
        fh.write(f"#!/bin/sh\necho '{out}'\nexit {code}\n")
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.task = os.path.join(root, "task")
        self.gates = os.path.join(root, "gates")
        os.makedirs(self.gates)
        self.config = os.path.join(root, "gates.json")
        self.set_config(enabled=["record-valid", "units-done"])
        os.environ["DELIVERY_GATES_DIR"] = self.gates
        os.environ["DELIVERY_GATES_CONFIG"] = self.config
        import importlib
        import transition
        self.t = importlib.reload(transition)

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("DELIVERY_GATES_DIR", None)
        os.environ.pop("DELIVERY_GATES_CONFIG", None)

    def set_config(self, enabled, steps=None, stages=None):
        cfg = {
            "stages": stages or {"intake": ["record-valid", "track-floor"], "units": ["units-done"],
                                 "close": []},
            "steps": steps or {},
            "enabled": {k: 1 for k in enabled},
        }
        with open(self.config, "w") as fh:
            json.dump(cfg, fh)

    def run_t(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = self.t.main(list(argv))
        return code, buf.getvalue()

    def state(self):
        with open(os.path.join(self.task, "state.json")) as fh:
            return json.load(fh)

    def init(self, track="fix"):
        code, out = self.run_t("init", self.task, "--task-id", "T1", "--track", track, "--repo-root", "/tmp")
        self.assertEqual(code, 0, out)


class StageTests(Base):
    def test_disabled_gate_is_announced_not_silent(self):
        self.init()
        code, out = self.run_t("advance", self.task, "--to", "units")
        self.assertEqual(code, 0, out)
        self.assertIn("NOT ENFORCED track-floor", out)
        self.assertEqual(self.state()["stage"], "units")

    def test_missing_enabled_gate_is_uncomputable_and_refuses(self):
        self.set_config(enabled=["record-valid", "track-floor"])
        self.init()
        code, out = self.run_t("advance", self.task, "--to", "units")
        self.assertEqual(code, 1)
        self.assertIn("track-floor: uncomputable", out)
        s = self.state()
        self.assertEqual(s["stage"], "intake")
        self.assertEqual(s["history"][-1]["gates"]["track-floor"], "uncomputable")

    def test_gate_exit_codes(self):
        self.set_config(enabled=["record-valid", "track-floor"])
        self.init()
        for code_, expect in ((1, "fail"), (3, "uncomputable"), (0, "pass")):
            write_gate(self.gates, "track-floor", code_, f"exit {code_}")
            code, out = self.run_t("advance", self.task, "--to", "units")
            self.assertIn(f"GATE track-floor {expect}", out)
        self.assertEqual(self.state()["stage"], "units")

    def test_stage_graph_is_per_track(self):
        self.init(track="change")
        code, out = self.run_t("advance", self.task, "--to", "units")
        self.assertEqual(code, 1)
        self.assertIn("not allowed for track change", out)

    def test_units_wait_for_the_outline_to_reach_a_digest(self):
        # ISS-19: the task advanced to units before the digest collected the outline, so it was never asked.
        import importlib.util
        spec = importlib.util.spec_from_file_location("question_digest", os.path.join(SCRIPTS, "question-digest.py"))
        qd = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(qd)
        self.init(track="change")
        plan = os.path.join(self.task, "plan.md")
        with open(plan, "w") as fh:
            fh.write("# Plan\n\n## Outline\n\n**Goal:** Ship it.\n")
        self.run_t("set-plan", self.task, "--path", plan)
        for stage in ("requirements", "plan"):
            self.assertEqual(self.run_t("advance", self.task, "--to", stage)[0], 0)
        code, out = self.run_t("advance", self.task, "--to", "units")
        self.assertEqual(code, 1, out)
        self.assertIn("the plan outline has not reached the operator", out)
        self.assertIn("question-digest.py", out)
        self.assertEqual(self.state()["stage"], "plan")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(qd.main(["--root", os.path.dirname(self.task), "--wake-id", "w1", "--all-tasks"]), 0)
        code, out = self.run_t("advance", self.task, "--to", "units")
        self.assertEqual((code, self.state()["stage"]), (0, "units"), out)

    def test_a_changed_plan_text_is_asked_again(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("question_digest", os.path.join(SCRIPTS, "question-digest.py"))
        qd = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(qd)
        self.init(track="change")
        plan = os.path.join(self.task, "plan.md")
        with open(plan, "w") as fh:
            fh.write("# Plan\n\n## Outline\n\n**Goal:** Ship it.\n")
        self.run_t("set-plan", self.task, "--path", plan)
        for stage in ("requirements", "plan"):
            self.run_t("advance", self.task, "--to", stage)
        with redirect_stdout(io.StringIO()):
            qd.main(["--root", os.path.dirname(self.task), "--wake-id", "w1", "--all-tasks"])
        with open(plan, "w") as fh:
            fh.write("# Plan\n\n## Outline\n\n**Goal:** Ship it differently.\n")
        code, out = self.run_t("advance", self.task, "--to", "units")
        self.assertEqual(code, 1, out)
        self.assertIn("has not reached the operator", out)

    def test_units_done_requires_terminal_units(self):
        self.init()
        self.run_t("add-unit", self.task, "--id", "U1", "--title", "one")
        self.run_t("advance", self.task, "--to", "units")
        code, out = self.run_t("advance", self.task, "--to", "close")
        self.assertEqual(code, 1)
        self.assertIn("open: ['U1']", out)
        self.run_t("advance", self.task, "--unit", "U1", "--to", "abandoned")
        code, out = self.run_t("advance", self.task, "--to", "close")
        self.assertEqual(code, 0, out)


FULL_COMMIT, POLISH_COMMIT = "a" * 40, "b" * 40


def review_doc(uid, commit=FULL_COMMIT, verdict="approve", findings=(), mode="full", prior_commit=None):
    return {"task_id": "T1", "unit_id": uid, "round": 1 if mode == "full" else 2, "commit": commit,
            "base": "c" * 40, "patch_id": "p1", "cr_dir": "cr", "verdict": verdict, "mode": mode,
            "prior_commit": prior_commit, "criteria": [],
            "findings": [{"id": f"F-{i}", "severity": s, "file": "a.ts", "line": None, "text": "t", "source": "r"}
                         for i, s in enumerate(findings, 1)]}


class UnitTests(Base):
    def setUp(self):
        super().setUp()
        steps = {s: ["g"] for s in ("build", "hygiene", "review", "triage", "rework", "polish", "merge",
                                    "merged")}
        self.set_config(enabled=["record-valid", "units-done", "g"], steps=steps)
        write_gate(self.gates, "g", 0, "ok")
        self.init()
        self.run_t("add-unit", self.task, "--id", "U1", "--title", "one")
        self.run_t("add-unit", self.task, "--id", "U2", "--title", "two", "--depends-on", "U1")
        self.run_t("advance", self.task, "--to", "units")
        self.reviewed("U1")

    def unit_file(self, uid, name, doc):
        os.makedirs(os.path.join(self.task, "units", uid), exist_ok=True)
        with open(os.path.join(self.task, "units", uid, name), "w") as fh:
            json.dump(doc, fh)

    def reviewed(self, uid, fixes=(), declines=(), **review):
        """review.json with one finding per severity in fixes + declines; triage.json fixing the first group."""
        doc = review_doc(uid, findings=tuple(fixes) + tuple(declines), **review)
        self.unit_file(uid, "review.json", doc)
        items = [{"finding": f["id"], "disposition": "fix" if i < len(fixes) else "decline", "reason": "r",
                  "evidence": "a.ts:1"} for i, f in enumerate(doc["findings"])]
        self.unit_file(uid, "triage.json", {"task_id": "T1", "unit_id": uid, "round": doc["round"],
                                            "review_commit": doc["commit"], "items": items})

    def walk(self, uid, *steps):
        for s in steps:
            code, out = self.run_t("advance", self.task, "--unit", uid, "--to", s)
            self.assertEqual(code, 0, f"{s}: {out}")

    def refused(self, uid, to, contains):
        code, out = self.run_t("advance", self.task, "--unit", uid, "--to", to)
        self.assertEqual(code, 1, out)
        self.assertIn(contains, out)
        return out

    def status(self):
        return self.state()["units"][0]["status"]

    def test_dependency_must_be_reconciled(self):
        code, out = self.run_t("advance", self.task, "--unit", "U2", "--to", "build")
        self.assertEqual(code, 1)
        self.assertIn("unreconciled ['U1']", out)

    def test_a_stacked_unit_starts_once_its_parents_pr_is_open(self):
        self.walk("U1", "build", "hygiene", "review", "triage")
        code, out = self.run_t("set-unit", self.task, "--unit", "U2", "--field", "stacked_on", "--value", "U1")
        self.assertEqual(code, 0, out)
        code, out = self.run_t("advance", self.task, "--unit", "U2", "--to", "build")
        self.assertEqual(code, 1)
        self.assertIn("stacked on U1, which may be at merge", out)
        self.walk("U1", "merge")
        self.walk("U2", "build")

    def test_full_loop_and_skipping_refused(self):
        code, out = self.run_t("advance", self.task, "--unit", "U1", "--to", "review")
        self.assertEqual(code, 1)
        self.walk("U1", "build", "hygiene", "review", "triage", "merge", "merged", "reconciled")
        self.walk("U2", "build")

    def test_failed_gate_keeps_status(self):
        self.walk("U1", "build")
        write_gate(self.gates, "g", 1, "tests failed")
        code, out = self.run_t("advance", self.task, "--unit", "U1", "--to", "hygiene")
        self.assertEqual(code, 1)
        self.assertIn("g: fail: tests failed", out)
        self.assertEqual(self.state()["units"][0]["status"], "build")

    def test_rework_limit(self):
        self.reviewed("U1", fixes=["medium"])
        self.walk("U1", "build", "hygiene", "review", "triage", "rework", "review", "triage", "rework",
                  "review", "triage")
        code, out = self.run_t("advance", self.task, "--unit", "U1", "--to", "rework")
        self.assertEqual(code, 1)
        self.assertIn("escalate", out)
        self.assertEqual(self.state()["units"][0]["rework_rounds"], 2)

    def test_the_human_grants_one_more_rework_round(self):
        self.reviewed("U1", fixes=["medium"])
        self.walk("U1", "build", "hygiene", "review", "triage")
        code, out = self.run_t("allow-rework", self.task, "--unit", "U1", "--by", "kris", "--reason", "r")
        self.assertIn("only a unit at triage that used its rounds", out)  # nothing to grant yet
        self.walk("U1", "rework", "review", "triage", "rework", "review", "triage")
        with mock.patch.dict(os.environ, {"DELIVERY_ROLE": "implementer"}):
            code, out = self.run_t("allow-rework", self.task, "--unit", "U1", "--by", "kris", "--reason", "r")
        self.assertIn("may not run it", out)
        code, out = self.run_t("allow-rework", self.task, "--unit", "U1", "--by", "kris", "--reason", "F-1 is real")
        self.assertIn("may take rework round 3", out)
        self.walk("U1", "rework", "review", "triage")
        self.assertEqual(self.state()["units"][0]["rework_rounds"], 3)
        self.refused("U1", "rework", "used its 3 rework rounds")

    def test_approve_with_low_fixes_polishes_then_merges_without_rework(self):
        self.reviewed("U1", fixes=["low", "low"], declines=["medium"])
        self.walk("U1", "build", "hygiene", "review", "triage")
        self.refused("U1", "rework", "polish, not rework")
        self.refused("U1", "merge", "polish, not rework")
        self.walk("U1", "polish")
        self.refused("U1", "review", "not allowed")
        self.refused("U1", "merge", "review the polish commit")
        self.unit_file("U1", "review.json", review_doc("U1", commit=POLISH_COMMIT, mode="delta",
                                                       prior_commit=FULL_COMMIT))
        self.walk("U1", "merge")
        u = self.state()["units"][0]
        self.assertEqual(u["rework_rounds"], 0)
        self.assertEqual(u["reviewed_patch"], "p1")
        self.assertEqual([h["to"] for h in self.state()["history"] if h["unit"] == "U1"][-3:],
                         ["triage", "polish", "merge"])

    def test_approve_with_a_medium_fix_reworks(self):
        self.reviewed("U1", fixes=["low", "medium"])
        self.walk("U1", "build", "hygiene", "review", "triage")
        self.refused("U1", "polish", "1 fix item(s) are medium")
        self.refused("U1", "merge", "1 fix item(s) are medium")
        self.walk("U1", "rework")
        self.assertEqual(self.state()["units"][0]["rework_rounds"], 1)

    def test_a_late_medium_fix_polishes_but_a_late_high_still_reworks(self):
        self.reviewed("U1", fixes=["medium", "low"])
        triage = json.load(open(os.path.join(self.task, "units", "U1", "triage.json")))
        triage["items"][0]["late"] = True
        self.unit_file("U1", "triage.json", triage)
        self.walk("U1", "build", "hygiene", "review", "triage")
        self.refused("U1", "rework", "polish, not rework")
        self.reviewed("U1", fixes=["high"])
        triage = json.load(open(os.path.join(self.task, "units", "U1", "triage.json")))
        triage["items"][0]["late"] = True
        self.unit_file("U1", "triage.json", triage)
        self.refused("U1", "polish", "1 fix item(s) are high")

    def test_changes_requested_with_a_low_fix_reworks(self):
        self.reviewed("U1", fixes=["low"], verdict="changes_requested")
        self.walk("U1", "build", "hygiene", "review", "triage")
        self.refused("U1", "polish", "requests changes")
        self.walk("U1", "rework")

    def test_approve_with_nothing_to_fix_merges_directly(self):
        self.reviewed("U1", declines=["low"])
        self.walk("U1", "build", "hygiene", "review", "triage")
        self.refused("U1", "polish", "triage marks nothing fix")
        self.refused("U1", "rework", "triage marks nothing fix")
        self.walk("U1", "merge")

    def test_low_findings_on_a_polish_commit_take_a_second_polish_then_rework(self):
        # ISS-14 U2: a low finding on the polish commit went to rework, which bar 3 forbids.
        self.reviewed("U1", fixes=["low"])
        self.walk("U1", "build", "hygiene", "review", "triage", "polish")
        self.unit_file("U1", "review.json", review_doc("U1", commit=POLISH_COMMIT, findings=("low",), mode="delta",
                                                       prior_commit=FULL_COMMIT))
        self.refused("U1", "merge", "triage them")
        self.walk("U1", "triage")
        self.reviewed("U1", fixes=["low"], commit=POLISH_COMMIT, mode="delta", prior_commit=FULL_COMMIT)
        self.walk("U1", "polish")
        self.refused("U1", "merge", "review the polish commit")
        second = "c" * 40
        self.unit_file("U1", "review.json", review_doc("U1", commit=second, findings=("low",), mode="delta",
                                                       prior_commit=FULL_COMMIT))
        self.walk("U1", "triage")
        self.reviewed("U1", fixes=["low"], commit=second, mode="delta", prior_commit=FULL_COMMIT)
        self.refused("U1", "polish", "the last of 2 polishes")
        self.walk("U1", "rework", "review", "triage", "polish")  # a new review cycle polishes again

    def test_a_medium_finding_on_a_polish_commit_polishes_again_and_a_high_one_reworks(self):
        # ISS-1 U5: a PR-thread fix left half done came back medium from the delta review.
        self.reviewed("U1", fixes=["low"])
        self.walk("U1", "build", "hygiene", "review", "triage", "polish")
        self.unit_file("U1", "review.json", review_doc("U1", commit=POLISH_COMMIT, findings=("medium",),
                                                       mode="delta", prior_commit=FULL_COMMIT))
        self.walk("U1", "triage")
        self.reviewed("U1", fixes=["high"], commit=POLISH_COMMIT, mode="delta", prior_commit=FULL_COMMIT)
        self.refused("U1", "polish", "1 fix item(s) are high")
        self.reviewed("U1", fixes=["medium"], commit=POLISH_COMMIT, mode="delta", prior_commit=FULL_COMMIT)
        self.refused("U1", "rework", "low or medium: polish")
        self.walk("U1", "polish")
        self.assertEqual(self.state()["units"][0]["rework_rounds"], 0)

    def rebase_fixture(self):
        """U1 at merge in a clone whose origin/main moved one commit past U1's base."""
        origin, wt = os.path.join(self.tmp.name, "o.git"), os.path.join(self.tmp.name, "wt")
        self.git = lambda *a, cwd=wt: subprocess.run(
            ["git", "-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True,
            text=True).stdout.strip()
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", origin], check=True)
        subprocess.run(["git", "clone", "-q", origin, wt], check=True, capture_output=True)
        self.git("checkout", "-q", "-B", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "m1")
        old = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "-b", "u")
        self.git("commit", "-q", "--allow-empty", "-m", "unit")
        reviewed = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "m2")
        self.git("push", "-q", "origin", "main")
        new = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "u")
        for field, value in (("worktree", wt), ("base", old), ("branch", "u")):
            self.run_t("set-unit", self.task, "--unit", "U1", "--field", field, "--value", value)
        self.reviewed("U1", commit=reviewed)
        return wt, old, new

    def rebased(self):
        return self.run_t("rebased", self.task, "--unit", "U1")

    def test_rebased_records_the_new_base_and_opens_polish(self):
        wt, old, new = self.rebase_fixture()
        self.assertIn("a unit is rebased at merge", self.rebased()[1])
        self.walk("U1", "build", "hygiene", "review", "triage", "merge")
        code, out = self.rebased()
        self.assertEqual(code, 1)
        self.assertIn("not rebased", out)
        self.git("rebase", "-q", "--onto", new, old)
        open(os.path.join(wt, "stray"), "w").close()
        self.assertIn("uncommitted changes", self.rebased()[1])
        os.remove(os.path.join(wt, "stray"))
        code, out = self.rebased()
        self.assertEqual(code, 0, out)
        u = self.state()["units"][0]
        self.assertEqual((u["status"], u["base"], u["head"]), ("polish", new, self.git("rev-parse", "HEAD")))
        h = self.state()["history"][-1]
        self.assertEqual((h["from"], h["to"]), ("merge", "polish"))
        self.refused("U1", "merge", "review the polish commit")

    def test_rebased_refuses_a_merge_of_main(self):
        _, _, new = self.rebase_fixture()
        self.walk("U1", "build", "hygiene", "review", "triage", "merge")
        self.git("merge", "-q", "--no-ff", "-m", "merge main", new)
        self.assertIn("holds a merge commit", self.rebased()[1])
        self.assertEqual(self.status(), "merge")

    def test_polish_does_not_count_against_the_rework_limit(self):
        self.reviewed("U1", fixes=["high"])
        self.walk("U1", "build", "hygiene", "review", "triage", "rework", "review", "triage", "rework",
                  "review")
        self.reviewed("U1", fixes=["low"])
        self.walk("U1", "triage", "polish")
        self.unit_file("U1", "review.json", review_doc("U1", commit=POLISH_COMMIT, mode="delta",
                                                       prior_commit=FULL_COMMIT))
        self.walk("U1", "merge")
        self.assertEqual(self.state()["units"][0]["rework_rounds"], 2)

    def test_merged_refused_while_the_review_of_head_requests_changes(self):
        self.walk("U1", "build", "hygiene", "review", "triage", "merge")
        # A delta review of the fixes pushed after the PR opened finds a regression.
        self.unit_file("U1", "review.json", review_doc("U1", commit=POLISH_COMMIT, verdict="changes_requested",
                                                       findings=("high",), mode="delta", prior_commit=FULL_COMMIT))
        out = self.refused("U1", "merged", "the review of HEAD (bbbbbbbbbbbb, units/U1/review.json) requests changes")
        self.assertIn("add a follow-up unit (`transition.py add-unit`)", out)
        self.assertIn("transition.py waive --gate review-verdict --unit U1`, human only", out)
        self.assertEqual(self.status(), "merge")

    def test_merged_after_a_follow_up_unit_and_a_human_waiver(self):
        self.walk("U1", "build", "hygiene", "review", "triage", "merge")
        self.unit_file("U1", "review.json", review_doc("U1", commit=POLISH_COMMIT, verdict="changes_requested",
                                                       findings=("high",), mode="delta", prior_commit=FULL_COMMIT))
        self.refused("U1", "merged", "requests changes")
        code, out = self.run_t("add-unit", self.task, "--id", "U3", "--title", "follow-up: F-1")
        self.assertEqual(code, 0, out)
        s = self.state()  # waive needs a terminal; record what it would write
        s["waivers"].append({"gate": "review-verdict", "unit": "U1", "by": "human", "reason": "U3 fixes F-1",
                             "at": "2026-12-10T00:00:00Z"})
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(s, fh)
        self.walk("U1", "merged")
        self.assertEqual(self.state()["units"][0]["gates"]["review-verdict"]["result"], "waived")

    def test_fixes_after_the_pr_opened_go_through_polish_before_merging(self):
        wt = os.path.join(self.tmp.name, "wt")
        os.makedirs(wt)
        git = lambda *a: subprocess.run(["git", "-C", wt, "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                        check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q")
        git("commit", "-q", "--allow-empty", "-m", "reviewed")
        reviewed = git("rev-parse", "HEAD")
        code, out = self.run_t("set-unit", self.task, "--unit", "U1", "--field", "worktree", "--value", wt)
        self.assertEqual(code, 0, out)
        self.reviewed("U1", commit=reviewed)
        self.walk("U1", "build", "hygiene", "review", "triage", "merge")
        self.refused("U1", "polish", "the review covers HEAD")
        git("commit", "-q", "--allow-empty", "-m", "fix a PR thread")
        fixed = git("rev-parse", "HEAD")
        self.refused("U1", "merged", "go through polish")
        self.walk("U1", "polish")
        self.refused("U1", "merge", "review the polish commit")
        self.unit_file("U1", "review.json", review_doc("U1", commit=fixed, mode="delta", prior_commit=reviewed))
        self.walk("U1", "merge", "merged")
        self.assertEqual(self.state()["units"][0]["rework_rounds"], 0)

    def test_a_quality_pass_at_the_same_commit_is_reused(self):
        """ISS-1 U3: a retried move re-ran the 8-minute quality gate at a commit it had already passed."""
        wt = os.path.join(self.tmp.name, "wt")
        os.makedirs(wt)
        subprocess.run(["git", "-C", wt, "init", "-q"], check=True)
        subprocess.run(["git", "-C", wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty",
                        "-m", "x"], check=True)
        self.run_t("set-unit", self.task, "--unit", "U1", "--field", "worktree", "--value", wt)
        counter = os.path.join(self.tmp.name, "quality-runs")
        with open(os.path.join(self.gates, "quality"), "w") as fh:
            fh.write(f"#!/bin/sh\necho run >> {counter}\necho 'quality ok'\nexit 0\n")
        os.chmod(os.path.join(self.gates, "quality"), 0o755)
        write_gate(self.gates, "other", 1, "no")
        self.set_config(enabled=["record-valid", "units-done", "g", "quality", "other"],
                        steps={"build": ["quality", "other"]})
        self.walk("U1", "build")
        self.refused("U1", "hygiene", "other")
        write_gate(self.gates, "other", 0, "ok")
        code, out = self.run_t("advance", self.task, "--unit", "U1", "--to", "hygiene")
        self.assertEqual(code, 0, out)
        self.assertIn("reused: passed at this commit", out)
        with open(counter) as fh:
            self.assertEqual(len(fh.read().split()), 1)

    def test_a_push_refused_at_the_reviewed_head_opens_polish(self):
        """ISS-1 U3: the repo's pre-push hook refused the reviewed HEAD, and no route led to a fix."""
        wt = os.path.join(self.tmp.name, "wt")
        os.makedirs(wt)
        git = lambda *a: subprocess.run(["git", "-C", wt, "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                        check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q")
        git("commit", "-q", "--allow-empty", "-m", "reviewed")
        reviewed = git("rev-parse", "HEAD")
        code, out = self.run_t("set-unit", self.task, "--unit", "U1", "--field", "worktree", "--value", wt)
        self.assertEqual(code, 0, out)
        self.reviewed("U1", commit=reviewed)
        self.walk("U1", "build", "hygiene", "review", "triage", "merge")
        self.unit_file("U1", "push-refusal.json", {"commit": "0" * 40, "output": "check:source-gates failed"})
        self.refused("U1", "polish", "the review covers HEAD")
        self.unit_file("U1", "push-refusal.json", {"commit": reviewed, "output": "check:source-gates failed"})
        self.walk("U1", "polish")
        self.refused("U1", "merge", "review the polish commit")

    def test_a_pr_thread_triaged_fix_opens_polish_before_the_fix_commit(self):
        # ISS-14 U2: the implementer commits only in polish, so waiting for HEAD to move deadlocked.
        wt = os.path.join(self.tmp.name, "wt")
        os.makedirs(wt)
        git = lambda *a: subprocess.run(["git", "-C", wt, "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                        check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q")
        git("commit", "-q", "--allow-empty", "-m", "reviewed")
        reviewed = git("rev-parse", "HEAD")
        code, out = self.run_t("set-unit", self.task, "--unit", "U1", "--field", "worktree", "--value", wt)
        self.assertEqual(code, 0, out)
        self.reviewed("U1", commit=reviewed)
        self.walk("U1", "build", "hygiene", "review", "triage", "merge")
        self.refused("U1", "polish", "the review covers HEAD")
        self.unit_file("U1", "triage.json", {"task_id": "T1", "unit_id": "U1", "round": 2,
                                             "review_commit": reviewed,
                                             "items": [{"finding": "pr-thread-1", "disposition": "fix",
                                                        "reason": "r", "evidence": "a.ts:1"}]})
        self.walk("U1", "polish")
        self.refused("U1", "merge", "review the polish commit")

    def test_merged_with_an_approving_review_needs_no_waiver(self):
        self.walk("U1", "build", "hygiene", "review", "triage", "merge")
        self.unit_file("U1", "review.json", review_doc("U1", commit=POLISH_COMMIT, mode="delta",
                                                       prior_commit=FULL_COMMIT))
        self.walk("U1", "merged")
        self.assertNotIn("review-verdict", self.state()["units"][0]["gates"])

    def test_unreadable_triage_is_refused_not_routed(self):
        self.walk("U1", "build", "hygiene", "review", "triage")
        os.remove(os.path.join(self.task, "units", "U1", "triage.json"))
        self.refused("U1", "merge", "cannot tell where the unit goes")
        self.assertEqual(self.status(), "triage")

    def test_parked_resumes_only_where_it_left(self):
        self.walk("U1", "build", "parked")
        code, out = self.run_t("advance", self.task, "--unit", "U1", "--to", "review")
        self.assertEqual(code, 1)
        self.walk("U1", "build")
        self.assertIsNone(self.state()["units"][0]["parked_from"])

    def test_gate_bound_to_worktree_head(self):
        wt = os.path.join(self.tmp.name, "wt")
        subprocess.run(["git", "init", "-q", wt], check=True)
        subprocess.run(["git", "-C", wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                        "--allow-empty", "-m", "x"], check=True)
        head = subprocess.run(["git", "-C", wt, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.run_t("set-unit", self.task, "--unit", "U1", "--field", "worktree", "--value", wt)
        self.walk("U1", "build", "hygiene")
        u = self.state()["units"][0]
        self.assertEqual(u["gates"]["g"]["commit"], head)
        self.assertEqual(u["head"], head)

    def hygiene_commit(self, uid="U1"):
        """A worktree for the unit, its build gate recorded at one commit, then a commit at hygiene."""
        wt = os.path.join(self.tmp.name, "wt")
        git = ["git", "-C", wt, "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run(["git", "init", "-q", wt], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "build"], check=True)
        self.set_config({"b": 1, "h": 1}, steps={"build": ["b"], "hygiene": ["h"], "review": [], "triage": []})
        write_gate(self.gates, "b", 0, "b ok")
        write_gate(self.gates, "h", 0, "h ok")
        self.run_t("set-unit", self.task, "--unit", uid, "--field", "worktree", "--value", wt)
        self.walk(uid, "build", "hygiene")
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "hygiene"], check=True)
        return subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()

    def test_a_commit_at_hygiene_reruns_the_build_gates(self):
        # ISS-15 U1: the test engineer's commit left quality recorded at the commit before it, and the gap only
        # showed when the release engineer's preflight refused the push.
        head = self.hygiene_commit()
        write_gate(self.gates, "b", 1, "the new commit broke it")
        self.refused("U1", "review", "the new commit broke it")
        write_gate(self.gates, "b", 0, "b ok")
        self.walk("U1", "review")
        self.assertEqual({g: r["commit"] for g, r in self.state()["units"][0]["gates"].items()}, {"b": head, "h": head})

    def test_recheck_reruns_only_stale_gates_and_moves_nothing(self):
        head = self.hygiene_commit()
        self.assertIn("recheck is for a unit at merge", self.run_t("recheck", self.task, "--unit", "U1")[1])
        state = self.state()
        state["units"][0]["status"] = "merge"
        state["units"][0]["gates"]["h"] = {"result": "pass", "commit": head, "at": "2026-12-14T00:00:00Z", "detail": ""}
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(state, fh)
        self.unit_file("U1", "review.json", review_doc("U1", commit="f" * 40))
        self.assertIn("not the reviewed commit", self.run_t("recheck", self.task, "--unit", "U1")[1])
        self.unit_file("U1", "review.json", review_doc("U1", commit=head))
        code, out = self.run_t("recheck", self.task, "--unit", "U1")
        self.assertEqual((code, "1 gate(s) rerun" in out), (0, True), out)
        self.assertEqual(self.state()["units"][0]["gates"]["b"]["commit"], head)
        self.assertEqual(self.state()["units"][0]["status"], "merge")

    def test_hand_edited_state_is_refused(self):
        path = os.path.join(self.task, "state.json")
        s = self.state()
        s["units"][0]["status"] = "done"
        with open(path, "w") as fh:
            json.dump(s, fh)
        code, out = self.run_t("advance", self.task, "--unit", "U1", "--to", "build")
        self.assertEqual(code, 1)
        self.assertIn("not written by this script", out)

    def test_waive_needs_a_terminal(self):
        code, out = self.run_t("waive", self.task, "--gate", "g", "--unit", "U1", "--reason", "r")
        self.assertEqual(code, 1)
        self.assertIn("human-only", out)

    def test_set_unit_field_whitelist(self):
        code, out = self.run_t("set-unit", self.task, "--unit", "U1", "--field", "status", "--value", "merged")
        self.assertEqual(code, 1)


def load_unit_run():
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("unit_run", os.path.join(SCRIPTS, "unit-run.py"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("unit_run", loader))
    loader.exec_module(mod)
    return mod


FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as fh:
    fh.write(json.dumps({"tool": "gh", "argv": a, "cwd": os.getcwd()}) + "\n")
if a[:2] == ["api", "graphql"]:
    print(os.environ["FAKE_GH_GRAPHQL"])
    sys.exit(int(os.environ.get("FAKE_GH_EXIT", "0")))
if a[:2] == ["pr", "view"]:
    print(json.dumps({"url": "https://github.com/acme/app/pull/42"}))
    sys.exit(0)
sys.exit(4)
'''

# Fake pnpm: `prisma migrate status` reports pending until `prisma migrate deploy` has run.
FAKE_PNPM = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
log = os.environ["FAKE_LOG"]
with open(log, "a") as fh:
    fh.write(json.dumps({"tool": "pnpm", "argv": a, "cwd": os.getcwd()}) + "\n")
deployed = os.path.join(os.path.dirname(log), "deployed")
if a == ["exec", "prisma", "migrate", "status"]:
    if os.environ.get("FAKE_PENDING") and not os.path.exists(deployed):
        print("5 migrations found in prisma/migrations")
        print("Following migrations have not yet been applied:")
        print("20261201000000_a")
        print("20261209000000_b")
        print("")
        print("To apply migrations in production run prisma migrate deploy.")
        sys.exit(1)
    if os.environ.get("FAKE_STATUS_ERROR"):
        print("Error: P1001: Can't reach database server")
        sys.exit(1)
    print("Database schema is up to date!")
    sys.exit(0)
if a == ["exec", "prisma", "migrate", "deploy"]:
    open(deployed, "w").close()
    print("All migrations have been successfully applied.")
    sys.exit(0)
sys.exit(4)
'''

FAKE_LAUNCHER = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as fh:
    fh.write(json.dumps({"tool": "launcher", "argv": sys.argv[1:]}) + "\n")
print(json.dumps({"num_turns": 1, "total_cost_usd": 0, "duration_ms": 0, "result": "ok"}))
'''

GRAPHQL = {"data": {"repository": {"pullRequest": {
    "url": "https://github.com/acme/app/pull/42", "headRefOid": POLISH_COMMIT,
    "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": [
        {"id": "PRRT_1", "path": "src/search.ts", "line": 12, "isResolved": True, "comments": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [{"author": {"login": "alice"}, "body": "404 status:TODO pins the issue", "databaseId": 11},
                      {"author": {"login": "kw"}, "body": "Fixed in 1f2e3d4c", "databaseId": 12}]}},
        {"id": "PRRT_2", "path": "src/search.test.ts", "line": None, "isResolved": False, "comments": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [{"author": None, "body": "not an integration test", "databaseId": 13}]}}]},
    "reviews": {"pageInfo": {"hasNextPage": False}, "nodes": [
        {"author": {"login": "alice"}, "state": "CHANGES_REQUESTED", "body": "Two issues.", "databaseId": 21},
        {"author": {"login": "bob"}, "state": "COMMENTED", "body": "", "databaseId": 22}]}}}}}


def executable(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
    return path


class UnitRunTests(unittest.TestCase):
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
        self.saved_env = dict(os.environ)
        os.environ.update(PATH=bin_dir + os.pathsep + os.environ["PATH"], FAKE_LOG=self.log,
                          DELIVERY_GH=executable(os.path.join(bin_dir, "gh"), FAKE_GH),
                          FAKE_GH_GRAPHQL=json.dumps(GRAPHQL))

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved_env)
        self.tmp.cleanup()

    def calls(self, tool):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as fh:
            return [c for c in map(json.loads, fh) if c["tool"] == tool]

    def put(self, name, doc):
        with open(os.path.join(self.dir, name), "w") as fh:
            json.dump(doc, fh)

    def get(self, name):
        path = os.path.join(self.dir, name)
        if not os.path.exists(path):
            return None
        with open(path) as fh:
            return json.load(fh)

    def test_preserve_keeps_every_triage_round_for_the_shepherd(self):
        # ISS-14 U2: round 2's PR-thread fix was overwritten by the next round 2 (a delta after a delta).
        first = {"task_id": "T1", "unit_id": "U1", "round": 2, "review_commit": FULL_COMMIT,
                 "items": [{"finding": "pr-thread-1", "disposition": "fix", "reason": "r", "evidence": "e"}]}
        self.put("triage.json", first)
        self.ur.preserve(self.task, "U1", "triage")
        self.assertEqual(self.get("triage-r2.json"), first)
        second = dict(first, review_commit=POLISH_COMMIT, items=[])
        self.put("triage.json", second)
        self.ur.preserve(self.task, "U1", "triage")
        self.assertEqual(self.get("triage-r2.json"), first)
        self.assertEqual(self.get(f"triage-r2-{POLISH_COMMIT[:12]}.json"), second)
        self.ur.preserve(self.task, "U1", "triage")  # unchanged: nothing new
        import importlib.util
        spec = importlib.util.spec_from_file_location("release", os.path.join(os.path.dirname(self.ur.__file__), "release.py"))
        rel = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rel)
        self.assertIn("pr-thread-1", rel.triage_items(self.dir))

    def test_a_small_rework_is_reviewed_as_a_delta(self):
        """ISS-1 U3: a 30-line rework got a second full review of all 20 files ($13, 15 minutes)."""
        wt = os.path.join(self.tmp.name, "repo")
        os.makedirs(wt)
        git = lambda *a: subprocess.run(["git", "-C", wt, "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                        check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q")
        with open(os.path.join(wt, "a.ts"), "w") as fh:
            fh.write("x\n" * 10)
        git("add", "-A")
        git("commit", "-q", "-m", "reviewed")
        reviewed = git("rev-parse", "HEAD")
        u, full = {"worktree": wt}, {"mode": "full", "commit": reviewed}
        self.assertFalse(self.ur.small_rework(u, full))  # no new commit: evidence-only
        with open(os.path.join(wt, "a.ts"), "a") as fh:
            fh.write("y\n" * 30)
        git("commit", "-qam", "rework")
        self.assertTrue(self.ur.small_rework(u, full))
        self.assertFalse(self.ur.small_rework(u, dict(full, mode="delta")))
        with open(os.path.join(wt, "a.ts"), "a") as fh:
            fh.write("z\n" * (self.ur.SMALL_REWORK + 1))
        git("commit", "-qam", "big rework")
        self.assertFalse(self.ur.small_rework(u, full))

    def test_mode_follows_the_unit_status(self):
        m = self.ur.role_mode
        self.assertEqual(m("reviewer", "review", None), "full")
        self.assertEqual(m("reviewer", "polish", None), "delta")
        self.assertEqual(m("reviewer", "polish", "full"), "full")
        self.assertEqual(m("reviewer", "merge", None), "delta")
        self.assertEqual(m("implementer", "build", None), "build")
        self.assertEqual(m("implementer", "rework", None), "rework")
        self.assertEqual(m("implementer", "polish", None), "polish")
        self.assertIsNone(m("triage", "triage", None))
        for role, status, mode in (("reviewer", "review", "delta"), ("implementer", "rework", "polish"),
                                   ("reviewer", "review", "rework"), ("triage", "triage", "full"),
                                   ("implementer", "merge", None), ("implementer", "merge", "polish"),
                                   ("implementer", "build", "rebase")):
            with self.subTest(role=role, mode=mode), self.assertRaises(SystemExit):
                m(role, status, mode)
        self.assertEqual(self.ur.DELTA_TIER, "sonnet")
        # ISS-14 U2: rework of a polish commit's finding; the full review still covers an ancestor.
        self.assertEqual(m("reviewer", "review", None, after_delta=True), "delta")
        self.assertEqual(m("reviewer", "review", "full", after_delta=True), "full")

    def test_delta_prior_archives_the_full_review_once(self):
        full = review_doc("U1", findings=("low",))
        triage = {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": FULL_COMMIT, "items": []}
        self.put("review.json", full)
        self.put("triage.json", triage)
        self.assertEqual(self.ur.delta_prior(self.task, "U1"), (FULL_COMMIT, 1, 2))
        self.assertEqual(self.get("review-r1.json"), full)
        self.assertEqual(self.get("triage-r1.json"), triage)
        self.put("review.json", review_doc("U1", commit=POLISH_COMMIT, mode="delta", prior_commit=FULL_COMMIT))
        self.assertEqual(self.ur.delta_prior(self.task, "U1"), (FULL_COMMIT, 1, 2))
        self.assertEqual(self.get("review-r1.json"), full)
        self.put("review.json", full)
        self.put("review-r1.json", review_doc("U1", commit=POLISH_COMMIT))
        with self.assertRaises(SystemExit):
            self.ur.delta_prior(self.task, "U1")

    def test_pr_threads_are_fetched_for_the_reviewer(self):
        with redirect_stdout(io.StringIO()):
            rel = self.ur.pr_threads(self.task, "U1", "https://github.com/acme/app/pull/42", self.wt)
        self.assertEqual(rel, "units/U1/pr-threads.json")
        doc = self.get("pr-threads.json")
        self.assertEqual(doc["pr"], "https://github.com/acme/app/pull/42")
        self.assertEqual(doc["threads"][0], {"id": "PRRT_1", "path": "src/search.ts", "line": 12, "isResolved": True,
                                             "comments": [
            {"author": "alice", "body": "404 status:TODO pins the issue", "databaseId": 11},
            {"author": "kw", "body": "Fixed in 1f2e3d4c", "databaseId": 12}]})
        self.assertEqual(doc["threads"][1]["comments"][0]["author"], None)
        self.assertEqual(doc["reviews"], [{"author": "alice", "state": "CHANGES_REQUESTED", "body": "Two issues.",
                                           "databaseId": 21}])
        (call,) = self.calls("gh")
        argv = call["argv"]
        self.assertEqual(argv[:2], ["api", "graphql"])
        for arg in ("owner=acme", "repo=app", "number=42"):
            self.assertIn(arg, argv)
        self.assertEqual(argv[argv.index("number=42") - 1], "-F")
        query = next(x for x in argv if x.startswith("query="))
        for field in ("reviewThreads", "path", "line", "isResolved", "login", "body", "databaseId", "reviews"):
            self.assertIn(field, query)

    def test_pr_threads_resolve_a_bare_pr_number_and_refuse_partial_or_failed_reads(self):
        with redirect_stdout(io.StringIO()):
            self.ur.pr_threads(self.task, "U1", "42", self.wt)
        self.assertEqual([c["argv"][:2] for c in self.calls("gh")], [["pr", "view"], ["api", "graphql"]])
        more = json.loads(json.dumps(GRAPHQL))
        more["data"]["repository"]["pullRequest"]["reviewThreads"]["pageInfo"]["hasNextPage"] = True
        os.environ["FAKE_GH_GRAPHQL"] = json.dumps(more)
        with self.assertRaises(SystemExit) as e:
            self.ur.pr_threads(self.task, "U1", "https://github.com/acme/app/pull/42", self.wt)
        self.assertIn("more than 100 review threads", str(e.exception))
        os.environ.update(FAKE_GH_GRAPHQL="HTTP 401: Bad credentials", FAKE_GH_EXIT="1")
        with self.assertRaises(SystemExit) as e:
            self.ur.pr_threads(self.task, "U1", "https://github.com/acme/app/pull/42", self.wt)
        self.assertIn("exit 1", str(e.exception))

    def role_fixture(self, status, pr):
        state = {"task_id": "T1", "units": [{"id": "U1", "status": status, "worktree": self.wt, "base": "c" * 40,
                                             "pr": pr}]}
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(state, fh)
        self.put("review.json", review_doc("U1"))
        self.put("index.json", {"cbm_project": "p", "indexed_head": FULL_COMMIT})
        self.put("database.json", {"name": "delivery_t1_u1", "env_files": []})
        self.ur.LAUNCHER = executable(os.path.join(self.tmp.name, "bin", "launcher"), FAKE_LAUNCHER)
        import argparse
        return argparse.Namespace(task_dir=self.task, unit="U1", role="reviewer", mode=None, round=None,
                                  model=None)

    def role(self, a):
        out = io.StringIO()
        with redirect_stdout(out):
            self.ur.cmd_role(a)
        return out.getvalue()

    def task_message(self):
        (call,) = self.calls("launcher")
        return json.loads(call["argv"][-1].split("\n", 1)[1])

    def test_delta_review_at_merge_reads_the_pr_threads_not_the_triage(self):
        self.role(self.role_fixture("merge", "https://github.com/acme/app/pull/42"))
        msg = self.task_message()
        self.assertEqual(msg["mode"], "delta")
        self.assertEqual(msg["pr_threads"], "units/U1/pr-threads.json")
        self.assertNotIn("prior_triage", msg)
        self.assertEqual(len(self.get("pr-threads.json")["threads"]), 2)

    def test_a_role_reads_the_operator_answers_on_its_unit_only(self):
        """ISS-18 U1: the operator kept the load error, and triage had no way to learn it."""
        answered = os.path.join(self.task, "inbox", "answered")
        os.makedirs(answered)
        for subject, answer in (("U1:question:skew", "Keep the load error"), ("U2:question:other", "No")):
            with open(os.path.join(answered, subject.replace(":", "-") + ".json"), "w") as fh:
                json.dump({"subject": subject, "question": "What then?", "answer": answer}, fh)
        self.role(self.role_fixture("polish", None))
        self.assertEqual(self.task_message()["operator_rulings"],
                         [{"subject": "U1:question:skew", "question": "What then?", "answer": "Keep the load error"}])

    def test_delta_review_of_a_polish_commit_reads_the_triage(self):
        self.role(self.role_fixture("polish", "https://github.com/acme/app/pull/42"))
        msg = self.task_message()
        self.assertEqual(msg["prior_triage"], "units/U1/triage-r1.json")
        self.assertNotIn("pr_threads", msg)
        self.assertEqual(self.calls("gh"), [])

    def test_role_first_applies_the_branch_pending_migrations(self):
        os.environ["FAKE_PENDING"] = "1"
        out = self.role(self.role_fixture("polish", None))
        self.assertIn("database delivery_t1_u1: applied 2 pending migration(s): 20261201000000_a, 20261209000000_b",
                      out)
        pnpm = [c["argv"][3] for c in self.calls("pnpm")]
        self.assertEqual(pnpm, ["status", "deploy"])
        self.assertTrue(all(os.path.realpath(c["cwd"]) == os.path.realpath(os.path.join(self.wt, "packages", "database"))
                            for c in self.calls("pnpm")))
        self.assertEqual(len(self.calls("launcher")), 1)

    def test_role_with_the_schema_current_deploys_nothing(self):
        self.role(self.role_fixture("polish", None))
        self.assertEqual([c["argv"][3] for c in self.calls("pnpm")], ["status"])

    def test_role_refuses_to_start_on_an_unknown_schema_or_a_shared_database(self):
        os.environ["FAKE_STATUS_ERROR"] = "1"
        a = self.role_fixture("polish", None)
        with self.assertRaises(SystemExit) as e:
            self.role(a)
        self.assertIn("cannot tell whether the unit database", str(e.exception))
        os.remove(os.path.join(self.dir, "database.json"))
        with self.assertRaises(SystemExit) as e:
            self.role(a)
        self.assertIn("run unit-run.py database first", str(e.exception))
        self.assertEqual(self.calls("launcher"), [])

    def back_from_rework(self, review_round=1, mode="full"):
        """The unit's worktree as a repo at commit H; the unit back at review after a rework that changed only
        evidence: review.json (requesting changes) and its triage are of H."""
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.git = lambda *argv: subprocess.run(["git", "-C", self.wt, *argv], check=True, capture_output=True,
                                                text=True, env=env).stdout.strip()
        subprocess.run(["git", "init", "-q", self.wt], check=True, env=env)
        self.git("commit", "-q", "--allow-empty", "-m", "H")
        head = self.git("rev-parse", "HEAD")
        a = self.role_fixture("review", None)
        with open(os.path.join(self.task, "state.json")) as fh:
            st = json.load(fh)
        st["units"][0]["rework_rounds"] = 1
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(st, fh)
        review = dict(review_doc("U1", commit=head, verdict="changes_requested", findings=("high",)),
                      round=review_round, mode=mode, prior_commit=head if mode == "acceptance" else None)
        self.put("review.json", review)
        self.put("triage.json", {"task_id": "T1", "unit_id": "U1", "round": review_round, "review_commit": head,
                                 "items": [{"finding": "F-1", "disposition": "fix", "reason": "r", "evidence": "e"}]})
        return a, head, review

    def test_an_unchanged_patch_back_from_rework_gets_an_acceptance_recheck(self):
        # ISS-19 U1: the rework added only e2e evidence, and a second /code-review:deep ($5.46) re-reviewed it.
        a, head, review = self.back_from_rework()
        self.role(a)
        msg = self.task_message()
        self.assertEqual((msg["mode"], msg["round"], msg["prior_commit"]), ("acceptance", 2, head))
        self.assertEqual((msg["prior_review"], msg["prior_triage"]),
                         ("units/U1/review-r1.json", "units/U1/triage-r1.json"))
        (call,) = self.calls("launcher")
        self.assertEqual(call["argv"][call["argv"].index("--model") + 1], self.ur.params()["models"]["sonnet"])
        self.assertEqual(self.get("review-r1.json"), review)
        self.assertEqual(self.ur.ACCEPTANCE_TIER, "sonnet")

    def test_a_rerun_of_an_acceptance_round_keeps_its_round(self):
        a, head, review = self.back_from_rework()
        self.role(a)
        self.put("review.json", dict(review, round=2, mode="acceptance", prior_commit=head))
        os.remove(self.log)
        self.role(a)
        self.assertEqual((self.task_message()["round"], self.task_message()["prior_review"]),
                         (2, "units/U1/review-r1.json"))
        self.assertEqual(self.get("review-r1.json"), review)

    def test_an_acceptance_round_triaged_back_to_rework_rechecks_again(self):
        a, head, _ = self.back_from_rework(review_round=2, mode="acceptance")
        self.role(a)
        self.assertEqual((self.task_message()["round"], self.task_message()["prior_review"]),
                         (3, "units/U1/review-r2.json"))

    def test_new_code_from_rework_gets_a_full_review(self):
        a, head, _ = self.back_from_rework()
        self.git("commit", "-q", "--allow-empty", "-m", "rework")
        self.role(a)
        self.assertEqual(self.task_message()["mode"], "full")
        # The round-1 review is kept, and the new full review runs as round 2 (ISS-14 U2: a full review after
        # a rebase defaulted to round 1 again and collided with round 1's archive).
        self.assertEqual(self.get("review-r1.json")["commit"], head)
        self.assertEqual(self.task_message()["round"], 2)
        a.mode = "acceptance"
        with self.assertRaises(SystemExit) as e:
            self.role(a)
        self.assertIn("the rework changed code, so it gets a full review", str(e.exception))

    def test_rebased_only_when_every_remote_commit_is_on_the_rebased_branch(self):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, tmp, True)
        origin, wt = os.path.join(tmp, "origin.git"), os.path.join(tmp, "wt")
        run = lambda *argv, cwd=wt: subprocess.run(argv, cwd=cwd, check=True, capture_output=True, text=True,
                                                   env=env).stdout.strip()
        run("git", "init", "-q", "--bare", origin, cwd=tmp)
        run("git", "clone", "-q", origin, wt, cwd=tmp)
        run("git", "commit", "-q", "--allow-empty", "-m", "m1")
        old = run("git", "rev-parse", "HEAD")
        run("git", "checkout", "-q", "-b", "u")
        run("git", "commit", "-q", "--allow-empty", "-m", "unit work")
        run("git", "push", "-q", "origin", "u")
        self.assertFalse(self.ur.rebased(wt, "u", old))  # pushed as is: a fast-forward, nothing to force
        run("git", "checkout", "-q", "--detach", old)
        run("git", "commit", "-q", "--allow-empty", "-m", "m2")
        new = run("git", "rev-parse", "HEAD")
        run("git", "checkout", "-q", "-B", "u")
        run("git", "commit", "-q", "--allow-empty", "-m", "unit work")
        self.assertTrue(self.ur.rebased(wt, "u", new))
        # Someone else's commit on the PR branch has no counterpart on the rebased branch: never overwritten.
        other = os.path.join(tmp, "other")
        run("git", "clone", "-q", "-b", "u", origin, other, cwd=tmp)
        run("git", "commit", "-q", "--allow-empty", "-m", "reviewer fixup", cwd=other)
        run("git", "push", "-q", "origin", "u", cwd=other)
        self.assertFalse(self.ur.rebased(wt, "u", new))

    def rebase_unit(self, theirs):
        """U1 at merge on branch u (a.ts edited), and an origin/main that moved by writing `theirs` {path: text}."""
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        os.environ.update({k: v for k, v in env.items() if k.startswith("GIT_")})
        a = self.role_fixture("merge", "https://github.com/acme/app/pull/42")
        origin = os.path.join(self.tmp.name, "o.git")
        self.git = lambda *argv: subprocess.run(["git", "-C", self.wt, *argv], check=True, capture_output=True,
                                                text=True).stdout.strip()

        def commit(msg, **files):
            for name, text in files.items():
                with open(os.path.join(self.wt, name.replace("_", ".")), "w") as fh:
                    fh.write(text)
            self.git("add", "-A")
            self.git("commit", "-q", "-m", msg)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", origin], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", self.wt], check=True)
        self.git("remote", "add", "origin", origin)
        commit("m1", a_ts="one\n", b_ts="b\n")
        old = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "-b", "u")
        commit("unit work", a_ts="unit\n")
        head = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        commit("m2", **theirs)
        self.git("push", "-q", "origin", "main")
        new = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "u")
        with open(os.path.join(self.task, "state.json")) as fh:
            st = json.load(fh)
        st["units"][0].update(base=old, branch="u")
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(st, fh)
        self.put("review.json", review_doc("U1", commit=head))
        self.recorded, self.indexed = [], []
        self.ur.transition = lambda *argv: self.recorded.append(argv)
        self.ur.index = lambda *argv: self.indexed.append(argv)
        a.abort = False
        return a, old, head, new

    def quiet(self, fn, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            fn(*argv)
        return buf.getvalue()

    def test_a_clean_rebase_is_recorded_and_reindexed(self):
        a, old, head, new = self.rebase_unit({"b_ts": "main\n"})
        self.quiet(self.ur.cmd_rebase, a)
        self.assertEqual(self.git("merge-base", "HEAD", "origin/main"), new)
        self.assertEqual(self.recorded, [("rebased", self.task, "--unit", "U1")])
        self.assertEqual(len(self.indexed), 1)
        rec = self.get("rebase.json")
        self.assertEqual((rec["old_head"], rec["old_base"], rec["onto"], rec["finished"], rec["conflicts"]),
                         (head, old, new, True, []))
        with self.assertRaises(SystemExit) as e:
            self.quiet(self.ur.cmd_rebase, a)
        self.assertIn("nothing to rebase", str(e.exception))

    def test_a_conflicted_rebase_is_the_implementers_and_is_recorded_once_finished(self):
        # ISS-14 U2: no role could rebase, so the orchestrator resolved it and edited the state by hand.
        a, _, _, new = self.rebase_unit({"a_ts": "main\n"})
        a.mode, a.role = None, "implementer"
        with self.assertRaises(SystemExit):
            self.role(a)  # an implementer at merge has nothing to do
        out = self.quiet(self.ur.cmd_rebase, a)
        self.assertIn("stopped on 1 conflicted file(s): a.ts", out)
        self.assertEqual((self.recorded, self.get("rebase.json")["conflicts"]), ([], ["a.ts"]))
        a.mode = "rebase"
        with self.assertRaises(SystemExit) as e:
            self.role(a)  # the fake session resolves nothing
        self.assertIn("the rebase is not finished", str(e.exception))
        self.assertEqual(self.recorded, [])
        msg = self.task_message()
        self.assertEqual((msg["mode"], msg["rebase"], msg["rebase_in_progress"]),
                         ("rebase", "units/U1/rebase.json", True))
        with open(os.path.join(self.wt, "a.ts"), "w") as fh:
            fh.write("both\n")
        self.git("add", "a.ts")
        self.git("-c", "core.editor=true", "rebase", "--continue")
        self.quiet(self.ur.finish_rebase, self.task, "U1")
        self.assertEqual(self.recorded, [("rebased", self.task, "--unit", "U1")])
        self.assertEqual(self.git("merge-base", "HEAD", "origin/main"), new)

    def test_a_rebase_that_drops_a_commit_is_not_recorded_and_abort_restores(self):
        a, _, head, _ = self.rebase_unit({"a_ts": "main\n"})
        self.quiet(self.ur.cmd_rebase, a)
        a.abort = True
        self.quiet(self.ur.cmd_rebase, a)
        self.assertEqual((self.git("rev-parse", "HEAD"), self.get("rebase.json")), (head, None))
        a.abort = False
        self.quiet(self.ur.cmd_rebase, a)
        self.git("rebase", "--skip")
        with self.assertRaises(SystemExit) as e:
            self.quiet(self.ur.finish_rebase, self.task, "U1")
        self.assertIn("dropped 1 of the unit's commits (unit work)", str(e.exception))
        self.assertEqual(self.recorded, [])

    def test_a_rebase_whose_recording_failed_is_picked_up_there(self):
        a, _, _, new = self.rebase_unit({"packages_json": "{}", "package_json": "{}"})
        ran = []

        def bootstrap(*argv):
            ran.append(argv)
            if len(ran) == 1:
                sys.exit("bootstrap exited 1")
        self.ur.bootstrap = bootstrap
        with self.assertRaises(SystemExit):
            self.quiet(self.ur.cmd_rebase, a)
        self.assertEqual((self.recorded, self.get("rebase.json")["finished"]), ([], False))
        self.quiet(self.ur.cmd_rebase, a)
        self.assertEqual((len(ran), len(self.recorded), self.get("rebase.json")["finished"]), (2, 1, True))

    def test_the_review_after_a_rebase_is_full_by_default(self):
        a, _, _, _ = self.rebase_unit({"b_ts": "main\n"})
        self.quiet(self.ur.cmd_rebase, a)
        with open(os.path.join(self.task, "state.json")) as fh:
            st = json.load(fh)
        st["units"][0]["status"] = "polish"
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(st, fh)
        a.mode, a.role = None, "reviewer"
        self.role(a)
        self.assertEqual((self.task_message()["mode"], self.task_message()["round"]), ("full", 2))

    def test_only_rebase_mode_may_continue_a_rebase(self):
        allow, deny = self.ur.permissions("implementer", self.task, "U1", self.wt, "rebase")
        self.assertIn("Bash(git rebase --continue)", allow)
        self.assertIn("Bash(git rebase --skip*)", deny)
        self.assertNotIn("Bash(git rebase*)", deny)
        self.assertIn("Bash(git push*)", deny)
        _, deny = self.ur.permissions("implementer", self.task, "U1", self.wt, "polish")
        self.assertIn("Bash(git rebase*)", deny)

    def test_git_rules_also_match_the_worktree_c_form(self):
        """ISS-3: a test-engineer wrote `git -C <worktree> log` and every call was refused."""
        wt = os.path.abspath(self.wt)
        allow, deny = self.ur.permissions("test-engineer", self.task, "U1", self.wt)
        self.assertIn(f"Bash(git -C {wt} log*)", allow)
        self.assertIn(f"Bash(cd {wt})", allow)
        self.assertIn(f"Bash(git -C {wt} push*)", deny)
        self.assertFalse([r for r in allow if "-C" in r and wt not in r])

    def test_acceptance_mode_only_at_review(self):
        for status in ("polish", "merge"):
            with self.subTest(status=status), self.assertRaises(SystemExit):
                self.ur.role_mode("reviewer", status, "acceptance")
        self.assertEqual(self.ur.role_mode("reviewer", "review", "acceptance"), "acceptance")

    def test_triage_of_a_clean_approval_needs_no_session(self):
        self.put("review.json", review_doc("U1"))
        self.assertTrue(self.ur.trivial_triage(self.task, "U1"))
        self.assertEqual(self.get("triage.json"), {"task_id": "T1", "unit_id": "U1", "round": 1,
                                                   "review_commit": FULL_COMMIT, "items": []})
        os.remove(os.path.join(self.dir, "triage.json"))
        for doc in (review_doc("U1", findings=("low",)), review_doc("U1", verdict="changes_requested")):
            self.put("review.json", doc)
            self.assertFalse(self.ur.trivial_triage(self.task, "U1"))
            self.assertIsNone(self.get("triage.json"))


class SchemaTests(unittest.TestCase):
    def verdict(self, **over):
        v = {"task_id": "T", "unit_id": "U1", "status": "done", "commit": "abc1234", "summary": "s",
             "criteria": [{"id": "AC-1", "claim": "met", "evidence": "t"}], "deviations": [],
             "scope_widenings": [], "test_edits": [], "assumptions": [], "questions": [], "disputes": [],
             "followups": []}
        v.update(over)
        return v

    def test_valid_verdict(self):
        self.assertEqual(schemas.validate("verdict", self.verdict()), ([], []))

    def test_closed_vocabulary(self):
        errors, _ = schemas.validate("verdict", self.verdict(status="complete"))
        self.assertTrue(any("not in" in e for e in errors))

    def test_paths_must_be_repo_relative(self):
        for bad in ("/Users/x/wt/a.ts", "./a.ts", "a/../b.ts", "a//b.ts"):
            errors, _ = schemas.validate("verdict", self.verdict(scope_widenings=[{"path": bad, "reason": "r"}]))
            self.assertTrue(errors, bad)
        errors, _ = schemas.validate("verdict", self.verdict(scope_widenings=[{"path": "packages/a.ts",
                                                                               "reason": "r"}]))
        self.assertEqual(errors, [])

    def test_types_not_just_keys(self):
        errors, _ = schemas.validate("verdict", self.verdict(criteria="AC-1"))
        self.assertIn("verdict.criteria: expected list, got str", errors)
        errors, _ = schemas.validate("verdict", self.verdict(commit="HEAD"))
        self.assertTrue(errors)

    def test_drift_reported_not_failed(self):
        errors, drift = schemas.validate("verdict", self.verdict(extra=1))
        self.assertEqual(errors, [])
        self.assertEqual(drift, ["verdict.extra"])

    def test_glob_allows_double_star(self):
        self.assertIsNone(schemas.bad_path("packages/**/x.ts", glob=True))
        self.assertIsNotNone(schemas.bad_path("packages/**/x.ts"))


if __name__ == "__main__":
    unittest.main()


class IssueStatusSync(unittest.TestCase):
    """The loop moves its issues' ClosedLoop status itself, forward only, and never approves anything."""

    def setUp(self):
        import importlib
        import transition
        self.t = importlib.reload(transition)

    def st(self, stage, *units, status="active"):
        return {"status": status, "stage": stage, "source": ["ISS-25"],
                "units": [{"id": f"U{n}", "status": s} for n, s in enumerate(units, 1)]}

    def test_the_status_follows_the_task(self):
        f = self.t.issue_status_for
        self.assertIsNone(f(self.st("intake")))
        self.assertEqual(f(self.st("requirements")), "IN_PROGRESS")
        self.assertEqual(f(self.st("units", "merge", "build")), "IN_PROGRESS")
        self.assertEqual(f(self.st("units", "merged", "merge", "abandoned")), "IN_REVIEW")
        self.assertEqual(f(self.st("units", "merged", "reconciled")), "IN_PROGRESS")  # no PR open: next unit
        self.assertEqual(f(self.st("closed", "reconciled")), "DONE")
        self.assertIsNone(f(self.st("units", "build", status="abandoned")))
        prd_task = dict(self.st("closed"), source=["PRD-7", "ISS-25"])
        self.assertIsNone(f(prd_task))  # closing a PRD's issues-only task never marks its issues DONE

    def test_it_moves_issues_forward_only_and_never_fails_the_transition(self):
        calls, statuses = [], {"ISS-25": "TRIAGE"}

        class Client:
            def __init__(self, write=False):
                pass

            def call(self, tool, **kw):
                calls.append((tool, kw))
                return {"status": statuses[kw["documentId"]]} if tool == "get-document" else {}

        fake = mock.MagicMock(Client=Client)
        with mock.patch.dict(sys.modules, {"closedloop": fake}), \
                mock.patch.dict(os.environ, {"DELIVERY_CLOSEDLOOP_SYNC": "1"}), redirect_stdout(io.StringIO()) as out:
            self.t.sync_issue_status(self.st("requirements"))
            statuses["ISS-25"] = "DONE"
            self.t.sync_issue_status(self.st("units", "build"))
            statuses["ISS-25"] = "BLOCKED"
            self.t.sync_issue_status(self.st("units", "build"))
        updates = [kw for tool, kw in calls if tool == "update-document"]
        self.assertEqual(updates, [{"documentId": "ISS-25", "status": "IN_PROGRESS", "expectedStatus": "TRIAGE"}])
        self.assertIn("CLOSEDLOOP ISS-25 TRIAGE -> IN_PROGRESS", out.getvalue())

        class Broken(Client):
            def call(self, tool, **kw):
                raise RuntimeError("down")

        with mock.patch.dict(sys.modules, {"closedloop": mock.MagicMock(Client=Broken)}), \
                mock.patch.dict(os.environ, {"DELIVERY_CLOSEDLOOP_SYNC": "1"}), redirect_stdout(io.StringIO()) as out:
            self.t.sync_issue_status(self.st("requirements"))
        self.assertIn("CLOSEDLOOP WARN", out.getvalue())


class IssuesOnlyTaskCloses(unittest.TestCase):
    """A requirements task that only writes a PRD's issues closes once they are published (PRD-3's stayed open)."""

    def test_requirements_can_close_once_every_issue_and_link_is_published(self):
        import transition
        self.assertIn("close", transition.STAGE_NEXT["requirements"])
        gate = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "gates",
                            "issues-published")
        with tempfile.TemporaryDirectory() as d:
            req = os.path.join(d, "requirements")
            os.makedirs(req)
            json.dump({"issues": [{"key": "NEW-1"}, {"key": "NEW-2"}]}, open(os.path.join(req, "readiness.json"), "w"))

            def run(pub):
                if pub is not None:
                    json.dump(pub, open(os.path.join(req, "published.json"), "w"))
                return subprocess.run([gate, "--task-dir", d], capture_output=True, text=True)

            self.assertNotEqual(run(None).returncode, 0)
            r = run({"issues": {"NEW-1": {"slug": "ISS-21"}}, "links": [], "complete": False})
            self.assertIn("NEW-2 is not published", r.stdout)
            self.assertIn("not complete", r.stdout)
            r = run({"issues": {"NEW-1": {"slug": "ISS-21"}, "NEW-2": {"slug": "ISS-22"}}, "links": [], "complete": True})
            self.assertEqual(r.returncode, 0, r.stdout)
