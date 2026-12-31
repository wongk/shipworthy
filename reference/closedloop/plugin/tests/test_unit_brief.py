"""unit-run.py brief: the implementer's brief comes from the recorded plan, never by hand (ISS-5's hand-written
briefs missed D-13 on U3 and left base_commit null)."""
import json
import os
import subprocess
import tempfile
import unittest

PLUGIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(PLUGIN, "scripts")

PLAN = """# Implementation Plan: X

## Outline

**Goal:** g
**Out of scope:** the cloud side
**Records relied on:** DOC-7 (approved: ledger table)

**Units:**
- U1 \u2014 build the ledger
- U2 \u2014 report from it

## Acceptance Criteria

| ID | Criterion |
|---|---|
| AC-1 | rows are kept |
| AC-2 | rows are reported |

## Decisions

### D-1: one row per cause.

Each cause is its own row.

### D-2: reported rows are kept a day.

## Tasks

### U1: Build the ledger

- **Scope:** `src/ledger.ts`
- **Criteria:** AC-1
- **Depends on:** none

- [ ] **T-1.1**: the table, per D-1 and DOC-7.

### U2: Report from it

- **Scope:** `src/report.ts`
- **Criteria:** AC-2
- **Depends on:** U1

- [ ] **T-2.1**: report, per D-2.
"""

RECORD = """# ADR: ledger

**Status:** APPROVED (published as DOC-7) | **Relates to:** X

## Decision

Where the rows live.

## Recommendation

Option 1: a dedicated table.
"""


class Brief(unittest.TestCase):
    def test_the_brief_carries_what_the_units_section_cites(self):
        with tempfile.TemporaryDirectory() as t:
            open(os.path.join(t, "plan.md"), "w").write(PLAN)
            os.makedirs(os.path.join(t, "records"))
            open(os.path.join(t, "records", "ADR-1.md"), "w").write(RECORD)
            os.makedirs(os.path.join(t, "critic"))
            json.dump({"findings": [
                {"id": "F-1", "grade": "should_fix", "where": "U1 T-1.1", "text": "name the index"},
                {"id": "F-2", "grade": "should_fix", "where": "U2 T-2.1", "text": "not U1's"},
                {"id": "F-3", "grade": "note", "where": "U1", "text": "a note"},
                {"id": "F-4", "grade": "should_fix", "where": "Test Plan", "text": "plan-wide point"}]},
                open(os.path.join(t, "critic", "findings.json"), "w"))
            st = {"task_id": "T1", "track": "change", "plan": {"path": "plan.md", "version": 2},
                  "units": [{"id": "U1", "status": "planned", "base": None}]}
            json.dump(st, open(os.path.join(t, "state.json"), "w"))
            run = lambda: subprocess.run(["python3", os.path.join(SCRIPTS, "unit-run.py"), "brief", "--task-dir", t,
                                          "--unit", "U1"], capture_output=True, text=True)
            r = run()
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("run unit-run.py worktree first", r.stderr)
            st["units"][0]["base"] = "a" * 40
            json.dump(st, open(os.path.join(t, "state.json"), "w"))
            r = run()
            self.assertEqual(r.returncode, 0, r.stderr)
            b = json.load(open(os.path.join(t, "units", "U1", "brief.json")))
            self.assertEqual((b["base_commit"], b["plan_version"], b["goal"]), ("a" * 40, 2, "build the ledger"))
            self.assertEqual(b["acceptance_criteria"], ["AC-1: rows are kept"])
            self.assertEqual(b["files_in_scope"], ["src/ledger.ts"])
            cons = "\n".join(b["constraints"])
            self.assertIn("D-1: one row per cause.", cons)
            self.assertNotIn("D-2", cons)
            self.assertIn("DOC-7 (approved: ledger table): Option 1: a dedicated table.", cons)
            self.assertIn("name the index", cons)
            self.assertNotIn("not U1's", cons)
            self.assertNotIn("a note", cons)
            self.assertIn("plan-wide point", cons)  # names no unit: every unit's implementer settles it
            self.assertIn("Work of U2 (report from it)", b["out_of_scope"])

    def test_a_protected_path_a_finding_asks_for_is_put_to_the_operator_before_the_build(self):
        # ISS-19 U1: critic F-3 asked for a lint rule edit; the operator was asked only after the build made it.
        rule = "scripts/lint/rules/population.ts"
        with tempfile.TemporaryDirectory() as t:
            open(os.path.join(t, "plan.md"), "w").write(PLAN.replace("`src/ledger.ts`", "`src/ledger.ts`, `.github/ci.yml`"))
            os.makedirs(os.path.join(t, "critic"))
            json.dump({"findings": [
                {"id": "F-1", "grade": "should_fix", "where": "U1", "text": f"Add {rule} to U1's scope. See `{rule}`."},
                {"id": "F-2", "grade": "should_fix", "where": "U2", "text": "Edit .husky/pre-push."}]},
                open(os.path.join(t, "critic", "findings.json"), "w"))
            st = {"task_id": "T1", "track": "change", "plan": {"path": "plan.md", "version": 1},
                  "units": [{"id": "U1", "status": "planned", "base": "a" * 40}]}

            def brief(*approved):
                st["waivers"] = [{"gate": f"machinery:{p}", "unit": u} for p, u in approved]
                json.dump(st, open(os.path.join(t, "state.json"), "w"))
                r = subprocess.run(["python3", os.path.join(SCRIPTS, "unit-run.py"), "brief", "--task-dir", t,
                                    "--unit", "U1"], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
                return r.stdout, json.load(open(os.path.join(t, "units", "U1", "brief.json")))["constraints"]
            out, cons = brief((rule, "U2"))
            self.assertIn(f"ASK the operator before U1 builds: its scope or a critic finding names protected path(s) "
                          f".github/ci.yml, {rule}.", out)
            self.assertIn(f"not approved for this unit: .github/ci.yml, {rule}.", cons[-1])
            out, cons = brief((rule, "U1"), (".github/ci.yml", "U1"))
            self.assertNotIn("ASK", out)
            self.assertNotIn("not approved", "\n".join(cons))

    def test_the_shipped_plan_skeleton_gives_the_brief_its_goals_and_decisions(self):
        # The skeleton lists units under **Units:** with a dash between id and line, and decisions as `### D-1:`
        # headings; the brief's `- U1: ` and `- D-1: ` patterns matched neither, so it lost goals and decisions.
        with open(os.path.join(PLUGIN, "skeletons", "plan.md")) as fh:
            skeleton = fh.read()
        self.assertIn("- [ ] **T-1.1**: <task> in", skeleton)
        plan = skeleton.replace("- [ ] **T-1.1**: <task> in", "- [ ] **T-1.1**: <task>, per D-1, in")
        with tempfile.TemporaryDirectory() as t:
            open(os.path.join(t, "plan.md"), "w").write(plan)
            st = {"task_id": "T1", "track": "change", "plan": {"path": "plan.md", "version": 1},
                  "units": [{"id": "U1", "status": "planned", "base": "a" * 40}]}
            json.dump(st, open(os.path.join(t, "state.json"), "w"))
            r = subprocess.run(["python3", os.path.join(SCRIPTS, "unit-run.py"), "brief", "--task-dir", t,
                                "--unit", "U1"], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            b = json.load(open(os.path.join(t, "units", "U1", "brief.json")))
            self.assertEqual(b["goal"], "<one line: what lands and why it is mergeable alone>")
            self.assertIn("D-1: <decision in one line>", b["constraints"])
            self.assertIn("Work of U2 (<one line>)", b["out_of_scope"])


if __name__ == "__main__":
    unittest.main()
