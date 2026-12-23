"""Tests for the requirements gates: spec-valid and questions-clear."""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATES = os.path.join(ROOT, "scripts", "gates")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from schemas import CHECKLIST_KEYS  # noqa: E402

ISSUE = """# Users add links inline

## Context

Carries PRD-1 v2, Associated artifacts. At abc1234 the table has no add control.

## Requirements

1. The table has an add control.
2. The add control is labelled "Link an artifact" (answered 2026-12-09).

## Acceptance criteria

- **AC-1** (Req 1): a user adds a link from Details.
- **AC-2** (Req 2): the control's accessible name is "Link an artifact".

## Dependencies

- **Parent:** PRD-1
- **Blocked by:** {blocked}

## Out of scope

- Bulk linking.

## Assumptions

- **A-1:** search shows 20 results, as the existing reference control does.

## Open questions

{questions}
"""


def readiness(**over):
    r = {
        "task_id": "T-1", "mode": "review", "base_commit": "abc1234",
        "sources": [{"slug": "PRD-1", "version": 2, "file": "PRD-1.md"}, {"slug": "ISS-2", "version": 1, "file": "ISS-2.md"}],
        "summary": "One issue, one gap filled.",
        "issues": [{"key": "ISS-2", "title": "Users add links inline", "file": "issues/ISS-2.md",
                    "action": "update", "ready": True, "blocked_by": [],
                    "checklist": {k: "ok" for k in CHECKLIST_KEYS}}],
        "coverage": [{"source": "Associated artifacts", "issues": ["ISS-2"]}],
        "gaps": [{"id": "G-1", "issue": "ISS-2", "dimension": "limits", "text": "result count",
                   "evidence": ["packages/x.tsx"], "resolution": "assumption", "ref": "ISS-2 A-1"}],
        "assumptions": [{"issue": "ISS-2", "id": "A-1", "user_impact": "Users see 20 results per search.",
                         "basis": "matches the reference control", "impact": "low"}],
        "questions": [],
    }
    r.update(over)
    return r


QUESTION = {"id": "Q-1", "issue": "ISS-2", "trigger": "business_semantics", "text": "Label of the add control?",
            "why": "Screen readers announce it.", "options": ["Link an artifact", "Add link"],
            "recommendation": "Link an artifact: matches the menu.", "default": "Link an artifact",
            "blocks": ["ISS-2 AC-2"], "answer": None}


class RequirementsGates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "requirements")
        os.makedirs(os.path.join(self.out, "issues"))

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, r, issues=None):
        with open(os.path.join(self.out, "readiness.json"), "w") as fh:
            json.dump(r, fh)
        for key, text in (issues or {"ISS-2": ISSUE.format(blocked="none", questions="- none")}).items():
            with open(os.path.join(self.out, "issues", f"{key}.md"), "w") as fh:
                fh.write(text)

    def gate(self, name):
        p = subprocess.run([os.path.join(GATES, name), "--task-dir", self.tmp.name], capture_output=True, text=True)
        return p.returncode, p.stdout

    def test_valid_output_passes_both(self):
        self.write(readiness())
        self.assertEqual(self.gate("spec-valid")[0], 0, self.gate("spec-valid")[1])
        self.assertEqual(self.gate("questions-clear")[0], 0)

    def test_missing_output_is_uncomputable(self):
        self.assertEqual(self.gate("spec-valid")[0], 3)
        self.assertEqual(self.gate("questions-clear")[0], 3)

    def test_open_question_valid_but_not_clear(self):
        r = readiness(questions=[QUESTION])
        r["issues"][0]["ready"] = False
        r["issues"][0]["checklist"]["copy"] = "gap"
        r["gaps"].append({"id": "G-2", "issue": "ISS-2", "dimension": "copy", "text": "label",
                          "evidence": ["PRD-1 Associated artifacts"], "resolution": "question", "ref": "Q-1"})
        self.write(r, {"ISS-2": ISSUE.format(blocked="none", questions="- **Q-1:** label of the add control")})
        code, out = self.gate("spec-valid")
        self.assertEqual(code, 0, out)
        code, out = self.gate("questions-clear")
        self.assertEqual(code, 1)
        self.assertIn("Q-1 (ISS-2) is unanswered", out)

    def open_question(self, trigger, answer=None):
        r = readiness(questions=[dict(QUESTION, trigger=trigger, answer=answer)])
        if answer is None:
            r["issues"][0]["ready"] = False
            r["issues"][0]["checklist"]["copy"] = "gap"
            r["gaps"].append({"id": "G-2", "issue": "ISS-2", "dimension": "copy", "text": "label",
                              "evidence": ["PRD-1 Associated artifacts"], "resolution": "question", "ref": "Q-1"})
        self.write(r, {"ISS-2": ISSUE.format(
            blocked="none", questions="- none" if answer else "- **Q-1:** label of the add control")})
        return self.gate("spec-valid")

    def test_question_trigger_names_an_escalation_row(self):
        for trigger in ("harm", "money", "business_semantics", "contract", "requirement_gap", "data_loss"):
            code, out = self.open_question(trigger)
            self.assertEqual(code, 0, f"{trigger}: {out}")
        for trigger in ("cheap_detail", "copy", "other"):
            code, out = self.open_question(trigger)
            self.assertEqual(code, 1, trigger)
            self.assertIn("decided by the role, not asked", out)
        code, out = self.open_question("style")
        self.assertEqual(code, 1)
        self.assertIn("trigger", out)

    def test_answered_question_keeps_its_legacy_trigger(self):
        code, out = self.open_question("copy", answer="Link an artifact")
        self.assertEqual(code, 0, out)

    def test_question_missing_from_issue_fails(self):
        r = readiness(questions=[QUESTION])
        r["issues"][0]["ready"] = False
        self.write(r)
        code, out = self.gate("spec-valid")
        self.assertEqual(code, 1)
        self.assertIn("differ from unanswered questions", out)

    def test_ready_with_gap_fails(self):
        r = readiness()
        r["issues"][0]["checklist"]["errors"] = "gap"
        self.write(r)
        self.assertIn("ready is True", self.gate("spec-valid")[1])

    def test_requirement_without_criterion_fails(self):
        text = ISSUE.format(blocked="none", questions="- none").replace("- **AC-2** (Req 2)", "- **AC-2** (Req 1)")
        self.write(readiness(), {"ISS-2": text})
        self.assertIn("Req 2 has no acceptance criterion", self.gate("spec-valid")[1])

    def test_marker_and_sections(self):
        text = ISSUE.format(blocked="none", questions="- none").replace("Bulk linking.", "TBD")
        text = text.replace("## Assumptions", "## Notes")
        r = readiness(gaps=[])
        self.write(r, {"ISS-2": text})
        out = self.gate("spec-valid")[1]
        self.assertIn("open marker 'TBD'", out)
        self.assertIn("sections are", out)

    def test_blocked_by_mismatch_and_cycle(self):
        r = readiness(mode="author")
        a = r["issues"][0]
        a.update(key="NEW-1", file="issues/NEW-1.md", action="create", blocked_by=["NEW-2"])
        b = copy.deepcopy(a)
        b.update(key="NEW-2", file="issues/NEW-2.md", blocked_by=["NEW-1"])
        r["issues"].append(b)
        r["gaps"] = []
        self.write(r, {"NEW-1": ISSUE.format(blocked="NEW-2 (needs its API)", questions="- none"),
                       "NEW-2": ISSUE.format(blocked="none", questions="- none")})
        out = self.gate("spec-valid")[1]
        self.assertIn("NEW-2: Blocked by [] differs", out)
        self.assertIn("Blocked by cycle", out)

    def test_gap_refs_must_resolve(self):
        r = readiness()
        r["gaps"][0]["ref"] = "ISS-2 A-7"
        r["gaps"].append(dict(r["gaps"][0], id="G-2", ref="somewhere"))
        r["gaps"].append(dict(r["gaps"][0], id="G-3", ref="ISS-2 Req 2", resolution="question"))
        self.write(r)
        out = self.gate("spec-valid")[1]
        self.assertIn("G-1: ISS-2 A-7 is not in the issue's Assumptions", out)
        self.assertIn("G-2: ref 'somewhere'", out)
        self.assertIn("G-3: resolution is question but ref is not a Q-n", out)

    def test_schema_errors_fail(self):
        r = readiness()
        r["issues"][0]["action"] = "rewrite"
        del r["coverage"]
        self.write(r)
        code, out = self.gate("spec-valid")
        self.assertEqual(code, 1)
        self.assertIn("coverage: missing", out)

    def test_assumptions_must_match_issue(self):
        r = readiness()
        r["assumptions"].append(dict(r["assumptions"][0], id="A-2", user_impact=" "))
        self.write(r)
        out = self.gate("spec-valid")[1]
        self.assertIn("differ from readiness.json", out)
        self.assertIn("A-2: no user impact", out)

    def test_outline_leads_with_user_impact(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("outline", os.path.join(ROOT, "scripts", "readiness-outline.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        r = readiness(questions=[QUESTION])
        r["assumptions"].append({"issue": "ISS-2", "id": "A-2", "impact": "high",
                                 "user_impact": "Users rename from the header; Name on Details is read-only.",
                                 "basis": "the PRD gives Name no editability"})
        text = mod.render(r)
        self.assertIn("1 questions, 1 assumptions to check.", text)
        self.assertIn("   - Users: Screen readers announce it.", text)
        self.assertIn("- A-2: Users rename from the header; Name on Details is read-only. _(the PRD gives Name no editability)_", text)
        self.assertIn("Not listed: 1 assumptions that users would not notice", text)
        self.assertNotIn("20 results", text)

    def test_unowned_coverage_fails(self):
        self.write(readiness(coverage=[{"source": "Attachments", "issues": []}]))
        self.assertIn("owned by no issue", self.gate("spec-valid")[1])


class Merge(unittest.TestCase):
    def test_merge_takes_each_focus_and_refuses_id_clash(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("merge", os.path.join(ROOT, "scripts", "merge-readiness.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            parts = []
            for key in ("ISS-2", "ISS-3"):
                d = os.path.join(tmp, key)
                os.makedirs(os.path.join(d, "issues"))
                r = readiness()
                other = copy.deepcopy(r["issues"][0])
                r["issues"][0].update(key=key, file=f"issues/{key}.md")
                other.update(key="ISS-9", file="issues/ISS-9.md")  # context the part did not focus on
                r["issues"].append(other)
                r["gaps"][0].update(id=f"G-{key[4:]}-1", issue=key, ref=f"{key} A-1")
                r["assumptions"][0]["issue"] = key
                r["coverage"] = [{"source": key, "issues": [key]}]
                with open(os.path.join(d, "readiness.json"), "w") as fh:
                    json.dump(r, fh)
                for k in (key, "ISS-9"):
                    with open(os.path.join(d, "issues", f"{k}.md"), "w") as fh:
                        fh.write(ISSUE.format(blocked="none", questions="- none"))
                parts.append(f"{d}@{key}")
            out = os.path.join(tmp, "task", "requirements")
            m = mod.merge(parts, out)
            self.assertEqual([i["key"] for i in m["issues"]], ["ISS-2", "ISS-3"])
            self.assertEqual(sorted(os.listdir(os.path.join(out, "issues"))), ["ISS-2.md", "ISS-3.md"])
            p = subprocess.run([os.path.join(GATES, "spec-valid"), "--task-dir", os.path.join(tmp, "task")],
                               capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stdout)
            with self.assertRaises(SystemExit):
                mod.merge([parts[0], parts[0]], os.path.join(tmp, "again"))


class PublishBody(unittest.TestCase):
    def test_title_line_is_dropped(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("publish", os.path.join(ROOT, "scripts", "publish-issues.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
            fh.write("\n# Title\n\n## Context\n\nx\n")
        try:
            self.assertEqual(mod.body(fh.name), "## Context\n\nx\n")
        finally:
            os.unlink(fh.name)

    def test_reviewed_new_issues_are_still_created(self):
        import contextlib, importlib.util, io, sys
        from unittest import mock
        spec = importlib.util.spec_from_file_location("publish", os.path.join(ROOT, "scripts", "publish-issues.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        calls = []

        class Fake:
            def __init__(self, write):
                pass

            def call(self, tool, **kw):
                calls.append((tool, kw))
                return {"projectSlug": "PRO-1"} if tool == "get-document" else {"items": []}

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "requirements"))
            r = {"sources": [{"slug": "PRD-1", "version": 1}],
                 "issues": [{"key": "NEW-1", "title": "One", "file": "issues/NEW-1.md", "action": "update",
                             "blocked_by": []},
                            {"key": "NEW-2", "title": "Two", "file": "issues/NEW-2.md", "action": "unchanged",
                             "blocked_by": ["NEW-1"]}]}
            with open(os.path.join(tmp, "requirements", "readiness.json"), "w") as fh:
                json.dump(r, fh)
            out = io.StringIO()
            with mock.patch.object(mod.closedloop, "Client", Fake), \
                    mock.patch.object(mod.subprocess, "run", return_value=mock.Mock(returncode=0)), \
                    mock.patch.object(sys, "argv", ["publish", "--task-dir", tmp, "--prd", "PRD-1"]), \
                    contextlib.redirect_stdout(out):
                mod.main()
        text = out.getvalue()
        self.assertIn("would create issue NEW-1", text)
        self.assertIn("would create issue NEW-2", text)
        self.assertIn("would link BLOCKS NEW-1 -> NEW-2 once NEW-1 exists", text)
        self.assertNotIn(("get-document", {"documentId": "NEW-1"}), calls)


if __name__ == "__main__":
    unittest.main()
