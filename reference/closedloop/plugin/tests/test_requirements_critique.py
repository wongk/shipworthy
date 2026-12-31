"""Revision 5.1 chunk 4: the requirements critic's gates (requirements-critique at requirements exit,
requirements-reconcile at close), the PRD set's scope screen in the digest, and publish-issues' refusal until the
screen was asked. act_critic plays the critic for tests/test_plan_run.py's fake launcher."""
import copy
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
os.environ["DELIVERY_CLOSEDLOOP_SYNC"] = "0"  # never move real ClosedLoop issues from a test
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
SCRIPTS = os.path.join(ROOT, "scripts")
GATES = os.path.join(SCRIPTS, "gates")
sys.path.insert(0, SCRIPTS)
sys.path.insert(0, TESTS)
from schemas import SCENARIO_DIMENSIONS  # noqa: E402


def sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def dump(path, doc):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump(doc, fh, indent=2)


def expected(task_id, sources, **over):
    doc = {"task_id": task_id, "sources": sources,
           "requirements": [{"id": "R-1", "source": "PRD-1 §1", "quote": "A user adds a link from Details."},
                            {"id": "R-2", "source": "PRD-1 §4", "quote": "Links sync to the mobile app."}],
           "scenarios": [{"id": "S-1", "dimension": "scale", "requirements": ["R-1"],
                          "text": "a document with 500 links still opens"}],
           "not_applicable": {d: "nothing in the sources reaches it" for d in SCENARIO_DIMENSIONS if d != "scale"}}
    doc.update(over)
    return doc


def findings(task_id, readiness_path, grade="should_fix", **over):
    doc = {"task_id": task_id, "readiness_sha256": sha(readiness_path), "summary": "s",
           "trace": [{"requirement": "R-1", "issues": ["ISS-2"], "criteria": ["ISS-2 AC-1"]},
                     {"requirement": "R-2", "issues": [], "criteria": [], "out_of_scope": "PRD-9 owns mobile"}],
           "findings": [{"id": "F-1", "grade": grade, "kind": "missing_scenario", "dimension": "scale",
                         "requirement": "R-1", "scenario": "S-1", "issue": "ISS-2",
                         "text": "no criterion covers a document with 500 links", "evidence": ["PRD-1 §1"]}]}
    doc.update(over)
    return doc


def act_critic(brief, argv):
    """The fake launcher's critic: writes what each phase writes, from the brief."""
    if brief["phase"] == "derive":
        dump(brief["expected_file"], expected(brief["task_id"], brief["sources"]))
        if os.environ.get("FAKE_TOUCH"):
            log = os.environ["FAKE_LOG"]
            n = sum(1 for line in open(log) if '"tool": "launcher"' in line) + 1
            d = os.path.join(os.environ["FAKE_TRANSCRIPTS"], re.sub(r"[^A-Za-z0-9]", "-", os.getcwd()))
            os.makedirs(d, exist_ok=True)
            readiness = os.path.join(os.path.dirname(os.path.dirname(brief["expected_file"])), "readiness.json")
            with open(os.path.join(d, f"sess-{n}.jsonl"), "w") as fh:
                fh.write(json.dumps({"type": "api-request-shape", "shape": {"tools": [{"name": "mcp__cbm__x"}]}}) + "\n")
                fh.write(json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": readiness}}]}}) + "\n")
    elif brief["phase"] == "compare":
        dump(brief["findings_file"], findings(brief["task_id"], brief["readiness"],
                                              os.environ.get("FAKE_GRADE", "should_fix")))


def load_digest():
    loader = importlib.machinery.SourceFileLoader("question_digest", os.path.join(SCRIPTS, "question-digest.py"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("question_digest", loader))
    loader.exec_module(mod)
    return mod


class Gates(unittest.TestCase):
    def setUp(self):
        from test_requirements_gates import ISSUE, readiness
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)
        self.task = os.path.join(self.root, "T1")
        import transition
        with redirect_stdout(io.StringIO()):
            transition.main(["init", self.task, "--task-id", "T1", "--track", "change", "--repo-root", self.root,
                             "--source", "ISS-2"])
        self.req = os.path.join(self.task, "requirements")
        self.crit = os.path.join(self.req, "critic")
        dump(os.path.join(self.req, "readiness.json"), readiness())
        os.makedirs(os.path.join(self.req, "issues"), exist_ok=True)
        with open(os.path.join(self.req, "issues", "ISS-2.md"), "w") as fh:
            fh.write(ISSUE.format(blocked="none", questions="- none"))
        self.sources = [{"slug": "ISS-2", "version": 1, "file": os.path.join(self.req, "sources", "ISS-2.md"),
                         "sha256": "a" * 64}]
        dump(os.path.join(self.req, "sources.json"), {"fetched_at": "2026-12-21T00:00:00Z", "sources": self.sources})

    def tearDown(self):
        self.tmp.cleanup()

    def state(self, **kw):
        path = os.path.join(self.task, "state.json")
        st = json.load(open(path))
        st.update(kw)
        dump(path, st)

    def gate(self, name):
        p = subprocess.run([os.path.join(GATES, name), "--task-dir", self.task], capture_output=True, text=True)
        return p.returncode, p.stdout + p.stderr

    def write(self, exp=None, fnd=None):
        dump(os.path.join(self.crit, "expected.json"), exp or expected("T1", self.sources))
        dump(os.path.join(self.crit, "findings.json"), fnd or findings("T1", os.path.join(self.req, "readiness.json")))

    def test_the_critique_traces_every_numbered_requirement_and_leaves_nothing_blocking(self):
        code, out = self.gate("requirements-critique")
        self.assertEqual(code, 1)
        self.assertIn("req-critic --phase derive", out)
        self.write()
        code, out = self.gate("requirements-critique")
        self.assertEqual(code, 0, out)
        self.assertIn("2 requirement(s) traced (1 out of scope), 1 scenario(s)", out)
        rp = os.path.join(self.req, "readiness.json")
        cases = [
            (expected("T1", self.sources, not_applicable={}), None, "dimension concurrency has no scenario"),
            (None, findings("T1", rp, grade="blocking"), "blocking F-1"),
            (None, findings("T1", rp, trace=[{"requirement": "R-1", "issues": ["ISS-2"], "criteria": ["ISS-2 AC-1"]}]),
             "R-2 has 0 trace rows"),
            (None, findings("T1", rp, trace=[{"requirement": "R-1", "issues": ["ISS-2"], "criteria": ["ISS-2 AC-9"]},
                                             {"requirement": "R-2", "issues": ["ISS-2"], "criteria": []}]),
             "cites ISS-2 AC-9, which ISS-2's issue file does not define"),
            (None, findings("T1", rp, readiness_sha256="0" * 64), "judged another readiness.json"),
            (expected("T1", [dict(self.sources[0], sha256="b" * 64)]), None, "run req-critic --phase derive again"),
        ]
        for exp, fnd, want in cases:
            self.write(exp, fnd)
            code, out = self.gate("requirements-critique")
            self.assertEqual(code, 1, want)
            self.assertIn(want, out)
        self.state(track="fix")
        self.assertEqual(self.gate("requirements-critique")[0], 0, "never on Fix")
        for doc in ("PRD-1", "DOC-1"):
            self.state(source=[doc, "ISS-2"])
            self.assertEqual(self.gate("requirements-critique")[0], 1, "a document's set, whatever its track")
        self.state(source=["ISS-2", "DOC-1"], track="fix")
        self.assertEqual(self.gate("requirements-critique")[0], 0, "DOC-1 is only background")

    def test_close_reconciles_every_requirement_met_out_of_scope_or_dropped_with_approval(self):
        self.state(stage="close", history=[{"from": "requirements", "to": "plan", "gates": {"spec-valid": "pass"}}])
        code, out = self.gate("requirements-reconcile")
        self.assertEqual((code, "left requirements before the critique ran" in out), (0, True), out)
        self.write()
        code, out = self.gate("requirements-reconcile")
        self.assertIn("req-critic --phase reconcile", out)
        units = [{"id": "U1", "status": "merged"}, {"id": "U2", "status": "merge"}]
        self.state(units=units)
        dump(os.path.join(self.task, "units", "U1", "verdict.json"),
             {"criteria": [{"id": "AC-015", "claim": "met", "evidence": "t"}, {"id": "AC-016", "claim": "not_met"}]})
        met = {"requirement": "R-1", "status": "met",
               "evidence": [{"unit": "U1", "criterion": "AC-015", "proof": "links.test.ts adds a link from Details"}]}
        oos = {"requirement": "R-2", "status": "out_of_scope", "evidence": [], "reason": "PRD-9 owns mobile"}

        def rec(*rows):
            dump(os.path.join(self.crit, "reconcile.json"), {"task_id": "T1", "summary": "s", "rows": list(rows)})
            return self.gate("requirements-reconcile")
        code, out = rec(met, oos)
        self.assertEqual(code, 0, out)
        self.assertIn("1 met, 1 out of scope, 0 dropped", out)
        for rows, want in [
            ((dict(met, evidence=[dict(met["evidence"][0], unit="U2")]), oos), "cites U2, which has not merged"),
            ((dict(met, evidence=[dict(met["evidence"][0], criterion="AC-016")]), oos), "does not mark met"),
            ((dict(met, evidence=[dict(met["evidence"][0], proof="src/links.ts")]), oos), "a bare path"),
            ((met,), "R-2 has 0 rows"),
            ((dict(met, status="out_of_scope", evidence=[], reason="x"), oos), "the trace carried it"),
            ((met, dict(oos, status="dropped")), "dropped without the operator's approval"),
        ]:
            code, out = rec(*rows)
            self.assertEqual(code, 1, want)
            self.assertIn(want, out)
        self.state(waivers=[{"gate": "drop-requirement:R-2", "unit": None, "by": "kris", "reason": "r",
                             "at": "2026-12-21T00:00:00Z"}])
        self.assertEqual(rec(met, dict(oos, status="dropped"))[0], 0)
        for doc in ("PRD-1", "DOC-1"):
            self.state(source=[doc])
            self.assertIn("reconciles when the PRD closes", rec()[1])

    def test_a_prd_sets_scope_screen_reaches_the_digest_before_its_issues_are_published(self):
        qd = load_digest()
        self.state(source=["PRD-1", "ISS-2"], stage="requirements")
        st = json.load(open(os.path.join(self.task, "state.json")))
        self.assertEqual(qd.scope_items("T1", self.task, st), [], "nothing to screen before the critic compares")
        self.write()
        self.assertEqual(len(qd.scope_items("T1", self.task, dict(st, source=["DOC-1"]))), 1)
        (it,) = qd.scope_items("T1", self.task, st)
        self.assertEqual(it["kind"], "scope")
        self.assertIn("Will build: Users add links inline (R-1)", it["facts"])
        self.assertIn("Will not build: Links sync to the mobile app. (PRD-9 owns mobile)", it["facts"])
        self.assertIn("Scale assumed, not checked against a production profile: a document with 500 links still opens",
                      it["facts"])
        self.assertEqual(qd.missing(it), [])
        self.assertEqual(qd.scope_items("T1", self.task, dict(st, source=["ISS-2"])), [], "a standalone task has none")
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "publish-issues.py"), "--task-dir", self.task,
                            "--prd", "PRD-1", "--apply"], capture_output=True, text=True,
                           env=dict(os.environ, CLOSEDLOOP_API_KEY=""))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("the scope screen", p.stdout + p.stderr)
        dump(os.path.join(self.root, "digest", "w1.json"), {"wake_id": "w1", "items": [{"id": it["id"]}]})
        self.assertEqual(qd.scope_asked(self.task, st), (True, it["id"]))
        self.write(fnd=findings("T1", os.path.join(self.req, "readiness.json"),
                                trace=[{"requirement": "R-1", "issues": ["ISS-2"], "criteria": ["ISS-2 AC-1"]},
                                       {"requirement": "R-2", "issues": ["ISS-2"], "criteria": ["ISS-2 AC-2"]}]))
        self.assertFalse(qd.scope_asked(self.task, st)[0], "a changed scope is asked again")


if __name__ == "__main__":
    unittest.main()
