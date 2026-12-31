"""Tests for scripts/pr_proof.py: the targeted test proof the repo requires in a PR's description."""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "scripts"))
import pr_proof  # noqa: E402
import repo_queue  # noqa: E402
import run_slot  # noqa: E402
import test_release  # noqa: E402
from test_release import GIT_ENV, git, proof_block  # noqa: E402
from test_transition import executable  # noqa: E402
import release  # noqa: E402

FAKE_GH = '''#!/usr/bin/env python3
import os, sys
sys.stdout.write(os.environ.get("FAKE_COMMITS", "") if sys.argv[1] == "api" else open(os.environ["FAKE_PR"]).read())
'''
# The repo's command: with no --graph and FAKE_ASKS (its exit code) the graph call, else what it does to the PR
# (FAKE_PROOF), and its exit code.
FAKE_COMMAND = '''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
with open(os.environ["FAKE_CALLS"], "a") as fh:
    fh.write(json.dumps({"argv": a, "cwd": os.getcwd(), "worktree": os.environ.get("TEST_PROOF_WORKTREE"),
                         "secret": os.environ.get("CLOSEDLOOP_API_KEY")}) + "\\n")
if "--graph" not in a and "FAKE_ASKS" in os.environ:
    print("call code_tests_for_changes with")
    print(json.dumps({"repo": "app", "change": {"base": "b", "head": json.load(open(os.environ["FAKE_PR"]))["headRefOid"]}}))
    print("no python 3.12", file=sys.stderr)
    sys.exit(int(os.environ["FAKE_ASKS"]))
if "FAKE_LARGE" in os.environ and a[-1] != "0123456789abcdef":
    print("""building
TEST_PROOF_NEEDS_DECISION
Complete selection: 900 files.
Smaller selection: 40 files.""")
    for choice in ("all", "smaller", "skip"):
        print(f"pnpm test:proof --pr 7 --choice {choice} --decision 0123456789abcdef")
    sys.exit(2)
doc = json.load(open(os.environ["FAKE_PR"]))
doc["body"] = "## Test plan\\n\\n" + os.environ.get("FAKE_PROOF", "")
json.dump(doc, open(os.environ["FAKE_PR"], "w"))
print("Not proven: a.test.ts" if os.environ.get("FAKE_EXIT") else "ok")
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
'''


class PrProof(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = os.path.realpath(tmp.name)
        self.origin, self.wt, self.base = (os.path.join(root, d) for d in ("origin", "wt", "base"))
        subprocess.run(["git", "init", "-q", "-b", "main", self.origin], check=True, env=GIT_ENV)
        git(self.origin, "commit", "-q", "--allow-empty", "-m", "base")
        subprocess.run(["git", "clone", "-q", self.origin, self.wt], check=True, env=GIT_ENV, capture_output=True)
        self.task = os.path.join(root, "task")
        self.dir = os.path.join(self.task, "units", "U1")
        os.makedirs(self.dir)
        self.pr, self.calls = os.path.join(root, "pr.json"), os.path.join(root, "calls")
        self.page = os.path.join(root, "page-0.json")
        with open(self.page, "w") as fh:
            fh.write("{}")
        self.script("wt")
        self.state(pr="https://github.com/acme/app/pull/7")
        self.live()
        patch = mock.patch.dict(os.environ, {
            "DELIVERY_GH": executable(os.path.join(root, "gh"), FAKE_GH), "FAKE_PR": self.pr, "FAKE_CALLS": self.calls,
            "CLOSEDLOOP_API_KEY": "k"})
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop("DELIVERY_ROLE", None)
        cfg = {"command": [executable(os.path.join(root, "proof"), FAKE_COMMAND)], "script": "proof.ts",
               "worktree_env": "TEST_PROOF_WORKTREE", "bases": ["main"]}
        self.line = os.path.join(root, "line")
        queue = {"dir": "unused", "dir_env": "FAKE_LINE", "taken_by": "admission.ts"}
        os.environ["FAKE_LINE"] = self.line
        lines = mock.patch.object(repo_queue, "config", lambda: queue)
        lines.start()
        self.addCleanup(lines.stop)
        conf = mock.patch.object(pr_proof, "config", lambda: cfg)
        conf.start()
        self.addCleanup(conf.stop)
        slots = mock.patch.object(run_slot, "DIR", os.path.join(root, "slot"))
        slots.start()
        self.addCleanup(slots.stop)

    def script(self, where):
        """Commit the repo's command into the worktree, or drop it there and put it in a base checkout."""
        if where == "wt":
            with open(os.path.join(self.wt, "proof.ts"), "w") as fh:
                fh.write("x")
            git(self.wt, "add", "proof.ts")
        else:
            git(self.wt, "rm", "-q", "proof.ts")
        git(self.wt, "commit", "-q", "-m", where)
        self.head = git(self.wt, "rev-parse", "HEAD")

    def state(self, pr):
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump({"units": [{"id": "U1", "worktree": self.wt, "pr": pr}]}, fh)

    def live(self, body="", **over):
        with open(self.pr, "w") as fh:
            json.dump(dict({"body": body, "headRefOid": self.head, "baseRefName": "main", "state": "OPEN"}, **over), fh)

    def run_cmd(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = pr_proof.main([*argv, "--task-dir", self.task, "--unit", "U1"])
        return code, out.getvalue()

    def test_status_says_why_a_proof_is_needed_and_keeps_one_that_holds(self):
        good = proof_block(self.head)
        for body, why in (("", "no targeted test proof"), (proof_block("a" * 40), "aaaaaaaaaaaa, which is no longer a commit"),
                          (proof_block(self.head, failed=1), "1 failed"),
                          (good.replace("a.test.ts", "b.test.ts"), "fingerprint")):
            self.live(body)
            code, out = self.run_cmd("status")
            self.assertEqual(code, 10, out)
            self.assertIn(why, out)
            self.assertIsNone(pr_proof.recorded(self.task, "U1", self.head))
        self.live("## Test plan\r\n\r\n" + good.replace("\n", "\r\n") + "\r\n\r\n## Next\r\n")
        self.assertEqual(self.run_cmd("status")[0], 0)
        self.assertEqual(pr_proof.recorded(self.task, "U1", self.head), good)
        self.assertIsNone(pr_proof.recorded(self.task, "U1", "b" * 40), "a proof is for one commit")

    def test_one_proof_counts_through_later_pushes_until_a_rebase_drops_its_commit(self):
        proven = self.head
        git(self.wt, "commit", "-q", "--allow-empty", "-m", "review fix")
        self.head = git(self.wt, "rev-parse", "HEAD")
        self.live(proof_block(proven))
        os.environ["FAKE_COMMITS"] = f"{proven}\n{self.head}\n"
        self.assertEqual(self.run_cmd("status")[0], 0)
        self.assertEqual(self.run_cmd("run"), (0, "no proof run is needed\n"))
        self.assertFalse(os.path.exists(self.calls), "no test ran again")
        self.assertIsNone(pr_proof.recorded(self.task, "U1", self.head), "it does not say the new head was tested")
        self.assertEqual(pr_proof.carried(self.task, "U1", self.wt, self.head), proof_block(proven))
        git(self.wt, "checkout", "-q", "--orphan", "rebased")
        git(self.wt, "commit", "-q", "-m", "rebased")
        head = git(self.wt, "rev-parse", "HEAD")
        self.assertIsNone(pr_proof.carried(self.task, "U1", self.wt, head))
        self.live(proof_block(proven), headRefOid=head)
        os.environ["FAKE_COMMITS"] = head
        self.assertEqual(self.run_cmd("status")[0], 10)

    def test_a_very_large_run_waits_for_the_humans_choice(self):
        os.environ.update(FAKE_LARGE="1", FAKE_PROOF=proof_block(self.head))
        self.assertIn("asked for no choice", self.run_cmd("run", "--choice", "all", "--said", "all of them")[1])
        code, out = self.run_cmd("run")
        self.assertEqual(code, 11, out)
        self.assertIn("Complete selection: 900 files.", out)
        self.assertNotIn("0123456789abcdef", out, "the repo's own command is not offered")
        self.assertEqual([n.rsplit("-", 1)[0] for n in os.listdir(os.path.join(self.dir, "runs"))], ["proof-decision"])
        self.assertIn("give both or neither", self.run_cmd("run", "--choice", "all")[1])
        self.assertEqual(self.run_cmd("run")[0], 11, "asked again until it is answered")
        code, out = self.run_cmd("run", "--choice", "all", "--said", "run everything")
        self.assertEqual(code, 0, out)
        with open(self.calls) as fh:
            self.assertEqual(json.loads(fh.read().splitlines()[-1])["argv"][-4:],
                             ["--choice", "all", "--decision", "0123456789abcdef"])
        self.assertEqual(pr_proof.decision(self.task, "U1", self.head)["said"], "run everything")
        self.assertIsNone(pr_proof.decision(self.task, "U1", "b" * 40), "an answer is for one commit")

    def test_a_choice_to_leave_tests_out_waits_for_the_humans_label(self):
        record = f"{pr_proof.START}\n**Incomplete targeted testing** for commit `{self.head}`.\n{pr_proof.END}"
        os.environ.update(FAKE_LARGE="1", FAKE_PROOF=record, FAKE_EXIT="3")
        self.run_cmd("run")
        with run_slot.place("another proof", run_slot.WAITS):  # skipping waits for nobody
            code, out = self.run_cmd("run", "--choice", "skip", "--said", "skip it")
        self.assertEqual(code, 0, out)
        self.assertIn("add the label `untested-merge-approved` to the PR themselves", out)
        self.assertTrue(pr_proof.awaits_label(self.task, "U1", self.head))
        self.assertFalse(pr_proof.awaits_label(self.task, "U1", "b" * 40))
        self.assertEqual(self.run_cmd("status")[0], 10, "it is no proof")
        self.assertEqual(pr_proof.carried(self.task, "U1", self.wt, self.head), record)

    def test_no_proof_is_asked_of_a_stacked_a_closed_or_an_unopened_pr(self):
        for over in ({"baseRefName": "delivery/u0"}, {"state": "MERGED"}):
            self.live(**over)
            self.assertEqual(self.run_cmd("status")[0], 0, over)
        self.live()
        self.state(pr=None)
        self.assertEqual(self.run_cmd("status")[0], 0)

    def test_run_writes_the_proof_and_records_it(self):
        os.environ["FAKE_PROOF"] = proof_block(self.head)
        for pages in ([], ["--graph", self.page]):
            self.live()
            code, out = self.run_cmd("run", *pages)
            self.assertEqual(code, 0, out)
            self.assertIn(f"PROVEN {self.head[:12]}", out)
            with open(self.calls) as fh:
                call = [json.loads(line) for line in fh][-1]
            self.assertEqual(call, {"argv": [*pages, "--pr", "7"], "cwd": self.wt, "worktree": None, "secret": None})
            self.assertTrue(pr_proof.recorded(self.task, "U1", self.head))

    def test_a_run_waits_for_the_one_ahead_and_is_told_its_cores(self):
        os.environ["FAKE_PROOF"] = proof_block(self.head)
        first = subprocess.Popen([sys.executable, "-c", "import sys,run_slot,time\nwith run_slot.slot('proof iss-1 U9'):\n"
                                  "    print('in', flush=True); time.sleep(3)"], stdout=subprocess.PIPE, text=True,
                                 cwd=os.path.dirname(pr_proof.__file__), env=dict(os.environ, DELIVERY_TEST_SLOT_DIR=run_slot.DIR))
        self.assertEqual(first.stdout.readline(), "in\n")
        with mock.patch.object(run_slot, "POLL", 0.1):
            code, out = self.run_cmd("run")
        first.communicate()
        self.assertEqual(code, 0, out)
        self.assertIn("WAITING for 1 test run(s) ahead on this computer: proof iss-1 U9", out)
        self.assertEqual(self.files(), [])
        self.assertEqual(pr_proof.prepared(self.task, "U1")[4]["CL_LOCAL_TEST_CORES"], "6")

    def test_the_slot_goes_in_order_and_a_dead_waiter_holds_nobody_up(self):
        os.makedirs(run_slot.DIR)
        for name in ("0-1.ticket", "9" * 25 + "-1.ticket"):  # a dead one ahead, one behind
            open(os.path.join(run_slot.DIR, name), "w").close()
        with run_slot.slot("mine"):
            self.assertEqual([n.split(".")[1] for n in self.files()], ["ticket", "turn", "ticket"])
            with run_slot.slot("nested"):  # what runs inside does not wait for itself
                pass
            self.assertEqual(len(run_slot.ahead("8" * 25)), 1)
        self.assertEqual(self.files(), ["9" * 25 + "-1.ticket"])

    def files(self):
        return sorted(n for n in os.listdir(run_slot.DIR) if n != ".lock")

    def waiting(self, holder, inside):
        """`holder` (a context manager's source) held by another process, and the seconds until `inside` got in beside it."""
        p = subprocess.Popen([sys.executable, "-c", f"import repo_queue,run_slot,time\nrepo_queue.config = lambda: {repo_queue.config()!r}\n"
                              f"with {holder}:\n    print('in', flush=True); time.sleep(2)"], stdout=subprocess.PIPE, text=True,
                             cwd=os.path.dirname(pr_proof.__file__), env=dict(os.environ, DELIVERY_TEST_SLOT_DIR=run_slot.DIR))
        self.assertEqual(p.stdout.readline(), "in\n")
        t0 = time.time()
        with mock.patch.object(run_slot, "POLL", 0.1), mock.patch.object(repo_queue, "POLL", 0.1), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), inside():
            took = time.time() - t0
        p.communicate()
        return took

    def test_a_gate_waits_for_a_running_proof_and_a_proof_for_running_gates_only(self):
        gate, proof = (lambda: run_slot.beside_no_proof("g")), (lambda: run_slot.slot("p"))
        self.assertGreater(self.waiting("run_slot.slot('p')", gate), 1)
        self.assertGreater(self.waiting("run_slot.beside_no_proof('g')", proof), 1)
        self.assertLess(self.waiting("run_slot.beside_no_proof('g')", gate), 1)
        self.assertGreater(self.waiting(f"repo_queue.held({self.base!r})", gate), 1, "a proof outside the plugin")

    def test_a_waiting_gate_goes_before_the_next_proof(self):
        os.makedirs(run_slot.DIR)
        with run_slot.place("next", run_slot.WAITS), run_slot.place("g", run_slot.GATE) as gate, \
                run_slot.place("next", run_slot.TURN) as turn, run_slot.place("late", run_slot.GATE) as late:
            seen = lambda name, kind: subprocess.run([sys.executable, "-c", f"import run_slot; print(len(run_slot.ahead({name!r}, {kind!r})))"],
                                                     cwd=os.path.dirname(pr_proof.__file__), capture_output=True, text=True,
                                                     env=dict(os.environ, DELIVERY_TEST_SLOT_DIR=run_slot.DIR)).stdout.strip()
            self.assertEqual([seen(gate, run_slot.TURN), seen(turn, run_slot.GATE), seen(late, run_slot.TURN)], ["0", "1", "1"])

    def test_an_older_branch_takes_its_place_in_the_repos_line(self):
        self.assertGreater(self.waiting(f"repo_queue.held({self.base!r})", lambda: repo_queue.held(self.wt)), 1)
        self.assertEqual(os.listdir(self.line), [], "nothing is left behind")
        with repo_queue.held(self.wt):
            (name,) = os.listdir(self.line)
            self.assertRegex(name, r"^\d+-[0-9a-f-]{36}\.reservation\.json$")
            self.assertIn("test:proof in", repo_queue.proof_running())
        with open(os.path.join(self.line, "1-x.reservation.json"), "w") as fh:
            json.dump({"pid": os.getpid(), "processStart": "another time", "lane": "test:proof"}, fh)
        self.assertIsNone(repo_queue.proof_running(), "a reused pid holds nothing")
        with open(os.path.join(self.wt, "admission.ts"), "w") as fh:
            fh.write("x")
        with repo_queue.held(self.wt):
            self.assertEqual(os.listdir(self.line), ["1-x.reservation.json"], "a newer branch does it itself")

    def test_a_dead_owner_of_the_repos_lock_holds_nobody_up(self):
        os.makedirs(os.path.join(self.line, ".mutex"))
        with open(os.path.join(self.line, ".mutex", "owner-1.json"), "w") as fh:
            json.dump({"pid": 2 ** 22, "processStart": "x", "host": "h"}, fh)
        with repo_queue.held(self.wt):
            self.assertEqual(len(os.listdir(self.line)), 1)

    def test_a_branch_that_cannot_pick_its_tests_gets_the_graph_call_and_no_proof(self):
        for exits in ("0", "1"):  # the repo's command before and since its #1
            os.environ["FAKE_ASKS"] = exits
            code, out = self.run_cmd("run")
            self.assertEqual(code, 10, out)
            self.assertIn("GRAPH NEEDED", out)
            self.assertIn("no python 3.12", out)
            self.assertIn(os.path.join(self.dir, "test-proof", self.head[:12]), out)
        os.environ["FAKE_PROOF"] = proof_block(self.head)
        self.assertEqual(self.run_cmd("run", "--graph", self.page)[0], 0)

    def test_a_call_a_test_printed_for_another_commit_is_not_the_commands_own(self):
        self.assertFalse(pr_proof.asks_for_graph('{"change": {"head": "a"}}\n{not json\n{"change": "x"}', self.head))

    def test_a_failed_or_unwritten_proof_is_never_proven(self):
        os.environ.update(FAKE_PROOF=proof_block(self.head, failed=1), FAKE_EXIT="1")
        code, out = self.run_cmd("run", "--graph", self.page)
        self.assertEqual(code, 1)
        self.assertIn("Not proven: a.test.ts", out)
        del os.environ["FAKE_EXIT"]
        code, out = self.run_cmd("run", "--graph", self.page)
        self.assertEqual(code, 1)
        self.assertIn("the command passed, but the proof has 1 failed", out)

    def test_a_branch_older_than_the_command_runs_it_from_the_base_checkout(self):
        self.script("base")
        self.live()
        code, out = self.run_cmd("run")
        self.assertEqual(code, 1)
        self.assertIn("unit-run.py base", out)
        os.makedirs(self.base)
        open(os.path.join(self.base, "proof.ts"), "w").close()
        with open(os.path.join(self.dir, "base.json"), "w") as fh:
            json.dump({"worktree": self.base}, fh)
        os.environ["FAKE_PROOF"] = proof_block(self.head)
        code, out = self.run_cmd("run")
        self.assertEqual(code, 0, out)
        with open(self.calls) as fh:
            call = json.loads(fh.read())
        self.assertEqual((call["cwd"], call["worktree"]), (self.base, self.wt))

    def test_it_refuses_an_unpushed_or_dirty_worktree_and_a_role_session(self):
        self.live(headRefOid="a" * 40)
        self.assertIn("push first", self.run_cmd("run")[1])
        self.live()
        open(os.path.join(self.wt, "stray"), "w").close()
        self.assertIn("uncommitted or untracked", self.run_cmd("run")[1])
        os.environ["DELIVERY_ROLE"] = "release-engineer"
        self.assertIn("the orchestrator's", self.run_cmd("status")[1])
        self.assertFalse(os.path.exists(self.calls))


class BodyKeepsTheProof(unittest.TestCase):
    setUp, tearDown = test_release.Release.setUp, test_release.Release.tearDown
    unit, set_state, put, records = (getattr(test_release.Release, n) for n in ("unit", "set_state", "put", "records"))

    def test_a_regenerated_body_ends_its_test_plan_with_the_proof_of_its_head(self):
        self.put("test-proof.json", {"commit": self.head, "block": proof_block(self.head)})
        plan = release.body(self.task, "U1").split("## Test plan")[1].split("\n## ")[0]
        self.assertTrue(plan.rstrip().endswith(proof_block(self.head)))
        self.put("test-proof.json", {"commit": "a" * 40, "block": proof_block("a" * 40)})
        self.assertNotIn("targeted-test-proof", release.body(self.task, "U1"))


if __name__ == "__main__":
    unittest.main()
