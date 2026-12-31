"""Tests for transition.py and schemas.py. Run: python3 -m unittest discover -s tests"""
import io
import json
import os
import re
os.environ["DELIVERY_CLOSEDLOOP_SYNC"] = "0"  # never move real ClosedLoop issues from a test
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from contextlib import redirect_stdout

LINES = tempfile.TemporaryDirectory()  # never wait for the computer's real test runs
os.environ["DELIVERY_TEST_SLOT_DIR"] = os.environ["TEST_LANES_RESERVATION_DIR"] = LINES.name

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

    def test_a_long_failure_shows_every_problem_and_keeps_its_whole_output(self):
        # ISS-36 U2: one stack trace filled the REFUSED line, hiding the reason and the second problem.
        self.set_config(enabled=["record-valid", "track-floor"])
        self.init()
        trace = "\n".join(f"        at frame {i} of the stack" for i in range(100))
        write_gate(self.gates, "track-floor", 1,
                   f"tests: failed: {'x' * 2000}\n  NOT EXCUSED: fails alone too\n{trace}\nbiome: failed\n2 problem(s)")
        out = self.run_t("advance", self.task, "--to", "units")[1]
        refused = next(line for line in out.splitlines() if line.startswith("  track-floor: fail"))
        self.assertIn("NOT EXCUSED: fails alone too", refused)
        self.assertIn("biome: failed", refused)
        with open(re.search(r"whole output: (\S+)\)", refused)[1]) as fh:
            self.assertIn("frame 99", fh.read())

    def test_stage_graph_is_per_track(self):
        self.init(track="change")
        code, out = self.run_t("advance", self.task, "--to", "units")
        self.assertEqual(code, 1)
        self.assertIn("not allowed for track change", out)

    def test_units_wait_for_the_outline_to_reach_a_digest(self):
        # ISS-11: the task advanced to units before the digest collected the outline, so it was never asked.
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
        with mock.patch.object(self.t, "measure_units") as measured:
            self.walk("U1", "build", "hygiene", "review", "triage", "merge", "merged")
            measured.assert_not_called()
            self.walk("U1", "reconciled")
            measured.assert_called_once_with(self.task)
        self.walk("U2", "build")

    def test_leaving_merged_records_the_prs_merge_commit(self):
        # ISS-6 U6: merge-verify said "merged as f27c4984dd04" and the re-plan refused for want of merge_commit.
        # cr-41347: the commit comes from GitHub's answer for the PR, not from the gate's prose.
        repo = os.path.join(self.tmp.name, "wt")
        subprocess.run(["git", "init", "-q", repo], check=True)
        subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty",
                        "-m", "m"], check=True)
        mc = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        steps = {s: ["g"] for s in ("build", "hygiene", "review", "triage", "merge")}
        self.set_config(enabled=["record-valid", "units-done", "g", "merge-verify"],
                        steps=dict(steps, merged=["merge-verify"]))
        write_gate(self.gates, "merge-verify", 0, "PR 1 merged, its patch the reviewed one")
        gh = executable(os.path.join(self.tmp.name, "bin", "gh"), "#!/bin/sh\necho '" + json.dumps(
            {"state": "MERGED", "mergeCommit": {"oid": mc}, "headRefOid": "h", "mergedBy": None}) + "'\n")
        self.walk("U1", "build", "hygiene", "review", "triage", "merge", "merged")
        self.run_t("set-unit", self.task, "--unit", "U1", "--field", "worktree", "--value", repo)
        self.run_t("set-unit", self.task, "--unit", "U1", "--field", "pr", "--value", "https://github.com/a/b/pull/1")
        os.environ["DELIVERY_GH"] = gh
        try:
            self.walk("U1", "reconciled")
        finally:
            os.environ.pop("DELIVERY_GH", None)
        self.assertEqual(self.state()["units"][0]["merge_commit"], mc)

    def test_failed_gate_keeps_status(self):
        self.walk("U1", "build")
        write_gate(self.gates, "g", 1, "tests failed")
        code, out = self.run_t("advance", self.task, "--unit", "U1", "--to", "hygiene")
        self.assertEqual(code, 1)
        self.assertIn("g: fail: tests failed", out)
        self.assertEqual(self.state()["units"][0]["status"], "build")

    def test_gate_stats_counts_a_units_latest_fail_once(self):
        def stats():
            out = subprocess.run([sys.executable, os.path.join(SCRIPTS, "gate-stats.py"), "--root", self.tmp.name,
                                  "--json"], capture_output=True, text=True)
            return json.loads(out.stdout).get("g", {"runs": 0})
        self.walk("U1", "build")
        before = stats()
        write_gate(self.gates, "g", 1, "tests failed")
        self.assertEqual(self.run_t("advance", self.task, "--unit", "U1", "--to", "hygiene")[0], 1)
        after = stats()
        self.assertEqual((after["fail"], after["runs"] - before["runs"]), (1, 1))
        write_gate(self.gates, "g", 0)
        self.walk("U1", "hygiene")
        self.assertEqual(stats()["caught"], 1)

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

    def budgets(self, **over):
        """Point transition.py at a params.json copy whose budgets carry over."""
        with open(os.path.join(SCRIPTS, "..", "config", "params.json")) as fh:
            prm = json.load(fh)
        prm["budgets"].update(over)
        path = os.path.join(self.tmp.name, "params.json")
        with open(path, "w") as fh:
            json.dump(prm, fh)
        patch = mock.patch.dict(os.environ, {"DELIVERY_PARAMS": path})
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_rework_limit_is_params_budgets_rework_rounds(self):
        self.budgets(rework_rounds=1)
        self.reviewed("U1", fixes=["medium"])
        self.walk("U1", "build", "hygiene", "review", "triage", "rework", "review", "triage")
        self.refused("U1", "rework", "used its 1 rework rounds")

    def test_a_unit_does_not_start_past_max_units_in_review(self):
        self.budgets(max_units_in_review=2)
        for uid in ("U3", "U4", "U5"):
            self.run_t("add-unit", self.task, "--id", uid, "--title", uid)
        self.reviewed("U3")
        self.walk("U1", "build")
        self.walk("U3", "build", "hygiene", "review", "triage", "merge")
        out = self.refused("U4", "build", "2 unit(s) are between build and merge (U1, U3)")
        self.assertIn("budgets.max_units_in_review allows (2)", out)
        self.walk("U3", "merged")  # merged is past merge: it no longer counts
        self.walk("U4", "build")

    def test_a_shadow_gate_runs_and_logs_without_blocking_or_being_recorded(self):
        # Retire by measurement: a gate on trial (or on trial for retirement) is observed, not enforced.
        with open(self.config) as fh:
            cfg = json.load(fh)
        cfg["steps"]["build"] = ["g", "s"]
        with open(self.config, "w") as fh:
            json.dump(dict(cfg, shadow=["s"]), fh)
        write_gate(self.gates, "s", 1, "would refuse")
        self.walk("U1", "build", "hygiene")
        self.assertNotIn("s", self.state()["units"][0]["gates"])
        with open(os.path.join(self.task, "shadow-gates.jsonl")) as fh:
            (entry,) = [json.loads(l) for l in fh]
        self.assertEqual((entry["unit"], entry["gate"], entry["result"]), ("U1", "s", "fail"))
        out = subprocess.run([sys.executable, os.path.join(SCRIPTS, "gate-stats.py"), "--root", self.tmp.name,
                              "--json"], capture_output=True, text=True)
        stats = json.loads(out.stdout)
        self.assertEqual((stats["s"]["shadow_runs"], stats["s"]["shadow_fails"]), (1, 1))
        self.assertGreater(stats["g"]["runs"], 0)

    def test_a_granted_gate_contest_waives_the_gate_at_that_commit_only(self):
        # A judgment gate a role contests with evidence goes to triage; its grant is a waiver bound to HEAD.
        wt = os.path.join(self.tmp.name, "wt")
        g = lambda *argv: subprocess.run(["git", "-C", wt, "-c", "user.name=t", "-c", "user.email=t@t", *argv],
                                         check=True, capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "init", "-q", wt], check=True)
        g("commit", "-q", "--allow-empty", "-m", "a")
        head = g("rev-parse", "HEAD")
        st = self.state()
        st["units"][0]["worktree"] = wt
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(st, fh)
        with open(self.config) as fh:
            cfg = json.load(fh)
        with open(self.config, "w") as fh:
            json.dump(dict(cfg, contestable=["g"]), fh)
        self.walk("U1", "build")
        write_gate(self.gates, "g", 1, "a test no mutation reaches")
        self.refused("U1", "hygiene", "a test no mutation reaches")
        grant = lambda: self.run_t("grant-contest", self.task, "--unit", "U1", "--gate", "g")
        self.assertIn("gate-contests.json", grant()[1])
        self.unit_file("U1", "gate-contests.json", {"task_id": "T1", "unit_id": "U1", "items": [
            {"gate": "g", "commit": head, "claim": "it reads the migrated database", "evidence": "a.test.ts:4"}]})
        self.unit_file("U1", "gate-rulings.json", {"task_id": "T1", "unit_id": "U1", "items": [
            {"gate": "g", "commit": head, "ruling": "uphold", "reason": "the cover breaks other code"}]})
        self.assertIn("it upheld the gate", grant()[1])
        self.unit_file("U1", "gate-rulings.json", {"task_id": "T1", "unit_id": "U1", "items": [
            {"gate": "g", "commit": head, "ruling": "grant", "reason": "the migration test covers it"}]})
        with mock.patch.dict(os.environ, {"DELIVERY_ROLE": "triage"}):
            self.assertIn("may not run it", grant()[1])
        code, out = grant()
        self.assertEqual(code, 0, out)
        self.walk("U1", "hygiene")
        self.assertEqual(self.state()["units"][0]["gates"]["g"]["result"], "waived")
        g("commit", "-q", "--allow-empty", "-m", "b")
        self.refused("U1", "review", "a test no mutation reaches")
        with open(self.config, "w") as fh:
            json.dump(dict(cfg, contestable=[]), fh)
        self.assertIn("is not contestable", grant()[1])
        # A scope-check grant names the recorded widenings the change uses: no unused row, no unrecorded file.
        with open(self.config, "w") as fh:
            json.dump(dict(cfg, contestable=["scope-check"]), fh)
        for name in ("a.md", "b.md"):
            with open(os.path.join(wt, name), "w") as fh:
                fh.write("x\n")
        g("add", ".")
        g("commit", "-q", "-m", "c")
        st = self.state()
        st["units"][0]["base"] = head
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(st, fh)
        at = {"gate": "scope-check", "commit": g("rev-parse", "HEAD")}
        self.unit_file("U1", "gate-contests.json", {"task_id": "T1", "unit_id": "U1", "items": [
            dict(at, claim="one new column", evidence="a.md:1")]})
        self.unit_file("U1", "gate-rulings.json", {"task_id": "T1", "unit_id": "U1", "items": [
            dict(at, ruling="grant", reason="the column needs them")]})
        scope = lambda: self.run_t("grant-contest", self.task, "--unit", "U1", "--gate", "scope-check")
        self.unit_file("U1", "verdict.json", {})
        self.assertIn("cannot read the widenings", scope()[1])
        self.unit_file("U1", "verdict.json", {"scope_widenings": [
            {"path": "a.md", "reason": "needed"}, {"path": "unused.md", "reason": "needed"}]})
        code, out = scope()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["waivers"][-1]["paths"], ["a.md"])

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

    def test_an_accepted_blocking_finding_reworks_though_triage_ruled_on_nothing(self):
        # Revision 5.1: the implementer accepts or contests each finding; triage rules only on contests, so an
        # accepted finding is a fix without a triage item.
        doc = review_doc("U1", findings=("blocking", "low"), verdict="changes_requested")
        self.unit_file("U1", "review.json", doc)
        self.unit_file("U1", "triage.json", {"task_id": "T1", "unit_id": "U1", "round": 1,
                                             "review_commit": doc["commit"], "items": []})
        self.unit_file("U1", "responses.json", {
            "task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": doc["commit"],
            "items": [{"finding": "F-1", "response": "accept", "reason": "", "evidence": ""},
                      {"finding": "F-2", "response": "accept", "reason": "", "evidence": ""}]})
        self.walk("U1", "build", "hygiene", "review", "triage")
        self.refused("U1", "merge", "1 fix item(s) are blocking")
        self.unit_file("U1", "responses.json", {
            "task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": "d" * 40, "items": []})
        self.refused("U1", "merge", "the implementer answers the current review first")
        self.unit_file("U1", "responses.json", {
            "task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": doc["commit"],
            "items": [{"finding": "F-1", "response": "accept", "reason": "", "evidence": ""}]})
        self.walk("U1", "rework")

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
        # ISS-13 U2: a low finding on the polish commit went to rework, which bar 3 forbids.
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
        # ISS-5 U5: a PR-thread fix left half done came back medium from the delta review.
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
        self.assertIn("a unit is rebased at merge or polish", self.rebased()[1])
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

    def test_a_unit_at_polish_is_rebased_there(self):
        # ISS-19 U2: its quality gate asked for a rebase, which was only for a unit at merge.
        _, old, new = self.rebase_fixture()
        self.reviewed("U1", fixes=["low"], commit=self.git("rev-parse", "HEAD"))
        self.walk("U1", "build", "hygiene", "review", "triage", "polish")
        self.git("rebase", "-q", "--onto", new, old)
        code, out = self.rebased()
        self.assertEqual(code, 0, out)
        self.assertIn("polish -> polish: rebased", out)
        u = self.state()["units"][0]
        self.assertEqual((u["status"], u["base"], u["head"]), ("polish", new, self.git("rev-parse", "HEAD")))
        self.refused("U1", "merge", "review the polish commit")

    def test_a_carried_review_merges_from_polish_even_after_a_triage_of_it(self):
        # ISS-6 U2: the rebase left the change identical, the review carried over, and a triage run on it made
        # polish -> merge read the carried review as the one polish started from.
        self.reviewed("U1", fixes=["low"])
        self.walk("U1", "build", "hygiene", "review", "triage", "polish")
        carried = review_doc("U1", commit=POLISH_COMMIT, mode="delta", prior_commit=FULL_COMMIT)
        carried.update(carried_from=FULL_COMMIT, carried_base="b" * 40)
        self.unit_file("U1", "review.json", carried)
        self.unit_file("U1", "triage.json", {"task_id": "T1", "unit_id": "U1", "round": 1,
                                             "review_commit": POLISH_COMMIT, "items": []})
        self.walk("U1", "merge")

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
        self.assertIn("ask in the digest, and on their yes record `transition.py waive --gate review-verdict --unit U1", out)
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
        """ISS-5 U3: a retried move re-ran the 8-minute quality gate at a commit it had already passed."""
        wt = os.path.join(self.tmp.name, "wt")
        os.makedirs(wt)
        subprocess.run(["git", "-C", wt, "init", "-q"], check=True)
        subprocess.run(["git", "-C", wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty",
                        "-m", "x"], check=True)
        self.run_t("set-unit", self.task, "--unit", "U1", "--field", "worktree", "--value", wt)
        counter = os.path.join(self.tmp.name, "quality-runs")
        with open(os.path.join(self.gates, "quality"), "w") as fh:
            fh.write(f"#!/bin/sh\necho run >> {counter}\nls {LINES.name} > {counter}.line\necho 'quality ok'\nexit 0\n")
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
        with open(counter + ".line") as fh:
            self.assertIn(".gate\n", fh.read(), "it kept the computer from a whole-branch run meanwhile")

    def test_the_task_can_be_written_while_the_quality_gate_runs(self):
        # Its tests take many minutes; under the task's lock every other unit waited for them.
        wt = os.path.join(self.tmp.name, "wt")
        os.makedirs(wt)
        subprocess.run(["git", "-C", wt, "init", "-q"], check=True)
        subprocess.run(["git", "-C", wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty",
                        "-m", "x"], check=True)
        self.run_t("set-unit", self.task, "--unit", "U1", "--field", "worktree", "--value", wt)
        self.set_config(enabled=["record-valid", "units-done", "g", "quality"], steps={"build": ["g", "quality"]})
        self.walk("U1", "build")
        write = f"{sys.executable} {self.t.__file__} set-unit {self.task} --unit %s --field churn --value %s"

        def gate(unit, value, code=0):
            path = os.path.join(self.gates, "quality")
            with open(path, "w") as fh:
                fh.write(f"#!/bin/sh\n{write % (unit, value)} & p=$!\nfor i in 1 2 3 4 5 6 7 8 9 10; do sleep 1; "
                         f"kill -0 $p 2>/dev/null || {{ echo written; exit {code}; }}; done\nkill $p; echo blocked; exit 1\n")
            os.chmod(path, 0o755)
        advance = lambda: self.run_t("advance", self.task, "--unit", "U1", "--to", "hygiene", "--expect-version",
                                     str(self.state()["version"]))
        gate("U1", 7, code=1)
        code, out = advance()
        self.assertEqual(code, 1)
        self.assertIn("version", out, "its own unit changed meanwhile: the caller decides again")
        gate("U2", 9)
        code, out = advance()
        self.assertEqual(code, 0, out)
        self.assertIn("GATE quality pass written", out)
        self.assertEqual([u["churn"] for u in self.state()["units"]], [7, 9])

    def test_a_push_refused_at_the_reviewed_head_opens_polish(self):
        """ISS-5 U3: the repo's pre-push hook refused the reviewed HEAD, and no route led to a fix."""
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

    def test_a_local_failure_recorded_at_the_reviewed_head_opens_polish_with_the_pr_open(self):
        """ISS-10 U3: its integration tests deadlocked in a lane the PR's CI never runs, and no route led back."""
        wt = os.path.join(self.tmp.name, "wt")
        os.makedirs(wt)
        git = lambda *a: subprocess.run(["git", "-C", wt, "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                        check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q")
        git("commit", "-q", "--allow-empty", "-m", "reviewed")
        reviewed = git("rev-parse", "HEAD")
        for field, value in (("worktree", wt), ("pr", "https://github.com/acme/app/pull/7")):
            code, out = self.run_t("set-unit", self.task, "--unit", "U1", "--field", field, "--value", value)
            self.assertEqual(code, 0, out)
        self.reviewed("U1", commit=reviewed)
        self.walk("U1", "build", "hygiene", "review", "triage", "merge")
        self.unit_file("U1", "local-failure.json", {"commit": reviewed, "exit": 0, "output": "passed"})
        self.refused("U1", "polish", "the review covers HEAD")
        self.unit_file("U1", "local-failure.json", {"commit": reviewed, "exit": 1, "output": "deadlock detected"})
        self.walk("U1", "polish")

    def test_rewritten_evidence_opens_polish_until_a_recheck_judges_it(self):
        import routing
        head = "a" * 40
        review = {"commit": head, "round": 2, "mode": "delta", "verdict": "approve", "findings": []}
        refresh = {"commit": head, "round": 2}
        merge = lambda r, e: routing.merge_routes(r, head, None, "pr", {}, {}, e)[0]
        self.assertEqual(merge(review, {}), ["merged"])
        self.assertEqual(merge(review, refresh), ["polish", "merged"])
        self.assertEqual(merge(review, dict(refresh, commit="b" * 40)), ["merged"], "rewritten at another commit")
        recheck = dict(review, round=3, mode="acceptance")
        self.assertEqual(merge(recheck, refresh), ["merged"])
        for at in (head, "c" * 40):  # triage of this commit's own review, or of an earlier one
            triage = {"review_commit": at, "round": 2, "items": []}
            self.assertEqual(routing.polish_routes(review, triage, refresh)[0], [])
            self.assertEqual(routing.polish_routes(recheck, triage, refresh)[0], ["merge"])
            self.assertEqual(routing.polish_routes(dict(recheck, verdict="changes_requested"), triage, refresh)[0], ["triage"])
        self.assertEqual(routing.polish_routes(review, {"review_commit": head, "round": 2}, {})[0], ["triage"])

    def test_a_pr_thread_triaged_fix_opens_polish_before_the_fix_commit(self):
        # ISS-13 U2: the implementer commits only in polish, so waiting for HEAD to move deadlocked.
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

    def test_a_machinery_waiver_names_one_file_for_one_unit(self):
        # ISS-39: `machinery:<dir>/**` was accepted, and no reader of it matched any file.
        waive = lambda path, *more: self.run_t("waive", self.task, "--gate", f"machinery:{path}", "--by", "kris",
                                               "--reason", "asked; yes", *more)
        for path in (".github/actions/a/**", "scripts/lint/?.ts", ".github/actions/a/", ""):
            code, out = waive(path, "--unit", "U1")
            self.assertEqual(code, 1, path)
            self.assertIn("one waiver for each file", out)
        self.assertIn("name the unit", waive(".github/workflows/ci.yml")[1])
        self.assertEqual(self.state()["waivers"], [])
        for path in (".github/workflows/ci.yml", "scripts/lint/[slug].ts"):
            code, out = waive(path, "--unit", "U1")
            self.assertEqual(code, 0, out)
        self.assertEqual(len(self.state()["waivers"]), 2)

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
        # ISS-12 U1: the test engineer's commit left quality recorded at the commit before it, and the gap only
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
        self.assertEqual((code, "1 gate(s) run at HEAD" in out), (0, True), out)
        self.assertEqual(self.state()["units"][0]["gates"]["b"]["commit"], head)
        self.assertEqual(self.state()["units"][0]["status"], "merge")

    def test_recheck_runs_a_gate_enabled_after_the_unit_left_its_step(self):
        # ISS-38 U1: track-floor was enabled between its build and its polish, and nothing would run it at merge.
        head = self.hygiene_commit()
        state = self.state()
        state["units"][0].update(status="merge", gates={
            g: {"result": "pass", "commit": head, "at": "2026-12-14T00:00:00Z", "detail": ""} for g in ("b", "h")})
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(state, fh)
        self.unit_file("U1", "review.json", review_doc("U1", commit=head))
        self.set_config({"b": 1, "h": 1, "new": 1}, steps={"build": ["b", "new", "off"], "hygiene": ["h"], "review": []})
        write_gate(self.gates, "new", 1, "new says no")
        code, out = self.run_t("recheck", self.task, "--unit", "U1")
        self.assertEqual((code, "GATE new fail" in out), (1, True), out)
        write_gate(self.gates, "new", 0, "new ok")
        code, out = self.run_t("recheck", self.task, "--unit", "U1")
        self.assertEqual((code, "1 gate(s) run at HEAD" in out), (0, True), out)
        self.assertEqual(self.t.clearance.owed(self.state()["units"][0], head), [])

    def test_every_gate_owed_at_merge_runs_again_when_rework_or_polish_commits(self):
        # A gate missing from either step stays recorded at the commit before, and the PR is refused.
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "gates.json")) as fh:
            cfg = json.load(fh)
        steps, on = cfg["steps"], set(cfg["enabled"])
        early = set(steps["build"]) | set(steps["hygiene"])
        self.assertEqual((early & on) - set(steps["rework"]), set())
        self.assertEqual(((early | set(steps["review"])) & on) - set(steps["polish"]), set())

    def test_hand_edited_state_is_refused(self):
        path = os.path.join(self.task, "state.json")
        s = self.state()
        s["units"][0]["status"] = "done"
        with open(path, "w") as fh:
            json.dump(s, fh)
        code, out = self.run_t("advance", self.task, "--unit", "U1", "--to", "build")
        self.assertEqual(code, 1)
        self.assertIn("not written by this script", out)

    def test_the_orchestrator_records_the_humans_waiver_and_a_role_may_not(self):
        # It needed a terminal, and the operator ran commands by hand for a one-line approval (ISS-6 U6).
        with mock.patch.dict(os.environ, {"DELIVERY_ROLE": "implementer"}):
            code, out = self.run_t("waive", self.task, "--gate", "g", "--unit", "U1", "--by", "kris", "--reason", "r")
        self.assertEqual(code, 1)
        self.assertIn("may not run it", out)
        code, out = self.run_t("waive", self.task, "--gate", "g", "--unit", "U1", "--by", "kris",
                               "--reason", "asked to approve one rulings entry; yes")
        self.assertEqual(code, 0, out)
        (w,) = self.state()["waivers"]
        self.assertEqual((w["gate"], w["unit"], w["by"]), ("g", "U1", "kris"))

    def test_a_rebuttal_waiver_is_bound_to_the_review_it_answers(self):
        review = os.path.join(self.task, "units", "U1", "review.json")
        if os.path.exists(review):
            os.remove(review)
        code, out = self.run_t("waive", self.task, "--gate", "rebuttal:F-1", "--unit", "U1", "--by", "kris",
                               "--reason", "r")
        self.assertEqual(code, 1)
        self.assertIn("no units/U1/review.json", out)
        self.unit_file("U1", "review.json", review_doc("U1", commit=POLISH_COMMIT))
        code, out = self.run_t("waive", self.task, "--gate", "rebuttal:F-1", "--unit", "U1", "--by", "kris",
                               "--reason", "sided with the push-back on F-1")
        self.assertEqual(code, 0, out)
        (w,) = self.state()["waivers"]
        self.assertEqual(w["review_commit"], POLISH_COMMIT)

    def test_a_role_may_set_only_the_pr_and_churn(self):
        with mock.patch.dict(os.environ, {"DELIVERY_ROLE": "implementer"}):
            code, out = self.run_t("set-unit", self.task, "--unit", "U1", "--field", "base", "--value", "deadbeef")
            self.assertEqual(code, 1)
            self.assertIn("may set only", out)
            code, out = self.run_t("set-unit", self.task, "--unit", "U1", "--field", "churn", "--value", "12")
            self.assertEqual(code, 0, out)
        code, out = self.run_t("set-unit", self.task, "--unit", "U1", "--field", "base", "--value", "deadbeef")
        self.assertEqual(code, 0, out)

    def test_set_unit_field_whitelist(self):
        code, out = self.run_t("set-unit", self.task, "--unit", "U1", "--field", "status", "--value", "merged")
        self.assertEqual(code, 1)


def load_unit_run():
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("unit_run", os.path.join(SCRIPTS, "unit-run.py"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("unit_run", loader))
    loader.exec_module(mod)
    # The repository's main checkout is a fixture: unit-run.py reads its database URL, and the operator's own
    # checkout (and its .env) is neither the tests' to read nor there on another machine.
    root = tempfile.TemporaryDirectory()
    real = mod.params

    def params():
        p = json.loads(json.dumps(real()))
        p["repo"]["root"] = root.name
        return p

    db = real()["repo"]["unit_database"]
    os.makedirs(os.path.dirname(os.path.join(root.name, db["env_file"])))
    with open(os.path.join(root.name, db["env_file"]), "w") as fh:
        fh.write(f'{db["env_key"]}="postgresql://test@localhost:1/main"\n')
    mod.params, mod._test_root = params, root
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
        # ISS-13 U2: round 2's PR-thread fix was overwritten by the next round 2 (a delta after a delta).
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
        spec = importlib.util.spec_from_file_location("unit_records", os.path.join(os.path.dirname(self.ur.__file__), "unit_records.py"))
        rel = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rel)
        self.assertIn("pr-thread-1", rel.triage_items(self.dir))

    def test_a_third_triage_of_one_round_and_commit_is_kept_not_refused(self):
        # ISS-6 U2: a PR triage at merge stays round 3 at the same commit, and preserve exited.
        import glob
        import importlib.util
        base = {"task_id": "T1", "unit_id": "U1", "round": 3, "review_commit": POLISH_COMMIT}
        docs = [dict(base, review_commit=FULL_COMMIT, items=[]), dict(base, items=[]),
                dict(base, items=[{"finding": "pr-thread-7", "disposition": "decline", "reason": "r", "evidence": "e"}])]
        for doc in docs:
            self.put("triage.json", doc)
            self.ur.preserve(self.task, "U1", "triage")
        third = glob.glob(os.path.join(self.dir, f"triage-r3-{POLISH_COMMIT[:12]}-*.json"))
        self.assertEqual([self.get(os.path.basename(p)) for p in third], [docs[2]])
        self.ur.preserve(self.task, "U1", "triage")  # unchanged: nothing new
        self.assertEqual(len(glob.glob(os.path.join(self.dir, "triage-r3*.json"))), 3)
        # The operator's ruling, rerun as a fresh triage.json, wins; the ruled-on archive is next.
        self.put("triage.json", dict(base, items=[{"finding": "pr-thread-7", "disposition": "fix", "reason": "ruled",
                                                   "evidence": "e"}]))
        spec = importlib.util.spec_from_file_location("unit_records", os.path.join(os.path.dirname(self.ur.__file__), "unit_records.py"))
        rel = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rel)
        self.assertEqual(rel.triage_items(self.dir)["pr-thread-7"]["disposition"], "fix")
        self.assertEqual(rel.newest_first(self.dir, "triage")[1], third[0], "the newest archive of the round first")

    def test_a_full_review_is_repeated_once_for_many_fixes_in_a_large_rework(self):
        """ISS-5 U3: a 30-line rework got a second full review of all 20 files ($13, 15 minutes)."""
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
        put = self.put
        put("review.json", dict(full, round=1, findings=[]))

        def fixes(n):
            """n fixes: one ruled by triage, the rest accepted, and one accepted finding triage also ruled on."""
            put("triage.json", {"round": 1, "review_commit": reviewed, "items": [
                {"finding": "F-1", "disposition": "fix"}, {"finding": "F-99", "disposition": "decline"}]})
            put("responses.json", {"review_commit": reviewed, "items": [
                {"finding": f"F-{k}", "response": "accept"} for k in range(1, n + 1)] + [
                {"finding": "F-98", "response": "contest"}]})
        review = lambda doc=full: self.ur.rework_review(self.task, "U1", u, doc)
        rule = self.ur.params()["unit_loop"]["full_rereview"]
        fixes(rule["min_fixes"])
        self.assertIsNone(review())  # no new commit: evidence-only
        with open(os.path.join(wt, "a.ts"), "a") as fh:
            fh.write("y\n" * rule["over_lines"])
        git("commit", "-qam", "rework")
        self.assertEqual(review()["mode"], "delta", "many fixes in a small rework")
        self.assertIsNone(review(dict(full, mode="delta")))
        with open(os.path.join(wt, "a.ts"), "a") as fh:
            fh.write("z\n")
        git("commit", "-qam", "over the line limit")
        got = review()
        self.assertEqual((got["mode"], got["fixes"], got["lines"], got["full_reviews"]),
                         ("full", rule["min_fixes"], rule["over_lines"] + 1, 1))
        fixes(rule["min_fixes"] - 1)
        self.assertEqual(review()["mode"], "delta", "too few fixes, whatever their severity")
        fixes(rule["min_fixes"])
        put("review-r0.json", dict(full, round=0, commit="e" * 40, findings=[]))
        self.assertEqual(review()["mode"], "delta", "one repeated full review per unit")
        self.assertIn("has had its", review()["why"])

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
        tier = self.ur.session_tier
        for mode in ("build", "rework"):
            self.assertEqual(tier("implementer", mode), "opus")
        for mode in ("polish", "rebase", "respond", "summary"):
            self.assertEqual(tier("implementer", mode), "sonnet")
        self.assertEqual(tier("reviewer", "full"), "opus")
        self.assertEqual(tier("reviewer", "delta", self.ur.SMALL_REWORK), "sonnet")
        self.assertEqual(tier("reviewer", "delta", self.ur.SMALL_REWORK + 1), "opus", "new code in bulk")
        # ISS-13 U2: rework of a polish commit's finding; the full review still covers an ancestor.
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

    def test_a_triage_rerun_on_the_same_review_becomes_the_rounds_archive(self):
        # ISS-6 U5: triage rerun to apply a ruling, and the next delta review exited "rounds collide".
        self.put("review.json", review_doc("U1", findings=("low",)))
        first = {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": FULL_COMMIT,
                 "items": [{"finding": "F-1", "disposition": "fix"}]}
        rerun = dict(first, items=[{"finding": "F-1", "disposition": "decline"}])
        self.put("triage-r1.json", first)
        self.put("triage.json", rerun)
        self.assertEqual(self.ur.delta_prior(self.task, "U1"), (FULL_COMMIT, 1, 2))
        self.assertEqual(self.get("triage-r1.json"), rerun)
        self.assertEqual(self.get(f"triage-r1-{FULL_COMMIT[:12]}.json"), first, "the earlier triage is kept")
        self.put("triage-r1.json", dict(first, review_commit=POLISH_COMMIT))
        with self.assertRaises(SystemExit):
            self.ur.delta_prior(self.task, "U1")

    def test_a_delta_after_a_carried_review_is_over_the_carried_commit_as_the_next_round(self):
        # ISS-6 U1: the polish delta ran as the carried review's round 3, and the gate refused it.
        self.put("review-r3.json", dict(review_doc("U1", mode="delta", prior_commit="c" * 40), round=3))
        carried = dict(review_doc("U1", commit=POLISH_COMMIT, mode="delta", prior_commit="c" * 40), round=3,
                       carried_from=FULL_COMMIT, carried_base="d" * 40)
        self.put("review.json", carried)
        self.assertEqual(self.ur.delta_prior(self.task, "U1"), (POLISH_COMMIT, 3, 4))
        self.assertEqual(self.get(f"review-r3-{POLISH_COMMIT[:12]}.json"), carried)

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

    def test_an_implementer_killed_at_its_limit_counts_when_its_work_is_finished(self):
        # ISS-19 U6, ISS-35 U1: done at HEAD, killed in a last test run that the quality gate repeats.
        subprocess.run(["git", "init", "-q", self.wt], check=True)
        subprocess.run(["git", "-C", self.wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                        "--allow-empty", "-m", "c"], check=True)
        head = subprocess.run(["git", "-C", self.wt, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        a = self.role_fixture("build", None)
        a.role = "implementer"
        run, limit = mock.Mock(wt=self.wt, stem="s", te_from=None, mode="build"), subprocess.TimeoutExpired("x", 1)
        for verdict, dirty, finished in ((None, False, False), ({"status": "done", "commit": head}, False, True),
                                         ({"status": "blocked", "commit": head}, False, False),
                                         ({"status": "done", "commit": "a" * 40}, False, False),
                                         ({"status": "done", "commit": head}, True, False)):
            with self.subTest(verdict=verdict, dirty=dirty):
                if verdict:
                    self.put("verdict.json", verdict)
                if dirty:
                    open(os.path.join(self.wt, "stray"), "w").close()
                self.assertEqual(self.ur.finished_work(a, run, 0), finished)
                if verdict is None:
                    continue
                self.assertFalse(self.ur.finished_work(a, run, time.time() + 60), "an earlier session's verdict")

    def test_nothing_a_session_started_outlives_it(self):
        import sessions
        left = os.path.join(self.tmp.name, "left")
        script = f"import subprocess,sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], " \
                 f"start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); " \
                 f"import os; open({left!r}, 'w').write(os.environ['CL_LOCAL_TEST_CORES'])"
        with mock.patch.object(sessions, "stop_marked", wraps=sessions.stop_marked) as stop:
            sessions.run([sys.executable, "-c", script], self.tmp.name, dict(os.environ))
        with open(left) as fh:
            self.assertEqual(fh.read(), "3")
        said = subprocess.run(["ps", "-Eww", "-axo", "pid=,command="], capture_output=True, text=True, errors="replace").stdout
        self.assertNotIn(stop.call_args[0][0], said)

    def test_a_blocked_implementer_run_exits_with_why(self):
        # ISS-17 U2: the verdict said blocked, the run exited 0, and the next role was started.
        a = self.role_fixture("polish", None)
        a.role = "implementer"
        for mode, status, stops in (("polish", "blocked", True), ("polish", "done", False), ("respond", "blocked", False)):
            self.put("verdict.json", {"status": status, "summary": "index.lock collision"})
            run = mock.Mock(mode=mode)
            check = next(c for applies, c in self.ur.ON_RESULT if c is self.ur.not_blocked)
            applies = next(f for f, c in self.ur.ON_RESULT if c is check)
            if applies(a, run) and stops:
                with self.assertRaises(SystemExit) as e:
                    check(a, run)
                self.assertIn("index.lock collision", str(e.exception))
            else:
                self.assertFalse(stops)
                self.assertFalse(applies(a, run) and check(a, run))

    def test_no_gated_move_off_the_units_branch_or_beside_a_running_gate(self):
        import fcntl
        import transition as t
        git = lambda *argv: subprocess.run(["git", "-C", self.wt, "-c", "user.name=t", "-c", "user.email=t@t", *argv],
                                           check=True, capture_output=True)
        subprocess.run(["git", "init", "-q", self.wt], check=True)
        git("commit", "-q", "--allow-empty", "-m", "c")
        git("checkout", "-q", "-b", "unit")
        u = {"id": "U1", "worktree": self.wt, "branch": "unit"}
        t.settle_worktree(u)
        with open(os.path.join(self.wt, ".git", "delivery-gates.lock"), "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_SH)
            with self.assertRaisesRegex(t.Refused, "a gate still runs"):
                t.settle_worktree(u)
        git("checkout", "-q", "--detach")
        with self.assertRaisesRegex(t.Refused, "not on the unit's branch unit"):
            t.settle_worktree(u)

    def test_triage_rules_on_gate_contests_at_head_and_must_rule_on_each(self):
        subprocess.run(["git", "init", "-q", self.wt], check=True)
        subprocess.run(["git", "-C", self.wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                        "--allow-empty", "-m", "c"], check=True)
        head = subprocess.run(["git", "-C", self.wt, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        cfg = os.path.join(self.tmp.name, "gates.json")
        with open(cfg, "w") as fh:
            json.dump({"contestable": ["fail-proof"]}, fh)
        os.environ["DELIVERY_GATES_CONFIG"] = cfg
        a = self.role_fixture("hygiene", None)
        a.role, a.mode = "triage", "contest"
        with open(os.path.join(self.task, "state.json")) as fh:
            st = json.load(fh)
        st["units"][0]["gates"] = {"fail-proof": {"result": "fail", "commit": head, "at": "2026-12-21T00:00:00Z",
                                                  "detail": "no proof for `reads the live schema`"}}
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(st, fh)
        with self.assertRaises(SystemExit) as e:
            self.role(a)
        self.assertIn("nothing to rule on", str(e.exception))
        self.put("gate-contests.json", {"task_id": "T1", "unit_id": "U1", "items": [
            {"gate": "fail-proof", "commit": head, "claim": "no mutation reaches it", "evidence": "a.test.ts:4"},
            {"gate": "quality", "commit": head, "claim": "not contestable", "evidence": "x"}]})
        with self.assertRaises(SystemExit) as e:
            self.role(a)
        self.assertIn("fail-proof without a ruling", str(e.exception))
        (contest,) = self.task_message()["contests"]
        self.assertEqual((contest["gate"], contest["gate_detail"]), ("fail-proof", "no proof for `reads the live schema`"))
        self.put("gate-rulings.json", {"task_id": "T1", "unit_id": "U1", "items": [
            {"gate": "fail-proof", "commit": head, "ruling": "grant", "reason": "covered by the migration test"}]})
        open(self.log, "w").close()
        self.assertIn("grant-contest", self.role(a))
        with self.assertRaises(SystemExit) as e:
            self.ur.role_mode("implementer", "build", "contest")
        self.assertIn("triage's", str(e.exception))

    def test_local_failure_records_the_first_failing_run_and_polish_is_handed_it(self):
        subprocess.run(["git", "init", "-q", self.wt], check=True)
        subprocess.run(["git", "-C", self.wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                        "--allow-empty", "-m", "c"], check=True)
        head = subprocess.run(["git", "-C", self.wt, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        a = self.role_fixture("polish", "https://github.com/acme/app/pull/42")
        rec = os.path.join(self.dir, "local-failure.json")
        counter = os.path.join(self.tmp.name, "n")
        flaky = [sys.executable, "-c", f"import os,sys;p={counter!r};n=int(open(p).read()) if os.path.exists(p) else 0;"
                 "open(p,'w').write(str(n+1));print('deadlock detected' if n==1 else 'ok');sys.exit(1 if n==1 else 0)"]
        run = lambda *argv: self.ur.main(["local-failure", "--task-dir", self.task, "--unit", "U1", *argv])
        out = io.StringIO()
        with redirect_stdout(out):
            run("--runs", "1", "--", *flaky)
        self.assertIn("nothing recorded", out.getvalue())
        self.assertFalse(os.path.exists(rec))
        with redirect_stdout(out):
            run("--runs", "3", "--", *flaky)
        doc = json.load(open(rec))
        self.assertEqual((doc["commit"], doc["exit"], doc["run"]), (head, 1, 1))
        self.assertIn("deadlock detected", doc["output"])
        a.role, a.mode = "implementer", "polish"
        self.role(a)
        self.assertIn("deadlock detected", self.task_message()["gate_failure"])
        open(os.path.join(self.wt, "dirty"), "w").close()
        with self.assertRaises(SystemExit) as e:
            run("--", *flaky)
        self.assertIn("uncommitted", str(e.exception))

    def test_a_timed_out_local_run_records_both_streams_as_text(self):
        # TimeoutExpired carries bytes even with text=True: the record was one line of b'...' and no stderr.
        subprocess.run(["git", "init", "-q", self.wt], check=True)
        subprocess.run(["git", "-C", self.wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                        "--allow-empty", "-m", "c"], check=True)
        self.role_fixture("polish", None)
        hang = [sys.executable, "-c", "import sys,time;print('first');print('second',flush=True);"
                "print('lock wait',file=sys.stderr,flush=True);time.sleep(30)"]
        with mock.patch.object(self.ur, "LOCAL_TIMEOUT", 2), redirect_stdout(io.StringIO()):
            self.ur.main(["local-failure", "--task-dir", self.task, "--unit", "U1", "--", *hang])
        doc = json.load(open(os.path.join(self.dir, "local-failure.json")))
        self.assertIsNone(doc["exit"])
        self.assertEqual(doc["output"].splitlines(), ["timed out after 2s", "first", "second", "lock wait"])

    def test_a_sandboxed_role_writes_only_its_own_unit_and_the_worktree(self):
        # 795 role runs, 1817 denials, ~93% shell syntax: listed roles run Bash in the OS sandbox instead.
        real = self.ur.params()
        os.makedirs(os.path.join(self.task, "units", "U2"))
        open(os.path.join(self.task, "plan.md"), "w").close()
        for roles, sandboxed in (([], False), (["reviewer"], True)):
            a = self.role_fixture("review", None)
            open(self.log, "w").close()
            with mock.patch.object(self.ur, "params", lambda: dict(real, sandbox=dict(real.get("sandbox") or {},
                                                                                       roles=roles))):
                self.role(a)
            (call,) = self.calls("launcher")
            argv = call["argv"]
            self.assertEqual("--settings" in argv, sandboxed)
            self.assertEqual(json.loads(argv[-1].split("\n", 1)[1]).get("sandboxed", False), sandboxed)
            if not sandboxed:
                continue
            cfg = json.load(open(argv[argv.index("--settings") + 1]))["sandbox"]
            self.assertTrue(cfg["enabled"] and cfg["autoAllowBashIfSandboxed"] and cfg["failIfUnavailable"])
            self.assertFalse(cfg["allowUnsandboxedCommands"])
            deny = cfg["filesystem"]["denyWrite"]
            for path in (self.ur.PLUGIN, "state.json", "plan.md", os.path.join("units", "U2"),
                         os.path.join("units", "U1", "runs"), os.path.join("units", "U1", "test-engineer-runs.json")):
                self.assertTrue(any(d.endswith(path) for d in deny), path)
            self.assertFalse(any(d.endswith(os.path.join("units", "U1")) for d in deny), "its own unit stays writable")
            # ISS-10 U7: tsx's IPC pipe in the sandbox temp dir, which the repo's pre-commit hook needs
            self.assertIn(f"/tmp/claude-{os.getuid()}", cfg["network"]["allowUnixSockets"])
            self.assertNotIn("allowAllUnixSockets", cfg["network"])
            self.assertLess(argv.index("--settings"), argv.index("--"))

    def test_tests_first_tests_cut_after_the_build_are_restored_before_hygiene(self):
        # ISS-10 U3: hygiene deleted a tests-first file as a duplicate and cut an assertion from another.
        g = lambda *argv: subprocess.run(["git", "-C", self.wt, "-c", "user.name=t", "-c", "user.email=t@t", *argv],
                                         check=True, capture_output=True, text=True).stdout.strip()
        put = lambda rel, text: open(os.path.join(self.wt, rel), "w").write(text)
        subprocess.run(["git", "init", "-q", self.wt], check=True)
        g("commit", "-q", "--allow-empty", "-m", "base")
        start = g("rev-parse", "HEAD")
        put("a.test.ts", "import x from './x'\nexpect(x).toBe(1)\nexpect(x).toBe(2)\n")
        put("b.test.ts", "expect(y).toBe(3)\n")
        g("add", "-A"); g("commit", "-q", "-m", "tests first")
        first = g("rev-parse", "HEAD")
        put("a.test.ts", "import x from './y'\nexpect(x).toBe(1)\nexpect(x).toBe(2)\n")  # the build's own edit
        put("x.ts", "export default 1\n")
        g("add", "-A"); g("commit", "-q", "-m", "build")
        put("a.test.ts", "import x from './y'\nexpect(x).toBe(1)\n")
        os.remove(os.path.join(self.wt, "b.test.ts"))
        g("add", "-A"); g("commit", "-q", "-m", "prune")
        self.put("test-engineer-runs.json", [{"mode": "first", "from": start, "to": first}])
        with mock.patch.object(self.ur, "state", lambda _t: {"task_id": "iss-1"}):
            self.assertEqual(self.ur.restore_tests_first(self.task, "U1", self.wt), ["a.test.ts", "b.test.ts"])
            self.assertEqual(open(os.path.join(self.wt, "a.test.ts")).read(),
                             "import x from './y'\nexpect(x).toBe(1)\nexpect(x).toBe(2)\n", "the build's edit stays")
            self.assertEqual(open(os.path.join(self.wt, "b.test.ts")).read(), "expect(y).toBe(3)\n")
            self.assertEqual(g("status", "--porcelain"), "")
            self.assertEqual(self.ur.restore_tests_first(self.task, "U1", self.wt), [], "nothing left to restore")
            self.assertEqual(sorted(self.ur.tests_first(self.task, "U1", self.wt)), ["a.test.ts", "b.test.ts"])

    def test_a_renamed_tests_first_file_is_followed(self):
        # ISS-17 U2: a review finding renamed one, and the old copy came back beside it.
        g = lambda *argv: subprocess.run(["git", "-C", self.wt, "-c", "user.name=t", "-c", "user.email=t@t", *argv],
                                         check=True, capture_output=True, text=True).stdout.strip()
        put = lambda rel, text: open(os.path.join(self.wt, rel), "w").write(text)
        restore = lambda: self.ur.restore_tests_first(self.task, "U1", self.wt)
        body = "import x from './x'\n// one\n// two\n// three\nexpect(x).toBe(1)\nexpect(x).toBe(2)\n"
        subprocess.run(["git", "init", "-q", self.wt], check=True)
        g("commit", "-q", "--allow-empty", "-m", "base")
        start = g("rev-parse", "HEAD")
        put("a.test.ts", body)
        g("add", "-A"); g("commit", "-q", "-m", "tests first")
        self.put("test-engineer-runs.json", [{"mode": "first", "from": start, "to": g("rev-parse", "HEAD")}])
        with mock.patch.object(self.ur, "state", lambda _t: {"task_id": "iss-1"}):
            g("mv", "a.test.ts", "b.test.ts"); g("commit", "-q", "-m", "rename")
            self.assertEqual(restore(), [])
            put("b.test.ts", body.replace("expect(x).toBe(2)\n", "")); g("commit", "-qam", "cut")
            self.assertEqual(restore(), ["b.test.ts"], "a cut is restored under the new name")
            self.assertEqual(open(os.path.join(self.wt, "b.test.ts")).read(), body)
            g("mv", "b.test.ts", "b.test-db.ts"); g("commit", "-q", "-m", "a name no test run collects")
            self.put("verdict.json", {"test_edits": [{"file": "b.test-db.ts"}]})
            self.assertEqual(restore(), [], "listed under its new name")
            self.put("verdict.json", {"test_edits": []})
            hook = os.path.join(self.wt, ".git", "hooks", "pre-commit")
            os.makedirs(os.path.dirname(hook), exist_ok=True)
            with open(hook, "w") as fh:
                fh.write("#!/bin/sh\necho typecheck failed >&2\nexit 1\n")
            os.chmod(hook, 0o755)
            with self.assertRaisesRegex(SystemExit, "typecheck failed"):
                restore()
            self.assertEqual(g("status", "--porcelain"), "", "a refused restore leaves nothing behind")
            os.unlink(hook)
            self.assertEqual(restore(), ["b.test.ts"], "not listed: the test comes back")

    def test_a_test_engineer_session_outside_its_scope_is_reset_before_anything_builds_on_it(self):
        # ISS-10 U4: tests first added production stubs through the shell, which the file-tool hook never sees.
        g = lambda *argv: subprocess.run(["git", "-C", self.wt, "-c", "user.name=t", "-c", "user.email=t@t", *argv],
                                         check=True, capture_output=True, text=True).stdout.strip()
        put = lambda rel, text: open(os.path.join(self.wt, rel), "w").write(text)
        subprocess.run(["git", "init", "-q", self.wt], check=True)
        put("x.ts", "export const a = 1;\n")
        g("add", "-A"); g("commit", "-q", "-m", "base")
        base = g("rev-parse", "HEAD")
        put("a.test.ts", "expect(a).toBe(1)\n")
        g("add", "-A"); g("commit", "-q", "-m", "tests first")
        ok = g("rev-parse", "HEAD")
        self.put("test-engineer-runs.json", [{"mode": "first", "from": base, "to": ok}])
        self.assertEqual(self.ur.out_of_scope(self.task, "U1", self.wt, base, base), [], "test code only")
        self.assertEqual(g("rev-parse", "HEAD"), ok)
        put("x.ts", "export const a = 1;\nexport const b = z.never();\n")
        put("b.test.ts", "expect(b).toBe(2)\n")
        g("add", "-A"); g("commit", "-q", "-m", "tests first with a stub")
        bad = g("rev-parse", "HEAD")
        runs = [{"mode": "first", "from": base, "to": ok}, {"mode": "first", "from": ok, "to": bad}]
        self.put("test-engineer-runs.json", runs)
        put("left.txt", "untracked\n")
        problems = self.ur.out_of_scope(self.task, "U1", self.wt, base, ok)
        self.assertTrue(any("changed production file x.ts" in p for p in problems), problems)
        self.assertEqual(g("rev-parse", "HEAD"), ok)
        self.assertEqual(g("status", "--porcelain"), "")
        self.assertEqual(json.load(open(os.path.join(self.task, "units", "U1", "test-engineer-runs.json"))), runs[:1])

    def test_a_role_session_reaches_only_the_units_own_database(self):
        # ISS-10 U3: the test engineer was denied every command that set DATABASE_URL, so nothing was proved.
        cfg = {"repo": {"unit_database": {"env_key": "DATABASE_URL"}}}
        url = "postgresql://u@localhost:5432/delivery_t1_u1"
        with mock.patch.object(self.ur, "params", lambda: cfg), \
                mock.patch.object(self.ur, "db_urls", lambda *a, **k: ("delivery_t1_u1", "", url, "")):
            env = {"DATABASE_URL": "postgresql://u@localhost:5432/closedloop_ai"}
            self.ur.database_env(self.task, "U1", env)
            self.assertNotIn("DATABASE_URL", env, "no unit database: the shared one is never handed on")
            self.put("database.json", {"name": "delivery_t1_u1", "env_files": []})
            self.ur.database_env(self.task, "U1", env)
            self.assertEqual(env["DATABASE_URL"], url)

    def test_summary_mode_rewrites_only_the_pr_summary_of_an_open_pr(self):
        # ISS-6 #17: a reviewer's thread on Breaking changes had no path at merge (no implementer, no polish).
        subprocess.run(["git", "init", "-q", self.wt], check=True)
        subprocess.run(["git", "-C", self.wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                        "--allow-empty", "-m", "c"], check=True)
        verdict = {"task_id": "T1", "unit_id": "U1", "status": "done", "summary": "s",
                   "pr_summary": {"why": "w", "highlights": ["h"]}}
        a = self.role_fixture("merge", "https://github.com/acme/app/pull/42")
        a.role, a.mode = "implementer", "summary"
        vpath = os.path.join(self.dir, "verdict.json")
        edit = r'''#!/usr/bin/env python3
import json, os, sys
open(os.environ["FAKE_VERDICT"] + ".msg", "w").write(sys.argv[-1])
p = os.environ["FAKE_VERDICT"]
v = json.load(open(p))
if not os.environ.get("FAKE_NO_BREAKING"):
    v["pr_summary"]["breaking_changes"] = "None."
if os.environ.get("FAKE_TOO_MUCH"):
    v["summary"] = "rewritten"
json.dump(v, open(p, "w"))
print(json.dumps({"num_turns": 1, "total_cost_usd": 0, "result": "ok"}))
'''
        os.environ["FAKE_VERDICT"] = vpath
        self.put("triage-r3.json", {"round": 3, "review_commit": FULL_COMMIT, "items": [
            {"finding": "pr-thread-9", "disposition": "fix", "reason": "r",
             "evidence": "pr_summary.breaking_changes: say the filtered group header rule"},
            {"finding": "pr-thread-8", "disposition": "fix", "reason": "r", "evidence": "a.ts:3"}]})
        for too_much in ("", "1"):
            self.put("verdict.json", verdict)
            os.environ["FAKE_TOO_MUCH"] = too_much
            self.ur.LAUNCHER = executable(os.path.join(self.tmp.name, "bin", "edit-launcher"), edit)
            if too_much:
                with self.assertRaises(SystemExit) as e:
                    self.role(a)
                self.assertIn("changed more than verdict.json's pr_summary", str(e.exception))
                self.assertEqual(self.get("verdict.json"), verdict, "restored")
            else:
                self.assertIn("pr_summary rewritten", self.role(a))
                # ISS-6 U1: triage ruled what the description must say, and no summary run was told.
                msg = json.loads(open(vpath + ".msg").read().split("\n", 1)[1])
                self.assertEqual(msg["description_fixes"], [{"finding": "pr-thread-9", "evidence":
                                 "pr_summary.breaking_changes: say the filtered group header rule"}])
                self.assertEqual(self.get("verdict.json")["pr_summary"]["breaking_changes"], "None.")
            (meta,) = [os.path.join(self.dir, "runs", n) for n in os.listdir(os.path.join(self.dir, "runs"))
                       if n.startswith("implementer-summary") and n.endswith(".meta.json")]
            with open(meta) as fh:
                self.assertEqual(json.load(fh)["description_fixes"], [] if too_much else ["pr-thread-9"])
            os.remove(meta)
        os.environ.pop("FAKE_TOO_MUCH")
        self.put("verdict.json", verdict)
        os.environ["FAKE_NO_BREAKING"] = "1"  # ISS-6 U2: the first summary run left it out
        try:
            with self.assertRaises(SystemExit) as e:
                self.role(a)
        finally:
            os.environ.pop("FAKE_NO_BREAKING")
        self.assertIn("left pr_summary.breaking_changes empty", str(e.exception))
        self.assertEqual(self.get("verdict.json"), verdict, "restored")
        with self.assertRaises(SystemExit):
            self.ur.role_mode("implementer", "build", "summary")

    def test_evidence_mode_rewrites_only_the_evidence_and_is_rechecked_in_polish(self):
        # ISS-46 U1: the runs were repeated at the final commit, and no route could correct the ledger's words.
        a, head, review = self.back_from_rework()
        verdict = {"task_id": "T1", "unit_id": "U1", "criteria": [{"id": "AC-1", "claim": "met", "evidence": "old run"}],
                   "assumptions": [{"id": "A-1", "text": "old", "impact": "low"}], "summary": "s"}
        edit = '''#!/usr/bin/env python3
import json, os
p = os.environ["FAKE_VERDICT"]
v = json.load(open(p))
exec(os.environ["FAKE_EDIT"])
json.dump(v, open(p, "w"))
print(json.dumps({"num_turns": 1, "total_cost_usd": 0, "result": "ok"}))
'''
        launcher, st = self.ur.LAUNCHER, self.ur.state(self.task)

        def at(status):
            st["units"][0]["status"] = status
            with open(os.path.join(self.task, "state.json"), "w") as fh:
                json.dump(st, fh)
        at("merge")
        a.role, a.mode, a.facts = "implementer", "evidence", None
        with self.assertRaises(SystemExit) as e:
            self.role(a)
        self.assertIn("needs --facts", str(e.exception))
        a.facts = "AC-1: run.log at HEAD"
        self.ur.LAUNCHER = executable(os.path.join(self.tmp.name, "bin", "evidence-launcher"), edit)
        os.environ["FAKE_VERDICT"] = os.path.join(self.dir, "verdict.json")
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("FAKE_VERDICT", "FAKE_EDIT")])
        with mock.patch.object(self.ur, "validate", lambda kind, doc: ([], [])):
            for change, why in (("v['criteria'][0]['claim'] = 'not_met'", "changed more"), ("v['summary'] = 'x'", "changed more"),
                                ("v['criteria'].pop()", "changed more"), ("pass", "changed nothing")):
                self.put("verdict.json", verdict)
                os.environ["FAKE_EDIT"] = change
                with self.subTest(change=change), self.assertRaises(SystemExit) as e:
                    self.role(a)
                self.assertIn(why, str(e.exception))
                self.assertEqual(self.get("verdict.json"), verdict, "restored")
                self.assertIsNone(self.get("evidence-refresh.json"))
            os.environ["FAKE_EDIT"] = "v['criteria'][0]['evidence'] = 'new run'; v['assumptions'][0]['text'] = 'new'"
            self.role(a)
            # At polish too: the review of HEAD found a criterion unmet only for its evidence (ISS-18).
            at("polish")
            self.put("verdict.json", verdict)
            os.remove(os.path.join(self.dir, "evidence-refresh.json"))
            self.role(a)
            at("rework")
            with self.assertRaises(SystemExit) as e:
                self.role(a)
            self.assertIn("at polish or merge", str(e.exception))
        refresh = self.get("evidence-refresh.json")
        self.assertEqual((refresh["commit"], refresh["round"]), (head, 1))
        at("polish")
        self.put("triage.json", dict(self.get("triage.json"), items=[]))
        self.ur.LAUNCHER, a.role, a.mode = launcher, "reviewer", None
        self.role(a)
        msg = self.task_message()
        self.assertEqual((msg["mode"], msg["round"], msg["prior_commit"], msg["prior_review"]),
                         ("acceptance", 2, head, "units/U1/review-r1.json"))

    def test_a_fix_of_the_ledgers_words_is_rechecked_without_a_commit(self):
        """ISS-17 U6: the finding asked only for verdict.json text, and a commit would have staled its timings."""
        a, head, review = self.back_from_rework()
        path = os.path.join(self.task, "state.json")
        with open(path) as fh:
            st = json.load(fh)
        st["units"][0]["status"] = "polish"
        with open(path, "w") as fh:
            json.dump(st, fh)
        fix = self.get("triage.json")
        launcher, vpath = self.ur.LAUNCHER, os.path.join(self.dir, "verdict.json")
        fake = '''#!/usr/bin/env python3
import json, os
v = json.load(open(os.environ["FAKE_VERDICT"]))
v.update(json.loads(os.environ["FAKE_EDIT"]))
json.dump(v, open(os.environ["FAKE_VERDICT"], "w"))
print(json.dumps({"num_turns": 1, "total_cost_usd": 0, "result": "ok"}))
'''
        polish = executable(os.path.join(self.tmp.name, "bin", "polish-launcher"), fake)
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("FAKE_VERDICT", "FAKE_EDIT")])
        os.environ["FAKE_VERDICT"] = vpath

        def implement(edit, triage=fix):
            self.put("triage.json", triage)
            self.put("verdict.json", {"task_id": "T1", "unit_id": "U1", "status": "done", "summary": "old", "commit": "x"})
            os.environ["FAKE_EDIT"] = json.dumps(edit)
            self.ur.LAUNCHER, a.role, a.mode = polish, "implementer", "polish"
            self.role(a)
            self.ur.LAUNCHER, a.role, a.mode = launcher, "reviewer", None
        thread = dict(fix, items=fix["items"] + [dict(fix["items"][0], finding="pr-thread-1")])
        for edit, triage in (({"commit": head}, fix), ({"summary": "new"}, thread)):
            implement(edit, triage)
            self.assertIsNone(self.get("evidence-refresh.json"))
            with self.assertRaises(SystemExit) as e:
                self.role(a)
            self.assertIn("owed at HEAD", str(e.exception))
        implement({"summary": "new"})
        u = self.ur.unit(self.task, "U1")
        self.assertIn("not re-checked", self.ur.unsettled(self.task, u, head))
        self.role(a)
        msg = self.task_message()
        self.assertEqual((msg["mode"], msg["round"], [f["finding"] for f in msg["fixes"]]), ("acceptance", 2, ["F-1"]))
        # The re-check kept the finding: it needs code, so no review runs again before a commit.
        self.put("review.json", dict(review, round=2, mode="acceptance", prior_commit=head))
        self.put("triage.json", dict(fix, round=2))
        with self.assertRaises(SystemExit) as e:
            self.role(a)
        self.assertIn("owed at HEAD", str(e.exception))

    def test_delta_review_at_merge_reads_the_pr_threads_not_the_triage(self):
        self.role(self.role_fixture("merge", "https://github.com/acme/app/pull/42"))
        msg = self.task_message()
        self.assertEqual(msg["mode"], "delta")
        self.assertEqual(msg["pr_threads"], "units/U1/pr-threads.json")
        self.assertNotIn("prior_triage", msg)
        self.assertEqual(len(self.get("pr-threads.json")["threads"]), 2)

    def test_a_role_reads_the_operator_answers_on_its_unit_only(self):
        """ISS-34 U1: the operator kept the load error, and triage had no way to learn it."""
        answered = os.path.join(self.task, "inbox", "answered")
        os.makedirs(answered)
        for subject, answer in (("U1:question:skew", "Keep the load error"), ("U2:question:other", "No")):
            with open(os.path.join(answered, subject.replace(":", "-") + ".json"), "w") as fh:
                json.dump({"subject": subject, "question": "What then?", "answer": answer}, fh)
        self.role(self.role_fixture("polish", None))
        self.assertEqual(self.task_message()["operator_rulings"],
                         [{"subject": "U1:question:skew", "question": "What then?", "answer": "Keep the load error"}])

    def test_a_role_is_told_which_requirements_the_operator_changed(self):
        self.role(self.role_fixture("polish", None))
        self.assertNotIn("requirement_rulings", self.task_message())
        os.makedirs(os.path.join(self.task, "requirements"), exist_ok=True)
        row = {"issue": "ISS-7", "edits": [{"old": "300 ms", "new": "500 ms"}], "by": "kris", "ruling": "500 is fine",
               "at": "2026-12-29T00:00:00Z", "sha256": "x"}
        with open(os.path.join(self.task, "requirements", "rulings.json"), "w") as fh:
            json.dump({"rulings": [row]}, fh)
        self.role(self.role_fixture("polish", None))
        msg = json.loads(self.calls("launcher")[-1]["argv"][-1].split("\n", 1)[1])["requirement_rulings"]
        self.assertEqual(msg["rulings"][0]["edits"], row["edits"])

    def test_a_role_is_told_which_rule_files_main_changed_since_the_branch_forked(self):
        """ISS-35 U1: triage declined a request on a rule main had replaced after the branch forked."""
        a = self.role_fixture("polish", None)
        g = lambda *argv: subprocess.run(["git", "-C", self.wt, "-c", "user.name=t", "-c", "user.email=t@t", *argv],
                                         check=True, capture_output=True, text=True).stdout.strip()

        def message():
            self.role(a)
            return json.loads(self.calls("launcher")[-1]["argv"][-1].split("\n", 1)[1])
        self.assertNotIn("newer_rules", message(), "no origin to compare with")

        def write(path, text):
            os.makedirs(os.path.dirname(os.path.join(self.wt, path)), exist_ok=True)
            with open(os.path.join(self.wt, path), "w") as fh:
                fh.write(text)
            g("add", path)
            g("commit", "-qm", path)
        subprocess.run(["git", "init", "-q", self.wt], check=True)
        write("AGENTS.md", "old\n")
        head = g("rev-parse", "HEAD")
        branch = g("rev-parse", "--abbrev-ref", "HEAD")
        g("checkout", "-q", "-b", "mains")
        for path in ("AGENTS.md", "apps/web/CLAUDE.md", "apps/web/page.ts"):
            write(path, "new\n")
        tip = g("rev-parse", "HEAD")
        remote = os.path.join(self.tmp.name, "origin.git")
        subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
        g("remote", "add", "origin", remote)
        g("push", "-q", "origin", f"{head}:refs/heads/main")
        g("checkout", "-q", branch)
        self.assertNotIn("newer_rules", message(), "main has not moved")
        g("push", "-q", remote, f"{tip}:refs/heads/main")  # only a fetch shows it
        newer = message()["newer_rules"]
        self.assertEqual(newer["files"], ["AGENTS.md", "apps/web/CLAUDE.md"])
        self.assertIn(f"git show {tip}:<file>", newer["how"])

    def test_delta_review_of_a_polish_commit_reads_the_triage(self):
        self.role(self.role_fixture("polish", "https://github.com/acme/app/pull/42"))
        msg = self.task_message()
        self.assertEqual(msg["prior_triage"], "units/U1/triage-r1.json")
        self.assertNotIn("pr_threads", msg)
        self.assertEqual(self.calls("gh"), [])

    def test_fixes_owed_at_head_go_to_the_implementer_and_hold_the_review(self):
        # ISS-6 U3: polish acted only on triage's fix items, made no commit for the three findings the
        # implementer accepted, and a second delta review of the same commit approved with none.
        g = lambda *argv: subprocess.run(["git", "-C", self.wt, "-c", "user.name=t", "-c", "user.email=t@t", *argv],
                                         check=True, capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "init", "-q", self.wt], check=True)
        g("commit", "-q", "--allow-empty", "-m", "reviewed")
        head = g("rev-parse", "HEAD")
        a = self.role_fixture("polish", "https://github.com/acme/app/pull/42")
        with open(os.path.join(self.task, "state.json")) as fh:
            st = json.load(fh)
        st["history"] = [{"unit": "U1", "from": "merge", "to": "polish"}, {"unit": "U1", "from": "polish",
                                                                         "to": "triage"},
                         {"unit": "U1", "from": "triage", "to": "polish"}]
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(st, fh)
        self.put("review.json", review_doc("U1", commit=head, findings=("medium", "low"), mode="delta",
                                           prior_commit="c" * 40))
        self.put("responses.json", {"review_commit": head, "items": [{"finding": "F-1", "response": "accept"},
                                                                      {"finding": "F-2", "response": "contest"}]})
        self.put("triage.json", {"round": 2, "review_commit": head, "items": [
            {"finding": "F-2", "disposition": "fix"}, {"finding": "pr-thread-9", "disposition": "fix"}]})
        with self.assertRaises(SystemExit) as e:
            self.role(a)
        self.assertIn("3 fix(es) owed at HEAD", str(e.exception))
        self.assertEqual(self.calls("launcher"), [], "no review of the same commit")
        a.role = "implementer"
        self.role(a)
        msg = self.task_message()
        self.assertEqual([(f["finding"], f["source"], f.get("pr_thread")) for f in msg["fixes"]],
                         [("F-1", "accepted", None), ("F-2", "triage", False), ("pr-thread-9", "triage", True)])
        self.assertTrue(msg["from_merge"], "a polish triage reopened after merge -> polish still answers the PR")
        g("commit", "-q", "--allow-empty", "-m", "polish")
        open(self.log, "w").close()
        a.role = "reviewer"
        self.role(a)
        self.assertEqual([f["finding"] for f in self.task_message()["fixes"]], ["F-1", "F-2", "pr-thread-9"],
                         "the delta review checks each fix owed where the polish started")

    def responder(self, items, commit=FULL_COMMIT):
        """A launcher whose session writes responses.json with `items`."""
        doc = {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": commit, "items": items}
        self.ur.LAUNCHER = executable(os.path.join(self.tmp.name, "bin", "responder"), f"""#!/usr/bin/env python3
import json
json.dump({doc!r}, open({os.path.join(self.dir, "responses.json")!r}, "w"))
print(json.dumps({{"num_turns": 1, "total_cost_usd": 0, "result": "ok"}}))
""")

    def test_a_respond_run_leaves_valid_answers_or_none(self):
        # ISS-33 U1: accepts without `evidence` failed triage, and were then archived as the round's answers.
        a = self.role_fixture("triage", None)
        a.role, a.mode = "implementer", "respond"
        self.responder([{"finding": "F-1", "response": "accept"}])
        self.role(a)
        self.assertEqual(self.get("responses.json")["items"],
                         [{"finding": "F-1", "response": "accept", "reason": "", "evidence": ""}])
        self.responder([{"finding": "F-1", "response": "contest", "reason": "r"}])
        with self.assertRaises(SystemExit) as e:
            self.role(a)
        self.assertIn("items[0].evidence: missing", str(e.exception))
        names = os.listdir(self.dir)
        self.assertNotIn("responses.json", names)
        self.assertEqual(len([n for n in names if n.startswith("rejected-responses-")]), 1)
        self.assertEqual(self.get("responses-r1.json")["items"][0]["response"], "accept", "the valid one is kept")
        self.responder([], commit=POLISH_COMMIT)
        with self.assertRaises(SystemExit) as e:
            self.role(a)
        self.assertIn("not the current one", str(e.exception))

    def test_a_respond_run_keeps_the_answers_it_replaces(self):
        # ISS-6 U3: the next respond run overwrote the round that accepted F-13, and scope-check lost the remedy.
        a = self.role_fixture("triage", None)
        a.role, a.mode = "implementer", "respond"
        self.responder([{"finding": "F-1", "response": "contest", "reason": "r", "evidence": "e"}])
        old = {"task_id": "T1", "unit_id": "U1", "round": 2, "review_commit": POLISH_COMMIT,
               "items": [{"finding": "F-13", "response": "accept"}]}
        self.put("responses.json", old)
        self.role(a)
        self.assertEqual(self.get("responses-r2.json"), old)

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
        # ISS-11 U1: the rework added only e2e evidence, and a second /code-review:deep ($5.46) re-reviewed it.
        a, head, review = self.back_from_rework()
        self.role(a)
        msg = self.task_message()
        self.assertEqual((msg["mode"], msg["round"], msg["prior_commit"]), ("acceptance", 2, head))
        self.assertEqual((msg["prior_review"], msg["prior_triage"]),
                         ("units/U1/review-r1.json", "units/U1/triage-r1.json"))
        (call,) = self.calls("launcher")
        self.assertEqual(call["argv"][call["argv"].index("--model") + 1], self.ur.params()["models"]["sonnet"])
        self.assertEqual(self.get("review-r1.json"), review)
        self.assertEqual(self.ur.session_tier("reviewer", "acceptance"), "sonnet")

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

    def back_from_delta_rework(self):
        """The unit back at review from a rework that changed only evidence, after a delta review (round 2) of HEAD
        over the full review (round 1) of the commit before it."""
        a, first, full = self.back_from_rework()
        self.put("review-r1.json", full)
        self.git("commit", "-q", "--allow-empty", "-m", "rework")
        head = self.git("rev-parse", "HEAD")
        delta = dict(full, round=2, commit=head, mode="delta", prior_commit=first)
        self.put("review.json", delta)
        self.put("responses.json", {"task_id": "T1", "unit_id": "U1", "round": 2, "review_commit": head,
                                    "items": [{"finding": "F-1", "response": "accept", "reason": "", "evidence": ""}]})
        self.put("triage.json", {"task_id": "T1", "unit_id": "U1", "round": 2, "review_commit": head, "items": []})
        return a, first, head, delta

    def test_an_evidence_only_rework_after_a_delta_review_gets_an_acceptance_recheck(self):
        # ISS-18 U2: the finding was the operator's to decide; the owed fix refused every review of the commit.
        a, first, head, delta = self.back_from_delta_rework()
        self.role(a)
        msg = self.task_message()
        self.assertEqual((msg["mode"], msg["round"], msg["prior_commit"], msg["prior_review"]),
                         ("acceptance", 3, head, "units/U1/review-r2.json"))
        self.assertEqual(self.get("review-r2.json"), delta)
        self.assertEqual(self.get("responses-r2.json")["items"][0]["finding"], "F-1")

    def test_code_after_a_recheck_over_a_delta_is_reviewed_over_the_full_review(self):
        a, first, head, delta = self.back_from_delta_rework()
        self.role(a)
        recheck = dict(delta, round=3, mode="acceptance", prior_commit=head, findings=[], verdict="approve")
        self.put("review.json", recheck)
        self.assertEqual(self.ur.owed_fixes(self.task, "U1", head), [], "evidence settled the accepted finding")
        self.put("review.json", dict(recheck, findings=delta["findings"]))
        self.assertEqual([o["finding"] for o in self.ur.owed_fixes(self.task, "U1", head)], ["F-1"])
        self.put("review.json", recheck)
        self.git("commit", "-q", "--allow-empty", "-m", "more")
        os.remove(self.log)
        self.role(a)
        msg = self.task_message()
        self.assertEqual((msg["mode"], msg["round"], msg["prior_commit"], msg["prior_review"]),
                         ("delta", 4, first, "units/U1/review-r1.json"))
        self.put("review.json", dict(delta, round=4, commit=self.git("rev-parse", "HEAD")))
        self.assertEqual(self.ur.delta_prior(self.task, "U1"), (first, 1, 4), "a delta after that keeps its basis")

    def test_a_recheck_of_a_second_delta_of_the_round_keeps_both(self):
        # A delta after a delta reuses its round, so round 2's archive already holds the first one.
        a, first, head, delta = self.back_from_delta_rework()
        older = dict(delta, commit=first)
        old_triage = dict(self.get("triage.json"), review_commit=first)
        self.put("review-r2.json", older)
        self.put("triage-r2.json", old_triage)
        self.role(a)
        self.assertEqual(self.get("review-r2.json"), delta)
        self.assertEqual(self.get(f"review-r2-{first[:12]}.json"), older)
        self.assertEqual(self.get(f"triage-r2-{first[:12]}.json"), old_triage)
        self.assertEqual(self.task_message()["prior_review"], "units/U1/review-r2.json")

    def test_new_code_from_rework_gets_a_full_review(self):
        a, head, _ = self.back_from_rework()
        self.git("commit", "-q", "--allow-empty", "-m", "rework")
        self.role(a)
        self.assertEqual(self.task_message()["mode"], "full")
        # The round-1 review is kept, and the new full review runs as round 2 (ISS-13 U2: a full review after
        # a rebase defaulted to round 1 again and collided with round 1's archive).
        self.assertEqual(self.get("review-r1.json")["commit"], head)
        self.assertEqual(self.task_message()["round"], 2)
        a.mode = "acceptance"
        with self.assertRaises(SystemExit) as e:
            self.role(a)
        self.assertIn("the rework changed code, so it gets a full or a delta review", str(e.exception))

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

    def test_a_stacked_branch_is_rebased_once_the_unit_under_it_merged_as_a_squash(self):
        # ISS-14 U13: its remote branch still held U7's commits, which main has only as one squash.
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        origin, wt = os.path.join(self.tmp.name, "origin.git"), os.path.join(self.tmp.name, "stack")
        run = lambda *argv: subprocess.run(["git", *argv], cwd=wt if os.path.isdir(wt) else self.tmp.name, check=True,
                                           capture_output=True, text=True, env=env).stdout.strip()
        commit = lambda text: (run("commit", "-q", "--allow-empty", "-m", text), run("rev-parse", "HEAD"))[1]
        run("init", "-q", "--bare", origin)
        run("clone", "-q", origin, wt)
        old = commit("m1")
        run("checkout", "-q", "-b", "u")
        commit("parent a")
        parent = commit("parent b")
        commit("unit work")
        run("push", "-q", "origin", "u")
        run("checkout", "-q", "--detach", old)
        new = commit("parent, squashed")
        run("checkout", "-q", "-B", "u")
        commit("unit work")
        units = [{"id": "U7", "status": "reconciled", "base": old, "head": parent},
                 {"id": "U13", "status": "merge", "stacked_on": "U7", "base": new, "head": None}]
        self.assertFalse(self.ur.rebased(wt, "u", new))
        self.assertTrue(self.ur.rebased(wt, "u", new, self.ur.merged_below({"units": units}, units[1])))
        units[0]["status"] = "merge"
        self.assertEqual(self.ur.merged_below({"units": units}, units[1]), [], "an open parent's commits still count")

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

    def github_rebase(self, new, old, extra=None):
        """origin/u as GitHub leaves it: the unit's commits rebased onto `new` under other ids, u itself untouched."""
        self.git("push", "-q", "origin", "u")
        self.git("checkout", "-q", "-b", "gh", "u")
        self.git("rebase", "-q", "--onto", new, old)
        self.git("commit", "-q", "--amend", "--no-edit", "--date=2026-01-02T00:00:00Z")
        if extra:
            self.git("commit", "-q", "--allow-empty", "-m", extra)
        self.git("push", "-q", "-f", "origin", "gh:u")
        theirs = self.git("rev-parse", "gh")
        self.git("checkout", "-q", "u")
        self.git("update-ref", "refs/remotes/origin/u", "u")  # this checkout has not seen it yet
        return theirs

    def test_a_branch_github_already_rebased_is_taken_as_it_is(self):
        # ISS-14 U13: GitHub rebased the stack when the PR below merged; a second rebase would push new ids again.
        a, old, head, new = self.rebase_unit({"b_ts": "main\n"})
        theirs = self.github_rebase(new, old)
        self.git("checkout", "-q", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "m3")  # main moved on since
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "u")
        self.assertIn("nothing to push", self.quiet(self.ur.cmd_rebase, a))
        self.assertEqual((self.git("rev-parse", "HEAD"), self.git("branch", "--show-current")), (theirs, "u"))
        rec = self.get("rebase.json")
        self.assertEqual((rec["old_head"], rec["onto"], rec["new_head"], rec["finished"]), (head, new, theirs, True))
        self.assertEqual(self.recorded, [("rebased", self.task, "--unit", "U1")])

    def test_githubs_rebase_onto_a_replaced_parent_head_is_not_taken(self):
        a, old, head, new = self.rebase_unit({"b_ts": "main\n"})
        theirs = self.github_rebase(new, old)
        self.git("checkout", "-q", "main")
        self.git("commit", "-q", "--amend", "-m", "m2 pushed again")
        self.git("push", "-q", "-f", "origin", "main")
        newest = self.git("rev-parse", "main")
        self.git("checkout", "-q", "u")
        self.quiet(self.ur.cmd_rebase, a)
        self.assertNotEqual(self.git("rev-parse", "HEAD"), theirs)
        self.assertEqual(self.git("rev-parse", "HEAD^"), newest)

    def test_a_unit_already_on_a_newer_base_is_not_moved_back(self):
        a, old, head, new = self.rebase_unit({"b_ts": "main\n"})
        self.github_rebase(new, old)
        self.git("checkout", "-q", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "m3")
        self.git("push", "-q", "origin", "main")
        newest = self.git("rev-parse", "main")
        self.git("checkout", "-q", "u")
        self.git("rebase", "-q", "--onto", newest, old)
        path = os.path.join(self.task, "state.json")
        with open(path) as fh:
            st = json.load(fh)
        st["units"][0]["base"] = newest
        with open(path, "w") as fh:
            json.dump(st, fh)
        mine = self.git("rev-parse", "HEAD")
        with self.assertRaises(SystemExit) as e:
            self.quiet(self.ur.cmd_rebase, a)
        self.assertIn("nothing to rebase", str(e.exception))
        self.assertEqual(self.git("rev-parse", "HEAD"), mine)

    def test_a_branch_holding_anything_more_than_the_rebase_is_not_taken(self):
        a, old, head, new = self.rebase_unit({"b_ts": "main\n"})
        theirs = self.github_rebase(new, old, extra="someone else's commit")
        self.assertNotIn("nothing to push", self.quiet(self.ur.cmd_rebase, a))
        self.assertNotEqual(self.git("rev-parse", "HEAD"), theirs)
        self.assertEqual(self.git("rev-parse", "HEAD^"), new)

    def rebased_review(self, theirs, resolve=None):
        """rebase_unit(theirs), rebased (its conflict resolved as `resolve`) and at polish on the new base."""
        a, old, head, new = self.rebase_unit(theirs)
        self.put("review.json", dict(review_doc("U1", commit=head), base=old))
        rc = subprocess.run(["git", "-C", self.wt, "rebase", "-q", "--onto", new, old], capture_output=True).returncode
        if rc:
            with open(os.path.join(self.wt, "a.ts"), "w") as fh:
                fh.write(resolve)
            self.git("add", "-A")
            self.git("-c", "core.editor=true", "rebase", "--continue")
        with open(os.path.join(self.task, "state.json")) as fh:
            st = json.load(fh)
        st["units"][0].update(base=new, status="polish")
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(st, fh)
        a.role, a.mode, a.round, a.model = "reviewer", None, None, None
        return a, old, head, new

    def test_a_rebase_that_only_moved_the_change_runs_no_reviewer(self):
        a, old, head, new = self.rebased_review({"b_ts": "main\n"})
        out = self.role(a)
        self.assertIn("no reviewer runs", out)
        self.assertEqual(self.calls("launcher"), [])
        doc = self.get("review.json")
        self.assertEqual((doc["carried_from"], doc["carried_base"], doc["base"]), (head, old, new))

    def test_a_rebase_with_a_conflict_gets_a_delta_review_of_its_resolution(self):
        a, old, head, new = self.rebased_review({"a_ts": "main\n"}, resolve="unit and main\n")
        self.role(a)
        msg = self.task_message()
        self.assertEqual((msg["mode"], msg["round"], msg["prior_commit"], msg["prior_base"]), ("delta", 2, head, old))
        diff = self.git("diff", msg["interdiff_from"], "HEAD")
        self.assertIn("+unit and main", diff)
        self.assertIn("-<<<<<<<", diff)
        (call,) = self.calls("launcher")
        self.assertEqual(call["argv"][call["argv"].index("--model") + 1], self.ur.params()["models"]["sonnet"])

    def test_a_rebase_of_a_unit_with_no_review_on_record_is_reviewed_in_full(self):
        a, old, head, new = self.rebased_review({"a_ts": "main\n"}, resolve="unit and main\n")
        self.put("review.json", dict(self.get("review.json"), mode="delta", prior_commit="e" * 40))
        self.role(a)
        self.assertEqual(self.task_message()["mode"], "full")

    def test_a_conflicted_rebase_is_the_implementers_and_is_recorded_once_finished(self):
        # ISS-13 U2: no role could rebase, so the orchestrator resolved it and edited the state by hand.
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

    def test_a_unit_at_polish_is_rebased_and_its_conflict_resolved_there(self):
        for theirs, stops in (({"b_ts": "main\n"}, False), ({"a_ts": "main\n"}, True)):
            with self.subTest(stops=stops):
                if stops:
                    self.tearDown()
                    self.setUp()
                a, _, _, new = self.rebase_unit(theirs)
                path = os.path.join(self.task, "state.json")
                with open(path) as fh:
                    st = json.load(fh)
                st["units"][0]["status"] = "polish"
                with open(path, "w") as fh:
                    json.dump(st, fh)
                self.quiet(self.ur.cmd_rebase, a)
                if stops:
                    self.assertEqual(self.recorded, [])
                    a.mode, a.role = "rebase", "implementer"
                    with self.assertRaises(SystemExit) as e:
                        self.role(a)  # the fake session resolves nothing
                    self.assertIn("the rebase is not finished", str(e.exception))
                    self.assertTrue(self.task_message()["rebase_in_progress"])
                else:
                    self.assertEqual(self.recorded, [("rebased", self.task, "--unit", "U1")])
                    self.assertEqual(self.git("merge-base", "HEAD", "origin/main"), new)
                    self.assertFalse(self.ur.mid_rebase(self.task, self.ur.unit(self.task, "U1")))

    def test_a_rebase_at_polish_waits_for_what_is_open_at_head(self):
        # A carried review goes straight to merge: a finding or a fix tied to the old commit would be lost.
        a, _, head, new = self.rebase_unit({"b_ts": "main\n"})
        path = os.path.join(self.task, "state.json")
        with open(path) as fh:
            st = json.load(fh)
        st["units"][0]["status"] = "polish"
        with open(path, "w") as fh:
            json.dump(st, fh)
        review = review_doc("U1", commit=head, findings=["low"])
        triage = {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": head,
                  "items": [{"finding": "F-1", "disposition": "fix", "rationale": "r"}]}
        for docs, why in (({"review.json": review}, "not triaged"),
                          ({"triage.json": triage}, "1 fix(es) owed"),
                          ({"triage.json": dict(triage, items=[]), "evidence-refresh.json": {"commit": head, "round": 9}},
                           "not re-checked")):
            for name, doc in docs.items():
                self.put(name, doc)
            with self.assertRaises(SystemExit) as e:
                self.quiet(self.ur.cmd_rebase, a)
            self.assertIn(why, str(e.exception))
            self.assertEqual((self.git("rev-parse", "HEAD"), self.recorded), (head, []))
        self.put("evidence-refresh.json", {"commit": head, "round": 0})
        self.quiet(self.ur.cmd_rebase, a)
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
        """ISS-8: a test-engineer wrote `git -C <worktree> log` and every call was refused."""
        wt = os.path.abspath(self.wt)
        allow, deny = self.ur.permissions("test-engineer", self.task, "U1", self.wt)
        self.assertIn(f"Bash(git -C {wt} log*)", allow)
        self.assertIn(f"Bash(cd {wt})", allow)
        self.assertIn(f"Bash(git -C {wt} push*)", deny)
        self.assertFalse([r for r in allow if "-C" in r and wt not in r])

    def test_acceptance_mode_only_at_review_or_a_polish_of_the_evidence(self):
        with self.assertRaises(SystemExit):
            self.ur.role_mode("reviewer", "merge", "acceptance")
        with self.assertRaises(SystemExit) as e, redirect_stdout(io.StringIO()):
            a = self.role_fixture("polish", None)
            a.mode = "acceptance"
            self.role(a)
        self.assertIn("evidence was not rewritten at HEAD", str(e.exception))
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


    # unit-run.py under params unit_loop.accept_contest: triage runs only on contested findings.
    def responses(self, answers, commit=FULL_COMMIT):
        self.put("responses.json", {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": commit,
                                    "items": [{"finding": f, "response": r, "reason": "x", "evidence": "a.ts:1"}
                                              for f, r in answers.items()]})

    def test_triage_needs_no_session_when_nothing_is_contested(self):
        # Revision 5.1 done-when: triage runs only on contested findings.
        self.put("review.json", review_doc("U1", findings=("blocking", "low"), verdict="changes_requested"))
        self.responses({"F-1": "accept", "F-2": "accept"})
        _, _, ids = self.ur.contested(self.task, "U1")
        self.assertEqual(ids, [])
        self.assertEqual(self.get("triage.json"), {"task_id": "T1", "unit_id": "U1", "round": 1,
                                                   "review_commit": FULL_COMMIT, "items": []})
        os.remove(os.path.join(self.dir, "triage.json"))
        self.responses({"F-1": "accept", "F-2": "contest"})
        _, _, ids = self.ur.contested(self.task, "U1")
        self.assertEqual(ids, ["F-2"])
        self.assertIsNone(self.get("triage.json"))

    def test_triage_waits_for_the_implementers_answers(self):
        self.put("review.json", review_doc("U1", findings=("high",), verdict="changes_requested"))
        with self.assertRaises(SystemExit):
            self.ur.contested(self.task, "U1")
        self.responses({"F-1": "contest"}, commit=POLISH_COMMIT)
        with self.assertRaises(SystemExit):
            self.ur.contested(self.task, "U1")

    def test_respond_and_rebuttal_run_only_at_triage(self):
        self.assertEqual(self.ur.role_mode("implementer", "triage", "respond"), "respond")
        self.assertEqual(self.ur.role_mode("reviewer", "triage", "rebuttal"), "rebuttal")
        for role, mode in (("implementer", "respond"), ("reviewer", "rebuttal")):
            with self.subTest(role=role), self.assertRaises(SystemExit):
                self.ur.role_mode(role, "review", mode)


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

    def test_a_phase_file_path_with_one_backslash_is_refused(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("validate_phase", os.path.join(SCRIPTS, "validate-phase.py"))
        vp = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(vp)
        self.assertEqual(vp.bad_path(json.loads('"src\\\\foo.ts"')), "backslash separator (use POSIX /)")
        self.assertIsNone(vp.bad_path("src/foo.ts"))


if __name__ == "__main__":
    unittest.main()


class IssueStatusSync(unittest.TestCase):
    """The loop moves its issues' ClosedLoop status itself, forward only, and never approves anything."""

    def setUp(self):
        import importlib
        import transition
        self.t = importlib.reload(transition)

    def st(self, stage, *units, status="active"):
        return {"status": status, "stage": stage, "source": ["ISS-7"],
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
        for doc in ("PRD-1", "DOC-1"):  # closing a document's issues-only task never marks its issues DONE
            self.assertIsNone(f(dict(self.st("closed"), source=[doc, "ISS-7"])))
        self.assertEqual(f(dict(self.st("closed"), source=["ISS-7", "DOC-1"])), "DONE")  # DOC-1 is background

    def test_it_moves_issues_forward_only_and_never_fails_the_transition(self):
        calls, statuses = [], {"ISS-7": "TRIAGE"}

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
            statuses["ISS-7"] = "DONE"
            self.t.sync_issue_status(self.st("units", "build"))
            statuses["ISS-7"] = "BLOCKED"
            self.t.sync_issue_status(self.st("units", "build"))
        updates = [kw for tool, kw in calls if tool == "update-document"]
        self.assertEqual(updates, [{"documentId": "ISS-7", "status": "IN_PROGRESS", "expectedStatus": "TRIAGE"}])
        self.assertIn("CLOSEDLOOP ISS-7 TRIAGE -> IN_PROGRESS", out.getvalue())

        class Broken(Client):
            def call(self, tool, **kw):
                raise RuntimeError("down")

        with mock.patch.dict(sys.modules, {"closedloop": mock.MagicMock(Client=Broken)}), \
                mock.patch.dict(os.environ, {"DELIVERY_CLOSEDLOOP_SYNC": "1"}), redirect_stdout(io.StringIO()) as out:
            self.t.sync_issue_status(self.st("requirements"))
        self.assertIn("CLOSEDLOOP WARN", out.getvalue())


class IssueTextIsPublished(unittest.TestCase):
    """ISS-30: the requirements step narrowed Req 8 locally, the ticket kept the old wording, and a reviewer of the
    PR read the ticket."""

    def setUp(self):
        import tracker
        self.tracker = tracker
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        os.makedirs(os.path.join(self.dir, "requirements", "issues"))
        self.write("# T\n\nNo other row is skipped.\n")
        with open(os.path.join(self.dir, "requirements", "readiness.json"), "w") as fh:
            json.dump({"sources": [{"slug": "ISS-7", "version": 2}],
                       "issues": [{"key": "ISS-7", "file": "issues/ISS-7.md", "action": "update"}]}, fh)
        self.text, self.version, self.calls, self.lose = "No row is skipped.\n", 2, [], False

    def write(self, text):
        with open(os.path.join(self.dir, "requirements", "issues", "ISS-7.md"), "w") as fh:
            fh.write(text)

    def sync(self, stage="plan", source=("ISS-7",)):
        case = self

        class Client:
            def __init__(self, write=False):
                pass

            def content(self, slug):
                case.calls.append("read")
                return case.text, case.version, "sha"

            def call(self, tool, **kw):
                case.calls.append(tool)
                case.text, case.version = kw["content"], case.version + 1
                if case.lose:
                    raise RuntimeError("timed out after the write")

        with mock.patch.dict(sys.modules, {"closedloop": mock.MagicMock(Client=Client)}), \
                mock.patch.dict(os.environ, {"DELIVERY_CLOSEDLOOP_SYNC": "1"}), redirect_stdout(io.StringIO()) as out:
            self.tracker.sync_issue_text(self.dir, {"status": "active", "stage": stage, "source": list(source)})
        return out.getvalue()

    def test_a_rewritten_issue_is_published_once_and_again_when_it_changes(self):
        self.sync("requirements")
        self.sync(source=("PRD-1", "ISS-7"))
        self.sync(source=("DOC-1", "ISS-7"))
        self.assertEqual(self.calls, [])  # still being written, or a PRD set: publish-issues.py's work
        self.assertIn("ISS-7 v3", self.sync())
        self.assertEqual((self.text, self.version), ("No other row is skipped.\n", 3))
        self.sync("units")
        self.assertEqual(self.calls, ["read", "create-document-version"])  # published: nothing to look up
        self.write("# T\n\nNo other row is skipped or repeated.\n")
        self.assertIn("ISS-7 v4", self.sync("units"))

    def test_a_ticket_a_person_edited_is_left_alone(self):
        self.text, self.version = "Edited by hand.\n", 3
        self.assertIn("CLOSEDLOOP WARN ISS-7 is at v3", self.sync())
        self.assertEqual((self.text, self.version), ("Edited by hand.\n", 3))

    def test_a_write_whose_answer_was_lost_is_not_repeated(self):
        self.lose = True
        self.assertIn("CLOSEDLOOP WARN", self.sync())
        self.sync()
        self.assertEqual(self.calls, ["read", "create-document-version", "read"])
        self.assertEqual(self.version, 3)


class RequirementAmended(unittest.TestCase):
    """ISS-30: a limit the operator set after planning reached the plan and never the ticket."""

    ISSUE = """# T

## Context

Today it is slow.

## Requirements

1. A page takes 300 ms or less.

## Acceptance criteria

- **AC-1** (Req 1): Every page is at 300 ms or less, measured.

## Dependencies

- **Parent:** PRD-1
- **Blocked by:** none

## Out of scope

## Assumptions

## Open questions
"""

    def setUp(self):
        import tracker
        import transition
        self.t, self.tracker = transition, tracker
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        os.makedirs(os.path.join(self.dir, "requirements", "issues"))
        self.write(self.ISSUE)
        self.text, self.version, self.calls = tracker.issue_body(self.ISSUE), 2, []
        self.readiness("unchanged")
        self.stage("units")

    def write(self, text):
        with open(os.path.join(self.dir, "requirements", "issues", "ISS-7.md"), "w") as fh:
            fh.write(text)

    def readiness(self, action):
        with open(os.path.join(self.dir, "requirements", "readiness.json"), "w") as fh:
            json.dump({"sources": [{"slug": "ISS-7", "version": 2}], "issues": [
                {"key": "ISS-7", "file": "issues/ISS-7.md", "action": action, "blocked_by": []}]}, fh)

    def stage(self, stage, source="ISS-7"):
        if not os.path.exists(os.path.join(self.dir, "state.json")):
            with redirect_stdout(io.StringIO()):
                self.t.main(["init", self.dir, "--task-id", "T1", "--track", "change", "--repo-root", "/tmp",
                             "--source", source])
        path = os.path.join(self.dir, "state.json")
        with open(path) as fh:
            st = json.load(fh)
        with open(path, "w") as fh:
            json.dump(dict(st, stage=stage, source=[source]), fh)

    def amend(self, *pairs, role=None):
        argv = ["amend-requirement", self.dir, "--issue", "ISS-7", "--by", "kris", "--ruling", "500 ms is fine"]
        for old, new in pairs:
            argv += ["--old", old, "--new", new]
        case = self

        class Client:
            def __init__(self, write=False):
                pass

            def content(self, slug):
                return case.text, case.version, "sha"

            def call(self, tool, **kw):
                case.calls.append(tool)
                case.text, case.version = kw["content"], case.version + 1

        env = {"DELIVERY_CLOSEDLOOP_SYNC": "1", **({"DELIVERY_ROLE": role} if role else {})}
        with mock.patch.dict(sys.modules, {"closedloop": mock.MagicMock(Client=Client)}), \
                mock.patch.dict(os.environ, env), redirect_stdout(io.StringIO()) as out:
            code = self.t.main(argv)
        return code, out.getvalue()

    def files(self):
        out = {}
        for root, _, names in os.walk(self.dir):
            for n in names:
                with open(os.path.join(root, n), "rb") as fh:
                    out[os.path.relpath(os.path.join(root, n), self.dir)] = fh.read()
        return out

    BOTH = (("takes 300 ms", "takes 500 ms"), ("at 300 ms", "at 500 ms"))

    def test_the_ruling_reaches_the_ticket_and_nothing_a_review_judged_changes(self):
        before = self.files()
        code, out = self.amend(*self.BOTH)
        self.assertEqual((code, self.version), (0, 3), out)
        self.assertIn("published to ClosedLoop", out)
        self.assertNotIn("300 ms", self.text)
        after = self.files()
        changed = {k for k in after if after[k] != before.get(k)}
        self.assertEqual(changed, {"requirements/issues/ISS-7.md", "requirements/rulings.json",
                                   "requirements/published.json"})
        self.assertEqual(self.amend(*self.BOTH)[0], 0)  # again: nothing is applied or published twice
        self.assertEqual((self.version, len(json.loads(self.files()["requirements/rulings.json"])["rulings"])), (3, 1))

    def test_a_stop_before_the_text_was_written_is_finished_by_a_rerun(self):
        self.amend(("300 ms or less.", "300 ms or less. Larger lists: 500 ms."))
        self.write(self.ISSUE)
        self.text, self.version = self.tracker.issue_body(self.ISSUE), 2
        os.unlink(os.path.join(self.dir, "requirements", "published.json"))
        self.assertEqual(self.amend(("300 ms or less.", "300 ms or less. Larger lists: 500 ms."))[0], 0)
        self.assertEqual(self.text.count("Larger lists"), 1)
        self.assertEqual(len(json.loads(self.files()["requirements/rulings.json"])["rulings"]), 1)

    def test_a_ticket_a_person_edited_is_reported_and_left_alone(self):
        self.text, self.version = "Edited by hand.\n", 5
        code, out = self.amend(*self.BOTH)
        self.assertIn("NOT PUBLISHED", out)
        self.assertEqual((code, self.text), (0, "Edited by hand.\n"))

    def test_what_is_not_an_amendment_is_refused_and_writes_nothing(self):
        before = self.files()
        for pairs, why in (([("300 ms", "500 ms")], "exactly once"), ([("400 ms", "500 ms")], "exactly once"),
                           ([("or less.\n", "or less.\n2. It also exports.\n")], "keeps every requirement's"),
                           ([("(Req 1)", "(Req 2)")], "malformed")):
            code, out = self.amend(*pairs)
            self.assertEqual(code, 1, out)
            self.assertIn(why, out)
        self.assertIn("a triage session may not", self.amend(*self.BOTH, role="triage")[1])
        self.assertEqual({k: v for k, v in self.files().items() if k != "state.lock"},
                         {k: v for k, v in before.items() if k != "state.lock"})
        self.stage("requirements")
        self.assertIn("--answers", self.amend(*self.BOTH)[1])
        self.stage("units", "PRD-1")
        self.assertIn("not an issue this task delivers", self.amend(*self.BOTH)[1])
        self.assertEqual(self.calls, [])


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
            r = run({"issues": {"NEW-1": {"slug": "ISS-1"}}, "links": [], "complete": False})
            self.assertIn("NEW-2 is not published", r.stdout)
            self.assertIn("not complete", r.stdout)
            r = run({"issues": {"NEW-1": {"slug": "ISS-1"}, "NEW-2": {"slug": "ISS-2"}}, "links": [], "complete": True})
            self.assertEqual(r.returncode, 0, r.stdout)
