"""Tests for the Revision 5.1 unit-loop pieces outside the review gates: the test engineer's removal scope, patch
dependencies, the escalation policy, the PR watch's ready gates and the plan's tests-first field.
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
GATES = os.path.join(ROOT, "scripts", "gates")
sys.path.insert(0, os.path.join(ROOT, "scripts"))

GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

TEST = 'import { add } from "./math";\n\nit("adds", () => {\n  expect(add(1, 1)).toBe(2);\n});\n'
MATH = "// add two numbers\nexport function add(a: number, b: number) {\n  return a + b;\n}\n"


class Repo(unittest.TestCase):
    """A worktree with a base commit, and a task dir whose unit U1 is cut from it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.wt = os.path.join(self.tmp, "wt")
        self.task = os.path.join(self.tmp, "task")
        self.units = os.path.join(self.task, "units", "U1")
        os.makedirs(self.units)
        subprocess.run(["git", "init", "-q", "-b", "main", self.wt], check=True, env=GIT_ENV)
        self.base = self.commit({"src/math.ts": MATH, "src/math.test.ts": TEST}, "base")
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump({"units": [{"id": "U1", "status": "hygiene", "worktree": self.wt, "base": self.base}],
                       "waivers": []}, fh)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, *argv):
        return subprocess.run(["git", "-C", self.wt, *argv], check=True, capture_output=True, text=True,
                              env=GIT_ENV).stdout.strip()

    def commit(self, files, msg):
        for rel, text in files.items():
            path = os.path.join(self.wt, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg)
        return self.git("rev-parse", "HEAD")

    def gate(self, name):
        p = subprocess.run([os.path.join(GATES, name), "--task-dir", self.task, "--unit", "U1"],
                           capture_output=True, text=True, env=GIT_ENV)
        return p.returncode, p.stdout + p.stderr

    def assertGate(self, name, code, contains=None):
        got, out = self.gate(name)
        self.assertEqual(got, code, out)
        if contains:
            self.assertIn(contains, out)
        return out


class Built(Repo):
    """The implementer's commit over the base: a production comment and line, and a noise test."""

    def setUp(self):
        super().setUp()
        self.built = self.commit({"src/math.ts": MATH + "// TODO: overflow\nexport const two = add(1, 1);\n",
                                  "src/math.test.ts": TEST + 'it("noise", () => {\n  expect(1).toBe(1);\n});\n'},
                                 "implementer")

    def ran(self, mode="hygiene", start=None):
        runs = [{"mode": mode, "from": start or self.built, "to": self.git("rev-parse", "HEAD")}]
        with open(os.path.join(self.units, "test-engineer-runs.json"), "w") as fh:
            json.dump(runs, fh)


class RemovalScope(Built):
    """Revision 5.1: the test engineer removes only test code and comments this change added."""

    def test_removing_tests_and_comments_the_change_added_passes(self):
        self.commit({"src/math.test.ts": TEST, "src/math.ts": MATH + "export const two = add(1, 1);\n"}, "prune")
        self.ran()
        self.assertGate("removal-scope", 0, "1 test-engineer span(s)")

    def test_removing_a_line_the_base_had_fails(self):
        self.commit({"src/math.test.ts": TEST.replace("  expect(add(1, 1)).toBe(2);\n", "")
                     + 'it("noise", () => {\n  expect(1).toBe(1);\n});\n'}, "prune too much")
        self.ran()
        self.assertGate("removal-scope", 1, "removed 1 line(s) src/math.test.ts had before this change")

    def test_a_production_comment_the_base_had_stays(self):
        self.commit({"src/math.ts": MATH.replace("// add two numbers\n", "")
                     + "// TODO: overflow\nexport const two = add(1, 1);\n"}, "drop old comment")
        self.ran()
        self.assertGate("removal-scope", 1, "src/math.ts had before this change")

    def test_production_code_is_not_the_test_engineers(self):
        self.commit({"src/math.ts": MATH + "// TODO: overflow\nexport const two = 2;\n"}, "edit code")
        self.ran()
        out = self.assertGate("removal-scope", 1, "changed production file src/math.ts")
        self.assertIn("removed 1 non-comment line(s) from src/math.ts", out)

    def test_a_removed_line_starting_with_two_dashes_is_not_a_diff_header(self):
        # Removing `-- seed rows` shows in the diff as `--- seed rows`, the shape of a file header line.
        self.base = self.commit({"db/seed.sql": "-- seed rows\nINSERT INTO t VALUES (1);\n"}, "base sql")
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump({"units": [{"id": "U1", "status": "hygiene", "worktree": self.wt, "base": self.base}],
                       "waivers": []}, fh)
        start = self.git("rev-parse", "HEAD")
        self.commit({"db/seed.sql": "INSERT INTO t VALUES (1);\n"}, "drop the base's sql comment")
        self.ran(start=start)
        out = self.assertGate("removal-scope", 1, "removed 1 non-comment line(s) from db/seed.sql")
        self.assertIn("removed 1 line(s) db/seed.sql had before this change", out)

    def test_tests_written_first_keep_their_assertions(self):
        first = self.commit({"src/math.test.ts": TEST + 'it("doubles", () => {\n  expect(double(2)).toBe(4);\n});\n'},
                            "tests first")
        self.ran(mode="first", start=self.built)
        self.assertGate("removal-scope", 0)
        self.commit({"src/math.test.ts": TEST + 'it("doubles", () => {\n  expect(double(2)).toBeDefined();\n});\n'},
                    "implementer weakens the test")
        with open(os.path.join(self.units, "test-engineer-runs.json"), "w") as fh:
            json.dump([{"mode": "first", "from": self.built, "to": first}], fh)
        self.assertGate("removal-scope", 1, "assertion(s) the test engineer wrote before the build are gone")
        with open(os.path.join(self.units, "verdict.json"), "w") as fh:
            json.dump({"test_edits": [{"file": "src/math.test.ts", "criterion": "AC-1"}]}, fh)
        self.assertGate("removal-scope", 0)

    def test_a_renamed_tests_first_file_is_judged_under_its_new_name(self):
        self.commit({"src/new.test.ts": TEST}, "tests first")
        self.ran(mode="first", start=self.built)
        self.git("mv", "src/new.test.ts", "src/newer.test.ts")
        self.git("commit", "-qm", "rename")
        self.assertGate("removal-scope", 0)
        self.git("mv", "src/newer.test.ts", "src/new.test-db.ts")
        self.git("commit", "-qm", "a name no test run collects")
        self.assertGate("removal-scope", 1, "assertion(s) the test engineer wrote before the build are gone")
        with open(os.path.join(self.units, "verdict.json"), "w") as fh:
            json.dump({"test_edits": [{"file": "src/new.test-db.ts", "criterion": "AC-1"}]}, fh)
        self.assertGate("removal-scope", 0)

    def test_no_session_recorded_is_nothing_to_check(self):
        self.assertGate("removal-scope", 0, "no test-engineer session recorded")


class TestScopeHook(Built):
    """scripts/hooks/test-scope.py refuses the test engineer's out-of-scope edit before it happens."""

    HOOK = os.path.join(ROOT, "scripts", "hooks", "test-scope.py")

    def hook(self, tool, role="test-engineer", **tool_input):
        env = dict(GIT_ENV, DELIVERY_ROLE=role, DELIVERY_WORKTREE=self.wt, DELIVERY_BASE=self.base)
        p = subprocess.run(["python3", "-I", self.HOOK], input=json.dumps({"tool_name": tool, "tool_input": tool_input}),
                           capture_output=True, text=True, env=env)
        return p.returncode, p.stderr

    def path(self, rel):
        return os.path.join(self.wt, rel)

    def test_removing_what_the_change_added_passes(self):
        code, err = self.hook("Edit", file_path=self.path("src/math.test.ts"),
                              old_string='it("noise", () => {\n  expect(1).toBe(1);\n});\n', new_string="")
        self.assertEqual(code, 0, err)
        code, err = self.hook("Edit", file_path=self.path("src/math.ts"), old_string="// TODO: overflow\n",
                              new_string="")
        self.assertEqual(code, 0, err)

    def test_removing_a_line_the_base_had_is_refused(self):
        code, err = self.hook("Edit", file_path=self.path("src/math.test.ts"),
                              old_string="  expect(add(1, 1)).toBe(2);\n", new_string="")
        self.assertEqual(code, 2)
        self.assertIn("was there before this change", err)
        code, err = self.hook("Edit", file_path=self.path("src/math.ts"), old_string="// add two numbers\n",
                              new_string="")
        self.assertEqual(code, 2, err)

    def test_production_code_is_refused(self):
        code, err = self.hook("Edit", file_path=self.path("src/math.ts"), old_string="add(1, 1)", new_string="2")
        self.assertEqual(code, 2)
        self.assertIn("not a test file", err)
        code, _ = self.hook("Write", file_path=self.path("src/new.ts"), content="export const x = 1;\n")
        self.assertEqual(code, 2)

    def test_an_edit_that_creates_a_file_is_held_to_the_same_rules(self):
        # cr-41347: an empty old_string on a missing file creates it, and the hook let it through unread.
        code, err = self.hook("Edit", file_path=self.path("src/made.ts"), old_string="", new_string="export const x = 1;\n")
        self.assertEqual(code, 2, err)
        self.assertIn("not a test file", err)
        code, _ = self.hook("MultiEdit", file_path=self.path("src/made.ts"),
                            edits=[{"old_string": "", "new_string": "export const x = 1;\n"}])
        self.assertEqual(code, 2)
        self.assertEqual(self.hook("Edit", file_path=self.path("src/made.test.ts"), old_string="",
                                   new_string="it('x', () => {});\n")[0], 0)

    def test_other_roles_and_files_outside_the_worktree_pass(self):
        self.assertEqual(self.hook("Edit", role="implementer", file_path=self.path("src/math.ts"),
                                   old_string="add(1, 1)", new_string="2")[0], 0)
        self.assertEqual(self.hook("Write", file_path=os.path.join(self.units, "proofs.json"), content="{}")[0], 0)
        self.assertEqual(self.hook("Write", file_path=self.path("src/new.test.ts"), content="it('x', () => {});\n")[0], 0)


class Escalation(unittest.TestCase):
    def test_a_question_names_a_blocking_row_of_the_policy(self):
        from schemas import question_problems
        q = {"id": "Q-1", "text": "t", "options": ["a", "b"], "recommendation": "a"}
        for row in ("harm", "money", "business_semantics", "contract", "data_loss", "public_contract",
                    "requirement_gap"):
            self.assertEqual(question_problems({"questions": [dict(q, trigger=row)]}), [], row)
        self.assertIn("names no row of the escalation policy",
                      question_problems({"questions": [dict(q, trigger="style")]})[0])
        self.assertIn("decided by the role, not asked",
                      question_problems({"questions": [dict(q, trigger="cheap_detail")]})[0])


class ReadyGates(Repo):
    """watch.py runs config/gates.json `ready` (when enabled) before it reports a PR ready to queue."""

    def setUp(self):
        super().setUp()
        self.gates = os.path.join(self.tmp, "gates")
        os.makedirs(self.gates)
        for name, code in (("removed-callers", 1), ("blocking-resolved", 0)):
            path = os.path.join(self.gates, name)
            with open(path, "w") as fh:
                fh.write(f"#!/bin/sh\necho '{name} said {code}'\nexit {code}\n")
            os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        self.config = os.path.join(self.tmp, "gates.json")
        os.environ["DELIVERY_GATES_DIR"] = self.gates
        os.environ["DELIVERY_GATES_CONFIG"] = self.config
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("watch_mod", os.path.join(ROOT, "scripts", "watch.py"))
        self.watch = importlib.util.module_from_spec(importlib.util.spec_from_loader("watch_mod", loader))
        loader.exec_module(self.watch)

    def tearDown(self):
        os.environ.pop("DELIVERY_GATES_DIR", None)
        os.environ.pop("DELIVERY_GATES_CONFIG", None)
        super().tearDown()

    def configure(self, enabled):
        with open(self.config, "w") as fh:
            json.dump({"ready": ["removed-callers", "blocking-resolved"], "enabled": {g: 1 for g in enabled}}, fh)

    def test_a_failed_ready_gate_is_not_ready(self):
        self.configure(["removed-callers", "blocking-resolved"])
        self.assertEqual(self.watch.ready_gates(self.task, {"id": "U1"}), "gate removed-callers: removed-callers said 1")
        self.configure(["blocking-resolved"])
        self.assertIsNone(self.watch.ready_gates(self.task, {"id": "U1"}))


    def test_a_waived_or_shadow_ready_gate_does_not_hold_the_unit(self):
        # cr-41347: the watch ran its ready gates straight, so a gate the human waived blocked readiness forever.
        self.configure(["removed-callers", "blocking-resolved"])
        with open(os.path.join(self.task, "state.json")) as fh:
            st = json.load(fh)
        st["waivers"] = [{"gate": "removed-callers", "unit": "U1", "by": "kris", "reason": "r", "at": "x", "commit": "h1"}]
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(st, fh)
        self.assertIsNone(self.watch.ready_gates(self.task, {"id": "U1"}, "h1"))
        self.assertEqual(self.watch.ready_gates(self.task, {"id": "U1"}, "h2"), "gate removed-callers: removed-callers said 1",
                         "a waiver bound to a commit holds there only")
        with open(self.config, "w") as fh:
            json.dump({"ready": ["removed-callers", "blocking-resolved"], "enabled": {"removed-callers": 1, "blocking-resolved": 1},
                       "shadow": ["removed-callers"]}, fh)
        self.assertIsNone(self.watch.ready_gates(self.task, {"id": "U1"}, "h2"))


class TestCodeReading(unittest.TestCase):
    def test_a_test_file_and_test_code_are_read_one_way(self):
        # cr-41347: the hook, the gates and the triggers each kept their own reading of "a test".
        import testcode
        for path, file_, code in (("src/a.test.ts", True, True), ("src/a.spec.tsx", True, True),
                                  ("src/__tests__/helpers.ts", False, True), ("e2e/fixtures/user.ts", False, True),
                                  ("tests/test_math.py", False, True), ("src/test_utils.py", False, True),
                                  ("src/latest.ts", False, False), ("src/contest/entry.ts", False, False)):
            with self.subTest(path=path):
                self.assertEqual((testcode.is_test_file(path), testcode.is_test_code(path)), (file_, code))


class TestsFirst(unittest.TestCase):
    def test_the_plan_marks_what_is_written_before_the_build(self):
        import plan
        text = ("## Tasks\n\n### U1: one\n\n- **Scope:** `src/**`\n- **Criteria:** AC-001\n"
                "- **Tests first:** bug reproduction: totals double count; authorization: only owners delete\n\n"
                "### U2: two\n\n- **Scope:** `src/**`\n- **Criteria:** AC-002\n- **Tests first:** none\n")
        units = plan.units(text)
        self.assertEqual(units[0]["tests_first"], ["bug reproduction: totals double count",
                                                   "authorization: only owners delete"])
        self.assertEqual(units[1]["tests_first"], [])


if __name__ == "__main__":
    unittest.main()
