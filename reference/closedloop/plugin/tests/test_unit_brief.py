"""unit-run.py brief: the implementer's brief comes from the recorded plan, never by hand (ISS-1's hand-written
briefs missed D-13 on U3 and left base_commit null)."""
import json
import os
import subprocess
import tempfile
import unittest

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")

PLAN = """# Implementation Plan: X

## Outline

**Goal:** g
**Out of scope:** the cloud side
**Records relied on:** DOC-2 (approved: ledger table)
- U1: build the ledger
- U2: report from it

## Acceptance Criteria

| ID | Criterion |
|---|---|
| AC-1 | rows are kept |
| AC-2 | rows are reported |

## Decisions

- D-1: one row per cause.
- D-2: reported rows are kept a day.

## Tasks

### U1: Build the ledger

- **Scope:** `src/ledger.ts`
- **Criteria:** AC-1
- **Depends on:** none

- [ ] **T-1.1**: the table, per D-1 and DOC-2.

### U2: Report from it

- **Scope:** `src/report.ts`
- **Criteria:** AC-2
- **Depends on:** U1

- [ ] **T-2.1**: report, per D-2.
"""

RECORD = """# ADR: ledger

**Status:** APPROVED (published as DOC-2) | **Relates to:** X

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
            self.assertIn("DOC-2 (approved: ledger table): Option 1: a dedicated table.", cons)
            self.assertIn("name the index", cons)
            self.assertNotIn("not U1's", cons)
            self.assertNotIn("a note", cons)
            self.assertIn("plan-wide point", cons)  # names no unit: every unit's implementer settles it
            self.assertIn("Work of U2 (report from it)", b["out_of_scope"])


if __name__ == "__main__":
    unittest.main()
