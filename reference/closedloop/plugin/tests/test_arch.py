"""Tests for the PRD-level architecture step: the validate-architecture gate and arch-run.py's clearing and approval
rules (references/architecture.md)."""
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(TESTS), "scripts")
GATE = os.path.join(SCRIPTS, "gates", "validate-architecture")
BASE = "a" * 40

TRIGGERS = "\n".join(f"- **T{i}** {{t{i}}} — reason {i}" for i in range(1, 8))

INVESTIGATION = """# Architecture: Issue sync

**PRD:** PRD-9 v3 | **Classification:** investigation | **Base commit:** {base}

## Summary

Issue sync reuses the webhook intake and adds one publisher worker.

## What exists today

- **Webhook intake** (M-1): receives pull request events{exists}.

## Recommended architecture

Webhooks in, worker out.

## Questions

### Q-1: Which intake does issue sync use?

**Why it matters:** T3.

**Options:**

- **A — Webhooks:** reuse the handler. **Cost:** small; misses events during outages.
- **B — Poller:** reuse the poller. **Cost:** rate limits.

**Recommendation:** {rec}, because outages are rare.

## Risks and spikes

- **S-1** latency spike: settles Q-1; measure; 2 days
"""

EVIDENCE = """# Evidence: Issue sync

## Triggers checked

{triggers}

## Capabilities

- **C-1** receive issue changes — Sync

## Mechanisms

### M-1: Webhook intake

**Where:** {where}

Receives pull request events.

## Integration with the platform

- the webhook route: a new event type

## Constraints on planning

- intake first

## Requirements coverage

- Sync: webhook intake

## Assumptions

- **A-1** (material): GitHub sends issue events to the app.
"""

FIT = """# Architecture fit: Multi-project issues

**PRD:** PRD-8 v1 | **Classification:** fit | **Base commit:** {base}

It extends the project membership table.

## Builds on

- **M-1** Project membership (`apps/api/app/projects/membership.ts:12`): a join row per project

## Triggers checked

{triggers}

## Constraints on planning

- none

## Assumptions

none
"""


def triggers(**yes):
    return TRIGGERS.format(**{f"t{i}": "yes" if yes.get(f"t{i}") else "no" for i in range(1, 8)})


def investigation(**kw):
    """(architecture.md, evidence.md)"""
    args = dict(base=BASE, triggers=triggers(t1=True, t3=True), where="apps/api/app/webhooks/github/route.ts:40",
                rec="A", exists="")
    args.update(kw)
    return INVESTIGATION.format(**args), EVIDENCE.format(**args)


def verdict(kind="investigation", prd="PRD-9", assumptions=("A-1",), **kw):
    return dict({"prd": prd, "classification": kind, "status": "done", "base_commit": BASE, "summary": "s",
                 "assumptions": list(assumptions), "questions": []}, **kw)


class Gate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = self.tmp.name

    def run_gate(self, text, v):
        text, evidence = text if isinstance(text, tuple) else (text, None)
        with open(os.path.join(self.d, "architecture.md"), "w") as fh:
            fh.write(text)
        ev = os.path.join(self.d, "evidence.md")
        if evidence is not None:
            with open(ev, "w") as fh:
                fh.write(evidence)
        elif os.path.exists(ev):
            os.remove(ev)
        with open(os.path.join(self.d, "verdict.json"), "w") as fh:
            json.dump(v, fh)
        p = subprocess.run([GATE, "--task-dir", self.d], capture_output=True, text=True)
        return p.returncode, p.stdout

    def test_a_well_formed_investigation_passes(self):
        code, out = self.run_gate(investigation(), verdict())
        self.assertEqual(code, 0, out)
        self.assertIn("architecture ok: investigation", out)

    def test_a_well_formed_fit_note_passes(self):
        code, out = self.run_gate(FIT.format(base=BASE, triggers=triggers()), verdict("fit", "PRD-8", ()))
        self.assertEqual(code, 0, out)

    def test_a_fit_note_with_a_trigger_holding_must_be_an_investigation(self):
        code, out = self.run_gate(FIT.format(base=BASE, triggers=triggers(t2=True)), verdict("fit", "PRD-8", ()))
        self.assertEqual(code, 1)
        self.assertIn("a fit note with trigger(s) T2 holding", out)

    def test_an_investigation_with_no_trigger_holding_is_a_fit_note(self):
        code, out = self.run_gate(investigation(triggers=triggers()), verdict())
        self.assertIn("no trigger holds: write a fit note", out)

    def test_every_trigger_is_answered_once(self):
        a, e = investigation()
        text = (a, e.replace("- **T5** no — reason 5\n", ""))
        code, out = self.run_gate(text, verdict())
        self.assertIn("T5: answer it once", out)

    def test_a_mechanism_cites_where_it_lives(self):
        code, out = self.run_gate(investigation(where="the webhook code"), verdict())
        self.assertIn("M-1: **Where:** cites no path", out)
        code, out = self.run_gate(investigation(where="`GithubWebhookHandler.handle`"), verdict())
        self.assertEqual(code, 0, out)

    def test_a_question_needs_two_costed_options_and_recommends_one_of_them(self):
        a, e = investigation()
        one = (a.replace("- **B — Poller:** reuse the poller. **Cost:** rate limits.\n", ""), e)
        self.assertIn("Q-1: fewer than two options", self.run_gate(one, verdict())[1])
        uncosted = (a.replace("**Cost:** rate limits.", "rate limits."), e)
        self.assertIn("Q-1: fewer than two options", self.run_gate(uncosted, verdict())[1])
        self.assertIn("recommends C, which is not one of its options", self.run_gate(investigation(rec="C"), verdict())[1])

    def test_the_approvers_document_is_short_and_plain_and_the_evidence_is_separate(self):
        code, out = self.run_gate(investigation(exists=" (apps/api/app/webhooks/github/route.ts:40)"), verdict())
        self.assertIn("architecture.md is for the approver: no paths", out)
        a, e = investigation()
        self.assertIn("no evidence.md", self.run_gate(a, verdict())[1])
        long = (a.replace("Webhooks in, worker out.", " ".join(["word"] * 1800)), e)
        self.assertIn("words; limit 1800", self.run_gate(long, verdict())[1])
        wordy = (a.replace("reuse the poller.", " ".join(["poll"] * 170) + "."), e)
        self.assertIn("Q-1 is ", self.run_gate(wordy, verdict())[1])

    def test_the_verdict_agrees_with_the_document(self):
        code, out = self.run_gate(investigation(), verdict("fit"))
        self.assertIn("verdict.json classification fit is not the document's investigation", out)
        code, out = self.run_gate(investigation(), verdict(assumptions=()))
        self.assertIn("verdict.json assumptions [] are not the document's ['A-1']", out)
        code, out = self.run_gate(investigation(), verdict(base_commit="b" * 40))
        self.assertIn("base_commit", out)

    def test_size_limits(self):
        text = FIT.format(base=BASE, triggers=triggers()) + "\n".join("x" for _ in range(80))
        self.assertIn("fit is ", self.run_gate(text, verdict("fit", "PRD-8", ()))[1])


def load_arch_run():
    loader = importlib.machinery.SourceFileLoader("arch_run", os.path.join(SCRIPTS, "arch-run.py"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("arch_run", loader))
    loader.exec_module(mod)
    return mod


class Clearing(unittest.TestCase):
    def setUp(self):
        self.ar = load_arch_run()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = self.tmp.name
        for name, text in zip(("architecture.md", "evidence.md"), investigation()):
            with open(os.path.join(self.d, name), "w") as fh:
                fh.write(text)
        self.write("verdict.json", verdict())
        self.write("workstream.json", {"prd": "PRD-9", "title": "Issue sync", "sources": [
            {"slug": "PRD-9", "version": 3, "file": "x"}], "architecture": {"classification": "investigation"},
            "history": [], "version": 1, "lease": None, "in_flight": None})
        os.makedirs(os.path.join(self.d, "critic"))

    def write(self, rel, doc):
        with open(os.path.join(self.d, rel), "w") as fh:
            json.dump(doc, fh)

    def critic(self, *grades, agrees=True, sha=None):
        text = open(os.path.join(self.d, "architecture.md"), "rb").read()
        self.write("critic/findings.json", {
            "prd": "PRD-9", "architecture": "a", "architecture_sha256": sha or hashlib.sha256(text).hexdigest(),
            "summary": "s", "classification_agrees": agrees,
            "findings": [{"id": f"F-{i}", "grade": g, "kind": "missed_mechanism", "where": "M-1", "text": "t",
                          "evidence": []} for i, g in enumerate(grades, 1)],
            "mechanisms": [{"id": "M-1", "claim": "holds", "evidence": "e"}], "assumptions": []})

    def test_every_write_checks_and_renews_the_lease(self):
        # cr-41347: arch-run checked the lease once, before a session of many minutes, and never renewed it.
        import records as rc
        from types import SimpleNamespace
        soon = rc.iso(rc.utcnow() + __import__("datetime").timedelta(seconds=30))
        ws = json.load(open(os.path.join(self.d, "workstream.json")))
        self.write("workstream.json", dict(ws, lease={"holder": "me", "taken_at": rc.iso(rc.utcnow()), "expires_at": soon}))
        ws = self.ar.writable(self.d, SimpleNamespace(holder="me"))
        self.ar.log(self.d, ws, "x")
        disk = json.load(open(os.path.join(self.d, "workstream.json")))
        self.assertGreater(rc.parse(disk["lease"]["expires_at"]), rc.parse(soon), "the writer's lease was not renewed")
        ws = self.ar.writable(self.d, SimpleNamespace(holder="me"))
        later = rc.iso(rc.utcnow() + __import__("datetime").timedelta(seconds=600))
        self.write("workstream.json", dict(ws, lease={"holder": "other", "taken_at": rc.iso(rc.utcnow()), "expires_at": later}))
        with self.assertRaises(SystemExit) as e:
            self.ar.log(self.d, ws, "y")
        self.assertIn("leased by other", str(e.exception))

    def test_it_clears_only_after_the_critic_reviewed_this_text_with_nothing_open(self):
        self.assertIn("has not reviewed", self.ar.cleared(self.d)[1])
        self.critic(sha="0" * 64)
        self.assertIn("has not reviewed", self.ar.cleared(self.d)[1])
        self.critic("blocking")
        self.assertIn("blocking finding(s) F-1", self.ar.cleared(self.d)[1])
        self.critic("note", agrees=False)
        self.assertIn("disagrees with the classification", self.ar.cleared(self.d)[1])
        self.critic("note", "should_fix")
        self.assertIn("F-2 neither fixed nor disputed", self.ar.cleared(self.d)[1])
        self.write("verdict.json", verdict(disputes=[{"finding": "F-2", "evidence": "x.ts:1"}]))
        self.assertEqual(self.ar.cleared(self.d), (True, "cleared"))

    def test_the_human_approves_the_published_text_and_no_role_can(self):
        self.critic("note")
        argv = ["approve", "--dir", self.d, "--by", "Kris", "--reason", "asked in chat"]
        with mock.patch.dict(os.environ, {"DELIVERY_ROLE": "architect"}), self.assertRaises(SystemExit) as e:
            self.ar.main(argv)
        self.assertIn("only the human", str(e.exception))
        with mock.patch.dict(os.environ, {"DELIVERY_ROLE": ""}), self.assertRaises(SystemExit) as e:
            self.ar.main(argv)
        self.assertIn("publish first", str(e.exception))
        ws = json.load(open(os.path.join(self.d, "workstream.json")))
        ws["architecture"]["published_sha256"] = self.ar.sha256(os.path.join(self.d, "architecture.md"))
        self.write("workstream.json", ws)
        with mock.patch.dict(os.environ, {"DELIVERY_ROLE": ""}):
            self.ar.main(argv)
        ws = json.load(open(os.path.join(self.d, "workstream.json")))
        self.assertEqual(ws["architecture"]["approved_by"], "Kris")
        self.assertEqual(ws["history"][-1]["event"], "approve")

    def test_discussion_threads_skip_the_architects_own_replies(self):
        raw = {"threads": [
            {"id": "t1", "anchorText": "Q-2", "status": "OPEN",
             "comments": [{"author": {"name": "Kris"}, "body": {"text": "why not a worker?"}}]},
            {"id": "t2", "comments": [{"author": "bot", "body": f"Re: x\n\ny\n\n{self.ar.MARK}, round 1"}]}]}
        ts = self.ar.threads_of(raw)
        self.assertEqual([t["anchor"] for t in ts], ["Q-2", None])
        self.assertEqual(ts[0]["comments"][0]["body"], "why not a worker?")
        self.assertIn(self.ar.MARK, ts[1]["comments"][0]["body"])

    def test_after_three_rounds_open_should_fix_findings_go_to_planning_as_notes(self):
        for n in (1, 2, 3):
            self.write(f"critic/findings.r{n}.json", {})
        self.critic("should_fix")
        ok, why = self.ar.cleared(self.d)
        self.assertTrue(ok, why)
        self.assertIn("F-1 go to planning as notes", why)
        self.critic("blocking")
        self.assertFalse(self.ar.cleared(self.d)[0])

    def test_the_round_limit_is_params_budgets_critic_rounds(self):
        for n in (1, 2, 3):
            self.write(f"critic/findings.r{n}.json", {})
        self.critic("should_fix")
        real = self.ar.params()
        four = dict(real, budgets=dict(real["budgets"], critic_rounds=4))
        with mock.patch.object(self.ar, "params", lambda: four):
            self.assertIn("F-1 neither fixed nor disputed", self.ar.cleared(self.d)[1])

    def test_revise_archives_the_round_with_the_text_it_reviewed(self):
        self.critic("blocking")
        self.assertEqual(self.ar.critic_round(self.d), 1)
        self.assertEqual(self.ar.critic_round(self.d), 1)  # a rerun keeps its round
        self.assertTrue(os.path.exists(os.path.join(self.d, "critic", "architecture.r1.md")))
        self.critic("note")
        with self.assertRaises(SystemExit) as e:
            self.ar.critic_round(self.d)
        self.assertIn("nothing to revise", str(e.exception))


if __name__ == "__main__":
    unittest.main()
