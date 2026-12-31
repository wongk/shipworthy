"""Tests for re-planning after a merge: transition.py plan-revised and the re-brief check on leaving planned."""
import hashlib
import io
import json
import os
os.environ["DELIVERY_CLOSEDLOOP_SYNC"] = "0"  # never move real ClosedLoop issues from a test
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, SCRIPTS)


def write_gate(gates_dir, name, code, out=""):
    path = os.path.join(gates_dir, name)
    with open(path, "w") as fh:
        fh.write(f"#!/bin/sh\necho '{out}'\nexit {code}\n")
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)


def brief(uid, plan_version):
    doc = {"task_id": "T1", "unit_id": uid, "role": "implementer", "track": "change", "goal": "g",
           "base_commit": "a" * 40, "acceptance_criteria": ["AC-1: x"], "read_first": [], "files_in_scope": ["src/**"],
           "out_of_scope": [], "constraints": [], "output_skeleton": "skeletons/verdict.json"}
    if plan_version is not None:
        doc["plan_version"] = plan_version
    return doc


class Replan(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.task = os.path.join(root, "task")
        self.gates = os.path.join(root, "gates")
        os.makedirs(self.gates)
        self.config = os.path.join(root, "gates.json")
        with open(self.config, "w") as fh:
            json.dump({"stages": {"plan": ["plan-gate"], "units": ["units-done"]},
                       "steps": {"build": ["g"]}, "enabled": {"record-valid": 1, "units-done": 1, "g": 1,
                                                              "plan-gate": 1}}, fh)
        write_gate(self.gates, "g", 0, "ok")
        write_gate(self.gates, "plan-gate", 0, "plan ok")
        os.environ["DELIVERY_GATES_DIR"] = self.gates
        os.environ["DELIVERY_GATES_CONFIG"] = self.config
        import importlib
        import transition
        self.t = importlib.reload(transition)
        self.ok("init", self.task, "--task-id", "T1", "--track", "change", "--repo-root", root)
        self.v1 = self.plan_file("plan.md", "# Plan v1\n")
        self.ok("set-plan", self.task, "--path", self.v1)
        for uid in ("U1", "U2", "U3"):
            self.ok("add-unit", self.task, "--id", uid, "--title", uid)
        for stage in ("requirements", "plan", "units"):
            self.ok("advance", self.task, "--to", stage)
        self.ok("advance", self.task, "--unit", "U1", "--to", "build")

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("DELIVERY_GATES_DIR", None)
        os.environ.pop("DELIVERY_GATES_CONFIG", None)

    def run_t(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = self.t.main(list(argv))
        return code, buf.getvalue()

    def ok(self, *argv):
        code, out = self.run_t(*argv)
        self.assertEqual(code, 0, out)
        return out

    def refused(self, contains, *argv):
        code, out = self.run_t(*argv)
        self.assertEqual(code, 1, out)
        self.assertIn(contains, out)
        return out

    def plan_file(self, name, text):
        path = os.path.join(self.task, name)
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def state(self):
        with open(os.path.join(self.task, "state.json")) as fh:
            return json.load(fh)

    def unit(self, uid):
        return next(u for u in self.state()["units"] if u["id"] == uid)

    def write_brief(self, uid, plan_version):
        os.makedirs(os.path.join(self.task, "units", uid), exist_ok=True)
        with open(os.path.join(self.task, "units", uid, "brief.json"), "w") as fh:
            json.dump(brief(uid, plan_version), fh)

    def revise(self, text="# Plan v2\n\n## Re-plan\n\n- U2: re-briefed after U1's deviation D1\n", version=2):
        path = self.plan_file(f"plan.v{version}.md", text)
        sha = hashlib.sha256(text.encode()).hexdigest()
        return self.run_t("plan-revised", self.task, "--version", str(version), "--sha256", sha, "--path", path)

    def test_revised_plan_marks_planned_units_and_records_the_version(self):
        code, out = self.revise()
        self.assertEqual(code, 0, out)
        self.assertIn("GATE plan-gate pass", out)
        self.assertIn("rebrief before starting: U2, U3", out)
        st = self.state()
        self.assertEqual(st["plan"]["version"], 2)
        self.assertTrue(st["plan"]["path"].endswith("plan.v2.md"))
        self.assertNotIn("rebrief_needed", self.unit("U1"))
        self.assertTrue(self.unit("U2")["rebrief_needed"])
        self.assertEqual(st["history"][-1]["to"], "plan v2")
        self.assertIn("U2 planned REBRIEF", self.ok("show", self.task))

    def critic(self, plan_text, *blocking):
        os.makedirs(os.path.join(self.task, "critic"), exist_ok=True)
        with open(os.path.join(self.task, "critic", "findings.json"), "w") as fh:
            json.dump({"plan_sha256": hashlib.sha256(plan_text.encode()).hexdigest(), "findings": list(blocking)}, fh)

    def waive_critic(self, *more):
        return self.run_t("waive", self.task, "--gate", "critic-clear", "--by", "kris", "--reason", "asked F-1; yes", *more)

    def test_a_critic_waiver_covers_only_the_findings_it_was_asked_about(self):
        # iss-17: a waiver of the first plan's F-1 cleared the critic gate for every later version, unread.
        with open(self.config) as fh:
            cfg = json.load(fh)
        cfg["stages"]["plan"], cfg["enabled"]["critic-clear"] = ["critic-clear"], 1
        with open(self.config, "w") as fh:
            json.dump(cfg, fh)
        write_gate(self.gates, "critic-clear", 1, "blocking F-1")
        self.assertIn("no critic/findings.json", self.waive_critic()[1])
        self.assertEqual(self.revise("v2", 2)[0], 1)
        self.critic("v2", "F-1")
        self.assertEqual(self.waive_critic()[0], 0)
        code, out = self.revise("v2 edited", 2)
        self.assertEqual(code, 1, "a version the critic has not read")
        code, out = self.revise("v2", 2)
        self.assertEqual(code, 0, out)
        self.assertIn("GATE critic-clear waived", out)
        self.critic("v3", "a new F-1")
        code, out = self.revise("v3", 3)
        self.assertEqual(code, 1, out)
        self.assertIn("answered an earlier critic review: asked F-1; yes", out)
        self.assertEqual(self.state()["plan"]["version"], 2)
        self.assertEqual(self.waive_critic("--standing")[0], 0)
        self.assertEqual(self.revise("v3", 3)[0], 0)
        self.critic("v4", "another")
        self.assertEqual(self.revise("v4", 4)[0], 0, "the answer covered later plans")
        self.assertIn("--standing is for critic-clear",
                      self.run_t("waive", self.task, "--gate", "g", "--by", "k", "--reason", "r", "--standing")[1])

    def test_a_critic_waiver_while_planning_survives_an_edit_but_not_another_critic_run(self):
        self.critic("v1", "F-1")
        findings = self.t.critic_findings(self.task)[0]
        st = {"stage": "plan", "plan": {"sha256": "edited"}}
        holds = lambda w, st=st: self.t.critic_waiver_holds(w, self.task, st)
        self.assertTrue(holds({"critic_findings": findings}))
        self.critic("edited", "F-9")
        self.assertFalse(holds({"critic_findings": findings}))
        legacy = {"by": "kris"}  # recorded before waivers named their findings
        self.assertTrue(holds(legacy))
        self.assertFalse(holds(legacy, dict(st, stage="units")))

    def test_planned_unit_refuses_to_start_until_rebriefed_from_the_current_version(self):
        self.assertEqual(self.revise()[0], 0)
        self.refused("no units/U2/brief.json", "advance", self.task, "--unit", "U2", "--to", "build")
        self.write_brief("U2", None)
        self.refused("written from plan vNone, and the plan is now v2", "advance", self.task, "--unit", "U2",
                     "--to", "build")
        self.write_brief("U2", 1)
        self.refused("regenerate the brief from the current plan", "advance", self.task, "--unit", "U2",
                     "--to", "build")
        self.assertEqual(self.unit("U2")["status"], "planned")
        self.write_brief("U2", 2)
        self.ok("advance", self.task, "--unit", "U2", "--to", "build")
        self.assertNotIn("rebrief_needed", self.unit("U2"))

    def test_a_revised_plan_moves_planned_units_behind_their_new_dependencies(self):
        # ISS-10: plan v2 put U3 behind a new U6, and the record kept U3 behind U2 only.
        text = ("# Plan v2\n\n## Tasks\n\n### U2: two\n\n- **Depends on:** U1\n\n### U3: three\n\n"
                "- **Depends on:** U4 (which depends on U2)\n\n### U4: four\n\n- **Depends on:** U2\n")
        self.refused("U3 depends on U4, which the record does not have: add-unit it first", "plan-revised",
                     self.task, "--version", "2", "--sha256", hashlib.sha256(text.encode()).hexdigest(), "--path",
                     self.plan_file("plan.v2.md", text))
        self.assertIsNone(self.state()["plan"]["version"])
        self.ok("add-unit", self.task, "--id", "U4", "--title", "U4", "--depends-on", "U2")
        code, out = self.revise(text)
        self.assertEqual(code, 0, out)
        self.assertIn("DEPENDS U3 depends on U4, U2 (was nothing)", out)
        self.assertEqual((self.unit("U2")["depends_on"], self.unit("U3")["depends_on"]), (["U1"], ["U4", "U2"]))

    def test_a_failing_plan_gate_keeps_the_old_version(self):
        write_gate(self.gates, "plan-gate", 1, "U2 and U3 both touch file x")
        code, out = self.revise()
        self.assertEqual(code, 1, out)
        self.assertIn("plan-gate: fail: U2 and U3 both touch file x", out)
        st = self.state()
        self.assertIsNone(st["plan"]["version"])
        self.assertEqual(st["plan"]["path"], self.v1)
        self.assertNotIn("rebrief_needed", self.unit("U2"))
        # Nothing was recorded, so the units start on their old briefs.
        self.ok("advance", self.task, "--unit", "U2", "--to", "build")

    def test_a_unit_scope_check_returned_goes_on_only_from_a_brief_of_the_new_plan(self):
        # ISS-18 U2: "return to the planner" on a unit at build had no command behind it.
        st = self.state()
        st["units"][0]["gates"] = {"scope-check": {"result": "fail", "commit": None, "at": "2026-12-24T17:01:37Z",
                                                   "detail": "1 problem(s): return to the planner: 6 scope widenings"}}
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(st, fh)
        code, out = self.revise()
        self.assertEqual(code, 0, out)
        self.assertIn("rebrief before starting: U1, U2, U3", out)
        self.write_brief("U1", 1)
        self.refused("regenerate the brief from the current plan", "advance", self.task, "--unit", "U1", "--to",
                     "hygiene")
        self.assertEqual(self.unit("U1")["status"], "build")
        self.write_brief("U1", 2)
        self.ok("advance", self.task, "--unit", "U1", "--to", "hygiene")
        self.assertNotIn("rebrief_needed", self.unit("U1"))

    def test_refusals(self):
        path = self.plan_file("plan.v2.md", "# Plan v2\n")
        self.refused("has sha256", "plan-revised", self.task, "--version", "2", "--sha256", "0" * 64, "--path", path)
        self.assertEqual(self.revise()[0], 0)
        code, out = self.revise(version=2)
        self.assertEqual(code, 1)
        self.assertIn("not newer than the recorded v2", out)

    def test_only_in_stage_units(self):
        other = os.path.join(self.tmp.name, "other")
        self.ok("init", other, "--task-id", "T2", "--track", "change", "--repo-root", self.tmp.name)
        self.refused("use set-plan", "plan-revised", other, "--version", "2", "--sha256", "0" * 64)


if __name__ == "__main__":
    unittest.main()
