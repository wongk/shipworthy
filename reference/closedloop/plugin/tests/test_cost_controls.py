"""Tests for Revision 5.1 cost controls and measurement (upgrade chunk 3): finding records and the stage ledger,
usage per stage, budget-check, conditional stages and their triggers, the track floor, and the context pack.
Run: python3 -m unittest discover -s tests"""
import contextlib
import importlib
import importlib.machinery
import importlib.util
import io
import json
import os
os.environ["DELIVERY_CLOSEDLOOP_SYNC"] = "0"  # never move real ClosedLoop issues from a test
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
sys.path.insert(0, SCRIPTS)
import budget  # noqa: E402
import runlog  # noqa: E402
import triggers  # noqa: E402


def script(name):
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), os.path.join(SCRIPTS, name + ".py"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


def write(path, doc):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        if isinstance(doc, str):
            fh.write(doc)
        else:
            json.dump(doc, fh)


def run_record(d, stem, role, mode, cost, turns, secs, started, rnd=None):
    write(os.path.join(d, stem + ".meta.json"), {"role": role, "mode": mode, "round": rnd, "started_at": started})
    write(os.path.join(d, stem + ".json"), {"total_cost_usd": cost, "num_turns": turns, "duration_ms": secs * 1000,
                                            "usage": {"input_tokens": 10, "output_tokens": 5}})


def git(wt, *argv):
    return subprocess.run(["git", "-C", wt, "-c", "user.name=t", "-c", "user.email=t@t", *argv], check=True,
                          capture_output=True, text=True).stdout.strip()


def quiet(fn, *a, **kw):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = fn(*a, **kw)
    return code, buf.getvalue()


class Fixture(unittest.TestCase):
    """A temp dir with a params.json copy (DELIVERY_PARAMS), a gates.json (DELIVERY_GATES_CONFIG) and a task."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.task = os.path.join(self.root, "delivery", "t1")
        with open(os.path.join(ROOT, "config", "params.json")) as fh:
            self.params = json.load(fh)
        self.params["security_sensitive_paths"] = ["packages/auth/**"]
        self.params["protected_paths"] = [".github/**"]
        self.params["generated_paths"] = ["pnpm-lock.yaml"]
        self.params_path = os.path.join(self.root, "params.json")
        self.save_params()
        os.environ["DELIVERY_PARAMS"] = self.params_path
        self.gates_dir = os.path.join(self.root, "gates")
        os.makedirs(self.gates_dir)
        self.gates_config = os.path.join(self.root, "gates.json")
        self.set_gates()
        os.environ["DELIVERY_GATES_DIR"] = self.gates_dir
        os.environ["DELIVERY_GATES_CONFIG"] = self.gates_config
        import transition
        self.t = importlib.reload(transition)

    def tearDown(self):
        self.tmp.cleanup()
        for k in ("DELIVERY_PARAMS", "DELIVERY_GATES_DIR", "DELIVERY_GATES_CONFIG", "DELIVERY_NOW"):
            os.environ.pop(k, None)

    def save_params(self):
        with open(self.params_path, "w") as fh:
            json.dump(self.params, fh)

    def set_gates(self, on=False, steps=None, enabled=("record-valid", "units-done")):
        cfg = {"stages": {"intake": ["record-valid"], "units": ["units-done"], "close": []},
               "steps": steps or {"build": [], "hygiene": ["fail-proof"], "review": [], "triage": []},
               "conditional": {"on": on, "fail-proof": "hygiene"},
               "enabled": {k: 1 for k in enabled}}
        with open(self.gates_config, "w") as fh:
            json.dump(cfg, fh)

    def tr(self, *argv):
        return quiet(self.t.main, list(argv))

    def init_task(self, track="change", units=("U1",)):
        code, out = self.tr("init", self.task, "--task-id", "T1", "--track", track, "--repo-root", self.root)
        self.assertEqual(code, 0, out)
        for u in units:
            self.assertEqual(self.tr("add-unit", self.task, "--id", u, "--title", f"unit {u}")[0], 0)

    def state(self):
        with open(os.path.join(self.task, "state.json")) as fh:
            return json.load(fh)

    def edit_state(self, fn):
        st = self.state()
        fn(st)
        write(os.path.join(self.task, "state.json"), st)

    def repo(self, files):
        """A git worktree with `files` committed as the base; returns (wt, base)."""
        wt = os.path.join(self.root, "wt")
        os.makedirs(wt)
        git(wt, "init", "-q")
        for p, text in files.items():
            write(os.path.join(wt, p), text)
        git(wt, "add", "-A")
        git(wt, "commit", "-q", "-m", "base")
        return wt, git(wt, "rev-parse", "HEAD")

    def commit(self, wt, files, delete=()):
        for p, text in files.items():
            write(os.path.join(wt, p), text)
        for p in delete:
            os.remove(os.path.join(wt, p))
        git(wt, "add", "-A")
        git(wt, "commit", "-q", "-m", "change")
        return git(wt, "rev-parse", "HEAD")

    def attach(self, uid, wt, base):
        self.edit_state(lambda st: next(u for u in st["units"] if u["id"] == uid).update(worktree=wt, base=base))


class Ledger(Fixture):
    """Done when: the ledger shows findings and outcomes per stage beside cost and time per stage."""

    def build_records(self):
        self.init_task(units=("U1",))
        self.edit_state(lambda st: st["history"].extend([
            {"at": "2026-12-10T10:00:00Z", "unit": None, "from": "intake", "to": "plan", "gates": {}},
            {"at": "2026-12-10T11:00:00Z", "unit": None, "from": "plan", "to": "units", "gates": {}},
            {"at": "2026-12-10T11:00:00Z", "unit": "U1", "from": "planned", "to": "build", "gates": {}},
            {"at": "2026-12-10T13:00:00Z", "unit": "U1", "from": "build", "to": "hygiene", "gates": {}},
            {"at": "2026-12-10T13:30:00Z", "unit": "U1", "from": "hygiene", "to": "review", "gates": {}},
            {"at": "2026-12-10T14:30:00Z", "unit": "U1", "from": "review", "to": "triage", "gates": {}},
            {"at": "2026-12-10T14:40:00Z", "unit": "U1", "from": "triage", "to": "merge", "gates": {}},
            {"at": "2026-12-10T20:40:00Z", "unit": "U1", "from": "merge", "to": "merged", "gates": {}},
            {"at": "2026-12-10T20:50:00Z", "unit": "U1", "from": "merged", "to": "reconciled", "gates": {}}]))
        runs = os.path.join(self.task, "runs")
        run_record(runs, "001-planner-plan", "planner", "plan", 10.0, 100, 600, "2026-12-10T10:00:00Z")
        run_record(runs, "002-plan-critic-review", "plan-critic", "review", 4.0, 50, 300, "2026-12-10T10:10:00Z")
        run_record(runs, "003-planner-revise-r1", "planner", "revise", 3.0, 30, 200, "2026-12-10T10:20:00Z", 1)
        run_record(runs, "004-plan-critic-review", "plan-critic", "review", 2.0, 20, 100, "2026-12-10T10:30:00Z")
        u = os.path.join(self.task, "units", "U1")
        run_record(os.path.join(u, "runs"), "implementer-build-r1-1", "implementer", "build", 5.0, 200, 3600,
                   "2026-12-10T11:00:00Z", 1)
        run_record(os.path.join(u, "runs"), "test-engineer-r1-2", "test-engineer", None, 1.0, 20, 600,
                   "2026-12-10T13:00:00Z", 1)
        run_record(os.path.join(u, "runs"), "reviewer-full-r1-3", "reviewer", "full", 8.0, 60, 1800,
                   "2026-12-10T13:30:00Z", 1)
        run_record(os.path.join(u, "runs"), "triage-r1-4", "triage", None, 1.5, 15, 300, "2026-12-10T14:30:00Z", 1)
        # The plan critic: round 1 raised a blocking finding (fixed: round 2 does not repeat it), a should_fix it
        # repeats, and a note; round 2 raised one should_fix.
        write(os.path.join(self.task, "critic", "findings.r1.json"), {"findings": [
            {"id": "F-1", "grade": "blocking", "kind": "unit_order", "where": "U1", "text": "order"},
            {"id": "F-2", "grade": "should_fix", "kind": "scope", "where": "U1", "text": "scope"},
            {"id": "F-3", "grade": "note", "kind": "other", "where": "U1", "text": "note"}]})
        write(os.path.join(self.task, "critic", "findings.r2.json"), {"findings": [
            {"id": "F-1", "grade": "should_fix", "kind": "scope", "where": "U1", "text": "scope still"}]})
        write(os.path.join(u, "review-r1.json"), {"round": 1, "commit": "a" * 40, "mode": "full", "findings": [
            {"id": "F-1", "severity": "high", "text": "real bug", "source": "bha"},
            {"id": "F-2", "severity": "medium", "text": "not worth it", "source": "auditor"},
            {"id": "F-3", "severity": "medium", "text": "wrong claim", "source": "bhb"},
            {"id": "F-4", "severity": "low", "text": "same as F-1", "source": "bhb"}]})
        write(os.path.join(u, "triage-r1.json"), {"round": 1, "review_commit": "a" * 40, "items": [
            {"finding": "F-1", "disposition": "fix"}, {"finding": "F-2", "disposition": "decline"},
            {"finding": "F-3", "disposition": "push_back"}, {"finding": "F-4", "disposition": "duplicate"}]})
        write(os.path.join(u, "pr-threads.json"), {"findings": [
            {"id": "pr-thread-9", "severity": "medium", "text": "PR comment", "comment": "9"}]})
        write(os.path.join(u, "triage.json"), {"round": 2, "review_commit": "b" * 40, "items": [
            {"finding": "pr-thread-9", "disposition": "fix"}]})

    def test_every_finding_carries_id_stage_severity_and_outcome(self):
        self.build_records()
        recs = runlog.findings(self.task)
        self.assertEqual(len(recs), 9)
        for f in recs:
            self.assertTrue(f["id"] and f["stage"] and f["severity"], f)
            self.assertIn(f["outcome"], runlog.OUTCOMES, f)
        by_id = {f["id"]: f for f in recs}
        self.assertEqual(by_id["U1:r1:F-1"]["outcome"], "fixed")
        self.assertEqual(by_id["U1:r1:F-2"]["outcome"], "declined")
        self.assertEqual(by_id["U1:r1:F-3"]["outcome"], "false_positive")
        self.assertEqual(by_id["U1:r1:F-4"]["outcome"], "duplicate")
        self.assertEqual(by_id["U1:pr:pr-thread-9"]["stage"], "pr-review")
        self.assertEqual(by_id["U1:pr:pr-thread-9"]["outcome"], "fixed")
        self.assertEqual(by_id["plan-critique:r1:F-1"]["outcome"], "fixed")
        self.assertEqual(by_id["plan-critique:r1:F-2"]["outcome"], "unrecorded")
        self.assertEqual(by_id["plan-critique:r1:F-3"]["outcome"], "unrecorded")
        self.assertEqual(by_id["U1:r1:F-1"]["basis"], "recorded")
        self.assertEqual(by_id["plan-critique:r1:F-1"]["basis"], "derived")

    def test_an_explicit_outcome_wins_over_the_disposition(self):
        """The finding record's outcome does not depend on how triage decides (Revision 5.1 accept or contest)."""
        self.build_records()
        u = os.path.join(self.task, "units", "U1")
        write(os.path.join(u, "triage-r1.json"), {"round": 1, "review_commit": "a" * 40, "items": [
            {"finding": "F-1", "decision": "accept"}, {"finding": "F-2", "disposition": "contest",
                                                      "outcome": "false_positive"}]})
        by_id = {f["id"]: f for f in runlog.findings(self.task)}
        self.assertEqual(by_id["U1:r1:F-1"]["outcome"], "fixed")
        self.assertEqual(by_id["U1:r1:F-2"]["outcome"], "false_positive")

    def test_accepts_are_fixes_and_another_rounds_triage_is_not_this_rounds(self):
        # Under accept/contest the accepts are in responses.json; finding ids restart every round.
        self.build_records()
        u = os.path.join(self.task, "units", "U1")
        r2 = {"task_id": "T1", "unit_id": "U1", "round": 2, "commit": "b" * 40, "mode": "delta", "verdict": "approve",
              "findings": [{"id": "F-1", "severity": "low", "text": "round two nit"},
                           {"id": "F-2", "severity": "low", "text": "round two other"}]}
        write(os.path.join(u, "review.json"), r2)
        write(os.path.join(u, "responses.json"), {"round": 2, "review_commit": "b" * 40, "items": [
            {"finding": "F-1", "response": "accept", "reason": "", "evidence": ""},
            {"finding": "F-2", "response": "contest", "reason": "r", "evidence": "e"}]})
        by_id = {f["id"]: f for f in runlog.findings(self.task)}
        self.assertEqual((by_id["U1:r2:F-1"]["outcome"], by_id["U1:r2:F-1"]["basis"]), ("fixed", "recorded"))
        self.assertEqual(by_id["U1:r2:F-2"]["outcome"], "open", "round 1's F-2 was declined; this one is undecided")
        self.assertEqual(by_id["U1:r1:F-2"]["outcome"], "declined")

    def test_the_ledger_shows_findings_beside_cost_and_time_per_stage(self):
        self.build_records()
        stages, _ = script("stage-ledger").ledger([self.task])
        review = stages["review"]
        self.assertEqual((review["runs"], review["cost"], review["agent_secs"]), (1, 8.0, 1800.0))
        self.assertEqual(review["wall_secs"], 3600)
        self.assertEqual(review["findings"], 4)
        self.assertEqual({k: v for k, v in review["outcomes"].items() if v},
                         {"fixed": 1, "declined": 1, "false_positive": 1, "duplicate": 1})
        self.assertEqual(review["fixed_by_severity"], {"high": 1})
        self.assertAlmostEqual(review["false_positive_rate"], 1 / 3, places=3)
        self.assertEqual(review["cost_per_fixed"], 8.0)
        self.assertEqual((stages["plan"]["runs"], stages["plan"]["cost"], stages["plan"]["wall_secs"]), (2, 13.0, 3600))
        self.assertEqual((stages["plan-critique"]["cost"], stages["plan-critique"]["findings"]), (6.0, 4))
        self.assertEqual(stages["merge"]["wall_secs"], 6 * 3600)
        self.assertEqual(stages["pr-review"]["outcomes"]["fixed"], 1)
        code, out = quiet(script("stage-ledger").main, [self.task])
        self.assertIn("review", out)
        self.assertIn("$8.00", out)

    def test_usage_report_rolls_up_per_unit_and_per_stage(self):
        self.build_records()
        rep = script("usage-report").report([self.task])
        self.assertEqual(rep["total"]["cost"], 34.5)
        self.assertEqual(rep["unit"]["t1/U1"]["cost"], 15.5)
        self.assertEqual(rep["stage"]["build"]["agent_secs"], 3600.0)
        self.assertEqual(rep["stage"]["build"]["wall_secs"], 7200)
        self.assertEqual(rep["unit_stage"]["t1/U1 hygiene"]["wall_secs"], 1800)
        self.assertEqual(rep["role"]["planner"]["runs"], 2)


class Budget(Fixture):
    """Done when: a runaway unit is parked by its budget."""

    def runaway(self, n=3, cost=40.0):
        self.init_task(units=("U1", "U2"))
        self.edit_state(lambda st: st["history"].append(
            {"at": "2026-12-10T10:00:00Z", "unit": "U1", "from": "planned", "to": "build", "gates": {}}))
        self.edit_state(lambda st: st.update(stage="units"))
        d = os.path.join(self.task, "units", "U1", "runs")
        for i in range(n):
            run_record(d, f"implementer-rework-r{i}-{i}", "implementer", "rework", cost, 100, 600,
                       f"2026-12-10T1{i}:00:00Z", i)
        os.environ["DELIVERY_NOW"] = "2026-12-10T20:00:00Z"

    def enforce(self, *measures):
        self.params["limits"]["enforce"] = list(measures)
        self.save_params()

    def test_a_runaway_unit_is_parked_by_its_budget(self):
        self.runaway()  # $120 on U1, over the $100 unit budget
        self.enforce("cost")
        code, out = quiet(budget.main, ["--task-dir", self.task, "--unit", "U1", "--role", "implementer", "--park"])
        self.assertEqual(code, budget.EXIT_PARK, out)
        self.assertIn("OVER unit U1 cost: $120.00 of $100.00", out)
        u1 = self.state()["units"][0]
        self.assertEqual((u1["status"], u1["parked_from"]), ("parked", "planned"))
        inbox = os.path.join(self.task, "inbox", "U1-budget.json")
        self.assertTrue(os.path.exists(inbox))
        with open(inbox) as fh:
            item = json.load(fh)
        self.assertEqual(len(item["options"]), 2)
        self.assertIn("unit U1 cost", " ".join(item["facts"]))
        # The other unit is not stopped by U1's budget.
        self.assertEqual(quiet(budget.main, ["--task-dir", self.task, "--unit", "U2", "--role", "implementer"])[0], 0)

    def test_the_runner_does_not_launch_a_parked_unit(self):
        self.runaway()
        self.enforce("cost")
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stdout(io.StringIO()):
            budget.gate_launch(self.task, "U1", "implementer")
        self.assertIn("over budget and parked", str(cm.exception))

    def test_report_only_prints_the_limit_and_launches(self):
        self.runaway()
        self.enforce("turns")
        code, out = quiet(budget.main, ["--task-dir", self.task, "--unit", "U1", "--role", "implementer", "--park"])
        self.assertEqual(code, 0)
        self.assertIn("OVER (report-only) unit U1 cost", out)
        self.assertEqual(self.state()["units"][0]["status"], "planned")
        self.assertFalse(os.path.exists(os.path.join(self.task, "inbox")))

    def test_repeated_delegations_of_one_role_on_one_unit_are_capped(self):
        self.runaway(n=8, cost=1.0)
        self.enforce("delegations")
        res = budget.check(self.task, "U1", "implementer")
        self.assertEqual(res["parks"]["unit"], ["implementer on U1 delegations (this one included): 9 of 8"])
        self.assertEqual(budget.check(self.task, "U1", "reviewer")["over"], [])

    def test_a_budget_waiver_grants_one_more_allotment(self):
        self.runaway()
        self.enforce("cost")
        self.edit_state(lambda st: st["waivers"].append({"gate": "budget", "unit": "U1", "by": "human",
                                                         "reason": "one more", "at": "2026-12-10T19:00:00Z"}))
        res = budget.check(self.task, "U1", "implementer")
        self.assertEqual(res["over"], [])
        self.assertIn("unit U1 cost: $120.00 of $200.00 (1 grant(s))", res["lines"])

    def test_the_task_budget_scales_with_its_units(self):
        self.runaway(n=1, cost=10.0)
        lines = budget.check(self.task, None, "planner")["lines"]
        self.assertIn("task cost: $10.00 of $360.00", lines)  # base 200 + 80 for each of 2 units

    def test_a_task_over_its_limit_asks_for_the_grant_that_lifts_it(self):
        """The question named the unit, and a waiver on the unit left the task's limit as it was."""
        self.runaway(n=3, cost=30.0)  # $90 on U1, within its own limit
        self.params["limits"]["task"]["cost_usd"] = 50
        self.enforce("cost")
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()):
            budget.gate_launch(self.task, "U1", "implementer")
        self.assertEqual(self.state()["units"][0]["status"], "planned")
        self.assertEqual(os.listdir(os.path.join(self.task, "inbox")), ["task-budget.json"])
        self.edit_state(lambda st: st["waivers"].append({"gate": "budget", "unit": None, "by": "human",
                                                         "reason": "one more", "at": "2026-12-10T19:00:00Z"}))
        with contextlib.redirect_stdout(io.StringIO()):
            budget.gate_launch(self.task, "U1", "implementer")

    def test_hours_and_a_workstreams_limits_only_warn(self):
        self.runaway(n=1, cost=10.0)
        with open(os.path.join(self.task, "workstream.json"), "w") as fh:
            json.dump({"prd": "PRD-9"}, fh)
        self.params["limits"].update(workstream={"cost_usd": 1}, unit={"elapsed_hours": 1})
        self.enforce("cost", "turns")
        res = budget.check(self.task, "U1", None)
        self.assertEqual((len(res["over"]), res["parks"]), (2, {}))

    def test_plan_run_checks_the_budget_before_launching(self):
        self.runaway(n=9, cost=1.0)
        run_record(os.path.join(self.task, "runs"), "001-planner-plan", "planner", "plan", 1.0, 1, 1,
                   "2026-12-10T10:00:00Z")
        self.params["limits"]["delegation_cap"] = {"default": 1}
        self.enforce("delegations")
        pr = script("plan-run")
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stdout(io.StringIO()):
            pr.launch(self.task, {}, {}, "planner", "revise", writes=[], check=None)
        self.assertIn("not launched", str(cm.exception))


class Triggers(Fixture):
    def unit_repo(self):
        self.init_task()
        wt, base = self.repo({"src/a.ts": "export const a = 1;\n", "src/a.test.ts": "test('a', () => {});\n",
                              "package.json": json.dumps({"dependencies": {"x": "1"}})})
        self.attach("U1", wt, base)
        return wt, base

    def test_hygiene_is_absent_for_a_change_with_no_test_or_comment(self):
        wt, _ = self.unit_repo()
        self.commit(wt, {"src/a.ts": "export const a = 2;\n"})
        on, why = triggers.fired("hygiene", self.task, "U1")
        self.assertFalse(on, why)

    def test_hygiene_fires_on_an_added_comment_or_test(self):
        wt, _ = self.unit_repo()
        self.commit(wt, {"src/a.ts": "// explain\nexport const a = 2;\n"})
        self.assertTrue(triggers.fired("hygiene", self.task, "U1")[0])
        self.commit(wt, {"src/a.ts": "export const a = 2;\n", "src/b.test.ts": "test('b', () => {});\n"})
        on, why = triggers.fired("hygiene", self.task, "U1")
        self.assertTrue(on)
        self.assertIn("test file added: src/b.test.ts", why)

    def test_a_deleted_test_alone_does_not_fire_hygiene(self):
        wt, _ = self.unit_repo()
        self.commit(wt, {}, delete=["src/a.test.ts"])
        self.assertFalse(triggers.fired("hygiene", self.task, "U1")[0])

    def test_security_fires_on_a_sensitive_path_or_a_new_dependency(self):
        wt, _ = self.unit_repo()
        self.commit(wt, {"src/a.ts": "export const a = 3;\n"})
        self.assertFalse(triggers.fired("security", self.task, "U1")[0])
        self.commit(wt, {"packages/auth/session.ts": "export const s = 1;\n"})
        on, why = triggers.fired("security", self.task, "U1")
        self.assertTrue(on)
        self.assertIn("security-sensitive path packages/auth/session.ts (packages/auth/**)", why)
        wt2 = wt
        self.commit(wt2, {"package.json": json.dumps({"dependencies": {"x": "1", "leftpad": "1"}})})
        self.assertIn("new dependency leftpad in package.json", triggers.fired("security", self.task, "U1")[1])

    def test_rereview_fires_only_when_the_patch_changed(self):
        wt, base = self.unit_repo()
        head = self.commit(wt, {"src/a.ts": "export const a = 4;\n"})
        write(os.path.join(self.task, "units", "U1", "review.json"), {"commit": head, "base": base})
        self.assertFalse(triggers.fired("rereview", self.task, "U1")[0])
        self.commit(wt, {"src/a.ts": "export const a = 5;\n"})
        on, why = triggers.fired("rereview", self.task, "U1")
        self.assertTrue(on)
        self.assertIn("the patch changed", why[0])

    def test_trigger_globs_read_as_the_gates_read_them(self):
        # One reading of globs (patches.glob_re): `*` stays in its segment and `[x]` is a literal route segment.
        self.assertIsNone(triggers.glob_match("src/a/b.py", ["src/*.py"]))
        self.assertEqual(triggers.glob_match("src/b.py", ["src/*.py"]), "src/*.py")
        self.assertIsNone(triggers.glob_match("apps/o/page.ts", ["apps/[org]/page.ts"]))
        self.assertEqual(triggers.glob_match("apps/[org]/page.ts", ["apps/[org]/page.ts"]), "apps/[org]/page.ts")
        hook = script("hooks/guard-machinery")
        import patches
        self.assertIs(hook.glob_re, patches.glob_re, "the machinery guard keeps no copy of the gates' glob reading")

    def test_a_trigger_that_cannot_be_computed_is_never_a_silent_skip(self):
        self.init_task()
        with self.assertRaises(triggers.Uncomputable):
            triggers.fired("hygiene", self.task, "U1")  # no worktree yet

    def test_holdout_skips_a_stable_share_of_low_risk_units_and_never_a_safety_stage(self):
        wt, _ = self.unit_repo()
        self.commit(wt, {"src/a.ts": "// c\nexport const a = 2;\n"})
        self.params["holdout"] = {"enabled": True, "share": "1/1", "stages": ["hygiene", "security"],
                                  "never": ["security"]}
        self.save_params()
        on, why = triggers.fired("hygiene", self.task, "U1")
        self.assertFalse(on)
        self.assertIn("held out", why[0])
        self.params["holdout"]["never"] = ["security", "hygiene"]  # a stage named a safety stage is never held out
        self.save_params()
        self.assertTrue(triggers.fired("hygiene", self.task, "U1")[0])
        self.params["holdout"]["never"] = []
        self.save_params()
        self.commit(wt, {"packages/auth/x.ts": "export const x = 1;\n"})
        self.assertTrue(triggers.fired("hygiene", self.task, "U1")[0], "a unit with a security trigger is not low-risk")


class ConditionalStages(Fixture):
    def hygiene_unit(self, files):
        self.init_task()
        wt, base = self.repo({"src/a.ts": "export const a = 1;\n"})
        self.attach("U1", wt, base)
        self.commit(wt, files)
        with open(os.path.join(self.gates_dir, "fail-proof"), "w") as fh:
            fh.write("#!/bin/sh\necho 'no proof'\nexit 1\n")
        os.chmod(os.path.join(self.gates_dir, "fail-proof"), 0o755)
        self.edit_state(lambda st: st.update(stage="units"))
        self.edit_state(lambda st: st["units"][0].update(status="build"))

    def test_a_skipped_gate_says_why_and_lets_the_unit_through(self):
        self.hygiene_unit({"src/a.ts": "export const a = 2;\n"})
        self.set_gates(on=True, enabled=("record-valid", "units-done", "fail-proof"))
        self.edit_state(lambda st: st["units"][0].update(status="hygiene"))
        code, out = self.tr("advance", self.task, "--unit", "U1", "--to", "review")
        self.assertEqual(code, 0, out)
        self.assertIn("GATE fail-proof skipped trigger hygiene absent", out)
        self.assertEqual(self.state()["units"][0]["gates"]["fail-proof"]["result"], "skipped")

    def test_with_conditional_stages_off_every_gate_runs_as_before(self):
        self.hygiene_unit({"src/a.ts": "export const a = 2;\n"})
        self.set_gates(on=False, enabled=("record-valid", "units-done", "fail-proof"))
        self.edit_state(lambda st: st["units"][0].update(status="hygiene"))
        code, out = self.tr("advance", self.task, "--unit", "U1", "--to", "review")
        self.assertEqual(code, 1, out)
        self.assertIn("fail-proof: fail", out)
        code, out = self.tr("advance", self.task, "--unit", "U1", "--to", "build")
        self.edit_state(lambda st: st["units"][0].update(status="build"))
        code, out = self.tr("advance", self.task, "--unit", "U1", "--to", "review")
        self.assertEqual(code, 1, out)
        self.assertIn("conditional stages are off", out)

    def test_build_skips_hygiene_only_when_its_trigger_is_absent(self):
        self.hygiene_unit({"src/a.ts": "export const a = 2;\n"})
        self.set_gates(on=True, enabled=("record-valid", "units-done", "fail-proof"))
        code, out = self.tr("advance", self.task, "--unit", "U1", "--to", "review")
        self.assertEqual(code, 0, out)
        gates = self.state()["units"][0]["gates"]
        self.assertEqual(gates["step:hygiene"]["result"], "skipped")
        self.assertEqual(gates["fail-proof"]["result"], "skipped")
        self.assertIn("hygiene skipped: trigger absent", out)

    def test_skipping_hygiene_still_runs_its_unconditional_gates(self):
        # removal-scope is a hygiene gate with no trigger: a skip that never recorded it left the push refused.
        self.hygiene_unit({"src/a.ts": "export const a = 2;\n"})
        steps = {"build": [], "hygiene": ["fail-proof", "removal-scope"], "review": [], "triage": []}
        self.set_gates(on=True, steps=steps, enabled=("record-valid", "units-done", "fail-proof", "removal-scope"))
        gate = os.path.join(self.gates_dir, "removal-scope")
        with open(gate, "w") as fh:
            fh.write("#!/bin/sh\necho 'one removal, in scope'\nexit 1\n")
        os.chmod(gate, 0o755)
        code, out = self.tr("advance", self.task, "--unit", "U1", "--to", "review")
        self.assertEqual(code, 1, out)
        self.assertIn("removal-scope: fail", out)
        with open(gate, "w") as fh:
            fh.write("#!/bin/sh\necho 'no removals'\nexit 0\n")
        code, out = self.tr("advance", self.task, "--unit", "U1", "--to", "review")
        self.assertEqual(code, 0, out)
        gates = self.state()["units"][0]["gates"]
        self.assertEqual((gates["removal-scope"]["result"], gates["fail-proof"]["result"]), ("pass", "skipped"))

    def test_build_cannot_skip_hygiene_when_the_change_adds_a_test(self):
        self.hygiene_unit({"src/a.test.ts": "test('a', () => {});\n"})
        self.set_gates(on=True, enabled=("record-valid", "units-done", "fail-proof"))
        code, out = self.tr("advance", self.task, "--unit", "U1", "--to", "review")
        self.assertEqual(code, 1, out)
        self.assertIn("the hygiene trigger fired", out)
        self.assertEqual(self.state()["units"][0]["status"], "build")

    def test_preflight_accepts_a_gate_skipped_at_head(self):
        release = importlib.import_module("release")
        self.assertIn("skipped", release.PASSING)


class TrackFloor(Fixture):
    GATE = os.path.join(SCRIPTS, "gates", "track-floor")

    def gate(self, *extra):
        p = subprocess.run([self.GATE, "--task-dir", self.task, *extra], capture_output=True, text=True,
                           env=dict(os.environ))
        return p.returncode, p.stdout

    def test_a_migration_rules_out_fix_and_only_a_new_service_needs_capability(self):
        """Recalibrated to the spec's tracks: every real Change task came out Capability on a migration or a lint
        ledger entry (ISS-11, 12, 5, 13, 8, 6)."""
        self.init_task(track="fix")
        wt, base = self.repo({"src/a.ts": "export const a = 1;\n", "scripts/lint/ledger.json": "{}\n"})
        self.attach("U1", wt, base)
        self.commit(wt, {"scripts/lint/ledger.json": '{"a": 1}\n'})
        self.assertEqual(triggers.track_floor(self.task, "U1")["floor"], "fix", "a lint ledger entry raises nothing")
        self.commit(wt, {"packages/database/prisma/migrations/20261218_x/migration.sql": "ALTER TABLE x;\n"})
        code, out = self.gate("--unit", "U1")
        self.assertEqual(code, 1, out)
        self.assertIn("below the floor change", out)
        self.assertIn("a migration: packages/database/prisma/migrations/20261218_x/migration.sql", out)
        self.assertEqual(self.tr("set-track", self.task, "--track", "change")[0], 0)
        code, out = self.gate("--unit", "U1")
        self.assertEqual(code, 0, out)
        self.commit(wt, {".github/workflows/ci.yml": "on: push\n"})
        self.assertIn("infrastructure configuration: .github/workflows/ci.yml (.github/workflows/**)",
                      triggers.track_floor(self.task, "U1")["reasons"])
        self.commit(wt, {"packages/newsvc/package.json": '{"name": "newsvc"}\n'})
        res = triggers.track_floor(self.task, "U1")
        self.assertEqual(res["floor"], "capability")
        self.assertIn("a new package or app: packages/newsvc/package.json", res["reasons"])

    def test_size_and_exported_interfaces_raise_a_fix_to_change(self):
        self.init_task(track="fix")
        wt, base = self.repo({"packages/api/x.ts": "export const x = 1;\n", "src/b.ts": "const b = 1;\n"})
        self.attach("U1", wt, base)
        self.commit(wt, {"src/b.ts": "const b = 2;\n"})
        self.assertEqual(triggers.track_floor(self.task, "U1")["floor"], "fix")
        self.commit(wt, {"packages/api/x.ts": "export const x = 2;\nexport const y = 3;\n"})
        res = triggers.track_floor(self.task, "U1")
        self.assertEqual(res["floor"], "change")
        self.assertIn("an exported interface changes: packages/api/x.ts", res["reasons"])
        self.commit(wt, {"src/big.ts": "x\n" * 400, "pnpm-lock.yaml": "y\n" * 900})
        self.assertIn("more than 300 changed lines: 405", triggers.track_floor(self.task, "U1")["reasons"])  # lockfile not counted

    def test_set_track_raises_and_never_lowers(self):
        self.init_task(track="change")
        code, out = self.tr("set-track", self.task, "--track", "fix")
        self.assertEqual(code, 1)
        self.assertIn("not a raise", out)
        self.assertEqual(self.tr("set-track", self.task, "--track", "capability")[0], 0)
        st = self.state()
        self.assertEqual(st["track"], "capability")
        self.assertEqual(st["history"][-1]["to"], "track:capability")
        self.assertNotIn((None, "track:capability"), runlog.wall_seconds(self.task))

    def test_an_operate_task_passes(self):
        self.init_task(track="operate")
        self.assertEqual(self.gate()[0], 0)


class ContextPack(Fixture):
    def setUp(self):
        super().setUp()
        self.cp = script("context-pack")
        self.init_task()
        self.wt, self.base = self.repo({"src/AGENTS.md": "# Src conventions\n", "AGENTS.md": "# Root\n",
                                        "src/a.ts": "export const a = 1;\nconst b = 2;\n",
                                        "src/a.test.ts": "test('a', () => {});\n"})
        self.attach("U1", self.wt, self.base)
        self.brief = os.path.join(self.task, "units", "U1", "brief.json")
        write(self.brief, {"goal": "Do it", "acceptance_criteria": ["AC-1: it works"], "files_in_scope": [
            "src/a*.ts", "src/new/**"], "constraints": ["D-1: use the queue"], "read_first": ["plan.md"]})

    def test_the_pack_gathers_files_conventions_and_decisions_once(self):
        md, built = self.cp.ensure(self.task, "U1")
        self.assertTrue(built)
        with open(md) as fh:
            text = fh.read()
        for want in ("`src/a.ts` (2 lines)", "`export const a = 1;`", "`src/a.test.ts` (1 lines) test", "`src/new/**`",
                     "`AGENTS.md`", "`src/AGENTS.md`", "D-1: use the queue", "AC-1: it works"):
            self.assertIn(want, text)
        self.assertFalse(self.cp.ensure(self.task, "U1")[1], "a current pack is not rebuilt")
        write(self.brief, {"goal": "Changed", "files_in_scope": ["src/a.ts"]})
        self.assertTrue(self.cp.ensure(self.task, "U1")[1], "a changed brief rebuilds the pack")

    def test_a_binary_file_in_scope_is_listed_without_reading_it(self):
        with open(os.path.join(self.wt, "src", "logo.png"), "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n\x00\x00\xff\xfe")
        base = self.commit(self.wt, {})
        self.attach("U1", self.wt, base)
        write(self.brief, {"goal": "Do it", "files_in_scope": ["src/**"]})
        md, built = self.cp.ensure(self.task, "U1")
        self.assertTrue(built)
        with open(md) as fh:
            text = fh.read()
        self.assertIn("`src/logo.png` (binary)", text)
        self.assertIn("`export const a = 1;`", text)


if __name__ == "__main__":
    unittest.main()
