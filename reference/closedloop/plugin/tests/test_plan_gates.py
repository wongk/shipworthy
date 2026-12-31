"""Tests for the planning gates: validate-plan, outline-length, critic-clear, record-immutable."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATES = os.path.join(ROOT, "scripts", "gates")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import transition  # noqa: E402

PLAN = """# Implementation Plan: Demo

## Outline

**Goal:** Add a thing.

**Units:**
- U1 — server side.
- U2 — client side.

**Out of scope:** everything else.

**Records relied on:** none

**Decisions for veto:**
- D-1 — reuse the existing client.

**Risks and rollback:** revert each PR.

**Cut and concurrency:** sequential, because U2 calls U1.

## Summary

Demo.

## Acceptance Criteria

| ID | Criterion | Source |
|----|-----------|--------|
| AC-001 | server returns x | ISS-1 |
| AC-002 | client shows x | ISS-1 |

## Architecture Fit

- Impacted files/modules: `src/server.ts`, `src/client/new.ts` (new)

## Decisions

### D-1: Reuse the existing client

Convention.

## Tasks

### U1: Server

- **Scope:** `src/server.ts`
- **Criteria:** AC-001
- **Depends on:** none
- **Size:** ~300 lines
- **Introduces:** none
- **Callers checked:** nothing deleted, moved or reshaped

- [ ] **T-1.1**: add x in `src/server.ts`

### U2: Client

- **Scope:** `src/client/**`
- **Criteria:** AC-002
- **Depends on:** U1
- **Size:** ~200 lines
- **Introduces:** none
- **Callers checked:** nothing deleted, moved or reshaped

- [ ] **T-2.1**: show x

## Rollback

Revert.
"""


class PlanGates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(os.path.join(self.repo, "src"))
        open(os.path.join(self.repo, "src", "server.ts"), "w").close()
        self.task = os.path.join(self.tmp.name, "task")
        transition.main(["init", self.task, "--task-id", "T", "--track", "change", "--repo-root", self.repo])

    def tearDown(self):
        self.tmp.cleanup()

    def use(self, text):
        path = os.path.join(self.task, "plan.md")
        with open(path, "w") as fh:
            fh.write(text)
        transition.main(["set-plan", self.task, "--path", path])
        return hashlib.sha256(text.encode()).hexdigest()

    def gate(self, name):
        p = subprocess.run([os.path.join(GATES, name), "--task-dir", self.task], capture_output=True, text=True)
        return p.returncode, p.stdout + p.stderr

    def test_valid_plan_passes(self):
        self.use(PLAN)
        code, out = self.gate("validate-plan")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.gate("outline-length")[0], 0)

    def test_rejections(self):
        cases = {
            "outline: missing **Goal:**": PLAN.replace("**Goal:** Add a thing.", ""),
            "criterion AC-002 is in no unit": PLAN.replace("- **Criteria:** AC-002", "- **Criteria:** AC-001"),
            "criterion AC-009 is not in the table": PLAN.replace("- **Criteria:** AC-002", "- **Criteria:** AC-002, AC-009"),
            "D-1 is not in the outline's veto list": PLAN.replace("- D-1 — reuse the existing client.", "- none"),
            "src/server.ts does not exist": PLAN.replace("`src/server.ts`, `src/client", "`src/gone/server.ts`, `src/client").replace("src/gone", "src").replace("`src/server.ts`, `src/client/new.ts` (new)", "`src/missing.ts`, `src/client/new.ts` (new)"),
            "exceeds the 4000-line hard limit": PLAN.replace("~300 lines", "~6,000 lines"),
            "depends on U2, which is ordered after it": PLAN.replace("- **Depends on:** none", "- **Depends on:** U2"),
            "record ADR-1 is a local draft, not APPROVED": PLAN.replace("**Records relied on:** none", "**Records relied on:** ADR-1"),
            "U2: missing **Callers checked:**": PLAN.replace("- **Callers checked:** nothing deleted, moved or reshaped\n\n- [ ] **T-2.1**", "\n- [ ] **T-2.1**"),
            "the first section is not ## Outline": PLAN.replace("## Outline", "## Overview", 1),
        }
        cases["src/missing.ts does not exist"] = cases.pop("src/server.ts does not exist")
        for expect, text in cases.items():
            self.use(text)
            code, out = self.gate("validate-plan")
            self.assertEqual(code, 1, f"{expect}: {out}")
            self.assertIn(expect, out)

    def test_a_role_session_without_the_closedloop_key_leaves_records_to_the_orchestrator(self):
        # ISS-10: the planner ran this gate in its session, which never holds the key, and it failed on it.
        self.use(PLAN.replace("**Records relied on:** none", "**Records relied on:** DOC-3"))
        env = {k: v for k, v in os.environ.items() if k != "CLOSEDLOOP_API_KEY"}
        p = subprocess.run([os.path.join(GATES, "validate-plan"), "--task-dir", self.task], capture_output=True,
                           text=True, env=env)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("DOC-3: no ClosedLoop key here", p.stdout + p.stderr)
        self.use(PLAN.replace("**Records relied on:** none", "**Records relied on:** DOC-3")
                 .replace("- **Criteria:** AC-002", "- **Criteria:** AC-001"))
        p = subprocess.run([os.path.join(GATES, "validate-plan"), "--task-dir", self.task], capture_output=True,
                           text=True, env=env)
        self.assertEqual(p.returncode, 1, "a real problem still fails")

    def test_a_rejected_record_named_after_none_is_not_relied_on(self):
        self.use(PLAN.replace("**Records relied on:** none", "**Records relied on:** none. ADR-1 was rejected by the operator."))
        code, out = self.gate("validate-plan")
        self.assertEqual(code, 0, out)

    def test_outline_too_long(self):
        self.use(PLAN.replace("**Out of scope:** everything else.", "**Out of scope:**\n" + "- x\n" * 40))
        code, out = self.gate("outline-length")
        self.assertEqual(code, 1)
        self.assertIn("limit 40", out)

    def test_critic_clear(self):
        sha = self.use(PLAN)
        code, out = self.gate("critic-clear")
        self.assertEqual(code, 1)
        self.assertIn("has not run", out)
        os.makedirs(os.path.join(self.task, "critic"))
        findings = {"task_id": "T", "plan": "plan.md", "plan_sha256": sha, "summary": "s",
                    "findings": [{"id": "F-1", "grade": "note", "kind": "other", "where": "U1", "text": "t",
                                  "evidence": []}]}
        fpath = os.path.join(self.task, "critic", "findings.json")
        json.dump(findings, open(fpath, "w"))
        self.assertEqual(self.gate("critic-clear")[0], 0)
        findings["findings"][0]["grade"] = "blocking"
        json.dump(findings, open(fpath, "w"))
        self.assertEqual(self.gate("critic-clear")[0], 1)
        findings["findings"][0]["grade"] = "note"
        json.dump(findings, open(fpath, "w"))
        self.use(PLAN + "\nedited\n")
        code, out = self.gate("critic-clear")
        self.assertEqual(code, 1)
        self.assertIn("different plan text", out)
        json.dump({"bad": 1}, open(fpath, "w"))
        self.assertEqual(self.gate("critic-clear")[0], 3)

    def test_a_bookkeeping_edit_keeps_the_critics_review(self):
        """ADR-n -> DOC-n and its status note are bookkeeping: ISS-8 paid a critic round for one."""
        draft = PLAN.replace("**Records relied on:** none", "**Records relied on:** ADR-1 (draft: ledger)") + \
            "\nPer ADR-1 (draft), rows are kept.\n"
        sha = self.use(draft)
        os.makedirs(os.path.join(self.task, "critic"))
        with open(os.path.join(self.task, "critic", "reviewed-plan.md"), "w") as fh:
            fh.write(draft)
        json.dump({"task_id": "T", "plan": "plan.md", "plan_sha256": sha, "summary": "s", "findings": []},
                  open(os.path.join(self.task, "critic", "findings.json"), "w"))
        self.use(draft.replace("ADR-1 (draft: ledger)", "DOC-3 (ADR-1, approved: ledger)")
                 .replace("Per ADR-1 (draft)", "Per DOC-3 (approved)"))
        code, out = self.gate("critic-clear")
        self.assertEqual(code, 0, out)
        self.assertIn("only in record bookkeeping", out)
        self.use(draft.replace("rows are kept", "rows are dropped"))
        code, out = self.gate("critic-clear")
        self.assertEqual(code, 1)
        self.assertIn("different plan text", out)
        # Citing another record, or editing a parenthetical that is not a record's status note, is not bookkeeping.
        for edited in (draft.replace("ADR-1", "ADR-2"),
                       draft.replace("ADR-1 (draft: ledger)", "DOC-40 (ADR-2, approved: ledger)")
                       .replace("Per ADR-1 (draft)", "Per DOC-40 (approved)"),
                       draft.replace("rows are kept.", "rows are kept (draft rows only).")):
            self.use(edited)
            code, out = self.gate("critic-clear")
            self.assertEqual(code, 1, edited)
            self.assertIn("different plan text", out)

    ASSUMED = PLAN.replace("## Rollback", "## Assumptions\n\n"
                           "- **A-1** (material): no other writer touches x during the backfill — T-1.1 proves it\n"
                           "- **A-2** (low): the client cache expires within a minute — cannot be checked locally\n\n"
                           "## Rollback")

    def test_a_material_assumption_is_in_the_outline_for_veto(self):
        self.use(self.ASSUMED)
        code, out = self.gate("validate-plan")
        self.assertEqual(code, 1)
        self.assertIn("A-1 is material and not in the outline's **Assumptions for veto:**", out)
        vetoed = self.ASSUMED.replace("**Risks and rollback:**", "**Assumptions for veto:** A-1 — no other writer.\n\n"
                                                                  "**Risks and rollback:**")
        self.use(vetoed)
        code, out = self.gate("validate-plan")
        self.assertEqual(code, 0, out)
        self.use(vetoed.replace("A-1 — no other writer.", "A-1, A-2 — both."))
        self.assertIn("outline lists A-2 for veto", self.gate("validate-plan")[1])
        self.use(vetoed.replace("- **A-2** (low):", "- A-2 low:"))
        self.assertIn("is not `- **A-n** (material|low): <claim>`", self.gate("validate-plan")[1])

    def test_the_critic_rules_on_every_assumption(self):
        sha = self.use(self.ASSUMED)
        os.makedirs(os.path.join(self.task, "critic"))
        fpath = os.path.join(self.task, "critic", "findings.json")
        doc = {"task_id": "T", "plan": "plan.md", "plan_sha256": sha, "summary": "s", "findings": []}

        def run(rulings, findings=()):
            json.dump(dict(doc, assumptions=rulings, findings=list(findings)), open(fpath, "w"))
            return self.gate("critic-clear")

        holds2 = {"id": "A-2", "claim": "holds", "evidence": "cacheTtlMs = 60_000 at src/client/cache.ts:12"}
        code, out = run([holds2])
        self.assertEqual(code, 1)
        self.assertIn("A-1: 0 rulings", out)
        code, out = run([{"id": "A-1", "claim": "holds", "evidence": "src/server.ts"}, holds2])
        self.assertIn("A-1: ruled holds without evidence", out)
        code, out = run([{"id": "A-1", "claim": "false", "evidence": "the sweep job writes x every minute"}, holds2])
        self.assertIn("A-1: ruled false, and no blocking finding names it", out)
        code, out = run([{"id": "A-1", "claim": "unproven", "evidence": "no writer list for x was found"}, holds2])
        self.assertIn("A-1: material and ruled unproven", out)
        # ISS-17: a finding on three assumptions named them in `where`, not in its text.
        note = {"id": "F-3", "grade": "note", "kind": "other", "where": "A-1, A-3", "evidence": ["plan.md Assumptions"],
                "text": "These cannot be proven from the repository; the outline lists them for veto."}
        self.assertEqual(run([{"id": "A-1", "claim": "unproven", "evidence": "F-3: it needs production data"}, holds2],
                             [note])[0], 0)
        code, out = run([{"id": "A-1", "claim": "unproven", "evidence": "T-1.1 tests it against Postgres"}, holds2])
        self.assertEqual(code, 0, out)
        self.assertIn("2 assumption(s) ruled on", out)
        code, out = run([{"id": "A-1", "claim": "unproven", "evidence": "T-1.1 tests it"}, holds2,
                         {"id": "A-9", "claim": "holds", "evidence": "x y"}])
        self.assertIn("rules on A-9, which the plan's ## Assumptions does not define", out)

    def test_no_plan_is_uncomputable(self):
        self.assertEqual(self.gate("validate-plan")[0], 3)

    def test_record_immutable_without_approvals(self):
        self.assertEqual(self.gate("record-immutable")[0], 0)


if __name__ == "__main__":
    unittest.main()
