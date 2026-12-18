"""Tests for scripts/poll.py against a fake gh. Run: python3 -m unittest discover -s tests"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POLL = os.path.join(ROOT, "scripts", "poll.py")
HEAD = "a" * 40
HEAD2 = "b" * 40

# Answers `gh api graphql` from $FAKE_GH_DIR/pr-<number>.json; pr-<number>.fail makes the call fail.
FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
d = os.environ["FAKE_GH_DIR"]
with open(os.path.join(d, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps(a) + "\n")
if a[:2] == ["api", "graphql"]:
    n = next(x.split("=", 1)[1] for x in a if x.startswith("number="))
    if os.path.exists(os.path.join(d, f"pr-{n}.fail")):
        print("HTTP 502: Bad Gateway", file=sys.stderr)
        sys.exit(1)
    with open(os.path.join(d, f"pr-{n}.json")) as fh:
        print(fh.read())
    sys.exit(0)
sys.exit(4)
'''


def conn(nodes, more=False):
    return {"pageInfo": {"hasNextPage": more}, "nodes": list(nodes)}


def comment(cid, body="please fix", who="alice"):
    return {"databaseId": cid, "author": {"login": who}, "body": body}


def thread(tid, *comments, resolved=False, path="src/a.ts", line=3):
    return {"id": tid, "path": path, "line": line, "isResolved": resolved, "comments": conn(comments)}


def check_run(cid, name="test", conclusion="FAILURE", status="COMPLETED", run=900):
    return {"__typename": "CheckRun", "databaseId": cid, "name": name, "status": status,
            "conclusion": conclusion if status == "COMPLETED" else None, "detailsUrl": f"https://ci/{cid}",
            "isRequired": True, "checkSuite": {"workflowRun": {"databaseId": run, "workflow": {"name": "CI"}}}}


def pull(number=7, head=HEAD, threads=(), reviews=(), comments=(), checks=(), queue=(), state="OPEN",
         mergeable="MERGEABLE", merge_state="CLEAN", entry=None, merge_commit=None, more_threads=False, draft=False,
         created="2026-12-10T00:00:00Z", labels=()):
    return {"data": {"repository": {"pullRequest": {
        "url": f"https://github.com/acme/app/pull/{number}", "state": state, "merged": state == "MERGED",
        "isDraft": draft, "createdAt": created, "labels": {"nodes": [{"name": n} for n in labels]},
        "mergedAt": "2026-12-10T00:00:00Z" if merge_commit else None,
        "mergeCommit": {"oid": merge_commit} if merge_commit else None, "mergeable": mergeable,
        "mergeStateStatus": merge_state, "isInMergeQueue": entry is not None,
        "mergeQueueEntry": {"id": entry, "state": "QUEUED", "position": 1} if entry else None,
        "headRefOid": head, "baseRefName": "main",
        "commits": {"nodes": [{"commit": {"oid": head, "statusCheckRollup": {"contexts": conn(checks)}}}]},
        "reviewThreads": conn(threads, more_threads), "reviews": conn(reviews), "comments": conn(comments),
        "timelineItems": conn(queue)}}}}


class Poll(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.task = os.path.join(self.tmp.name, "task")
        self.gh_dir = os.path.join(self.tmp.name, "gh")
        os.makedirs(self.gh_dir)
        self.gh = os.path.join(self.tmp.name, "bin", "gh")
        os.makedirs(os.path.dirname(self.gh))
        with open(self.gh, "w") as fh:
            fh.write(FAKE_GH)
        os.chmod(self.gh, os.stat(self.gh).st_mode | stat.S_IEXEC)
        self.units([("U1", "merge", "https://github.com/acme/app/pull/7")])
        self.answer(7, pull())

    def tearDown(self):
        self.tmp.cleanup()

    def units(self, rows):
        os.makedirs(self.task, exist_ok=True)
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump({"units": [{"id": u, "status": s, "pr": pr, "worktree": None} for u, s, pr in rows]}, fh)

    def answer(self, number, doc):
        with open(os.path.join(self.gh_dir, f"pr-{number}.json"), "w") as fh:
            json.dump(doc, fh)

    def fail(self, number):
        open(os.path.join(self.gh_dir, f"pr-{number}.fail"), "w").close()

    def poll(self, *extra):
        env = dict(os.environ, DELIVERY_GH=self.gh, FAKE_GH_DIR=self.gh_dir)
        p = subprocess.run([sys.executable, POLL, "--task-dir", self.task, *extra], capture_output=True, text=True,
                           env=env)
        events = [json.loads(line) for line in p.stdout.splitlines() if line.strip()]
        return p.returncode, events, p.stderr

    def kinds(self, events):
        return sorted((e["kind"], e["id"]) for e in events)

    def cursor(self, uid="U1"):
        path = os.path.join(self.task, "units", uid, "poll-cursor.json")
        if not os.path.exists(path):
            return None
        with open(path) as fh:
            return json.load(fh)

    def test_clean_pr_has_no_events(self):
        code, events, err = self.poll()
        self.assertEqual((code, events), (10, []), err)
        self.assertEqual(self.cursor()["pr"], "https://github.com/acme/app/pull/7")

    def test_only_units_at_merge_with_a_pr_are_polled(self):
        self.units([("U1", "merge", "https://github.com/acme/app/pull/7"), ("U2", "review", "8"),
                    ("U3", "merge", None)])
        code, _, _ = self.poll()
        self.assertEqual(code, 10)
        with open(os.path.join(self.gh_dir, "calls.jsonl")) as fh:
            self.assertEqual(len(fh.readlines()), 1)
        self.assertEqual(self.poll("--unit", "U2")[0], 2)

    def test_everything_new_is_reported_once(self):
        self.answer(7, pull(threads=[thread("T1", comment(11))],
                            reviews=[{"databaseId": 21, "author": {"login": "bob"}, "state": "CHANGES_REQUESTED",
                                      "body": "see threads"},
                                     {"databaseId": 22, "author": {"login": "bob"}, "state": "COMMENTED", "body": ""}],
                            comments=[{"databaseId": 31, "author": {"login": "carol"}, "body": "why?", "url": "u"}],
                            checks=[check_run(41), check_run(42, name="lint", conclusion="SUCCESS")],
                            mergeable="CONFLICTING", merge_state="DIRTY"))
        code, events, err = self.poll()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.kinds(events), [("ci_failure", "41"), ("comment", "31"), ("conflict", HEAD),
                                              ("review", "21"), ("thread", "T1:11")])
        t = next(e for e in events if e["kind"] == "thread")
        self.assertEqual((t["unit"], t["thread"], t["comment"], t["path"], t["line"]), ("U1", "T1", 11, "src/a.ts", 3))
        ci = next(e for e in events if e["kind"] == "ci_failure")
        self.assertEqual((ci["name"], ci["run_id"], ci["conclusion"], ci["head"]), ("CI / test", 900, "FAILURE", HEAD))
        self.assertEqual(self.poll()[:2], (10, []))

    def test_a_new_comment_on_a_reported_thread_is_new(self):
        self.answer(7, pull(threads=[thread("T1", comment(11))]))
        self.poll()
        self.answer(7, pull(threads=[thread("T1", comment(11), comment(12, "still wrong"))]))
        code, events, _ = self.poll()
        self.assertEqual(code, 0)
        (e,) = events
        self.assertEqual((e["kind"], e["id"], e["comment"]), ("thread", "T1:12", 11))
        self.assertEqual([c["databaseId"] for c in e["new_comments"]], [12])
        self.assertEqual(self.poll()[0], 10)

    def test_the_shepherds_own_reply_is_not_an_event(self):
        self.answer(7, pull(threads=[thread("T1", comment(11))]))
        self.poll()
        os.makedirs(os.path.join(self.task, "units", "U1"), exist_ok=True)
        with open(os.path.join(self.task, "units", "U1", "shepherd.json"), "w") as fh:
            json.dump({"replies": [{"reply_id": 12}]}, fh)
        self.answer(7, pull(threads=[thread("T1", comment(11), comment(12, "Fixed in abc1234", who="me"),
                                            resolved=True)]))
        self.assertEqual(self.poll()[:2], (10, []))
        self.answer(7, pull(threads=[thread("T1", comment(11), comment(12, "Fixed", who="me"),
                                            comment(13, "no it isn't"))]))
        code, events, _ = self.poll()
        self.assertEqual([(e["id"], [c["databaseId"] for c in e["new_comments"]]) for e in events], [("T1:13", [13])])

    def test_ci_failures_rerun_and_recovery(self):
        self.answer(7, pull(checks=[check_run(41)]))
        self.assertEqual(self.kinds(self.poll()[1]), [("ci_failure", "41")])
        self.assertEqual(self.poll()[0], 10)
        # A rerun is a new check run id: failing again is a new failure, passing is a recovery.
        self.answer(7, pull(checks=[check_run(41), check_run(43)]))
        self.assertEqual(self.kinds(self.poll()[1]), [("ci_failure", "43")])
        self.answer(7, pull(checks=[check_run(41), check_run(43), check_run(44, conclusion="SUCCESS")]))
        self.assertEqual(self.kinds(self.poll()[1]), [("ci_recovered", "44")])
        self.assertEqual(self.poll()[0], 10)
        # The same check failing on a new head commit is new.
        self.answer(7, pull(head=HEAD2, checks=[check_run(45)]))
        code, events, _ = self.poll()
        self.assertEqual(self.kinds(events), [("ci_failure", "45")])
        self.assertEqual(events[0]["head"], HEAD2)

    def test_a_failed_pr_metadata_check_is_marked(self):
        meta = check_run(46, name="pr-metadata-gates")
        meta["checkSuite"]["workflowRun"]["workflow"]["name"] = "PR Metadata Gates"
        self.answer(7, pull(checks=[check_run(41), meta]))
        _, events, _ = self.poll()
        self.assertEqual(sorted((e["name"], e["metadata"]) for e in events),
                         [("CI / test", False), ("PR Metadata Gates / pr-metadata-gates", True)])

    def test_an_in_progress_check_is_not_a_failure_until_it_fails(self):
        self.answer(7, pull(checks=[check_run(41, status="IN_PROGRESS")]))
        self.assertEqual(self.poll()[0], 10)
        self.answer(7, pull(checks=[check_run(41)]))
        self.assertEqual(self.kinds(self.poll()[1]), [("ci_failure", "41")])

    def test_conflict_once_per_head_until_cleared(self):
        self.answer(7, pull(mergeable="CONFLICTING", merge_state="DIRTY"))
        self.assertEqual(self.kinds(self.poll()[1]), [("conflict", HEAD)])
        self.answer(7, pull(mergeable="UNKNOWN", merge_state="UNKNOWN"))
        self.assertEqual(self.poll()[0], 10)
        self.answer(7, pull(mergeable="CONFLICTING", merge_state="DIRTY"))
        self.assertEqual(self.poll()[0], 10)
        self.answer(7, pull(mergeable="MERGEABLE"))
        self.poll()
        self.answer(7, pull(mergeable="CONFLICTING", merge_state="DIRTY"))
        self.assertEqual(self.kinds(self.poll()[1]), [("conflict", HEAD)])

    def test_queue_ejection_reported_once(self):
        added = {"__typename": "AddedToMergeQueueEvent", "id": "A1", "createdAt": "t1"}
        removed = {"__typename": "RemovedFromMergeQueueEvent", "id": "R1", "createdAt": "t2",
                   "reason": "merge group check failed"}
        self.answer(7, pull(queue=[added], entry="E1"))
        self.assertEqual(self.poll()[0], 10)
        self.answer(7, pull(queue=[added, removed]))
        code, events, _ = self.poll()
        self.assertEqual(self.kinds(events), [("queue_ejected", "R1")])
        self.assertEqual(events[0]["reason"], "merge group check failed")
        self.assertEqual(self.poll()[0], 10)

    def test_queue_ejection_seen_by_membership_before_the_timeline(self):
        added = {"__typename": "AddedToMergeQueueEvent", "id": "A1", "createdAt": "t1"}
        self.answer(7, pull(queue=[added], entry="E1"))
        self.poll()
        self.answer(7, pull(queue=[added]))
        self.assertEqual(self.kinds(self.poll()[1]), [("queue_ejected", "entry:E1")])
        removed = {"__typename": "RemovedFromMergeQueueEvent", "id": "R1", "createdAt": "t2", "reason": "x"}
        self.answer(7, pull(queue=[added, removed]))
        self.assertEqual(self.poll()[0], 10, "the same ejection, now on the timeline, is not new")
        # A second round trip through the queue is a new ejection.
        added2 = {"__typename": "AddedToMergeQueueEvent", "id": "A2", "createdAt": "t3"}
        removed2 = {"__typename": "RemovedFromMergeQueueEvent", "id": "R2", "createdAt": "t4", "reason": "y"}
        self.answer(7, pull(queue=[added, removed, added2], entry="E2"))
        self.assertEqual(self.poll()[0], 10)
        self.answer(7, pull(queue=[added, removed, added2, removed2]))
        self.assertEqual(self.kinds(self.poll()[1]), [("queue_ejected", "R2")])

    def test_first_pass_reports_an_open_ejection_but_not_history(self):
        q = [{"__typename": "AddedToMergeQueueEvent", "id": "A1", "createdAt": "t1"},
             {"__typename": "RemovedFromMergeQueueEvent", "id": "R1", "createdAt": "t2", "reason": "x"},
             {"__typename": "AddedToMergeQueueEvent", "id": "A2", "createdAt": "t3"}]
        self.answer(7, pull(queue=q, entry="E2"))
        self.assertEqual(self.poll()[0], 10)
        os.remove(os.path.join(self.task, "units", "U1", "poll-cursor.json"))
        self.answer(7, pull(queue=q + [{"__typename": "RemovedFromMergeQueueEvent", "id": "R2", "createdAt": "t4",
                                        "reason": "y"}]))
        self.assertEqual(self.kinds(self.poll()[1]), [("queue_ejected", "R2")])

    def test_merged_reported_once(self):
        self.answer(7, pull(state="MERGED", merge_commit="c" * 40))
        code, events, _ = self.poll()
        self.assertEqual(self.kinds(events), [("merged", "c" * 40)])
        self.assertEqual(events[0]["merge_commit"], "c" * 40)
        self.assertEqual(self.poll()[0], 10)

    def test_a_failed_read_is_never_no_events_and_moves_no_cursor(self):
        self.units([("U1", "merge", "https://github.com/acme/app/pull/7"),
                    ("U2", "merge", "https://github.com/acme/app/pull/8")])
        self.answer(7, pull(threads=[thread("T1", comment(11))]))
        self.fail(8)
        code, events, err = self.poll()
        self.assertEqual((code, events), (3, []))
        self.assertIn("U2", err)
        self.assertIsNone(self.cursor("U1"), "U1's event was not printed, so its cursor must not move")
        os.remove(os.path.join(self.gh_dir, "pr-8.fail"))
        self.answer(8, pull(number=8))
        code, events, _ = self.poll()
        self.assertEqual(self.kinds(events), [("thread", "T1:11")], "nothing was lost to the failed pass")

    def test_partial_or_malformed_reads_are_unreadable(self):
        self.answer(7, pull(threads=[thread("T1", comment(11))], more_threads=True))
        self.assertEqual(self.poll()[:2], (3, []))
        self.answer(7, {"errors": [{"message": "Field 'mergeQueueEntry' doesn't exist"}]})
        self.assertEqual(self.poll()[:2], (3, []))
        self.answer(7, {"data": {"repository": {"pullRequest": {"url": "x"}}}})
        self.assertEqual(self.poll()[:2], (3, []))
        self.assertIsNone(self.cursor())

    def test_pr_threads_refreshed_with_the_findings_kept(self):
        d = os.path.join(self.task, "units", "U1")
        os.makedirs(d)
        with open(os.path.join(d, "pr-threads.json"), "w") as fh:
            json.dump({"findings": [{"id": "pr-thread-11"}], "threads": []}, fh)
        self.answer(7, pull(threads=[thread("T1", comment(11))]))
        self.poll()
        with open(os.path.join(d, "pr-threads.json")) as fh:
            doc = json.load(fh)
        self.assertEqual(doc["findings"], [{"id": "pr-thread-11"}])
        self.assertEqual([t["id"] for t in doc["threads"]], ["T1"])
        self.assertEqual(doc["head"], HEAD)


if __name__ == "__main__":
    unittest.main()
