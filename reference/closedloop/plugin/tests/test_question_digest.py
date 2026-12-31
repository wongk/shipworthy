"""Tests for scripts/question-digest.py (step 5): one digest per wake, complete items only, nothing asked outside it."""
import importlib.util
import glob
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import schemas  # noqa: E402
import transition  # noqa: E402

_spec = importlib.util.spec_from_file_location("question_digest", os.path.join(ROOT, "scripts", "question-digest.py"))
qd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(qd)

GATE = {"result": "uncomputable", "commit": None, "at": "2026-12-10T00:00:00Z", "detail": "no pnpm in PATH"}

RECORD = """# ADR: Seed owners at session push

**Status:** {status} | **Relates to:** ISS-1 | **Supersedes:** none

## Decision

When owners are seeded.

## Facts that decide it

- Owners are written by three writers today.

## Options

### 1. Seed at push (recommended)

- **What it means:** one writer.
- **Costs:** a sweep job.

### 2. Seed in every writer

- **What it means:** three writers.
- **Costs:** three call sites to keep in step.

## Recommendation

{recommendation}

## Consequences

U2 changes.
"""


def question(qid, **over):
    q = {"id": qid, "issue": "ISS-1", "trigger": "requirement_gap", "text": "Which toast shows on a refused link?",
         "why": "Users see a generic error today.", "options": ["Per-case copy — four strings to approve",
                                                                "Generic toast — none"],
         "recommendation": "Per-case copy", "default": "Generic toast", "blocks": [], "answer": None}
    q.update(over)
    return q


def inbox_item(subject, kind="escalation", **over):
    it = {"id": f"esc-{subject}", "task_id": "T1", "kind": kind, "subject": subject,
          "question": "The quality gate cannot run: how should the unit proceed?",
          "facts": ["The test runner is missing on this machine."],
          "options": [{"label": "Install it and rerun", "cost": "ten minutes"},
                      {"label": "Waive the gate", "cost": "the unit merges with no test run"}],
          "recommendation": "Install it and rerun", "default": "The unit waits"}
    it.update(over)
    return it


class Digest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "delivery")
        self.task = os.path.join(self.root, "T1")
        buf = io.StringIO()
        with redirect_stdout(buf):
            transition.main(["init", self.task, "--task-id", "T1", "--track", "change", "--repo-root", self.tmp.name])
            transition.main(["add-unit", self.task, "--id", "U1", "--title", "one"])

    def tearDown(self):
        self.tmp.cleanup()

    def run_d(self, wake="w1", *extra):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = qd.main(["--root", self.root, "--wake-id", wake, *(extra or ["--all-tasks"])])
        return code, buf.getvalue()

    def written(self, wake="w1"):
        code, out = self.run_d(wake)
        self.assertEqual(code, 0, out)
        path = out.strip()
        self.assertTrue(path.endswith(".md") and os.path.isfile(path), out)
        with open(path[:-3] + ".json") as fh:
            doc = json.load(fh)
        self.assertEqual(doc["wake_id"], wake)
        for it in doc["items"]:
            self.assertEqual(schemas.validate("digest", it), ([], []))
        with open(path) as fh:
            return doc, fh.read()

    def rejected(self, *needles):
        code, out = self.run_d()
        self.assertEqual(code, 1, out)
        for n in needles:
            self.assertIn(n, out)
        self.assertFalse(os.path.isdir(os.path.join(self.root, "digest")), "a refused digest wrote nothing")
        return out

    def put(self, rel, doc):
        path = os.path.join(self.task, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(doc if isinstance(doc, str) else json.dumps(doc))

    def edit_state(self, fn):
        path = os.path.join(self.task, "state.json")
        with open(path) as fh:
            st = json.load(fh)
        fn(st)
        with open(path, "w") as fh:
            json.dump(st, fh)

    # clean

    def test_open_requirement_question_reaches_the_digest(self):
        self.put("requirements/readiness.json", {"questions": [question("Q-1"), question("Q-2", answer="generic")]})
        doc, md = self.written()
        self.assertEqual([i["subject"] for i in doc["items"]], ["requirements:Q-1"])
        it = doc["items"][0]
        self.assertEqual(it["options"][0], {"label": "Per-case copy", "cost": "four strings to approve"})
        self.assertEqual((it["recommendation"], it["default"]), ("Per-case copy", "Generic toast"))
        self.assertIn("If unanswered: Generic toast", md)

    def test_nothing_to_ask_writes_nothing(self):
        code, out = self.run_d()
        self.assertEqual(code, 10, out)
        self.assertFalse(os.path.isdir(os.path.join(self.root, "digest")))

    def test_record_in_review_carries_its_options_and_costs(self):
        self.put("records/ADR-1.md", RECORD.format(status="IN_REVIEW", recommendation="Seed at push: one writer."))
        self.put("records/ADR-2.md", RECORD.format(status="APPROVED", recommendation="x"))
        doc, _ = self.written()
        [it] = doc["items"]
        self.assertEqual((it["kind"], it["subject"]), ("record", "record:ADR-1"))
        self.assertEqual(it["options"][1], {"label": "Seed in every writer", "cost": "three call sites to keep in step."})
        self.assertIn("plan waits", it["default"])

    def test_outline_in_stage_plan_is_asked_once(self):
        self.put("plan.md", "# Plan\n\n## Outline\n\n**Goal:** Ship it.\n\n## Tasks\n")
        self.edit_state(lambda st: st.update(stage="plan", plan={"path": os.path.join(self.task, "plan.md"),
                                                                 "slug": None, "version": None, "sha256": "x"}))
        doc, _ = self.written()
        self.assertEqual([i["kind"] for i in doc["items"]], ["outline"])
        self.assertEqual(doc["items"][0]["facts"], ["**Goal:** Ship it."])
        code, out = self.run_d("w2")
        self.assertEqual(code, 10, out)

    def test_pr_event_the_shepherd_marked_reaches_the_digest(self):
        self.put("units/U1/shepherd.json", {"escalations": [
            {"event": "ev-7", "kind": "conflict", "text": "main moved under the PR"},
            {"event": "ev-6", "kind": "queue_ejected", "text": "ejected twice"},
            {"event": "ev-8", "kind": "merged", "text": "merged"}]})
        self.rejected("marked conflict event ev-7 on U1", "subject U1:pr:ev-7")
        self.put("inbox/pr-1.json", inbox_item("U1:pr:ev-7", kind="pr_event"))
        self.put("inbox/answered/pr-0.json", inbox_item("U1:pr:ev-6", kind="pr_event"))
        doc, _ = self.written()
        self.assertEqual([i["subject"] for i in doc["items"]], ["U1:pr:ev-7"])

    def test_a_conflict_a_rebase_answered_needs_no_operator(self):
        self.put("units/U1/shepherd.json", {"escalations": [{"event": "ev-7", "kind": "conflict", "text": "main moved"}]})
        self.put("units/U1/rebase.json", {"finished": False})
        self.rejected("marked conflict event ev-7 on U1")
        self.put("units/U1/rebase.json", {"finished": True})
        self.assertEqual(self.run_d("w2")[0], 10)
        # A later close run rewrote the shepherd's record, the old escalation still in it (ISS-19 U1).
        os.utime(os.path.join(self.task, "units/U1/rebase.json"), (1, 1))
        self.rejected("marked conflict event ev-7 on U1")
        self.put("units/U1/rebase.json", {"finished": True, "old_head": "ev-7"})
        os.utime(os.path.join(self.task, "units/U1/rebase.json"), (1, 1))
        self.assertEqual(self.run_d("w4")[0], 10)

    def test_a_merged_units_pr_events_need_no_operator(self):
        self.put("units/U1/shepherd.json", {"escalations": [{"event": "ev-9", "kind": "other", "text": "a note"}]})
        self.rejected("marked other event ev-9 on U1")
        for n, status in enumerate(("merged", "reconciled")):
            self.edit_state(lambda st: st["units"][0].update(status=status))
            self.assertEqual(self.run_d(f"m{n}")[0], 10, status)

    def test_triage_declines_are_sampled_and_asked_once(self):
        items = [{"finding": f"F-{n}", "disposition": "decline", "reason": "out of scope", "evidence": "a"}
                 for n in range(20)]
        items.append({"finding": "F-99", "disposition": "fix", "reason": "r", "evidence": "a"})
        self.put("units/U1/triage.json", {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": "a" * 40,
                                          "items": items})
        due = [f"U1:decline:F-{n}" for n in range(20) if qd.sampled(f"T1:U1:r1:F-{n}", 5)]
        self.assertTrue(0 < len(due) < 20)
        doc, _ = self.written()
        self.assertEqual(sorted(i["subject"] for i in doc["items"]), sorted(due))
        self.assertEqual(self.run_d("w2")[0], 10)

    def test_a_digest_asks_only_about_the_tasks_it_names_and_not_about_merged_units(self):
        # PRD-3's first session was asked to sample ISS-5's declines on two merged units.
        other = os.path.join(self.root, "T2")
        with redirect_stdout(io.StringIO()):
            transition.main(["init", other, "--task-id", "T2", "--track", "change", "--repo-root", self.tmp.name])
        self.assertEqual(self.run_d("w0", "--root", self.root)[0], 1)  # neither --task-dir nor --all-tasks
        items = [{"finding": f"F-{n}", "disposition": "decline", "reason": "r", "evidence": "a"} for n in range(20)]
        tri = {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": "a" * 40, "items": items}
        self.put("units/U1/triage.json", tri)
        self.put("units/U1/triage-r1-aaaa.json", tri)  # an archive of the same round
        code, out = self.run_d("w1", "--task-dir", other)
        self.assertEqual(code, 10, out)
        doc, _ = self.written("w2")
        subjects = [i["subject"] for i in doc["items"]]
        self.assertEqual(len(subjects), len(set(subjects)))
        self.edit_state(lambda st: st["units"][0].update(status="merged"))
        for f in glob.glob(os.path.join(self.root, "digest", "*")):
            os.remove(f)
        self.assertEqual(self.run_d("w3", "--task-dir", self.task)[0], 10)

    # traps

    def sub(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = qd.main([argv[0], "--task-dir", self.task, *argv[1:]])
        return code, buf.getvalue().strip()

    def test_a_unit_stage_question_goes_through_the_inbox(self):
        # ISS-13 U2: how to pass a gate main had broken was asked in chat, outside any digest.
        self.edit_state(lambda st: st.update(stage="units"))
        ask = ["add", "--subject", "U1:gate:quality:main-red", "--question", "How should U1 pass a test main broke?",
               "--fact", "The test also fails on main.", "--recommend", "Teach the gate", "--default", "U1 waits"]
        code, out = self.sub(*ask, "--option", "Teach the gate -- an hour")
        self.assertEqual(code, 1)
        self.assertIn("a second option", out)
        code, out = self.sub(*ask, "--option", "Teach the gate -- an hour", "--option", "Wait for main")
        self.assertIn("the cost of option 'Wait for main'", out)
        both = ("--option", "Teach the gate -- an hour", "--option", "Wait for main -- a day")
        code, path = self.sub(*ask, *both)
        self.assertEqual(code, 0, path)
        self.assertIn("already open", self.sub(*ask, *both)[1])
        code, out = self.run_d()
        self.assertEqual(code, 0, out)
        with open(out.strip()) as fh:
            self.assertIn("How should U1 pass a test main broke?", fh.read())
        code, done = self.sub("answer", "--subject", "U1:gate:quality:main-red", "--answer", "Teach the gate")
        self.assertEqual(code, 0, done)
        self.assertFalse(os.path.exists(path))
        with open(done) as fh:
            self.assertEqual(json.load(fh)["answer"], "Teach the gate")
        self.assertEqual(self.run_d("w2")[0], 10, "answered: nothing left to ask")
        self.assertEqual(self.sub("answer", "--subject", "nope", "--answer", "x")[0], 1)

    def test_two_digests_in_one_wake_are_refused(self):
        self.put("requirements/readiness.json", {"questions": [question("Q-1")]})
        self.written("w1")
        code, out = self.run_d("w1")
        self.assertEqual(code, 1, out)
        self.assertIn("already written in wake w1", out)
        self.assertEqual(len(os.listdir(os.path.join(self.root, "digest"))), 2)
        self.assertEqual(self.run_d("w2")[0], 10, "asked once: an open item is listed, not asked again")

    def test_a_reworded_question_is_asked_again(self):
        self.put("requirements/readiness.json", {"questions": [question("Q-1")]})
        self.written("w1")
        self.put("requirements/readiness.json", {"questions": [question("Q-1", text="Which banner?")]})
        self.assertEqual(self.written("w2")[0]["items"][0]["question"], "ISS-1: Which banner?")

    def test_an_action_needs_no_options_and_is_asked_once(self):
        add = ["add", "--kind", "action", "--subject", "U1:app-events", "--question", "Add the issues event to both Apps.",
               "--default", "The load test waits."]
        code, out = self.sub(*add)
        self.assertEqual(code, 1)
        self.assertIn("a title", out)
        code, out = self.sub(*add, "--title", "Add the issues event to both GitHub Apps.", "--blocks", "U1")
        self.assertEqual(code, 0, out)
        doc, md = self.written("w1")
        self.assertEqual(doc["items"][0]["blocks"], "U1")
        self.assertNotIn("Options:", md)
        self.assertEqual(self.run_d("w2")[0], 10)

    def test_an_answered_record_is_closed_though_its_header_says_in_review(self):
        self.put("records/ADR-1.md", RECORD.format(status="IN_REVIEW", recommendation="Seed at push: one writer."))
        self.assertEqual(self.sub("answer", "--subject", "record:ADR-1", "--answer", "yes")[0], 0)
        self.assertEqual(self.run_d("w1")[0], 10)
        self.put("records/ADR-1.md", RECORD.format(status="IN_REVIEW", recommendation="Seed in every writer."))
        self.assertEqual(self.written("w2")[0]["items"][0]["subject"], "record:ADR-1", "a changed record is a new question")

    def test_question_without_options_recommendation_or_default_is_rejected(self):
        for field, value in (("options", []), ("recommendation", ""), ("default", None)):
            self.put("requirements/readiness.json", {"questions": [question("Q-1"), question("Q-2", **{field: value})]})
            self.rejected(f"requirement requirements:Q-2 lacks: {field}")

    def test_inbox_item_without_a_recommendation_is_rejected(self):
        self.put("inbox/e1.json", inbox_item("U1:waiver:size-budget", recommendation=""))
        self.rejected("inbox item inbox/e1.json lacks: recommendation")

    def test_record_without_a_recommendation_is_rejected(self):
        self.put("records/ADR-1.md", RECORD.format(status="IN_REVIEW", recommendation=""))
        self.rejected("record record:ADR-1 lacks: recommendation")

    def test_question_raised_outside_the_digest_is_rejected(self):
        self.put("units/U1/verdict.json", {"questions": [{"id": "Q-1", "trigger": "t", "text": "Keep the old API?",
                                                          "options": ["yes", "no"], "recommendation": "yes"}]})
        self.rejected("U1 verdict question Q-1 (Keep the old API?) was raised outside the digest",
                      "subject U1:question:Q-1")
        self.put("inbox/q1.json", inbox_item("U1:question:Q-1"))
        doc, _ = self.written()
        self.assertEqual([i["subject"] for i in doc["items"]], ["U1:question:Q-1"])

    def test_uncomputable_gate_must_be_escalated(self):
        self.edit_state(lambda st: st["units"][0]["gates"].update(quality=GATE))
        self.rejected("gate quality is uncomputable for unit U1: no pnpm in PATH", "subject U1:gate:quality")
        self.put("inbox/answered/e1.json", inbox_item("U1:gate:quality"))
        self.assertEqual(self.run_d()[0], 10)

    def test_unit_at_its_rework_limit_must_be_escalated(self):
        def at_limit(st):
            st["stage"] = "units"
            st["units"][0].update(status="triage", rework_rounds=transition.rework_limit(st, "U1"))
        self.edit_state(at_limit)
        self.put("units/U1/review.json", {
            "task_id": "T1", "unit_id": "U1", "round": 3, "commit": "a" * 40, "base": "c" * 40, "patch_id": "p",
            "cr_dir": "cr", "verdict": "changes_requested", "mode": "full", "prior_commit": None, "criteria": [],
            "findings": [{"id": "F-1", "severity": "high", "file": "a.ts", "line": None, "text": "t", "source": "r"}]})
        self.put("units/U1/triage.json", {"task_id": "T1", "unit_id": "U1", "round": 3, "review_commit": "a" * 40,
                                          "items": [{"finding": "F-1", "disposition": "fix", "reason": "r",
                                                     "evidence": "a.ts:1"}]})
        self.rejected("unit U1 needs rework and has used its 2 rounds", "subject U1:rework-limit")
        self.put("inbox/e2.json", inbox_item("U1:rework-limit"))
        doc, _ = self.written()
        self.assertEqual([i["kind"] for i in doc["items"]], ["escalation"])


if __name__ == "__main__":
    unittest.main()
