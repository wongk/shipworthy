"""Tests for the PR shepherd: scripts/shepherd.py (CI evidence, the output check) and its unit-run.py role.
Run: python3 -m unittest discover -s tests"""
import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SHEPHERD = os.path.join(ROOT, "scripts", "shepherd.py")
sys.path.insert(0, HERE)
from test_transition import FAKE_LAUNCHER, FAKE_PNPM, executable, load_unit_run, review_doc  # noqa: E402

GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
PR = "https://github.com/acme/app/pull/7"


def git(cwd, *argv):
    return subprocess.run(["git", "-C", cwd, *argv], check=True, capture_output=True, text=True,
                          env=GIT_ENV).stdout.strip()


class Repo(unittest.TestCase):
    """origin with main (commit M); a unit worktree on feature (commit H over M); a clean base checkout of main."""

    @classmethod
    def setUpClass(cls):
        cls.template = tempfile.mkdtemp()
        origin = os.path.join(cls.template, "origin.git")
        wt, base = os.path.join(cls.template, "wt"), os.path.join(cls.template, "base")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", origin], check=True, env=GIT_ENV)
        subprocess.run(["git", "clone", "-q", origin, wt], check=True, env=GIT_ENV, capture_output=True)
        git(wt, "checkout", "-q", "-b", "main")
        with open(os.path.join(wt, "a.test.ts"), "w") as fh:
            fh.write("test\n")
        git(wt, "add", "a.test.ts")
        git(wt, "commit", "-q", "-m", "M")
        cls.main = git(wt, "rev-parse", "HEAD")
        git(wt, "push", "-q", "origin", "main")
        git(wt, "checkout", "-q", "-b", "feature")
        git(wt, "commit", "-q", "--allow-empty", "-m", "H")
        cls.head = git(wt, "rev-parse", "HEAD")
        subprocess.run(["git", "clone", "-q", origin, base], check=True, env=GIT_ENV, capture_output=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.template, ignore_errors=True)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        shutil.copytree(self.template, self.tmp.name, dirs_exist_ok=True, symlinks=True)
        self.wt, self.base = os.path.join(self.tmp.name, "wt"), os.path.join(self.tmp.name, "base")
        for clone in (self.wt, self.base):
            git(clone, "remote", "set-url", "origin", os.path.join(self.tmp.name, "origin.git"))
        self.task = os.path.join(self.tmp.name, "task")
        self.dir = os.path.join(self.task, "units", "U1")
        os.makedirs(self.dir)
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump({"task_id": "T1", "units": [{"id": "U1", "title": "one", "status": "merge", "depends_on": [],
                                                    "branch": "feature", "worktree": self.wt, "pr": PR,
                                                    "base": self.main}]}, fh)

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name, doc):
        with open(os.path.join(self.dir, name), "w") as fh:
            json.dump(doc, fh)

    def get(self, name):
        with open(os.path.join(self.dir, name)) as fh:
            return json.load(fh)

    def shepherd(self, *argv):
        p = subprocess.run([sys.executable, SHEPHERD, argv[0], "--task-dir", self.task, "--unit", "U1", *argv[1:]],
                           capture_output=True, text=True, env=GIT_ENV)
        return p.returncode, p.stdout + p.stderr

    def evidence(self, at, command, file="a.test.ts", event="41", base_dir=None):
        argv = ["evidence", "--event", event, "--file", file, "--at", at]
        if base_dir:
            argv += ["--base-dir", base_dir]
        return self.shepherd(*argv, "--", command)


class Evidence(Repo):
    def test_head_and_base_runs_are_recorded(self):
        self.assertEqual(self.evidence("head", "false # a.test.ts")[0], 0)
        self.assertEqual(self.evidence("base", "true # a.test.ts", base_dir=self.base)[0], 0)
        head, base = self.get("ci-evidence.json")
        self.assertEqual((head["at"], head["commit"], head["result"]), ("head", self.head, "fail"))
        self.assertEqual((base["at"], base["commit"], base["result"], base["ref"]), ("base", self.main, "pass",
                                                                                    "origin/main"))

    def test_base_runs_in_the_recorded_base_checkout_never_the_main_checkout(self):
        code, out = self.evidence("base", "true # a.test.ts")
        self.assertEqual(code, 1)
        self.assertIn("has no base checkout", out)
        self.put("base.json", {"worktree": self.base, "ref": "origin/main", "commit": self.main})
        code, out = self.evidence("base", "true # a.test.ts")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.get("ci-evidence.json")[-1]["cwd"], self.base)

    def test_a_command_given_as_argv_keeps_each_tokens_quoting(self):
        # `-- pytest -k "foo and bar" x.py` must run with "foo and bar" as one argument, not three.
        code, out = self.shepherd("evidence", "--event", "41", "--file", "a.test.ts", "--at", "head", "--",
                                  "test", "a b", "=", "a b", "-a", "-f", "a.test.ts")
        self.assertEqual(code, 0, out)
        (rec,) = self.get("ci-evidence.json")
        self.assertEqual((rec["command"], rec["result"]), ("test 'a b' = 'a b' -a -f a.test.ts", "pass"))
        self.assertEqual(self.evidence("head", "test -f a.test.ts && true")[0], 0)  # one string runs as written
        self.assertEqual(self.get("ci-evidence.json")[-1]["command"], "test -f a.test.ts && true")

    def test_a_run_that_does_not_name_the_file_is_refused(self):
        code, out = self.evidence("head", "pnpm test")
        self.assertEqual(code, 1)
        self.assertIn("does not name the failing file", out)

    def test_base_must_be_a_clean_checkout_of_the_base(self):
        git(self.base, "commit", "-q", "--allow-empty", "-m", "local")
        code, out = self.evidence("base", "true # a.test.ts", base_dir=self.base)
        self.assertEqual(code, 1)
        self.assertIn("not origin/main", out)
        git(self.base, "reset", "-q", "--hard", "origin/main")
        with open(os.path.join(self.base, "a.test.ts"), "a") as fh:
            fh.write("edit\n")
        code, out = self.evidence("base", "true # a.test.ts", base_dir=self.base)
        self.assertEqual(code, 1)
        self.assertIn("uncommitted changes", out)


class Check(Repo):
    def setUp(self):
        super().setUp()
        self.events = os.path.join(self.dir, "events.jsonl")
        with open(self.events, "w") as fh:
            for e in ({"unit": "U1", "kind": "thread", "id": "PRRT_1:11"}, {"unit": "U1", "kind": "ci_failure", "id": "41"},
                      {"unit": "U1", "kind": "conflict", "id": self.head}):
                fh.write(json.dumps(e) + "\n")
        self.put("pr-threads.json", {
            "pr": PR, "head": self.head, "fetched_at": "2026-12-10T00:00:00Z",
            "threads": [{"id": "PRRT_1", "path": "src/a.ts", "line": 3, "isResolved": False,
                         "comments": [{"author": "alice", "body": "null breaks this", "databaseId": 11}]}],
            "reviews": [],
            "findings": [{"id": "pr-thread-11", "kind": "thread", "source": "pr", "severity": "medium",
                          "file": "src/a.ts", "line": 3, "text": "null input throws", "thread": "PRRT_1", "comment": 11,
                          "event": "PRRT_1:11", "at": self.head},
                         {"id": "ci-41", "kind": "ci_failure", "source": "ci", "severity": "high", "file": "a.test.ts",
                          "line": None, "text": "a.test.ts fails", "thread": None, "comment": None, "event": "41",
                          "at": self.head}]})
        self.doc = {"task_id": "T1", "unit_id": "U1", "pr": PR, "mode": "route",
                    "events_file": "units/U1/events.jsonl",
                    "events": [{"kind": "thread", "id": "PRRT_1:11", "route": "finding", "ref": "pr-thread-11", "note": ""},
                               {"kind": "ci_failure", "id": "41", "route": "ci", "ref": "ci-41", "note": ""},
                               {"kind": "conflict", "id": self.head, "route": "orchestrator", "ref": None, "note": ""}],
                    "ci": [self.ci("regression", finding="ci-41")],
                    "escalations": [{"event": self.head, "kind": "conflict", "text": "main moved; a.ts conflicts"}],
                    "replies": []}
        self.put("shepherd.json", self.doc)

    def ci(self, verdict, finding=None, evidence="head fails, base passes"):
        return {"event": "41", "check": "CI / test", "run_id": "900", "head": self.head, "file": "a.test.ts",
                "command": "pnpm vitest run a.test.ts", "verdict": verdict, "evidence": evidence, "finding": finding}

    def runs(self, head=None, base=None):
        runs = []
        if head:
            runs.append({"event": "41", "file": "a.test.ts", "at": "head", "commit": self.head, "result": head})
        if base:
            runs.append({"event": "41", "file": "a.test.ts", "at": "base", "commit": self.main, "result": base})
        self.put("ci-evidence.json", runs)

    def check(self, **over):
        self.put("shepherd.json", dict(self.doc, **over))
        return self.shepherd("check")

    def assertCheck(self, code, contains=None, **over):
        got, out = self.check(**over)
        self.assertEqual(got, code, out)
        if contains:
            self.assertIn(contains, out)

    def test_clean_route(self):
        self.runs(head="fail", base="pass")
        self.assertCheck(0, "3 event(s) routed, 1 CI verdict(s)")

    def test_flaky_or_pre_existing_without_rerunning_and_checking_base(self):
        self.runs()
        self.assertCheck(1, "no recorded rerun of a.test.ts alone", ci=[self.ci("flake")])
        self.assertCheck(1, "no recorded run of a.test.ts on base", ci=[self.ci("pre_existing")])
        self.runs(head="pass")
        self.assertCheck(1, "no recorded run of a.test.ts on base", ci=[self.ci("flake")])
        self.runs(base="fail")
        self.assertCheck(1, "no recorded rerun", ci=[self.ci("pre_existing")])

    def test_verdicts_must_agree_with_the_runs(self):
        self.runs(head="fail", base="pass")
        self.assertCheck(1, "a flake passes when rerun", ci=[self.ci("flake")])
        self.assertCheck(1, "pre-existing means it fails on base", ci=[self.ci("pre_existing")])
        self.runs(head="pass", base="fail")
        self.assertCheck(0, ci=[self.ci("flake")])
        self.assertCheck(0, ci=[self.ci("pre_existing")])
        self.assertCheck(1, "a regression fails on HEAD and passes on base", ci=[self.ci("regression", "ci-41")])
        self.assertCheck(1, "infra needs the cause", ci=[self.ci("infra", evidence=" ")])

    def test_a_regression_is_a_finding(self):
        self.runs(head="fail", base="pass")
        self.assertCheck(1, "a regression is a finding for triage", ci=[self.ci("regression")])

    def test_a_rerun_at_another_commit_is_not_a_rerun(self):
        self.put("ci-evidence.json", [
            {"event": "41", "file": "a.test.ts", "at": "head", "commit": self.main, "result": "pass"},
            {"event": "41", "file": "a.test.ts", "at": "base", "commit": self.main, "result": "pass"}])
        self.assertCheck(1, "no recorded rerun of a.test.ts alone at the failing commit", ci=[self.ci("flake")])

    def test_every_event_is_routed(self):
        self.runs(head="fail", base="pass")
        self.assertCheck(1, f"event conflict {self.head} is not routed", events=self.doc["events"][:2])
        bad = [dict(self.doc["events"][0], ref="pr-thread-99")] + self.doc["events"][1:]
        self.assertCheck(1, "which pr-threads.json does not hold", events=bad)
        dropped = self.doc["events"][:1] + [dict(self.doc["events"][1], route="noise", note="flaky")] + \
            self.doc["events"][2:]
        self.assertCheck(1, "a CI failure is classified, never dropped", events=dropped, ci=[])
        self.assertCheck(1, "with no escalation", escalations=[])

    def test_a_pr_metadata_failure_goes_to_the_release_engineer(self):
        # ISS-11 PR #20: a PR Metadata Gates failure is not a code finding; the orchestrator fixed it outside the loop.
        self.runs(head="fail", base="pass")
        with open(self.events, "a") as fh:
            fh.write(json.dumps({"unit": "U1", "kind": "ci_failure", "id": "42", "metadata": True,
                                 "name": "PR Metadata Gates / pr-metadata-gates"}) + "\n")
        meta = {"kind": "ci_failure", "id": "42", "route": "metadata", "ref": None,
                "note": "title over 63 characters; the release engineer regenerates title and body"}
        self.assertCheck(0, events=self.doc["events"] + [meta])
        self.assertCheck(1, "route it to the release engineer (route: metadata)",
                         events=self.doc["events"] + [dict(meta, route="ci")])
        self.assertCheck(1, "is not a PR metadata check",
                         events=[dict(self.doc["events"][0])] + [dict(self.doc["events"][1], route="metadata")]
                         + self.doc["events"][2:] + [meta])

    def test_a_metadata_check_is_known_by_name_too(self):
        self.runs(head="fail", base="pass")
        with open(self.events, "a") as fh:
            fh.write(json.dumps({"unit": "U1", "kind": "ci_failure", "id": "42",
                                 "name": "PR Metadata Gates / pr-metadata-gates"}) + "\n")
        self.assertCheck(1, "route it to the release engineer", events=self.doc["events"] + [
            {"kind": "ci_failure", "id": "42", "route": "noise", "note": "just metadata", "ref": None}])

    def reply(self, **over):
        r = {"finding": "pr-thread-11", "thread": "PRRT_1", "in_reply_to": 11, "reply_id": 51,
             "verified_in_reply_to": 11, "disposition": "fix", "cites": self.head[:9],
             "body": f"Fixed in {self.head[:9]}.", "resolved": True}
        r.update(over)
        return r

    def triage(self, disposition="fix", reason="real bug", evidence="a.ts:3"):
        self.put("triage.json", {"task_id": "T1", "unit_id": "U1", "round": 2, "review_commit": self.main,
                                 "items": [{"finding": "pr-thread-11", "disposition": disposition, "reason": reason,
                                            "evidence": evidence}]})

    def test_a_description_fix_cites_its_field(self):
        self.runs(head="fail", base="pass")
        r = self.reply(cites="pr_summary.why", body="The PR description now says: it was broken.")
        self.triage()
        self.assertCheck(1, "cites the fix commit's SHA", replies=[r])
        self.triage(evidence="pr_summary.why: say what broke")
        self.assertCheck(0, replies=[r])
        self.assertCheck(0, replies=[self.reply()])
        self.assertCheck(1, "`cites` is pr_summary.why", replies=[dict(r, cites="pr_summary.highlights")])

    def test_replies(self):
        self.runs(head="fail", base="pass")
        self.assertCheck(1, "triage has no disposition", replies=[self.reply()])
        self.triage()
        self.assertCheck(0, replies=[self.reply()])
        self.assertCheck(1, "is not the thread's first comment", replies=[self.reply(in_reply_to=12)])
        self.assertCheck(1, "the reply is not on the thread", replies=[self.reply(verified_in_reply_to=None)])
        self.assertCheck(1, "cites the fix commit's SHA", replies=[self.reply(body="Fixed.")])
        self.assertCheck(1, "triage said fix", replies=[self.reply(disposition="decline")])
        self.triage("decline", "null is excluded by the zod schema at the route")
        self.assertCheck(1, "quotes triage's reason", replies=[self.reply(disposition="decline", cites="triage",
                                                                          body="Won't fix.")])
        self.assertCheck(0, replies=[self.reply(disposition="decline", cites="triage",
                                                body="Declined: null is excluded by the zod schema at the route.")])

    def test_a_posted_reply_stands_on_the_ruling_it_was_written_from(self):
        # ISS-17 U2: triage ran again, reworded a decline and called a fixed finding declined.
        self.runs(head="fail", base="pass")
        def archive(name):
            os.replace(os.path.join(self.dir, "triage.json"), os.path.join(self.dir, name))
        declined = self.reply(disposition="decline", cites="triage", body="Declined: the first wording.")
        self.triage("decline", "the first wording")
        archive("triage-r2.json")
        self.triage("decline", "already fixed")
        self.assertCheck(0, replies=[declined])
        self.assertCheck(1, "says fix, triage said decline", replies=[self.reply()])
        archive("triage-r3.json")
        self.triage()
        self.assertCheck(1, "says decline, triage said fix", replies=[declined])
        self.assertCheck(0, replies=[declined, self.reply()])
        archive("triage-r4.json")
        self.triage("decline", "no further change")
        self.assertCheck(0, replies=[self.reply()])

    def test_a_reply_quotes_a_late_decline_without_the_loops_mark(self):
        # PR #19: the public reply began "late: You are right about the code".
        self.runs(head="fail", base="pass")
        self.triage("decline", "late: raised and declined in round 2")
        self.assertCheck(0, replies=[self.reply(disposition="decline", cites="triage",
                                                body="raised and declined in round 2")])

    def test_a_reply_to_a_review_is_a_pr_comment_known_by_its_id(self):
        # ISS-12 attempt 3 PR #7: a review has no thread, so the reply was a PR comment recorded with reply_id
        # null (this check refused the id without an in_reply_to_id to verify), and the next wait woke on it.
        self.runs(head="fail", base="pass")
        threads = self.get("pr-threads.json")
        threads["reviews"] = [{"author": "bob", "state": "COMMENTED", "body": "Not approving until the race is closed",
                               "databaseId": 61}]
        threads["findings"].append({"id": "pr-review-61", "kind": "review", "source": "pr", "severity": "high",
                                    "file": None, "line": None, "text": "the delete races activation",
                                    "thread": None, "comment": None, "event": "61", "at": self.head})
        self.put("pr-threads.json", threads)
        reason = "settled in thread 11, fixed there"
        self.put("triage.json", {"task_id": "T1", "unit_id": "U1", "round": 2, "review_commit": self.main,
                                 "items": [{"finding": "pr-review-61", "disposition": "duplicate", "reason": reason,
                                            "evidence": "thread 11"},
                                           {"finding": "pr-thread-11", "disposition": "fix", "reason": "real bug",
                                            "evidence": "a.ts:3"}]})
        r = {"finding": "pr-review-61", "thread": None, "in_reply_to": 61, "reply_id": 71, "verified_in_reply_to": None,
             "disposition": "duplicate", "cites": "triage", "body": f"In reply to review 61: {reason}.",
             "resolved": False}
        self.assertCheck(0, replies=[r])
        self.assertCheck(1, "no reply_id", replies=[dict(r, reply_id=None)])
        self.assertCheck(1, "no reply_id", replies=[self.reply(reply_id=None, verified_in_reply_to=None)])
        self.assertCheck(1, "names it in the body", replies=[dict(r, body=f"Duplicate: {reason}.")])
        self.assertCheck(1, "is not the review it answers", replies=[dict(r, in_reply_to=62)])
        self.assertCheck(1, "verified_in_reply_to is null", replies=[dict(r, verified_in_reply_to=61)])


class ShepherdRole(unittest.TestCase):
    """unit-run.py role --role pr-shepherd, against a fake launcher."""

    def setUp(self):
        self.ur = load_unit_run()
        self.tmp = tempfile.TemporaryDirectory()
        self.task = os.path.join(self.tmp.name, "task")
        self.dir = os.path.join(self.task, "units", "U1")
        os.makedirs(self.dir)
        self.wt = os.path.join(self.tmp.name, "wt")
        os.makedirs(os.path.join(self.wt, "packages", "database"))
        subprocess.run(["git", "init", "-q", self.wt], check=True, env=GIT_ENV)
        git(self.wt, "commit", "-q", "--allow-empty", "-m", "one")
        git(self.wt, "checkout", "-q", "-b", "feature")
        bin_dir = os.path.join(self.tmp.name, "bin")
        self.log = os.path.join(self.tmp.name, "log", "calls.jsonl")
        os.makedirs(os.path.dirname(self.log))
        executable(os.path.join(bin_dir, "pnpm"), FAKE_PNPM)
        self.saved_env = dict(os.environ)
        os.environ.update(PATH=bin_dir + os.pathsep + os.environ["PATH"], FAKE_LOG=self.log, GH_TOKEN="tok",
                          **{k: v for k, v in GIT_ENV.items() if k.startswith("GIT_")})
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump({"task_id": "T1", "units": [{"id": "U1", "status": "merge", "worktree": self.wt,
                                                    "base": "c" * 40, "pr": PR, "branch": "feature",
                                                    "depends_on": []}]}, fh)
        for name, doc in (("review.json", review_doc("U1")), ("index.json", {"cbm_project": "p", "indexed_head": "x"}),
                          ("database.json", {"name": "delivery_t1_u1", "env_files": []})):
            with open(os.path.join(self.dir, name), "w") as fh:
                json.dump(doc, fh)
        self.events = os.path.join(self.tmp.name, "poll.jsonl")
        with open(self.events, "w") as fh:
            fh.write(json.dumps({"unit": "U1", "kind": "thread", "id": "T1:11"}) + "\n")
            fh.write(json.dumps({"unit": "U2", "kind": "thread", "id": "T9:99"}) + "\n")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved_env)
        self.tmp.cleanup()

    def launcher(self, extra=""):
        self.ur.LAUNCHER = executable(os.path.join(self.tmp.name, "bin", "launcher"), FAKE_LAUNCHER + extra)

    def run_role(self, role="pr-shepherd", mode=None, events=True):
        a = argparse.Namespace(task_dir=self.task, unit="U1", role=role, mode=mode, round=None, model=None,
                               events=self.events if events else None)
        out = io.StringIO()
        with redirect_stdout(out):
            self.ur.cmd_role(a)
        return out.getvalue()

    def test_no_role_starts_off_the_units_branch(self):
        # ISS-17 U2: two roles were started on a worktree a gate had left detached at the base.
        self.launcher()
        git(self.wt, "checkout", "-q", "--detach")
        with self.assertRaises(SystemExit) as e:
            self.run_role()
        self.assertIn("not on the unit's branch feature", str(e.exception))
        self.assertFalse(os.path.exists(self.log), "nothing was launched")

    def launch(self):
        with open(self.log) as fh:
            (call,) = [c for c in map(json.loads, fh) if c["tool"] == "launcher"]
        argv = call["argv"]
        allow = argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")]
        deny = argv[argv.index("--disallowedTools") + 1:argv.index("--add-dir")]
        return argv, allow, deny, json.loads(argv[-1].split("\n", 1)[1])

    def test_route_gets_its_own_events_on_sonnet(self):
        self.launcher()
        self.run_role()
        argv, _, _, msg = self.launch()
        self.assertEqual(argv[argv.index("--model") + 1], self.ur.params()["models"]["sonnet"])
        self.assertEqual((msg["mode"], msg["pr"], msg["branch"]), ("route", PR, "feature"))
        with open(os.path.join(self.task, msg["events"])) as fh:
            self.assertEqual([json.loads(line)["id"] for line in fh], ["T1:11"])

    def test_the_base_checkout_is_brought_to_the_tip_before_the_shepherd_runs(self):
        # ISS-6 U6: a base run's fetch failed, the checkout stayed at the old base, and the shepherd escalated.
        self.launcher()
        moved = []
        self.ur.cmd_base = lambda a: moved.append(a.unit)
        self.run_role()
        self.assertEqual(moved, [], "no base checkout recorded: nothing to move")
        with open(os.path.join(self.dir, "base.json"), "w") as fh:
            json.dump({"worktree": self.wt, "ref": "origin/main", "commit": "c" * 40}, fh)
        open(self.log, "w").close()
        self.run_role()
        self.assertEqual(moved, ["U1"])

    def test_permissions_route_without_fixing(self):
        self.launcher()
        self.run_role()
        _, allow, deny, _ = self.launch()
        for rule in ("Bash(gh api graphql*)", "Bash(gh api repos/*/pulls/*/comments*)", "Bash(gh pr checks*)",
                     "Bash(gh run view*)", "Bash(gh pr view*)"):
            self.assertIn(rule, allow)
        for rule in ("Write", "Edit", "Bash(git add *)", "Bash(git commit *)", "Bash(git push *)", "Bash(cp *)"):
            self.assertNotIn(rule, allow)
        own = "/" + os.path.join(os.path.abspath(self.task), "units", "U1") + "/**"
        self.assertIn(f"Write({own})", allow)
        for rule in ("Bash(git push*)", "Bash(git add*)", "Bash(git commit*)", "Bash(gh pr merge*)",
                     f"Edit(/{os.path.abspath(self.wt)}/**)", f"Write(/{os.path.abspath(self.wt)}/**)",
                     "Bash(git reset*)", "Bash(curl *)", "WebFetch", "Bash(python3 */scripts/watch.py*)"):
            self.assertIn(rule, deny)
        self.assertNotIn("Bash(gh *)", deny)
        self.assertFalse([r for r in allow if r.startswith("Bash(gh") and r not in self.ur.GH_ALLOW["pr-shepherd"]])

    def test_a_shepherd_that_changes_the_worktree_is_rejected(self):
        self.launcher(f"open({os.path.join(self.wt, 'fix.ts')!r}, 'w').write('patched')\n")
        with self.assertRaises(SystemExit) as e:
            self.run_role()
        self.assertIn("the shepherd never fixes code", str(e.exception))
        os.remove(os.path.join(self.wt, "fix.ts"))
        os.remove(self.log)
        self.launcher("import subprocess\nsubprocess.run(['git', '-C', " + repr(self.wt) +
                      ", 'commit', '-q', '--allow-empty', '-m', 'fix'], check=True)\n")
        with self.assertRaises(SystemExit) as e:
            self.run_role()
        self.assertIn("changed the worktree (HEAD", str(e.exception))

    def test_route_needs_events_and_a_unit_at_merge(self):
        self.launcher()
        with self.assertRaises(SystemExit) as e:
            self.run_role(events=False)
        self.assertIn("needs --events", str(e.exception))
        for role, status in (("pr-shepherd", "polish"), ("release-engineer", "review")):
            with self.subTest(role=role), self.assertRaises(SystemExit):
                self.ur.role_mode(role, status, None)
        self.assertEqual(self.ur.role_mode("pr-shepherd", "merge", "close"), "close")

    def test_close_mode_has_no_events(self):
        self.launcher()
        self.run_role(mode="close", events=False)
        _, _, _, msg = self.launch()
        self.assertEqual(msg["mode"], "close")
        self.assertNotIn("events", msg)

    def test_gh_roles_keep_the_gh_token_and_others_do_not(self):
        self.launcher("import os\nopen(os.environ['FAKE_LOG'] + '.env', 'w').write(os.environ.get('GH_TOKEN', ''))\n")
        self.run_role()
        with open(self.log + ".env") as fh:
            self.assertEqual(fh.read(), "tok")

    def test_pr_findings_are_triaged_as_the_next_round(self):
        self.launcher()
        triage = {"task_id": "T1", "unit_id": "U1", "round": 1, "review_commit": "a" * 40, "items": []}
        with open(os.path.join(self.dir, "triage.json"), "w") as fh:
            json.dump(triage, fh)
        with open(os.path.join(self.dir, "pr-threads.json"), "w") as fh:
            json.dump({"findings": [{"id": "pr-thread-11"}]}, fh)
        out = self.run_role(role="triage", events=False)
        self.assertNotIn("no session", out, "an approving review with no findings must not skip the PR findings")
        _, _, _, msg = self.launch()
        self.assertEqual((msg["pr_findings"], msg["round"]), ("units/U1/pr-threads.json", 2))
        with open(os.path.join(self.dir, "triage-r1.json")) as fh:
            self.assertEqual(json.load(fh), triage)
        # Triage writes round 2; the delta review that follows rests on the archive without a collision.
        with open(os.path.join(self.dir, "triage.json"), "w") as fh:
            json.dump(dict(triage, round=2, items=[{"finding": "pr-thread-11", "disposition": "fix", "reason": "r",
                                                    "evidence": "e"}]), fh)
        self.assertEqual(self.ur.delta_prior(self.task, "U1"), ("a" * 40, 1, 2))
        with open(os.path.join(self.dir, "triage-r1.json")) as fh:
            self.assertEqual(json.load(fh), triage)


if __name__ == "__main__":
    unittest.main()
