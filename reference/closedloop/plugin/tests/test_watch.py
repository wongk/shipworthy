"""Tests for scripts/watch.py: start / wait / baseline / label driving a unit's PR to ready-to-queue, against the
fake gh of test_poll (extended with branch rules, labels and `pr view`). Run: python3 -m unittest discover -s tests"""
import json
import os
import stat
import subprocess
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_poll as tp  # noqa: E402  (the module, not its Poll class: discovery would run Poll's tests here again)
from test_poll import check_run, comment, pull, thread  # noqa: E402
from test_release import proof_block  # noqa: E402

ROOT = os.path.dirname(HERE)
WATCH = os.path.join(ROOT, "scripts", "watch.py")
PR = "https://github.com/acme/app/pull/7"
GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

# test_poll's fake gh, plus: the base branch's rules (rules.json; absent = 404), the repo's labels
# (repo-labels.json), the PR's labels (labels-<n>.json, which the GraphQL answer then carries) and `pr view`.
WATCH_GH = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
d = os.environ["FAKE_GH_DIR"]
with open(os.path.join(d, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps(a) + "\n")

def read(name, default):
    p = os.path.join(d, name)
    if not os.path.exists(p):
        return default
    with open(p) as fh:
        return json.load(fh)

def write(name, doc):
    with open(os.path.join(d, name), "w") as fh:
        json.dump(doc, fh)

def opt(flag):
    return a[a.index(flag) + 1]

if a[:2] == ["api", "graphql"]:
    n = next(x.split("=", 1)[1] for x in a if x.startswith("number="))
    if os.path.exists(os.path.join(d, f"pr-{n}.fail")):
        print("HTTP 502: Bad Gateway", file=sys.stderr)
        sys.exit(1)
    doc = read(f"pr-{n}.json", None)
    labels = read(f"labels-{n}.json", None)
    if labels is not None:
        doc["data"]["repository"]["pullRequest"]["labels"] = {"nodes": [{"name": x} for x in labels]}
    print(json.dumps(doc))
elif a[:1] == ["api"] and "/rules/branches/" in a[1]:
    rules = read("rules.json", None)
    if rules is None:
        print("HTTP 404: Not Found", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(rules))
elif a[:2] == ["label", "list"]:
    print(json.dumps([{"name": x} for x in read("repo-labels.json", [])]))
elif a[:2] == ["label", "create"]:
    write("repo-labels.json", read("repo-labels.json", []) + [a[2]])
elif a[:2] == ["pr", "view"]:
    n = a[2].rsplit("/", 1)[-1]
    doc = read(f"pr-{n}.json", None)["data"]["repository"]["pullRequest"]
    print(json.dumps({"labels": [{"name": x} for x in read(f"labels-{n}.json", [])], "headRefOid": doc["headRefOid"],
                      "state": doc["state"], "baseRefName": doc["baseRefName"], "body": read(f"body-{n}.json", "")}))
elif a[:2] == ["pr", "edit"]:
    labels = read(f"labels-{a[2]}.json", [])
    if "--add-label" in a:
        if opt("--add-label") not in read("repo-labels.json", []):
            print("label not found", file=sys.stderr)
            sys.exit(1)
        labels = sorted(set(labels) | {opt("--add-label")})
    if "--remove-label" in a:
        labels = [x for x in labels if x != opt("--remove-label")]
    write(f"labels-{a[2]}.json", labels)
else:
    sys.exit(4)
'''


def git(cwd, *argv):
    return subprocess.run(["git", "-C", cwd, *argv], check=True, capture_output=True, text=True,
                          env=GIT_ENV).stdout.strip()


def review(rid, who, state="COMMENTED", body=""):
    return {"databaseId": rid, "author": {"login": who}, "state": state, "body": body}


def green(cid=40, name="test", required=True):
    c = check_run(cid, name=name, conclusion="SUCCESS")
    c["isRequired"] = required
    return c


def added(i):
    return {"__typename": "AddedToMergeQueueEvent", "id": i, "createdAt": "t1"}


def removed(i, reason):
    return {"__typename": "RemovedFromMergeQueueEvent", "id": i, "createdAt": "t2", "reason": reason}


class Watch(unittest.TestCase):
    """Unit U1 at merge with PR 7 and a worktree on branch feature whose HEAD is the PR head, tests
    passed there; the PR answered by the fake gh."""
    tearDown, answer, units = tp.Poll.tearDown, tp.Poll.answer, tp.Poll.units

    def setUp(self):
        tp.Poll.setUp(self)
        with open(self.gh, "w") as fh:
            fh.write(WATCH_GH)
        os.chmod(self.gh, os.stat(self.gh).st_mode | stat.S_IEXEC)
        self.wt = os.path.join(self.tmp.name, "wt")
        subprocess.run(["git", "init", "-q", "-b", "feature", self.wt], check=True, env=GIT_ENV)
        git(self.wt, "commit", "-q", "--allow-empty", "-m", "unit")
        self.head = git(self.wt, "rev-parse", "HEAD")
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump({"units": [{"id": "U1", "status": "merge", "pr": PR, "worktree": self.wt}]}, fh)
        self.mark()

    def mark(self, result="pass"):
        """Record the quality gate's result at the worktree's HEAD."""
        path = os.path.join(self.task, "state.json")
        with open(path) as fh:
            state = json.load(fh)
        state["units"][0]["gates"] = {"quality": {"result": result, "commit": git(self.wt, "rev-parse", "HEAD")}}
        with open(path, "w") as fh:
            json.dump(state, fh)

    def pr(self, **kw):
        """Answer PR 7 at the worktree's head; a clean, mergeable PR with one green required check by default."""
        kw.setdefault("head", self.head)
        kw.setdefault("checks", [green()])
        self.answer(7, pull(**kw))

    def run_watch(self, *argv, env=None):
        # The live config's ready gates would run on this fixture's records: none is enabled here unless a test says.
        gates = os.path.join(self.tmp.name, "gates.json")
        if not os.path.exists(gates):
            with open(gates, "w") as fh:
                json.dump({"ready": ["removed-callers", "blocking-resolved"], "enabled": {}}, fh)
        full = dict(GIT_ENV, DELIVERY_GH=self.gh, FAKE_GH_DIR=self.gh_dir, DELIVERY_GATES_CONFIG=gates)
        full.pop("DELIVERY_ROLE", None)
        full.update(env or {})
        return subprocess.run([sys.executable, WATCH, *argv], capture_output=True, text=True, env=full, timeout=120)

    def cmd(self, sub, *extra, env=None):
        p = self.run_watch(sub, "--task-dir", self.task, "--unit", "U1", *extra, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        (line,) = p.stdout.splitlines()
        return json.loads(line)

    def start(self, delay="0"):
        out = self.cmd("start", "--delay", delay)
        self.assertEqual(out["verdict"], "started", out)
        return out

    def wait(self, ceiling="10", every="1", *extra):
        return self.cmd("wait", "--ceiling", ceiling, "--poll", every, *extra)

    def baseline(self, every="1"):
        out = self.cmd("baseline", "--poll", every)
        self.assertEqual(out["verdict"], "baselined", out)
        return out

    def graphql_calls(self):
        with open(os.path.join(self.gh_dir, "calls.jsonl")) as fh:
            return sum(1 for line in fh if json.loads(line)[:2] == ["api", "graphql"])

    def lines(self, path):
        if not path or not os.path.exists(path):
            return []
        with open(path) as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def noise(self):
        return self.lines(os.path.join(self.task, "units", "U1", "noise.jsonl"))

    def state(self):
        path = os.path.join(self.task, "units", "U1", "watch.json")
        if not os.path.exists(path):
            return None
        with open(path) as fh:
            return json.load(fh)

    def labels(self):
        with open(os.path.join(self.gh_dir, "labels-7.json")) as fh:
            return json.load(fh)

    def acted(self):
        out = self.wait()
        self.assertEqual(out["verdict"], "act", out)
        return out

    # ---- verdicts ----------------------------------------------------------------------------------------------

    def test_a_verdict_for_each_state_of_the_pr(self):
        cases = [
            ("act", dict(threads=[thread("T1", comment(11))])),
            ("waiting", dict(checks=[check_run(41, status="IN_PROGRESS")])),
            ("ready", {}),
            ("closed", dict(state="MERGED", merge_commit="c" * 40)),
            ("closed", dict(state="CLOSED")),
        ]
        for verdict, kw in cases:
            with self.subTest(verdict=verdict, kw=kw):
                self.pr()
                self.start()
                self.pr(**kw)  # what the PR is at the first look
                out = self.wait("3")
                self.assertEqual(out["verdict"], verdict, out)
                if verdict == "closed":
                    self.assertIsNone(self.state(), "a terminal verdict ends the watch")
        self.pr(state="MERGED", merge_commit="c" * 40)
        out = self.cmd("start")
        self.assertEqual((out["verdict"], out["state"], out["merge_commit"]), ("closed", "MERGED", "c" * 40))
        out = self.wait()
        self.assertEqual(out["verdict"], "error")
        self.assertIn("run start first", out["error"])

    def test_gh_failing_on_every_attempt_is_an_error_and_a_partial_list_is_one_at_once(self):
        self.pr()
        self.start()
        tp.Poll.fail(self, 7)
        out = self.wait("2")
        self.assertEqual(out["verdict"], "error", out)
        self.assertIn("502", out["error"])
        os.remove(os.path.join(self.gh_dir, "pr-7.fail"))
        self.pr(more_threads=True)
        started = time.time()
        out = self.wait("20")
        self.assertEqual(out["verdict"], "error", out)
        self.assertIn("partial list", out["error"])
        self.assertLess(time.time() - started, 10, "a partial list is not retried")

    def test_first_look_counts_from_when_the_pr_opened(self):
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 600))
        self.pr(created=stamp)
        out = self.cmd("start")
        self.assertTrue(670 <= out["first_look_in_s"] <= 720, out)
        out = self.cmd("wait", "--ceiling", "1")
        self.assertEqual(out["verdict"], "waiting")
        self.assertEqual(self.graphql_calls(), 1, "only start read the PR: the first look is not due")
        self.pr(created=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600)))
        self.assertEqual(self.cmd("start")["first_look_in_s"], 0)

    def test_the_first_look_of_a_new_pr_falls_inside_the_first_wait(self):
        # At 1800 s the first wait (at most 1500 s) always slept out and returned waiting, and a second did the look.
        self.pr(created=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        self.assertLessEqual(self.cmd("start")["first_look_in_s"], 1500 - 120, "the wait ceiling, less time for the look")

    # ---- ready ---------------------------------------------------------------------------------------------------

    def test_ready_takes_two_looks_at_the_same_head(self):
        self.pr()
        self.start()
        out = self.wait("1", "2")
        self.assertEqual(out["verdict"], "waiting", "one clean look is not yet ready")
        self.assertEqual(out["blockers"], [])
        git(self.wt, "commit", "-q", "--allow-empty", "-m", "fix")
        self.head = git(self.wt, "rev-parse", "HEAD")
        self.mark()
        self.pr()  # a new head: its first clean look starts the count again
        out = self.wait("10", "2")
        self.assertEqual(out["verdict"], "ready", out)
        self.assertEqual(out["local_tests"], f"VERIFIED at {self.head[:12]}")
        self.assertEqual(self.graphql_calls(), 4, "start, then three looks: one at the old head, two at the new")

    def test_mergeable_unknown_is_not_ready(self):
        self.pr(mergeable="UNKNOWN", merge_state="UNKNOWN")
        self.start()
        out = self.wait("3")
        self.assertEqual(out["verdict"], "waiting", out)
        self.assertEqual(out["blockers"], ["mergeable is UNKNOWN"])

    def test_an_unresolved_thread_is_not_ready(self):
        self.pr(threads=[thread("T1", comment(11))])
        self.start()
        self.acted()
        self.baseline()
        out = self.wait("3")
        self.assertEqual(out["verdict"], "waiting", "handled once, the thread is no longer new, but still open")
        self.assertEqual(out["blockers"], ["1 unresolved review thread(s)"])
        self.pr(threads=[thread("T1", comment(11), resolved=True)])
        self.assertEqual(self.wait()["verdict"], "ready")

    def test_required_checks_from_the_branch_rules_and_github(self):
        with open(os.path.join(self.gh_dir, "rules.json"), "w") as fh:
            json.dump([{"type": "required_status_checks", "parameters": {"required_status_checks": [
                {"context": "test"}, {"context": "build"}]}}], fh)
        self.pr(checks=[green(40, required=False)])
        out = self.start()
        self.assertEqual(out["required_checks"], "2 named by the base branch's rules")
        out = self.wait("3")
        self.assertEqual(out["blockers"], ["required checks not reported yet: build"])
        self.pr(checks=[green(40, required=False), check_run(43, name="build", status="IN_PROGRESS")])
        self.assertEqual(self.wait("3")["blockers"], ["required checks running: CI / build"])
        skipped = check_run(44, name="build", conclusion="SKIPPED")
        self.pr(checks=[green(40, required=False), skipped, green(45, name="lint", required=False)])
        self.assertEqual(self.wait()["verdict"], "ready", "skipped counts as passed")

    def test_no_required_list_means_every_check_and_no_checks_is_not_ready(self):
        self.pr(checks=[])
        self.start()
        self.assertEqual(self.wait("3")["blockers"], ["no checks reported on the head commit"])
        self.pr(checks=[green(40, required=False), dict(check_run(41, name="lint", status="QUEUED"), isRequired=False)])
        self.assertEqual(self.wait("3")["blockers"], ["required checks running: CI / lint"])

    def test_not_verified_locally_is_an_act_not_ready(self):
        git(self.wt, "commit", "-q", "--allow-empty", "-m", "unverified")
        self.head = git(self.wt, "rev-parse", "HEAD")
        self.pr()
        self.start()
        out = self.acted()
        (item,) = out["items"]
        self.assertEqual((item["kind"], item["id"]), ("unverified", self.head))
        self.assertTrue(item["said"].startswith("no test run at"), item)
        self.assertIsNone(out["events_file"], "nothing for the shepherd: the orchestrator verifies")
        self.mark()
        self.baseline()
        self.assertEqual(self.wait()["verdict"], "ready")

    def test_a_worktree_behind_the_pr_head_is_unverified(self):
        self.pr(head="b" * 40)
        self.start()
        (item,) = self.acted()["items"]
        self.assertEqual(item["kind"], "unverified")
        self.assertIn("the PR at bbbbbbbbbbbb", item["said"])

    # ---- act, noise, stuck ------------------------------------------------------------------------------------------

    def test_what_acts_and_its_events_file_is_the_shepherds(self):
        cases = [
            ("conflict", dict(mergeable="CONFLICTING", merge_state="DIRTY")),
            ("ci_failure", dict(checks=[check_run(41)])),
            ("review", dict(reviews=[review(21, "vercel", state="CHANGES_REQUESTED")])),
            ("review", dict(reviews=[review(22, "alice", state="APPROVED", body="Approving; one question inline")])),
            ("comment", dict(comments=[comment(31, "why this name?", who="carol")])),
            ("thread", dict(threads=[thread("T1", comment(11, who="chatgpt-codex-connector"))])),
        ]
        for kind, kw in cases:
            with self.subTest(kind=kind):
                cursor = os.path.join(self.task, "units", "U1", "poll-cursor.json")
                if os.path.exists(cursor):
                    os.remove(cursor)
                self.pr(**kw)
                self.start()
                out = self.acted()
                self.assertEqual([i["kind"] for i in out["items"]], [kind])
                path = out["events_file"]
                self.assertEqual(os.path.dirname(path), os.path.join(self.task, "units", "U1"))
                self.assertRegex(os.path.basename(path), r"^events-\d{8}T\d{6}Z(-\d+)?\.jsonl$")
                (event,) = self.lines(path)
                self.assertEqual((event["unit"], event["kind"]), ("U1", kind), "poll.py's event, whole")

    def answer_review(self):
        """Act on review 61, record the shepherd's PR-comment reply 71 to it as close mode does, baseline."""
        rev = review(61, "bob", body="Not approving until the race is closed")
        self.pr(reviews=[rev])
        self.start()
        self.assertEqual([i["kind"] for i in self.acted()["items"]], ["review"])
        with open(os.path.join(self.task, "units", "U1", "shepherd.json"), "w") as fh:
            json.dump({"replies": [{"finding": "pr-review-61", "thread": None, "in_reply_to": 61, "reply_id": 71,
                                    "verified_in_reply_to": None, "disposition": "duplicate", "cites": "triage",
                                    "body": "In reply to review 61: settled in thread 11.", "resolved": False}]}, fh)
        self.baseline()
        return rev, comment(71, "In reply to review 61: settled in thread 11.", who="wongk")

    def test_the_loops_own_reply_to_a_review_does_not_wake_the_watch(self):
        # ISS-12 attempt 3 PR #7: the PR comment answering a review woke the next wait as if a human wrote it.
        rev, reply = self.answer_review()
        self.pr(reviews=[rev], comments=[reply])
        self.assertEqual(self.wait()["verdict"], "ready")
        self.assertNotIn("71", [e["id"] for e in self.noise()], "not noise: not an event at all")

    def test_a_new_top_level_comment_from_the_operators_account_still_wakes_the_watch(self):
        # The loop posts as the operator's account: only the recorded reply_id says a comment is the loop's.
        rev, reply = self.answer_review()
        self.pr(reviews=[rev], comments=[reply, comment(72, "One more: the ceiling needs a test", who="wongk")])
        out = self.acted()
        self.assertEqual([(i["kind"], i["id"], i["author"]) for i in out["items"]], [("comment", "72", "wongk")])
        self.assertEqual([e["id"] for e in self.lines(out["events_file"])], ["72"])

    def test_noise_is_logged_and_does_not_act(self):
        # ISS-11: the poll loop stopped on every vercel and codex comment.
        self.pr(comments=[comment(31, "[vc]: deploy preview", who="vercel"),
                          comment(32, "Codex usage limits have been reached", who="chatgpt-codex-connector[bot]"),
                          comment(33, "Queued to merge. Estimated time: 4m", who="github-actions")],
                reviews=[review(21, "chatgpt-codex-connector", body="Here are some suggestions"),
                         review(22, "alice", state="APPROVED")],
                threads=[thread("T9", comment(19), resolved=True)])
        self.start()
        self.assertEqual(self.wait()["verdict"], "ready")
        # poll.py reports no bodiless approval (22) at all; the rest reach the noise log, each with why.
        self.assertEqual(sorted(e["id"] for e in self.noise()), ["21", "31", "32", "33", "T9:19"])
        self.assertTrue(all(e["noise"] and e["logged_at"] for e in self.noise()))
        self.assertFalse([f for f in os.listdir(os.path.join(self.task, "units", "U1")) if f.startswith("events-")])

    def test_a_recovered_check_is_noise(self):
        self.pr(checks=[check_run(41)])
        self.start()
        self.acted()
        self.baseline()
        self.pr(checks=[check_run(41), check_run(42, conclusion="SUCCESS")])
        self.assertEqual(self.wait()["verdict"], "ready")
        self.assertEqual([(e["kind"], e["id"]) for e in self.noise()], [("ci_recovered", "42")])

    def test_a_required_check_failing_again_on_the_same_commit_is_stuck(self):
        self.pr(checks=[check_run(41)])
        self.start()
        self.acted()
        self.baseline()
        self.pr(checks=[check_run(41), check_run(42)])  # rerun on the same commit, red again
        out = self.wait()
        self.assertEqual(out["verdict"], "stuck", out)
        self.assertEqual([(i["id"], i["again_on_same_commit"]) for i in out["items"]], [("42", True)])
        self.assertIsNone(self.state())

    def metadata(self, cid):
        c = check_run(cid, name="pr-metadata-gates")
        c["checkSuite"]["workflowRun"]["workflow"]["name"] = "PR Metadata Gates"
        return c

    def test_a_held_proof_keeps_the_watch_up_until_the_other_pr_merges(self):
        # ISS-18 U3: the proof waited on purpose, and the loop ended stuck on it with nobody watching for comments.
        self.answer(9, pull(number=9))
        self.pr(checks=[green(), self.metadata(41)])
        self.assertIn("needs --until-pr", self.cmd("hold")["error"])
        self.assertIn("own PR", self.cmd("hold", "--until-pr", "7", "--reason", "r")["error"])
        self.assertEqual(self.cmd("hold", "--until-pr", "9", "--reason", "it conflicts")["verdict"], "held")
        self.start()
        out = self.wait("3", "1", "--idle-limit", "0")
        self.assertEqual((out["verdict"], out["proof_held_until"]), ("waiting", 9), out)
        self.assertEqual(out["blockers"], ["required checks not passing: PR Metadata Gates / pr-metadata-gates (FAILURE)"])
        self.assertIn("held until PR 9", self.noise()[0]["noise"])
        self.pr(checks=[green(), self.metadata(41), self.metadata(42)], threads=[thread("T1", comment(11))])
        self.assertEqual([i["kind"] for i in self.acted()["items"]], ["thread"], "a comment still acts")
        self.baseline()
        self.pr(checks=[check_run(43), self.metadata(42)], threads=[thread("T1", comment(11))])
        self.assertEqual([i["id"] for i in self.acted()["items"]], ["43"], "and so does another failure")
        self.baseline()
        self.pr(checks=[green(), self.metadata(42)], threads=[thread("T1", comment(11))])
        self.answer(9, pull(number=9, state="MERGED", merge_commit="c" * 40))
        out = self.acted()
        self.assertEqual([(i["kind"], i["id"], i["state"]) for i in out["items"]], [("proof_hold_over", "9", "MERGED")])
        self.assertIsNone(out["events_file"])
        self.baseline()
        self.assertEqual(self.wait("3")["verdict"], "waiting", "said once")
        self.assertIn("MERGED", self.cmd("hold", "--until-pr", "9", "--reason", "r")["error"])
        self.assertFalse(self.cmd("hold", "--clear")["was_held"])

    def test_a_missing_proof_is_asked_for_only_when_nothing_else_is_left(self):
        # 28 proofs ran for 15 PRs: one after every push, each made worthless by the next review fix.
        # The metadata check is itself required by the branch's rules (#23: it then counted as not reported).
        with open(os.path.join(self.gh_dir, "rules.json"), "w") as fh:
            json.dump([{"type": "required_status_checks", "parameters": {"required_status_checks": [
                {"context": "test"}, {"context": "pr-metadata-gates"}]}}], fh)
        self.pr(checks=[green(), self.metadata(41)], threads=[thread("T1", comment(11))])
        self.start()
        self.assertEqual([i["kind"] for i in self.acted()["items"]], ["thread"])
        self.baseline()
        self.pr(checks=[green(), self.metadata(41)], threads=[thread("T1", comment(11))])
        self.assertEqual(self.wait("3")["verdict"], "waiting", "an open thread may still move the head")
        self.pr(checks=[check_run(43), self.metadata(41)])
        self.assertEqual([i["id"] for i in self.acted()["items"]], ["43"])
        self.baseline()
        self.pr(checks=[green(), self.metadata(41)])
        out = self.acted()
        self.assertEqual([(i["kind"], i["id"]) for i in out["items"]], [("proof_due", self.head)])
        self.assertIsNone(out["events_file"])
        self.baseline()
        # Proved: the check's old failure and its next pass bring nothing back.
        with open(os.path.join(self.gh_dir, "body-7.json"), "w") as fh:
            json.dump("## Test plan\n\n" + proof_block(self.head), fh)
        self.assertEqual(self.wait("3")["verdict"], "waiting")
        done = dict(self.metadata(44), conclusion="SUCCESS")
        self.pr(checks=[green(), self.metadata(41), done])
        self.assertEqual(self.wait()["verdict"], "ready")

    def test_a_head_the_human_left_untested_waits_for_their_label(self):
        os.makedirs(os.path.join(self.task, "units", "U1"), exist_ok=True)
        with open(os.path.join(self.task, "units", "U1", "proof-decision.json"), "w") as fh:
            json.dump({"commit": self.head, "choice": "skip", "said": "skip", "block": "x"}, fh)
        self.pr(checks=[green(), self.metadata(41)])
        self.start()
        out = self.wait("4", "1", "--idle-limit", "0")
        self.assertEqual(out["verdict"], "waiting", out)
        self.assertIn("untested-merge-approved", out["blockers"][-1])
        self.pr(checks=[green(), self.metadata(41), dict(self.metadata(44), conclusion="SUCCESS")])
        self.assertEqual(self.wait()["verdict"], "ready")

    def github_rebased(self, text="unit\n"):
        """The unit's one commit on main, and the PR's head: that commit rebased onto a moved main, writing `text`."""
        def commit(name, body, msg):
            with open(os.path.join(self.wt, name), "w") as fh:
                fh.write(body)
            git(self.wt, "add", name)
            git(self.wt, "commit", "-q", "-m", msg)
            return git(self.wt, "rev-parse", "HEAD")
        origin = os.path.join(self.tmp.name, "o.git")
        subprocess.run(["git", "init", "-q", "--bare", origin], check=True, env=GIT_ENV)
        git(self.wt, "remote", "add", "origin", origin)
        base = git(self.wt, "rev-parse", "HEAD")
        mine = commit("a.ts", "unit\n", "unit work")
        git(self.wt, "checkout", "-q", "-b", "main", base)
        commit("b.ts", "main\n", "main moved")
        git(self.wt, "checkout", "-q", "-b", "gh")
        self.head = commit("a.ts", text, "unit work")
        git(self.wt, "push", "-q", "origin", "main", "gh:feature")
        git(self.wt, "checkout", "-q", "feature")
        self.assertEqual(git(self.wt, "rev-parse", "HEAD"), mine)
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump({"units": [{"id": "U1", "status": "merge", "pr": PR, "worktree": self.wt, "base": base,
                                  "branch": "feature"}]}, fh)
        self.answer(9, pull(number=9))
        self.pr()

    def test_a_held_pr_github_rebased_keeps_its_watch(self):
        # ISS-14 U13: GitHub rebased the stack above a merged PR, and the held watch ended on `unverified`.
        self.github_rebased()
        self.cmd("hold", "--until-pr", "9", "--reason", "stacked on it")
        self.start()
        out = self.wait("4")
        self.assertEqual((out["verdict"], out["blockers"]), ("waiting", ["held until PR 9 merges"]), out)
        self.cmd("hold", "--clear")
        (item,) = self.acted()["items"]
        self.assertEqual(item["kind"], "unverified")
        self.assertIn("unit-run.py rebase", item["said"])

    def test_a_held_pr_keeps_its_watch_when_its_parent_is_pushed_again(self):
        # ISS-14 U13: U7 was rebased and pushed after GitHub rebased U13 onto U7's earlier head.
        self.github_rebased()
        git(self.wt, "checkout", "-q", "main")
        git(self.wt, "commit", "-q", "--amend", "-m", "main moved, pushed again")
        git(self.wt, "push", "-q", "-f", "origin", "main")
        git(self.wt, "checkout", "-q", "feature")
        self.cmd("hold", "--until-pr", "9", "--reason", "stacked on it")
        self.start()
        out = self.wait("4")
        self.assertEqual((out["verdict"], out["blockers"]), ("waiting", ["held until PR 9 merges"]), out)
        self.cmd("hold", "--clear")
        (item,) = self.acted()["items"]
        self.assertNotIn("unit-run.py rebase", item["said"], "its base is not the parent's: a real rebase is due")

    def test_a_held_pr_whose_head_holds_another_change_still_acts(self):
        self.github_rebased(text="someone else's\n")
        self.cmd("hold", "--until-pr", "9", "--reason", "stacked on it")
        self.start()
        (item,) = self.acted()["items"]
        self.assertEqual(item["kind"], "unverified")
        self.assertNotIn("unit-run.py rebase", item["said"])

    def test_a_held_pr_is_never_ready(self):
        self.answer(9, pull(number=9))
        self.pr()
        self.cmd("hold", "--until-pr", "9", "--reason", "it conflicts")
        self.start()
        self.assertEqual(self.wait("4")["verdict"], "waiting")

    def test_a_hold_does_not_hide_a_metadata_failure_the_proof_does_not_explain(self):
        self.answer(9, pull(number=9))
        self.pr(checks=[green(), self.metadata(41)])
        self.cmd("hold", "--until-pr", "9", "--reason", "it conflicts")
        with open(os.path.join(self.gh_dir, "body-7.json"), "w") as fh:
            json.dump("## Test plan\n\n" + proof_block(self.head), fh)
        self.start()
        self.assertEqual([i["id"] for i in self.acted()["items"]], ["41"])

    def test_an_optional_check_failing_again_is_noise_and_does_not_block(self):
        with open(os.path.join(self.gh_dir, "rules.json"), "w") as fh:
            json.dump([{"type": "required_status_checks", "parameters": {"required_status_checks": [
                {"context": "test"}]}}], fh)
        lint = dict(check_run(41, name="lint"), isRequired=False)
        self.pr(checks=[green(), lint])
        self.start()
        self.acted()
        self.baseline()
        self.pr(checks=[green(), lint, dict(check_run(42, name="lint"), isRequired=False)])
        self.assertEqual(self.wait()["verdict"], "ready")
        self.assertIn("already acted on", self.noise()[-1]["noise"])

    def test_an_act_stays_pending_until_baseline(self):
        self.pr(threads=[thread("T1", comment(11))])
        self.start()
        self.acted()
        self.pr(threads=[thread("T1", comment(11), comment(12, who="bob"))])
        out = self.acted()  # no baseline: the first act's item is still there, with the new comment joined
        (item,) = out["items"]
        self.assertEqual((item["id"], item["new_comments"], item["authors"]), ("T1:12", 2, ["alice", "bob"]))
        self.assertEqual(self.baseline()["handled"], 1)

    def test_the_first_look_acts_on_what_an_earlier_watch_left_open(self):
        # The poll cursor already holds the thread and the failure: an earlier watch saw them and nobody acted.
        self.pr(threads=[thread("T1", comment(11))], checks=[check_run(41)])
        env = dict(os.environ, DELIVERY_GH=self.gh, FAKE_GH_DIR=self.gh_dir)
        subprocess.run([sys.executable, tp.POLL, "--task-dir", self.task], env=env, check=False, capture_output=True)
        self.start()
        out = self.acted()
        self.assertEqual(sorted(i["kind"] for i in out["items"]), ["ci_failure", "thread"])

    # ---- baseline and resume ------------------------------------------------------------------------------------

    def test_baseline_moves_the_next_look(self):
        self.pr(threads=[thread("T1", comment(11))])
        self.start()
        self.acted()
        calls = self.graphql_calls()
        self.assertEqual(self.baseline("300")["next_look_in_s"], 300)
        out = self.cmd("wait", "--ceiling", "1")
        self.assertEqual(out["verdict"], "waiting")
        self.assertTrue(295 <= out["next_look_in_s"] <= 300, out)
        self.assertEqual(self.graphql_calls(), calls, "no look before the baseline's poll interval")
        self.assertEqual(self.state()["pending"], [])

    def test_a_killed_wait_resumes(self):
        self.pr()
        self.start()
        env = dict(GIT_ENV, DELIVERY_GH=self.gh, FAKE_GH_DIR=self.gh_dir)
        p = subprocess.Popen([sys.executable, WATCH, "wait", "--task-dir", self.task, "--unit", "U1", "--ceiling", "60",
                              "--poll", "3"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            for _ in range(100):
                if self.graphql_calls() == 2 and (self.state() or {}).get("looks") == 1:
                    break
                time.sleep(0.1)
            self.assertEqual(self.state()["ready_looks"], 1, "the first clean look is on disk")
        finally:
            p.kill()
            p.communicate()
        out = self.wait("10", "3")
        self.assertEqual(out["verdict"], "ready", out)
        self.assertEqual(self.graphql_calls(), 3, "resumed at the second look, not from the start")

    # ---- label --------------------------------------------------------------------------------------------------

    def test_label_only_after_ready_then_add_and_remove(self):
        self.pr()
        self.start()
        out = self.cmd("label")
        self.assertEqual(out["verdict"], "error")
        self.assertIn("not reported ready", out["error"])
        self.assertEqual(self.wait()["verdict"], "ready")
        out = self.cmd("label")
        self.assertEqual((out["verdict"], out["created_in_repo"], out["present"]), ("labeled", True, True), out)
        self.assertEqual(self.labels(), ["waiting-to-queue"])
        self.assertEqual(self.state()["labeled"], self.head, "the label does not end the watch")
        out = self.cmd("label", "--remove")
        self.assertEqual((out["verdict"], out["present"]), ("unlabeled", False), out)
        self.assertEqual(self.labels(), [])

    def test_label_refused_when_the_head_moved_since_ready(self):
        self.pr()
        self.start()
        self.assertEqual(self.wait()["verdict"], "ready")
        self.pr(head="c" * 40)
        out = self.cmd("label")
        self.assertEqual(out["verdict"], "error")
        self.assertIn("moved", out["error"])

    def test_label_refused_after_a_look_that_was_not_ready(self):
        self.pr()
        self.start()
        self.assertEqual(self.wait()["verdict"], "ready")
        self.pr(comments=[comment(31, "one more thing", who="carol")])
        self.acted()
        self.assertIn("not reported ready", self.cmd("label")["error"])

    # ---- after the label: the merge queue ------------------------------------------------------------------------

    def labeled(self):
        self.pr()
        self.start()
        self.assertEqual(self.wait()["verdict"], "ready")
        self.assertEqual(self.cmd("label")["verdict"], "labeled")

    def test_an_ejection_after_the_label_acts_and_takes_the_label_off(self):
        # ISS-13 U2: the watch ended at the label; the queue ejected the PR and the operator had to say so.
        self.labeled()
        out = self.wait("3")
        self.assertEqual((out["verdict"], out["labeled"], out["in_queue"]), ("waiting", True, False), "not ready twice")
        self.pr(entry="MQE_1", queue=[added("A1")])
        out = self.wait("3")
        self.assertEqual((out["verdict"], out["labeled"], out["in_queue"]), ("waiting", True, True), out)
        self.pr(queue=[added("A1"), removed("R1", "FAILED_CHECKS")])
        out = self.acted()
        self.assertEqual([(i["kind"], i["reason"]) for i in out["items"]], [("queue_ejected", "FAILED_CHECKS")])
        self.assertTrue(out["label_removed"])
        self.assertEqual(self.labels(), [])
        self.baseline()
        self.assertEqual(self.wait()["verdict"], "ready", "ready again only after the act")

    def test_a_conflict_or_a_failure_after_the_label_acts(self):
        for kind, kw in (("conflict", dict(mergeable="CONFLICTING", merge_state="DIRTY")),
                         ("ci_failure", dict(checks=[check_run(41)])),
                         ("thread", dict(threads=[thread("T1", comment(11))]))):
            with self.subTest(kind=kind):
                self.labeled()
                self.pr(**kw)
                out = self.acted()
                self.assertEqual(([i["kind"] for i in out["items"]], self.labels()), ([kind], []))

    def test_an_approval_with_a_note_after_the_label_acts_and_keeps_it(self):
        self.labeled()
        self.pr(reviews=[review(31, "dana", state="APPROVED", body="Looks right to me.")])
        out = self.acted()
        self.assertEqual([i["kind"] for i in out["items"]], ["review"])
        self.assertNotIn("label_removed", out)
        self.assertEqual(self.labels(), ["waiting-to-queue"])

    def test_a_head_moved_after_the_label_takes_it_off(self):
        self.labeled()
        git(self.wt, "commit", "-q", "--allow-empty", "-m", "fix")
        self.head = git(self.wt, "rev-parse", "HEAD")
        self.mark()
        self.pr()
        self.assertEqual(self.wait()["verdict"], "ready", "the new head earns its own label")
        self.assertEqual(self.labels(), [])

    def test_one_unsettled_look_keeps_the_label_two_take_it_off(self):
        self.labeled()
        self.pr(mergeable="UNKNOWN", merge_state="UNKNOWN")
        self.assertEqual(self.wait("1", "2")["labeled"], True)
        self.pr()
        self.assertEqual(self.wait("3", "1")["labeled"], True)
        self.pr(threads=[], mergeable="UNKNOWN", merge_state="UNKNOWN")
        self.assertEqual(self.wait("4", "1")["labeled"], False)
        self.assertEqual(self.labels(), [])

    def test_what_arrives_while_queued_is_held_then_acted_on_or_reported_at_the_merge(self):
        for merged in (False, True):
            with self.subTest(merged=merged):
                cursor = os.path.join(self.task, "units", "U1", "poll-cursor.json")
                if os.path.exists(cursor):
                    os.remove(cursor)
                self.labeled()
                late = dict(threads=[thread("T1", comment(11))])
                self.pr(entry="MQE_1", queue=[added("A1")], **late)
                out = self.wait("3")
                self.assertEqual((out["verdict"], out["pending"]), ("waiting", 1), "a push would eject the PR")
                if merged:
                    self.pr(state="MERGED", merge_commit="c" * 40, queue=[added("A1")], **late)
                    out = self.wait()
                    self.assertEqual((out["verdict"], [i["kind"] for i in out["unanswered"]]), ("closed", ["thread"]))
                    self.assertIsNone(self.state())
                else:
                    self.pr(queue=[added("A1"), removed("R1", "MERGE_CONFLICT")], **late)
                    self.assertEqual(sorted(i["kind"] for i in self.acted()["items"]), ["queue_ejected", "thread"])

    def test_queued_before_the_label_is_said_once_and_the_watch_goes_on(self):
        self.pr()
        self.start()
        self.pr(entry="MQE_1")
        self.assertEqual(self.wait("3")["verdict"], "queued")
        self.assertEqual(self.wait("3")["verdict"], "waiting")
        self.pr(state="MERGED", merge_commit="c" * 40)
        self.assertEqual(self.wait("3")["verdict"], "closed")

    def test_a_watch_taken_up_in_the_queue_keeps_the_label(self):
        with open(os.path.join(self.gh_dir, "labels-7.json"), "w") as fh:
            json.dump(["waiting-to-queue"], fh)
        self.pr(entry="MQE_1")
        self.assertTrue(self.start("1800")["in_queue"])
        self.assertEqual(self.labels(), ["waiting-to-queue"])
        self.assertEqual(self.wait("3")["verdict"], "waiting")

    def test_a_queue_entry_gone_because_the_pr_merged_is_not_an_ejection(self):
        self.labeled()
        self.pr(entry="MQE_1")
        self.wait("2")
        self.pr()  # the entry is gone, GitHub does not say merged yet
        p = subprocess.Popen([sys.executable, WATCH, "wait", "--task-dir", self.task, "--unit", "U1", "--ceiling", "30",
                              "--poll", "5"], env=dict(GIT_ENV, DELIVERY_GH=self.gh, FAKE_GH_DIR=self.gh_dir),
                             stdout=subprocess.PIPE, text=True)
        calls = self.graphql_calls()
        for _ in range(200):
            if self.graphql_calls() > calls:
                break
            time.sleep(0.05)
        time.sleep(0.5)
        self.pr(state="MERGED", merge_commit="c" * 40)
        out = json.loads(p.communicate(timeout=30)[0])
        self.assertEqual((out["verdict"], out["state"]), ("closed", "MERGED"), out)
        self.assertEqual(self.labels(), ["waiting-to-queue"])

    def test_start_removes_a_stale_label(self):
        with open(os.path.join(self.gh_dir, "labels-7.json"), "w") as fh:
            json.dump(["waiting-to-queue", "other"], fh)
        self.pr()
        self.assertTrue(self.start()["label_removed"])
        self.assertEqual(self.labels(), ["other"])

    # ---- usage ----------------------------------------------------------------------------------------------------

    def test_the_old_poll_loop_and_role_sessions_are_refused(self):
        p = self.run_watch("--task-dir", self.task, "--interval", "0")
        self.assertEqual(p.returncode, 2)
        self.assertIn("replaced by start / wait / baseline / label", p.stderr)
        p = self.run_watch("label", "--task-dir", self.task, "--unit", "U1", env={"DELIVERY_ROLE": "implementer"})
        self.assertEqual(p.returncode, 2)
        self.assertIn("implementer session may not run it", p.stderr)
        p = self.run_watch("start", "--task-dir", self.task, "--unit", "U9")
        self.assertEqual((p.returncode, p.stdout), (2, ""))
        self.assertIn("no unit U9", p.stderr)


if __name__ == "__main__":
    unittest.main()
