"""Closing a PRD (prd-close.py, reconcile.py): every issue finished, every numbered requirement met by merged work, out
of scope as the operator was shown, or dropped by the operator; the undelivered ones reach them as one digest item."""
import hashlib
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
from contextlib import redirect_stdout
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(TESTS), "scripts")
sys.path.insert(0, SCRIPTS)
import reconcile  # noqa: E402
import transition  # noqa: E402
from schemas import SCENARIO_DIMENSIONS, validate  # noqa: E402


def load_script(name, file):
    loader = importlib.machinery.SourceFileLoader(name, os.path.join(SCRIPTS, file))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


def dump(path, doc):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump(doc, fh, indent=2)


EXPECTED = {"task_id": "PRD-9", "sources": [{"slug": "PRD-9", "version": 3, "file": "x", "sha256": "a"}],
            "requirements": [{"id": f"R-{n}", "source": "PRD-9 §1", "quote": q} for n, q in
                             ((1, "A user adds a link."), (2, "Links sync to mobile."), (3, "Links are exported."))],
            "scenarios": [], "not_applicable": {d: "n/a" for d in SCENARIO_DIMENSIONS}}
TRACE = {"task_id": "PRD-9-issues", "readiness_sha256": "x", "summary": "s", "findings": [], "trace": [
    {"requirement": "R-1", "issues": ["NEW-1"], "criteria": ["NEW-1 AC-1"]},
    {"requirement": "R-2", "issues": [], "criteria": [], "out_of_scope": "PRD-10 owns mobile"},
    {"requirement": "R-3", "issues": ["ISS-2"], "criteria": ["ISS-2 AC-1"]}]}


def met(rid, issue, unit="U1", criterion="AC-001", proof="links.test.ts adds a link"):
    return {"requirement": rid, "status": "met",
            "evidence": [{"issue": issue, "unit": unit, "criterion": criterion, "proof": proof}]}


OUT = {"requirement": "R-2", "status": "out_of_scope", "evidence": [], "reason": "PRD-10 owns mobile"}
UNDELIVERED = {"requirement": "R-3", "status": "dropped", "evidence": [], "reason": "no export exists",
               "recommend": "build"}


class Close(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.realpath(self.tmp.name)
        self.d = os.path.join(self.root, "prd-9")
        self.pc = load_script("prd_close", "prd-close.py")
        self.rows, self.briefs, self.denied = [met("R-1", "ISS-1"), OUT, met("R-3", "ISS-2")], [], []
        self.fakes()
        os.makedirs(self.d)
        with open(os.path.join(self.d, "architecture.md"), "w") as fh:
            fh.write("# Architecture\n")
        dump(os.path.join(self.d, "workstream.json"), {
            "prd": "PRD-9", "title": "Links", "version": 1, "lease": None, "in_flight": None, "history": [],
            "sources": [{"slug": "PRD-9", "version": 3, "file": "x", "sha256": "a"}],
            "architecture": {"approved_at": "2026-12-01T00:00:00Z",
                             "approved_sha256": hashlib.sha256(b"# Architecture\n").hexdigest()}})
        self.task("prd-9-issues", ["PRD-9", "ISS-2"], stage="closed")
        self.req = os.path.join(self.root, "prd-9-issues", "requirements")
        dump(os.path.join(self.req, "published.json"), {"complete": True, "links": [], "issues": {
            "NEW-1": {"slug": "ISS-1", "version": 1}, "ISS-2": {"slug": "ISS-2", "version": 2}}})
        dump(os.path.join(self.req, "critic", "expected.json"), EXPECTED)
        dump(os.path.join(self.req, "critic", "findings.json"), TRACE)
        self.task("iss-1", ["ISS-1"], stage="closed", units=["reconciled"])
        self.task("iss-2", ["ISS-2"], stage="closed", units=["reconciled"])

    def fakes(self):
        """The critic's session: records its brief and the reads denied it, and writes the rows the test set."""
        test = self

        class Fake(self.pc.sessions.Planning):
            def lock(self, ws):
                import contextlib
                return contextlib.nullcontext()

            def origin_tip(self):
                return "f" * 40

            def prepare(self, ws, tip=None):
                test.tip = tip
                return {"worktree": test.root, "base": tip, "cbm_project": "p"}

            def launch(self, ws, rec, role, mode, *, writes, check, model=None, brief=None, deny=(), **kw):
                test.briefs.append(brief)
                test.denied += deny
                dump(writes[0][0], EXPECTED if mode == "derive" else
                     {"task_id": "PRD-9", "summary": "s", "rows": test.rows})
                return {"session_id": "s1"}
        self.pc.planning = lambda: Fake(self.pc.ROLES, params=self.pc.params, transcripts=self.root)

    def task(self, name, source, stage="units", units=(), status="active"):
        d = os.path.join(self.root, name)
        dump(os.path.join(d, "state.json"), {
            "task_id": name.upper(), "source": source, "stage": stage, "status": status, "track": "change",
            "units": [{"id": f"U{n}", "title": "t", "status": s, "merge_commit": "c" * 40, "gates": {}}
                      for n, s in enumerate(units, 1)],
            "waivers": [], "stage_gates": {}, "history": [], "plan": {}})
        for n, _ in enumerate(units, 1):
            dump(os.path.join(d, "units", f"U{n}", "verdict.json"),
                 {"criteria": [{"id": "AC-001", "claim": "met", "evidence": "e"}, {"id": "AC-002", "claim": "not_met"}]})

    def run_pc(self, cmd, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            self.pc.main([cmd, "--dir", self.d, *argv])
        return out.getvalue()

    def refused(self, contains, cmd, *argv):
        with self.assertRaises(SystemExit) as e:
            self.run_pc(cmd, *argv)
        self.assertIn(contains, str(e.exception))

    def ws(self):
        with open(os.path.join(self.d, "workstream.json")) as fh:
            return json.load(fh)

    def digest(self, wake="w1"):
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "question-digest.py"), "--root", self.root, "--wake-id",
                            wake, "--task-dir", self.d], capture_output=True, text=True)
        if p.returncode != 0:
            return p.returncode, p.stdout + p.stderr
        with open(p.stdout.strip()[:-len(".md")] + ".json") as fh:
            return 0, json.load(fh)["items"]

    def test_a_delivered_prd_closes_and_says_what_was_not_checked(self):
        self.refused("not reconciled", "close")
        self.assertIn("prd-close.py reconcile", self.run_pc("status"))
        self.run_pc("reconcile")
        self.assertEqual(self.tip, "f" * 40, "the critic judges the merged product, not the tree planned against")
        self.assertEqual(self.briefs[0]["scope"], "prd")
        with open(os.path.join(self.briefs[0]["evidence_dir"], "ISS-1.json")) as fh:
            ev = json.load(fh)
        self.assertEqual((ev["trace_key"], ev["units"][0]["criteria"][0]["claim"]), ("NEW-1", "met"))
        out = self.run_pc("close")
        self.assertIn("2 met, 1 out of scope, 0 dropped", out)
        self.assertEqual(out.count("NOT CHECKED"), 3)
        self.assertEqual(self.ws()["version"], 3)
        self.refused("is closed", "drop", "--issue", "ISS-1", "--by", "kris", "--reason", "r")

    def test_every_issue_is_finished_first(self):
        self.task("iss-2", ["ISS-2"], stage="units", units=["merged"])
        self.refused("ISS-2 is units", "reconcile")
        self.task("iss-2", ["ISS-2"], units=["merged"], status="abandoned")
        self.refused("ISS-2 is abandoned", "reconcile")
        os.remove(os.path.join(self.root, "iss-2", "state.json"))
        self.refused("ISS-2 is not started", "reconcile")
        self.run_pc("drop", "--issue", "ISS-2", "--by", "kris", "--reason", "not needed")
        self.run_pc("reconcile")
        self.refused("cites ISS-2, which has no record of merged work", "close")

    def test_of_two_records_of_an_issue_the_live_or_closed_one_speaks_for_it(self):
        for other in (dict(units=["build"], status="abandoned"), dict(units=["build"], stage="units")):
            for name in ("a-replay", "z-replay"):
                self.task(name, ["ISS-1"], **other)
                self.assertEqual(self.pc.load(self.d).issue_status("ISS-1"), "closed", (name, other))
                os.remove(os.path.join(self.root, name, "state.json"))

    def test_an_issue_nobody_will_build_is_put_to_the_operator_on_the_prds_own_inbox(self):
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "question-digest.py"), "add", "--task-dir", self.d,
                            "--subject", "ISS-2:drop", "--question", "Leave ISS-2 out?", "--fact", "f", "--option",
                            "Drop it -- no export", "--option", "Build it -- a week", "--recommend", "Drop it",
                            "--default", "It stays open"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        code, items = self.digest()
        self.assertEqual((code, [(i["task_id"], i["subject"]) for i in items]), (0, [("PRD-9", "ISS-2:drop")]))

    def test_rows_must_be_proved_by_the_named_issues_merged_work(self):
        for row, want in [
            (met("R-3", "ISS-7"), "not one of PRD-9's"),
            (met("R-3", "ISS-2", unit="U9"), "cites ISS-2 U9, which has not merged"),
            (met("R-3", "ISS-2", criterion="AC-002"), "does not mark met"),
            (met("R-3", "ISS-2", proof="src/links.ts"), "a bare path"),
            (dict(OUT, requirement="R-3"), "the trace carried it"),
            (UNDELIVERED, "dropped without the operator's approval"),
        ]:
            self.rows = [met("R-1", "ISS-1"), OUT, row]
            self.run_pc("reconcile")
            self.refused(want, "close")

    def test_undelivered_requirements_are_one_question_answered_by_dropping_or_building(self):
        self.assertEqual(self.digest("w0")[0], 10)
        self.rows = [dict(UNDELIVERED, requirement="R-1", recommend="drop"), OUT, UNDELIVERED]
        self.run_pc("reconcile")
        code, items = self.digest()
        self.assertEqual((code, len(items)), (0, 1), items)
        self.assertEqual(validate("digest", items[0])[0], [])
        self.assertEqual(items[0]["options"][0]["label"], "Build R-3; drop R-1")
        self.assertIn("Links are exported. Not delivered: no export exists", items[0]["facts"][1])
        with mock.patch.dict(os.environ, DELIVERY_ROLE="requirements-critic"):
            self.refused("a role may not", "drop", "--requirement", "R-1", "--by", "kris", "--reason", "r")
        self.refused("--by and --reason", "drop", "--requirement", "R-1")
        self.run_pc("drop", "--requirement", "R-1", "--by", "kris", "--reason", "not needed")
        self.run_pc("add-issue", "--issue", "ISS-3", "--requirement", "R-3")
        self.assertEqual(self.digest("w2")[0], 10, "both are answered")
        self.refused("ISS-3 is not started", "close")
        self.task("iss-3", ["ISS-3"], stage="closed", units=["reconciled"])
        self.refused("work merged since", "close")
        self.rows = [dict(UNDELIVERED, requirement="R-1"), OUT, met("R-3", "ISS-3")]
        self.run_pc("reconcile")
        self.assertEqual(self.briefs[-1]["approved_drops"], ["R-1"])
        self.assertIn("1 met, 1 out of scope, 1 dropped", self.run_pc("close"))

    def test_a_requirement_an_added_issue_did_not_deliver_is_asked_again(self):
        self.rows = [met("R-1", "ISS-1"), OUT, UNDELIVERED]
        self.run_pc("reconcile")
        self.run_pc("add-issue", "--issue", "ISS-3", "--requirement", "R-3")
        self.task("iss-3", ["ISS-3"], stage="closed", units=["reconciled"])
        self.run_pc("reconcile")
        self.assertEqual(self.digest()[0], 0)

    def test_a_prd_split_before_the_critique_is_numbered_blind_at_its_close(self):
        self.refused("numbered this PRD's requirements at the split", "derive")
        for f in ("expected.json", "findings.json"):
            os.remove(os.path.join(self.req, "critic", f))
        self.refused("never numbered", "reconcile")
        self.assertIn("prd-close.py derive", self.run_pc("status"))
        self.run_pc("derive")
        denied = " ".join(self.denied)
        for built in ("iss-1/**", "iss-2/**", "requirements/issues/**", "readiness.json"):
            self.assertIn(built, denied)
        self.assertNotIn("issues_dir", self.briefs[0])
        self.run_pc("reconcile")
        self.assertIsNone(self.briefs[-1]["findings_file"])
        self.refused("no scope screen ever showed that", "close")

    def test_an_issue_merged_outside_the_delivery_system_counts_when_github_says_it_merged(self):
        os.remove(os.path.join(self.root, "iss-2", "state.json"))
        pr = {"number": 7, "state": "OPEN", "baseRefName": self.pc.params()["repo"]["default_branch"],
              "mergeCommit": {"oid": "d" * 40}}
        with mock.patch.object(self.pc.github, "gh_json", lambda *a: pr):
            self.refused("PR 7 is OPEN", "delivered", "--issue", "ISS-2", "--pr", "7")
            pr["state"] = "MERGED"
            self.run_pc("delivered", "--issue", "ISS-2", "--pr", "7")
        self.run_pc("reconcile")
        self.refused("ISS-2 U1, and PR-7 delivered it", "close")
        self.rows[2] = met("R-3", "ISS-2", unit="PR-7")
        self.run_pc("reconcile")
        self.run_pc("close")

    def test_the_approved_architecture_is_the_one_on_disk(self):
        self.run_pc("reconcile")
        with open(os.path.join(self.d, "architecture.md"), "a") as fh:
            fh.write("revised\n")
        self.refused("revised after it was approved", "close")
        self.refused("--by and --reason", "close", "--abandon")
        self.assertIn("abandoned by kris", self.run_pc("close", "--abandon", "--by", "kris", "--reason", "superseded"))

    def test_another_holders_lease_is_respected(self):
        ws = self.ws()
        ws["lease"] = {"holder": "other", "taken_at": "2026-12-01T00:00:00Z", "expires_at": "2099-01-01T00:00:00Z"}
        dump(os.path.join(self.d, "workstream.json"), ws)
        self.refused("leased by other", "drop", "--issue", "ISS-1", "--by", "kris", "--reason", "r")

    def test_closing_an_issue_says_how_much_of_its_prd_is_left(self):
        path = os.path.join(self.root, "iss-1", "state.json")
        with open(path) as fh:
            st = json.load(fh)
        self.assertIn("2 of 2 issues finished; close it", reconcile.progress(os.path.dirname(path), st)[0])
        self.task("iss-2", ["ISS-2"], units=["build"])
        self.assertEqual(reconcile.progress(os.path.dirname(path), st), ["PRD-9: 1 of 2 issues finished"])
        out = io.StringIO()
        with redirect_stdout(out):
            transition.report_prds(os.path.dirname(path), st)
        self.assertIn("1 of 2", out.getvalue())
        self.assertEqual(reconcile.progress(path, dict(st, source=["ISS-99"])), [])

    def test_a_doc_is_the_document_of_its_own_task_only(self):
        """DOC-4: a document is a document, whatever its slug. One that cites it, or an issue that does, is not its task."""
        dump(os.path.join(self.root, "doc-5", "workstream.json"), dict(self.ws(), prd="DOC-5"))
        self.task("doc-5-issues", ["DOC-5", "ISS-3"], stage="closed")
        self.task("prd-9-issues", ["PRD-9", "DOC-5", "ISS-2"], stage="closed")
        self.task("iss-3", ["ISS-3", "DOC-5"], units=["build"])
        doc = reconcile.Prd(os.path.join(self.root, "doc-5"), dict(self.ws(), prd="DOC-5"))
        self.assertEqual(os.path.basename(doc.requirements), "doc-5-issues")
        self.assertEqual(os.path.basename(doc.tasks["ISS-3"][0]), "iss-3")


if __name__ == "__main__":
    unittest.main()
