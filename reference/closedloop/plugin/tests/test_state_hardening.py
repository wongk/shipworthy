"""Revision 5.1 chunk 2, state and trust hardening: record versions, leases, intents in flight and their recovery,
external actions taken once, the state sweep, protected machinery and trusted gates.
Run: python3 -m unittest discover -s tests"""
import datetime
import importlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(TESTS)
SCRIPTS = os.path.join(PLUGIN, "scripts")
sys.path.insert(0, SCRIPTS)
sys.path.insert(0, TESTS)
import records as rc  # noqa: E402

GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


def load(name, file):
    loader = importlib.machinery.SourceFileLoader(name, os.path.join(SCRIPTS, file))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


def read(path, mode="r"):
    with open(path, mode) as fh:
        return fh.read()


def read_json(path):
    with open(path) as fh:
        return json.load(fh)


def write_json(path, doc):
    with open(path, "w") as fh:
        json.dump(doc, fh)


def git(cwd, *argv):
    return subprocess.run(["git", "-C", cwd, *argv], check=True, capture_output=True, text=True,
                          env=GIT_ENV).stdout.strip()


def write_gate(gates_dir, name, code, out=""):
    path = os.path.join(gates_dir, name)
    with open(path, "w") as fh:
        fh.write(f"#!/bin/sh\necho '{out}'\nexit {code}\n")
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)


class FakeClosedLoop:
    """ClosedLoop as the scripts see it: documents with statuses and content, links, comment threads, and a log of
    every write. `stop_after` names a write tool: the write reaches the server, then the session stops."""

    def __init__(self, docs=None):
        self.docs = docs or {}
        self.links, self.threads, self.writes = [], [], []
        self.stop_after = None
        self.next = 40

    def _stop(self, tool):
        if self.stop_after == tool:
            self.stop_after = None
            raise KeyboardInterrupt(f"session stopped after {tool}")

    def call(self, tool, **kw):
        if tool == "get-document":
            d = self.docs[kw["documentId"]]
            return {"status": d.get("status"), "latestVersion": d.get("version", 1), "slug": kw["documentId"]}
        if tool == "update-document":
            self.writes.append((tool, kw))
            self.docs[kw["documentId"]]["status"] = kw["status"]
            return self._stop(tool) or {}
        if tool == "create-document":
            self.next += 1
            slug = f"{'ISS' if kw['type'] == 'ISSUE' else 'DOC'}-{self.next}"
            self.docs[slug] = {"title": kw["title"], "type": kw["type"], "content": kw["content"], "version": 1}
            self.writes.append((tool, kw))
            self._stop(tool)
            return {"slug": slug, "webUrl": f"https://x/{slug}"}
        if tool == "create-document-version":
            d = self.docs[kw["documentId"]]
            d["version"] = d.get("version", 1) + 1
            d["content"] = kw["content"]
            self.writes.append((tool, kw))
            return self._stop(tool) or {}
        if tool == "create-artifact-link":
            self.links.append((kw["linkType"], kw["sourceId"], kw["targetId"]))
            self.writes.append((tool, kw))
            return self._stop(tool) or {}
        if tool == "list-artifact-links":
            s = kw["artifactId"]
            return {"items": [{"linkType": k, "source": {"slug": a}, "target": {"slug": b}}
                              for k, a, b in self.links if s in (a, b)], "hasMore": False}
        if tool == "search":
            return {"documents": [{"slug": k, "title": d.get("title"), "type": d.get("type")}
                                  for k, d in self.docs.items() if kw["q"].lower() in (d.get("title") or "").lower()]}
        if tool == "create-document-thread":
            self.threads.append({"id": f"t{len(self.threads) + 1}", "comments": [{"body": kw["body"]}]})
            self.writes.append((tool, kw))
            return self._stop(tool) or {}
        if tool == "get-document-comments":
            return {"threads": self.threads}
        raise AssertionError(f"unexpected tool {tool}")

    def content(self, slug, version=None):
        return self.docs[slug]["content"], self.docs[slug].get("version", 1), "sha"


def fake_closedloop_module(fake):
    mod = types.ModuleType("closedloop")
    mod.Client = lambda *a, **k: fake
    mod.ClosedLoopError = RuntimeError
    return mod


class TaskBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name
        self.root = root
        self.task = os.path.join(root, "tasks", "T1")
        self.gates = os.path.join(root, "gates")
        os.makedirs(self.gates)
        self.config = os.path.join(root, "gates.json")
        self.set_config(["record-valid", "units-done"])
        env = {"DELIVERY_GATES_DIR": self.gates, "DELIVERY_GATES_CONFIG": self.config,
               "DELIVERY_CLOSEDLOOP_SYNC": "0", "DELIVERY_LEASE_HOLDER": ""}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        import transition
        self.t = importlib.reload(transition)

    def set_config(self, enabled, steps=None, stages=None):
        with open(self.config, "w") as fh:
            json.dump({"stages": stages or {"intake": ["record-valid"], "units": ["units-done"], "close": []},
                       "steps": steps or {}, "enabled": {k: 1 for k in enabled}}, fh)

    def run_t(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = self.t.main(list(argv))
        return code, buf.getvalue()

    def state(self):
        with open(os.path.join(self.task, "state.json")) as fh:
            return json.load(fh)

    def put_state(self, st):
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(st, fh)

    def init(self, track="fix", source=None):
        argv = ["init", self.task, "--task-id", "T1", "--track", track, "--repo-root", self.root]
        if source:
            argv += ["--source", *source]
        code, out = self.run_t(*argv)
        self.assertEqual(code, 0, out)


class VersionAndLease(TaskBase):
    def test_a_new_record_starts_at_version_1_and_at_rest(self):
        self.init()
        st = self.state()
        self.assertEqual((st["version"], st["lease"], st["in_flight"]), (1, None, None))

    def test_every_write_bumps_the_version_and_a_stale_request_is_refused(self):
        self.init()
        code, out = self.run_t("add-unit", self.task, "--id", "U1", "--title", "a", "--expect-version", "1")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["version"], 2)
        code, out = self.run_t("advance", self.task, "--to", "units", "--expect-version", "1")
        self.assertEqual(code, 1)
        self.assertIn("stale: computed from version 1, but the record is at version 2", out)
        self.assertEqual(self.state()["stage"], "intake")
        code, out = self.run_t("advance", self.task, "--to", "units", "--expect-version", "2")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["stage"], "units")

    def test_the_expected_version_can_be_required_of_every_decision(self):
        self.init()
        with mock.patch.object(rc, "require_expected_version", return_value=True):
            code, out = self.run_t("advance", self.task, "--to", "units")
            self.assertEqual(code, 1)
            self.assertIn("--expect-version is required", out)
            code, out = self.run_t("add-unit", self.task, "--id", "U1", "--title", "a")  # a fact, not a decision
            self.assertEqual(code, 0, out)

    def test_a_live_lease_keeps_every_other_holder_out_until_it_expires(self):
        self.init()
        code, out = self.run_t("lease", self.task, "--holder", "wake-A")
        self.assertEqual(code, 0, out)
        code, out = self.run_t("add-unit", self.task, "--id", "U1", "--title", "a", "--holder", "wake-B")
        self.assertEqual(code, 1)
        self.assertIn("leased by wake-A", out)
        code, out = self.run_t("add-unit", self.task, "--id", "U1", "--title", "a")
        self.assertIn("this command names no holder", out)
        code, out = self.run_t("add-unit", self.task, "--id", "U1", "--title", "a", "--holder", "wake-A")
        self.assertEqual(code, 0, out)
        code, out = self.run_t("lease", self.task, "--holder", "wake-B")
        self.assertIn("leased by wake-A", out)
        st = self.state()
        st["lease"]["expires_at"] = "2026-01-01T00:00:00Z"
        self.put_state(st)
        code, out = self.run_t("lease", self.task, "--holder", "wake-B")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["lease"]["holder"], "wake-B")
        code, out = self.run_t("release", self.task, "--holder", "wake-A")
        self.assertIn("the lease is wake-B's", out)
        code, out = self.run_t("release", self.task, "--holder", "wake-B")
        self.assertEqual((code, self.state()["lease"]), (0, None))

    def test_raising_the_track_respects_the_lease(self):
        self.init()
        self.assertEqual(self.run_t("lease", self.task, "--holder", "wake-A")[0], 0)
        code, out = self.run_t("set-track", self.task, "--track", "change", "--holder", "wake-B")
        self.assertEqual(code, 1)
        self.assertIn("leased by wake-A", out)
        self.assertEqual(self.state()["track"], "fix")
        code, out = self.run_t("set-track", self.task, "--track", "change", "--holder", "wake-A")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["track"], "change")

    def test_an_event_is_applied_once(self):
        self.init()
        self.assertEqual(self.run_t("advance", self.task, "--to", "units", "--event", "E-1")[0], 0)
        version = self.state()["version"]
        code, out = self.run_t("advance", self.task, "--to", "close", "--event", "E-1")
        self.assertEqual(code, 0, out)
        self.assertIn("already processed E-1", out)
        self.assertEqual((self.state()["stage"], self.state()["version"]), ("units", version))

    def test_a_record_written_before_the_fields_refuses_writes_and_names_the_migration(self):
        self.init()
        st = self.state()
        for k in ("version", "lease", "in_flight", "events"):
            st.pop(k)
        self.put_state(st)
        code, out = self.run_t("advance", self.task, "--to", "units")
        self.assertEqual(code, 1)
        self.assertIn("transition.py migrate", out)
        code, out = self.run_t("show", self.task)
        self.assertEqual(code, 0, out)
        self.assertIn("not migrated", out)


class Migration(TaskBase):
    def legacy_tree(self):
        """A copy of the shape live records have today: two open tasks, a closed one, and a workstream."""
        root = os.path.join(self.root, "live")
        for name, stage in (("iss-1", "units"), ("iss-2", "plan"), ("iss-3", "closed")):
            d = os.path.join(root, name)
            os.makedirs(d)
            st = {"schema_version": 1, "task_id": name.upper(), "repo_root": "/r", "source": [], "track": "change",
                  "track_floor": "change", "stage": stage, "status": "active", "records_relied_on": [], "units": [],
                  "stage_gates": {}, "plan": {"path": None, "slug": None, "version": None, "sha256": None},
                  "scope_widenings": [], "open_questions": 0, "approvals": [], "waivers": [], "turns_used": 0,
                  "history": [{"at": "2026-12-15T00:00:00Z", "unit": None, "from": "none", "to": "intake",
                               "gates": {}}]}
            with open(os.path.join(d, "state.json"), "w") as fh:
                json.dump(st, fh)
        d = os.path.join(root, "prd-9")
        os.makedirs(d)
        with open(os.path.join(d, "workstream.json"), "w") as fh:
            json.dump({"prd": "PRD-9", "title": "t", "sources": [], "architecture": {}, "history": []}, fh)
        return root

    def test_dry_run_reports_and_writes_nothing_then_migrate_backfills_open_records(self):
        root = self.legacy_tree()
        before = {n: read(os.path.join(root, n, f)) for n, f in
                  (("iss-1", "state.json"), ("iss-3", "state.json"), ("prd-9", "workstream.json"))}
        code, out = self.run_t("migrate", "--root", root, "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("would", out)
        self.assertIn("left     " + os.path.join(root, "iss-3"), out)
        self.assertIn("DRY RUN: nothing written", out)
        for (n, f), text in zip((("iss-1", "state.json"), ("iss-3", "state.json"), ("prd-9", "workstream.json")),
                                before.values()):
            self.assertEqual(read(os.path.join(root, n, f)), text)
        code, out = self.run_t("migrate", "--root", root)
        self.assertEqual(code, 0, out)
        for n in ("iss-1", "iss-2"):
            st = read_json(os.path.join(root, n, "state.json"))
            self.assertEqual((st["version"], st["lease"], st["in_flight"]), (1, None, None))
        self.assertNotIn("version", read_json(os.path.join(root, "iss-3", "state.json")))
        ws = read_json(os.path.join(root, "prd-9", "workstream.json"))
        self.assertEqual((ws["version"], ws["lease"], ws["in_flight"]), (1, None, None))
        code, out = self.run_t("migrate", "--root", root)
        self.assertIn("ok       " + os.path.join(root, "iss-1"), out)

    def test_a_role_may_not_migrate(self):
        root = self.legacy_tree()
        with mock.patch.dict(os.environ, {"DELIVERY_ROLE": "implementer"}):
            code, out = self.run_t("migrate", "--root", root)
        self.assertIn("a role session may not migrate", out)


class Resumability(TaskBase):
    """Stop a session between an external action and its record; a fresh one must continue correctly."""

    def test_an_advance_stopped_between_the_tracker_update_and_its_record_is_finished_once(self):
        fake = FakeClosedLoop({"ISS-1": {"status": "TODO"}})
        with mock.patch.dict(sys.modules, {"closedloop": fake_closedloop_module(fake)}), \
                mock.patch.dict(os.environ, {"DELIVERY_CLOSEDLOOP_SYNC": "1"}):
            self.init(source=["ISS-1"])
            with mock.patch.object(rc, "clear", side_effect=KeyboardInterrupt("stopped")):
                with self.assertRaises(KeyboardInterrupt):
                    self.run_t("advance", self.task, "--to", "units")
            st = self.state()
            self.assertEqual(st["stage"], "units")
            self.assertEqual(st["in_flight"]["transition"], "advance")
            self.assertEqual(fake.docs["ISS-1"]["status"], "IN_PROGRESS")
            code, out = self.run_t("add-unit", self.task, "--id", "U1", "--title", "a")
            self.assertEqual(code, 0, out)
            self.assertIn("RECOVERED", out)
            self.assertIsNone(self.state()["in_flight"])
            updates = [w for w in fake.writes if w[0] == "update-document"]
            self.assertEqual(len(updates), 1, "the tracker was written twice")

    def test_an_intent_left_behind_by_the_tracker_failing_is_finished_by_recover(self):
        fake = FakeClosedLoop({"ISS-1": {"status": "TODO"}})
        with mock.patch.dict(sys.modules, {"closedloop": fake_closedloop_module(fake)}), \
                mock.patch.dict(os.environ, {"DELIVERY_CLOSEDLOOP_SYNC": "1"}):
            self.init(source=["ISS-1"])
            fake.stop_after = "update-document"
            with self.assertRaises(KeyboardInterrupt):
                self.run_t("advance", self.task, "--to", "units")
            self.assertIsNotNone(self.state()["in_flight"])
            code, out = self.run_t("recover", self.task)
            self.assertEqual(code, 0, out)
            self.assertIn("RECOVERED", out)
            self.assertIsNone(self.state()["in_flight"])
            self.assertEqual(len([w for w in fake.writes if w[0] == "update-document"]), 1)

    def test_published_issues_are_never_created_twice(self):
        pi = load("publish_issues", "publish-issues.py")
        d = os.path.join(self.root, "req")
        out = os.path.join(d, "requirements")
        os.makedirs(out)
        with open(os.path.join(out, "new-1.md"), "w") as fh:
            fh.write("# Sync deletes\n\nbody\n")
        with open(os.path.join(d, "state.json"), "w") as fh:  # the scope screen check reads it (chunk 4)
            json.dump({"task_id": "PRD-9-issues", "stage": "requirements", "source": ["PRD-9"]}, fh)
        with open(os.path.join(out, "readiness.json"), "w") as fh:
            json.dump({"task_id": "PRD-9-issues", "sources": [{"slug": "PRD-9", "version": 1, "file": "x"}],
                       "issues": [{"key": "NEW-1", "title": "Sync deletes", "file": "new-1.md", "action": "create",
                                   "blocked_by": []}]}, fh)
        fake = FakeClosedLoop({"PRD-9": {"status": "APPROVED", "title": "PRD", "type": "PRD"}})
        fake.stop_after = "create-document"
        pi.closedloop = fake_closedloop_module(fake)
        ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        argv = ["--task-dir", d, "--prd", "PRD-9", "--project", "PRO-1", "--apply"]
        with mock.patch.object(pi.subprocess, "run", return_value=ok), redirect_stdout(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                pi.main(argv)
            pub = read_json(os.path.join(out, "published.json"))
            self.assertIn("NEW-1", pub["intents"])
            self.assertNotIn("NEW-1", pub["issues"])
            buf = io.StringIO()
            with redirect_stdout(buf):
                pi.main(argv)
        self.assertIn("exists; adopted", buf.getvalue())
        creates = [w for w in fake.writes if w[0] == "create-document"]
        self.assertEqual(len(creates), 1, "the issue was created twice")
        pub = read_json(os.path.join(out, "published.json"))
        self.assertEqual((pub["issues"]["NEW-1"]["slug"], pub["intents"], pub["complete"]), ("ISS-41", {}, True))
        self.assertIn(("PRODUCES", "PRD-9", "ISS-41"), fake.links)

    def test_published_texts_name_each_issue_by_its_slug_wherever_the_run_stops(self):
        texts = {"NEW-1": "after NEW-2, not NEW-12\n", "NEW-2": "after NEW-1\n", "NEW-3": "alone\n",
                 "ISS-7": "before NEW-1\n"}
        for stop_at in (None, "create-document", "create-document-version"):
            with self.subTest(stop_at=stop_at):
                pi = load("publish_issues", "publish-issues.py")
                d = os.path.join(self.root, f"named-{stop_at}")
                out = os.path.join(d, "requirements")
                os.makedirs(out)
                for k, text in texts.items():
                    with open(os.path.join(out, f"{k}.md"), "w") as fh:
                        fh.write(f"# Title {k}\n\n{text}")
                with open(os.path.join(d, "state.json"), "w") as fh:
                    json.dump({"task_id": "PRD-9-issues", "stage": "requirements", "source": ["PRD-9"]}, fh)
                with open(os.path.join(out, "readiness.json"), "w") as fh:
                    json.dump({"task_id": "PRD-9-issues",
                               "sources": [{"slug": "PRD-9", "version": 1}, {"slug": "ISS-7", "version": 1}],
                               "issues": [{"key": k, "title": f"Title {k}", "file": f"{k}.md", "blocked_by": [],
                                           "action": "update" if k == "ISS-7" else "create"}
                                          for k in ("ISS-7", "NEW-1", "NEW-2", "NEW-3")]}, fh)
                fake = FakeClosedLoop({"PRD-9": {"type": "PRD"}, "ISS-7": {"content": "old", "type": "ISSUE"}})
                fake.stop_after = stop_at
                pi.closedloop = fake_closedloop_module(fake)
                ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
                argv = ["--task-dir", d, "--prd", "PRD-9", "--project", "PRO-1", "--apply"]
                with mock.patch.object(pi.subprocess, "run", return_value=ok), redirect_stdout(io.StringIO()):
                    if stop_at:
                        with self.assertRaises(KeyboardInterrupt):
                            pi.main(argv)
                    pi.main(argv)
                    pi.main(argv)  # a finished set: nothing more is written
                self.assertEqual({k: (v["content"], v["version"]) for k, v in fake.docs.items() if k != "PRD-9"},
                                 {"ISS-41": ("after ISS-42, not NEW-12\n", 2), "ISS-42": ("after ISS-41\n", 1),
                                  "ISS-43": ("alone\n", 1), "ISS-7": ("before ISS-41\n", 2)})
                pub = read_json(os.path.join(out, "published.json"))
                self.assertEqual((pub["issues"]["NEW-1"], pub["complete"]), ({"slug": "ISS-41", "version": 2}, True))

    def test_stopping_after_the_naming_version_is_written_does_not_repeat_it(self):
        pi = load("publish_issues", "publish-issues.py")
        fake = FakeClosedLoop({"ISS-41": {"content": "after NEW-2; edited by a human", "version": 2}})
        pub = {"issues": {"NEW-1": {"slug": "ISS-41", "version": 1, "drafts": ["NEW-2"]}, "NEW-2": {"slug": "ISS-42"}}}
        fake.stop_after = "create-document-version"
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                pi.name_drafts(fake, pub, lambda: None)
            pi.name_drafts(fake, pub, lambda: None)
        self.assertEqual(len(fake.writes), 1)
        self.assertEqual(fake.docs["ISS-41"]["content"], "after ISS-42; edited by a human")
        self.assertEqual(pub["issues"]["NEW-1"], {"slug": "ISS-41", "version": 3})


class ArchResumability(unittest.TestCase):
    def setUp(self):
        import test_arch
        self.ta = test_arch
        self.ar = load("arch_run_hardening", "arch-run.py")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = self.tmp.name
        for name, text in zip(("architecture.md", "evidence.md"), test_arch.investigation()):
            with open(os.path.join(self.d, name), "w") as fh:
                fh.write(text)
        with open(os.path.join(self.d, "verdict.json"), "w") as fh:
            json.dump(test_arch.verdict(), fh)
        with open(os.path.join(self.d, "workstream.json"), "w") as fh:
            json.dump({"prd": "PRD-9", "title": "Issue sync", "sources": [{"slug": "PRD-9", "version": 3, "file": "x"}],
                       "architecture": {"classification": "investigation"}, "history": [], "version": 1,
                       "lease": None, "in_flight": None}, fh)
        os.makedirs(os.path.join(self.d, "critic"))
        text = read(os.path.join(self.d, "architecture.md"), "rb")
        import hashlib
        with open(os.path.join(self.d, "critic", "findings.json"), "w") as fh:
            json.dump({"prd": "PRD-9", "architecture": "a", "architecture_sha256": hashlib.sha256(text).hexdigest(),
                       "summary": "s", "classification_agrees": True, "findings": [],
                       "mechanisms": [{"id": "M-1", "claim": "holds", "evidence": "e"}], "assumptions": []}, fh)

    def ws(self):
        return read_json(os.path.join(self.d, "workstream.json"))

    def test_a_publish_stopped_after_creating_the_document_is_finished_without_a_second_one(self):
        fake = FakeClosedLoop({"PRD-9": {"title": "PRD", "type": "PRD"}})
        fake.stop_after = "create-document"
        with mock.patch.dict(sys.modules, {"closedloop": fake_closedloop_module(fake)}), \
                redirect_stdout(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                self.ar.main(["publish", "--dir", self.d])
            self.assertEqual(self.ws()["in_flight"]["transition"], "publish")
            self.assertIsNone(self.ws()["architecture"].get("doc"))
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.ar.main(["recover", "--dir", self.d])
        self.assertIn("RECOVERED", buf.getvalue())
        ws = self.ws()
        self.assertEqual(ws["architecture"]["doc"], "DOC-41")
        self.assertEqual(ws["architecture"]["published_sha256"], self.ar.sha256(os.path.join(self.d, "architecture.md")))
        self.assertIsNone(ws["in_flight"])
        self.assertEqual(len([w for w in fake.writes if w[0] == "create-document"]), 1)
        self.assertIn(("PRODUCES", "PRD-9", "DOC-41"), fake.links)

    def test_a_publish_stopped_before_anything_reached_the_tracker_is_reversed(self):
        fake = FakeClosedLoop({"PRD-9": {"title": "PRD", "type": "PRD"}})
        ws = self.ws()
        rc.begin(ws, "PRD-9:publish:x", "publish", doc=None, sha256="x")
        with open(os.path.join(self.d, "workstream.json"), "w") as fh:
            json.dump(ws, fh)
        buf = io.StringIO()
        with mock.patch.dict(sys.modules, {"closedloop": fake_closedloop_module(fake)}), redirect_stdout(buf):
            self.ar.main(["publish", "--dir", self.d])
        self.assertIn("nothing reached ClosedLoop", buf.getvalue())
        self.assertEqual(len([w for w in fake.writes if w[0] == "create-document"]), 1)

    def test_a_write_from_a_stale_read_is_refused(self):
        ws = self.ws()
        on_disk = dict(ws, version=5)
        with open(os.path.join(self.d, "workstream.json"), "w") as fh:
            json.dump(on_disk, fh)
        with self.assertRaises(SystemExit) as e:
            self.ar.log(self.d, ws, "x")
        self.assertIn("stale", str(e.exception))

    def test_another_holders_lease_keeps_a_command_out(self):
        ws = self.ws()
        rc.take_lease(ws, "wake-A")
        with open(os.path.join(self.d, "workstream.json"), "w") as fh:
            json.dump(ws, fh)
        with mock.patch.dict(os.environ, {"DELIVERY_LEASE_HOLDER": "wake-B"}), self.assertRaises(SystemExit) as e:
            self.ar.main(["publish", "--dir", self.d])
        self.assertIn("leased by wake-A", str(e.exception))


class TrustedGates(TaskBase):
    """A pull request that edits a gate script cannot pass on its own version of that script."""

    def unit_with_worktree(self):
        self.wt = os.path.join(self.root, "wt")
        os.makedirs(os.path.join(self.wt, "gates"))
        write_gate(os.path.join(self.wt, "gates"), "scope-check", 0, "the unit's own copy: always passes")
        with open(os.path.join(self.wt, "gates.json"), "w") as fh:
            json.dump({"stages": {}, "steps": {"build": ["scope-check"]}, "enabled": {"scope-check": 1}}, fh)
        write_gate(self.gates, "scope-check", 1, "src/x.ts is outside files_in_scope")
        self.set_config(["record-valid", "units-done", "scope-check"], steps={"build": ["scope-check"]})
        self.init()
        self.run_t("add-unit", self.task, "--id", "U1", "--title", "a")
        self.run_t("advance", self.task, "--to", "units")
        self.run_t("set-unit", self.task, "--unit", "U1", "--field", "worktree", "--value", self.wt)
        self.run_t("advance", self.task, "--unit", "U1", "--to", "build")

    def test_the_trusted_gate_judges_the_unit(self):
        self.unit_with_worktree()
        code, out = self.run_t("advance", self.task, "--unit", "U1", "--to", "hygiene")
        self.assertEqual(code, 1, out)
        self.assertIn("outside files_in_scope", out)

    def test_gates_from_the_units_worktree_are_refused(self):
        self.unit_with_worktree()
        for var, value in (("DELIVERY_GATES_DIR", os.path.join(self.wt, "gates")),
                           ("DELIVERY_GATES_CONFIG", os.path.join(self.wt, "gates.json"))):
            with mock.patch.dict(os.environ, {var: value}):
                self.t = importlib.reload(self.t)
                code, out = self.run_t("advance", self.task, "--unit", "U1", "--to", "hygiene")
            self.assertEqual(code, 1, out)
            self.assertIn("gates run only from the plugin", out)
            self.assertNotIn("always passes", out)
            self.assertEqual(self.state()["units"][0]["status"], "build")


class MachineryGate(unittest.TestCase):
    GATE = os.path.join(SCRIPTS, "gates", "machinery-check")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wt = os.path.join(self.tmp.name, "wt")
        os.makedirs(self.wt)
        subprocess.run(["git", "init", "-q", "-b", "main", self.wt], check=True, env=GIT_ENV)
        git(self.wt, "commit", "-q", "--allow-empty", "-m", "base")
        self.base = git(self.wt, "rev-parse", "HEAD")
        self.task = os.path.join(self.tmp.name, "task")
        os.makedirs(self.task)
        self.waivers = []

    def change(self, path):
        full = os.path.join(self.wt, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as fh:
            fh.write("x\n")
        git(self.wt, "add", path)
        git(self.wt, "commit", "-q", "-m", path)

    def gate(self):
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump({"units": [{"id": "U1", "worktree": self.wt, "base": self.base}], "waivers": self.waivers}, fh)
        p = subprocess.run([self.GATE, "--task-dir", self.task, "--unit", "U1"], capture_output=True, text=True)
        return p.returncode, p.stdout

    def test_ordinary_code_passes(self):
        self.change("src/a.ts")
        self.assertEqual(self.gate()[0], 0)

    def test_ci_and_hook_config_need_the_human_even_when_widened(self):
        self.change("src/a.ts")
        self.change(".github/workflows/ci.yml")
        self.change(".husky/pre-push")
        code, out = self.gate()
        self.assertEqual(code, 1, out)
        self.assertIn(".github/workflows/ci.yml is enforcement machinery", out)
        self.assertIn(".husky/pre-push is enforcement machinery", out)
        self.waivers.append({"gate": "machinery:.github/workflows/ci.yml", "unit": "U1", "by": "human",
                             "reason": "asked", "at": "2026-12-18T00:00:00Z"})
        code, out = self.gate()
        self.assertEqual(code, 1, out)
        self.assertNotIn("ci.yml", out)
        self.assertIn(".husky/pre-push", out)

    def test_it_runs_at_build_rework_and_polish(self):
        # Shipped disabled with Revision 5.1; enabled once dry runs on live units passed (December 19, 2026).
        cfg = read_json(os.path.join(PLUGIN, "config", "gates.json"))
        for step in ("build", "rework", "polish"):
            self.assertIn("machinery-check", cfg["steps"][step])


class GuardMachinery(unittest.TestCase):
    HOOK = os.path.join(SCRIPTS, "hooks", "guard-machinery.py")

    def hook(self, tool, env=None, cwd="/tmp", **tool_input):
        p = subprocess.run(["python3", "-I", self.HOOK], input=json.dumps(
            {"tool_name": tool, "tool_input": tool_input, "cwd": cwd}), capture_output=True, text=True,
            env=dict(os.environ, **{"DELIVERY_SYSTEM_CHANGE": "", **(env or {})}))
        return p.returncode, p.stderr

    def test_file_writes_into_the_plugin_are_blocked(self):
        for path in ("scripts/gates/scope-check", "scripts/schemas.py", "agents/reviewer.md", "hooks/hooks.json",
                     "evals/tasks.json", "config/gates.json"):
            code, err = self.hook("Edit", file_path=os.path.join(PLUGIN, path))
            self.assertEqual(code, 2, path)
            self.assertIn("own machinery", err)

    def test_repository_machinery_in_a_delivery_worktree_is_blocked(self):
        wt = os.path.expanduser("~/.cache/delivery/worktrees/iss-1-u1")
        code, err = self.hook("Write", file_path=os.path.join(wt, ".github/workflows/ci.yml"))
        self.assertEqual(code, 2)
        self.assertIn("machinery of the repository", err)
        self.assertEqual(self.hook("Write", file_path=os.path.join(wt, "src/a.ts"))[0], 0)

    def test_a_machinery_path_the_human_approved_for_a_unit_may_be_written_by_it(self):
        # ISS-6 U6: a one-entry rulings change waited on the operator running three commands.
        wt = os.path.expanduser("~/.cache/delivery/worktrees/iss-1-u6")
        rel = ".github/workflows/ci.yml"
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "iss-1"))
            def state(waivers):
                with open(os.path.join(root, "iss-1", "state.json"), "w") as fh:
                    json.dump({"task_id": "iss-1", "units": [{"id": "U6", "worktree": wt}], "waivers": waivers}, fh)
            env = {"DELIVERY_TASKS_ROOT": root}
            state([])
            self.assertEqual(self.hook("Write", env=env, file_path=os.path.join(wt, rel))[0], 2)
            state([{"gate": f"machinery:{rel}", "unit": "U5", "by": "kris", "reason": "r", "at": "2026-12-21T00:00:00Z"}])
            self.assertEqual(self.hook("Write", env=env, file_path=os.path.join(wt, rel))[0], 2, "another unit's approval")
            state([{"gate": f"machinery:{rel}", "unit": "U6", "by": "kris", "reason": "r", "at": "2026-12-21T00:00:00Z"}])
            self.assertEqual(self.hook("Write", env=env, file_path=os.path.join(wt, rel)), (0, ""))
            self.assertEqual(self.hook("Write", env=env, file_path=os.path.join(wt, ".github/workflows/other.yml"))[0], 2)

    def test_shell_writes_into_the_plugin_are_blocked_and_running_it_is_not(self):
        gate = os.path.join(PLUGIN, "scripts", "gates", "scope-check")
        for cmd in (f"printf 'exit 0' > {gate}", f"sed -i '' s/1/0/ {gate}", f"cp /tmp/x {gate}",
                    f"git -C {PLUGIN} checkout -- scripts", "rm scripts/gates/scope-check",
                    f"cat <<'X' > {gate}\nexit 0\nX"):
            code, err = self.hook("Bash", cwd=PLUGIN, command=cmd)
            self.assertEqual(code, 2, cmd)
        # A cd earlier in the command moves where a relative target lands.
        cmd = f"cd {PLUGIN}/scripts && printf x > gates/scope-check"
        self.assertEqual(self.hook("Bash", cwd=tempfile.gettempdir(), command=cmd)[0], 2, cmd)
        for cmd in (f"python3 {SCRIPTS}/transition.py show /tmp/t", f"cat {gate}",
                    f"cp {PLUGIN}/skeletons/verdict.json /tmp/v.json", "python3 scripts/transition.py show /tmp/t > /tmp/o",
                    f"cat <<'X' > /tmp/o.sh\necho hi > scripts/gates/scope-check\nX"):
            self.assertEqual(self.hook("Bash", cwd=PLUGIN, command=cmd), (0, ""), cmd)

    def test_a_write_behind_git_options_or_a_nested_shell_is_seen(self):
        # cr-41347: `git --no-pager` / `-P` / `--work-tree=` stopped the option walk, and `bash -c` / `eval`
        # bodies were never read.
        gate = os.path.join(PLUGIN, "scripts", "gates", "scope-check")
        for cmd in (f"git --no-pager -C {PLUGIN} checkout -- scripts", f"git -P -C {PLUGIN} reset --hard",
                    f"git --work-tree={PLUGIN} checkout -- scripts", f"bash -c 'printf x > {gate}'",
                    f"sh -ec \"cp /tmp/x {gate}\"", f"eval 'rm {gate}'", f"! printf x > {gate}",
                    f"if true; then cp /tmp/x {gate}; fi", f"sudo -u me cp /tmp/x {gate}"):
            self.assertEqual(self.hook("Bash", cwd="/tmp", command=cmd)[0], 2, cmd)
        for cmd in (f"git --no-pager -C {PLUGIN} log -1", f"bash -c 'cat {gate}'", f"eval 'cat {gate}'"):
            self.assertEqual(self.hook("Bash", cwd="/tmp", command=cmd), (0, ""), cmd)

    def test_an_in_place_edits_script_is_not_a_target_and_every_file_is(self):
        # ISS-18: `sed -i '' 's/a/b/' <task file>` run from scripts/ was refused as a write to scripts/s/a/b/.
        ours, gate, cwd = "/tmp/iss-1/ADR-1.md", "scripts/gates/scope-check", PLUGIN
        for cmd in (f"sed -i '' 's/^A: B/A: C/' {ours}", f"sed -i 's/a/b/' {ours}", f"sed -i '' -e s/a/b/ -e s/c/d/ {ours}",
                    f"sed -E -i.bak 's/a/b/' {ours}", f"perl -pi -e 's/a/b/' {ours}", "sed -n 's/a/b/p' " + gate,
                    f"perl -ne 'print' {gate}"):
            self.assertEqual(self.hook("Bash", cwd=cwd, command=cmd), (0, ""), cmd)
        for cmd in (f"sed -i '' 's/a/b/' {gate}", f"sed -i s/a/b/ {gate}", f"sed -i -e s/a/b/ {gate}",
                    f"sed -i '' -e s/a/b/ {ours} {gate}", f"sed -i.bak --expression=s/a/b/ {gate}",
                    f"sed --in-place s/a/b/ {gate}", f"sed -Ei '' s/a/b/ {gate}", f"sed -i '' -f /tmp/x.sed {gate}",
                    f"perl -pi -e 's/a/b/' {gate}", f"perl -i.bak -pe 's/a/b/' {gate}"):
            self.assertEqual(self.hook("Bash", cwd=cwd, command=cmd)[0], 2, cmd)

    def test_a_target_through_a_shell_variable_is_where_the_variable_points(self):
        # ISS-10: `T=<task dir> && cat >> $T/answers.md` was read as a file under the plugin root.
        task = os.path.join(tempfile.gettempdir(), "iss-1")
        for cmd in (f"cd {PLUGIN} && T={task} && cat >> $T/answers.md <<EOF\nx\nEOF",
                    f"T={task}; printf x > ${{T}}/a.md"):
            self.assertEqual(self.hook("Bash", cwd=PLUGIN, command=cmd), (0, ""), cmd)
        self.assertEqual(self.hook("Bash", cwd="/tmp", command=f"G={PLUGIN}/scripts; printf x > $G/schemas.py")[0], 2)
        # A variable the command does not set, and the environment does not hold, cannot be placed: refused.
        self.assertEqual(self.hook("Bash", cwd="/tmp", command=f"printf x > $NOPE_UNSET/{PLUGIN}/x")[0], 2)

    def test_the_humans_own_session_may_change_the_system(self):
        code, _ = self.hook("Edit", env={"DELIVERY_SYSTEM_CHANGE": "1"},
                            file_path=os.path.join(PLUGIN, "scripts", "schemas.py"))
        self.assertEqual(code, 0)

    def test_registered_on_file_and_shell_tools(self):
        hooks = read_json(os.path.join(PLUGIN, "hooks", "hooks.json"))["hooks"]["PreToolUse"]
        entry = next(h for h in hooks if any("guard-machinery" in x["command"] for x in h["hooks"]))
        for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit", "Bash"):
            self.assertIn(tool, entry["matcher"].split("|"))
        self.assertEqual(next(x for x in entry["hooks"] if "guard-machinery" in x["command"])["onFailure"], "block")


class Sweep(unittest.TestCase):
    def setUp(self):
        self.sw = load("state_sweep", "state-sweep.py")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.at = datetime.datetime(2026, 12, 18, 12, 0, tzinfo=datetime.timezone.utc)

    def task(self, name, **kw):
        d = os.path.join(self.root, name)
        os.makedirs(d)
        st = {"task_id": name.upper(), "source": [], "track": "change", "stage": "units", "status": "active",
              "units": [], "history": [{"at": "2026-12-18T11:00:00Z"}], "version": 3, "lease": None,
              "in_flight": None}
        st.update(kw)
        with open(os.path.join(d, "state.json"), "w") as fh:
            json.dump(st, fh)

    def kinds(self, found):
        return sorted((k, os.path.basename(r)) for k, r, _ in found)

    def test_a_quiet_root_reports_nothing(self):
        self.task("t1")
        self.task("t2", stage="closed", history=[{"at": "2026-12-01T00:00:00Z"}])
        st = read_json(os.path.join(self.root, "t2", "state.json"))
        del st["version"]
        write_json(os.path.join(self.root, "t2", "state.json"), st)
        self.assertEqual(self.sw.sweep(self.root, at=self.at), [])

    def test_expired_leases_intents_left_behind_stuck_and_unmigrated_records(self):
        self.task("t1", lease={"holder": "wake-A", "taken_at": "2026-12-18T09:00:00Z",
                               "expires_at": "2026-12-18T09:30:00Z"})
        self.task("t2", in_flight={"event": "E", "transition": "advance", "started_at": "2026-12-18T11:00:00Z",
                                   "detail": {}})
        self.task("t3", history=[{"at": "2026-12-16T00:00:00Z"}],
                  units=[{"id": "U1", "status": "review"}])
        self.task("t4")
        st = read_json(os.path.join(self.root, "t4", "state.json"))
        del st["version"]
        write_json(os.path.join(self.root, "t4", "state.json"), st)
        found = self.sw.sweep(self.root, at=self.at)
        self.assertEqual(self.kinds(found), [("in_flight", "t2"), ("lease_expired", "t1"), ("not_migrated", "t4"),
                                             ("stuck", "t3")])
        self.assertIn("open units U1:review", next(w for k, _, w in found if k == "stuck"))

    def test_github_events_the_records_missed(self):
        self.task("t1", units=[{"id": "U1", "status": "merge", "pr": "https://github.com/a/b/pull/1", "head": "a" * 40},
                               {"id": "U2", "status": "merged", "pr": "https://github.com/a/b/pull/2"},
                               {"id": "U3", "status": "merge", "pr": "https://github.com/a/b/pull/3", "head": "c" * 40},
                               {"id": "U4", "status": "merge", "pr": "https://github.com/a/b/pull/4", "head": "d" * 40}])
        prs = {"1": {"state": "MERGED", "mergedAt": "x", "headRefOid": "a" * 40},
               "2": {"state": "OPEN", "headRefOid": "b" * 40},
               "3": {"state": "OPEN", "headRefOid": "e" * 40},
               "4": {"state": "OPEN", "headRefOid": "d" * 40}}
        found = self.sw.sweep(self.root, gh_json=lambda argv: prs[argv[2].rsplit("/", 1)[1]], at=self.at)
        whats = [w for _, _, w in found]
        self.assertEqual(len(found), 3, whats)
        self.assertTrue(any(w.startswith("U1:") and "merged" in w for w in whats))
        self.assertTrue(any(w.startswith("U2:") and "still open" in w for w in whats))
        self.assertTrue(any(w.startswith("U3:") and "past the recorded head" in w for w in whats))

    def test_a_github_failure_is_unchecked_never_clean(self):
        self.task("t1", units=[{"id": "U1", "status": "merge", "pr": "https://github.com/a/b/pull/1"}])

        def boom(argv):
            raise RuntimeError("rate limited")
        self.assertEqual(self.kinds(self.sw.sweep(self.root, gh_json=boom, at=self.at)), [("unchecked", "t1")])

    def test_tracker_status_behind_the_task(self):
        self.task("t1", source=["ISS-1", "ISS-2"])
        fake = FakeClosedLoop({"ISS-1": {"status": "TODO"}, "ISS-2": {"status": "DONE"}})
        found = self.sw.sweep(self.root, cl=fake, at=self.at)
        whats = sorted(w for _, _, w in found)
        self.assertEqual(len(found), 2, whats)
        self.assertIn("ISS-1 is TODO in ClosedLoop; the task is where IN_PROGRESS belongs", whats[0])
        self.assertIn("ISS-2 is DONE in ClosedLoop, and the task is still active", whats[1])

    def test_it_writes_nothing(self):
        self.task("t1", lease={"holder": "w", "taken_at": "2026-12-18T09:00:00Z", "expires_at": "2026-12-18T09:30:00Z"})
        before = read(os.path.join(self.root, "t1", "state.json"))
        self.sw.sweep(self.root, at=self.at)
        self.assertEqual(os.listdir(os.path.join(self.root, "t1")), ["state.json"])
        self.assertEqual(read(os.path.join(self.root, "t1", "state.json")), before)


if __name__ == "__main__":
    unittest.main()


class WatchLoopLease(TaskBase):
    """ISS-6: the watch loop's merge_commit write named no holder, so a wake's lease refused it silently."""

    def loop(self):
        plugin = os.path.join(self.root, "plugin")
        shutil.copytree(SCRIPTS, os.path.join(plugin, "scripts"), ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(os.path.join(PLUGIN, "config"), os.path.join(plugin, "config"))
        with open(os.path.join(plugin, "scripts", "watch.py"), "w") as fh:
            fh.write('import json\nprint(json.dumps({"verdict": "closed", "state": "MERGED", "merge_commit": "' + "a" * 40 + '"}))\n')
        os.makedirs(os.path.join(self.task, "units", "U1"), exist_ok=True)
        write_json(os.path.join(self.task, "units", "U1", "watch.json"), {})
        out = subprocess.run(["bash", os.path.join(plugin, "scripts", "watch-loop.sh"), self.task, "U1"],
                             capture_output=True, text=True, env=dict(os.environ))
        return out.stdout + out.stderr

    def test_the_merge_commit_is_recorded_as_the_watch_when_no_wake_holds_the_lease(self):
        self.init()
        self.run_t("add-unit", self.task, "--id", "U1", "--title", "a")
        out = self.loop()
        self.assertEqual(self.state()["units"][0]["merge_commit"], "a" * 40, out)

    def test_a_leased_task_refuses_the_watch_and_the_loop_says_who_records_it(self):
        self.init()
        self.run_t("add-unit", self.task, "--id", "U1", "--title", "a")
        code, out = self.run_t("lease", self.task, "--holder", "wake-1")
        self.assertEqual(code, 0, out)
        out = self.loop()
        self.assertIsNone(self.state()["units"][0]["merge_commit"])
        self.assertIn("not recorded (the task is leased): record it from units/U1/watch-last.json", out)
        self.assertIn("FINAL", out)
