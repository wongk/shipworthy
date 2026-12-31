"""A session killed at its time limit: how it is stopped, what it is recorded as having used, and what the next is told."""
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, SCRIPTS)
import measure  # noqa: E402
import runlog  # noqa: E402
import sessions  # noqa: E402

spec = importlib.util.spec_from_file_location("unit_run_killed", os.path.join(SCRIPTS, "unit-run.py"))
unit_run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(unit_run)


def put(path, doc):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(doc if isinstance(doc, str) else json.dumps(doc))


def stamp(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def message(mid, at, tool=None, model="claude-opus-5-6", **usage):
    return {"type": "assistant", "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(at)),
            "message": {"id": mid, "model": model, "usage": usage,
                        "content": [{"type": "tool_use", "id": tool}] if tool else [{"type": "text"}]}}


class KilledSessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.realpath(self.tmp.name)
        self.wt = os.path.join(self.root, "wt")
        self.transcripts = os.path.join(self.root, "projects")
        os.makedirs(self.wt)

    def transcript(self, *lines, role="implementer", name="s"):
        path = sessions.transcript(self.transcripts, self.wt, name)
        put(path, "\n".join([json.dumps({"type": "agent-setting", "agentSetting": f"delivery:{role}"}),
                             *(x if isinstance(x, str) else json.dumps(x) for x in lines)]))

    def test_what_a_session_was_running_can_clean_up_before_the_kill(self):
        held, ready = os.path.join(self.root, "held"), os.path.join(self.root, "ready")
        child = (f"import time\nopen({held!r}, 'w').write('mutated')\nopen({ready!r}, 'w').close()\n"
                 f"try:\n    time.sleep(60)\nfinally:\n    open({held!r}, 'w').write('restored')")
        session = f"import subprocess,sys,time\nsubprocess.run([sys.executable, '-c', {child!r}])\n" \
                  f"open({os.path.join(self.root, 'went-on')!r}, 'w').close()\ntime.sleep(60)"
        # As under a background shell, where jobs start with the interrupt ignored.
        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.SIG_IGN))
        with mock.patch.object(sessions, "ROLE_TIMEOUT", 3), mock.patch.object(sessions, "stop_marked",
                                                                                wraps=sessions.stop_marked) as stop:
            t0 = time.time()
            with self.assertRaises(subprocess.TimeoutExpired):
                sessions.run([sys.executable, "-c", session], self.wt, dict(os.environ))
        self.assertTrue(os.path.exists(ready))
        with open(held) as fh:
            self.assertEqual(fh.read(), "restored")
        self.assertFalse(os.path.exists(os.path.join(self.root, "went-on")), "the session took another step")
        self.assertLess(time.time() - t0, sessions.CLEAN_UP, "it waits only as long as something still runs")
        self.assertEqual(sessions.marked(stop.call_args[0][0]), [])

    def test_a_process_that_ignores_the_interrupt_is_killed(self):
        code = "import signal,time; signal.signal(signal.SIGINT, signal.SIG_IGN); time.sleep(60)"
        session = f"import subprocess,sys; subprocess.run([sys.executable, '-c', {code!r}])"
        with mock.patch.object(sessions, "ROLE_TIMEOUT", 2), mock.patch.object(sessions, "CLEAN_UP", 1), \
                mock.patch.object(sessions, "stop_marked", wraps=sessions.stop_marked) as stop:
            with self.assertRaises(subprocess.TimeoutExpired):
                sessions.run([sys.executable, "-c", session], self.wt, dict(os.environ))
        self.assertEqual(sessions.marked(stop.call_args[0][0]), [])

    def test_usage_comes_from_the_transcript_of_that_role_and_time(self):
        now = time.time()
        million = {"input_tokens": 10 ** 6, "output_tokens": 10 ** 6, "cache_read_input_tokens": 10 ** 6,
                   "cache_creation_input_tokens": 2 * 10 ** 6, "cache_creation": {"ephemeral_1h_input_tokens": 10 ** 6}}
        self.transcript(message("m1", now, tool="t1", **million), message("m1", now, tool="t2", **million),
                        message("m0", now - 900, tool="t0", **million),
                        message("m2", now, model="claude-new", input_tokens=5), '{"type": "assist')
        self.transcript(message("m9", now, tool="t9", **million), role="reviewer", name="other")
        used = runlog.transcript_usage(self.transcripts, self.wt, "implementer", now - 60, now + 60)
        # 4 input + 20 output + 0.2 cache read + 8 for the one-hour write + 5 for the five-minute one
        self.assertEqual(used, {"cost": 37.2, "turns": 3, "tokens": 5 * 10 ** 6 + 5, "unpriced": ["claude-new"]})
        self.assertIsNone(runlog.transcript_usage(self.transcripts, self.wt, "planner", now - 60, now + 60))

    def task(self, name="iss-1", start=None):
        task = os.path.join(self.root, name)
        put(os.path.join(task, "state.json"), {"units": [{"id": "U1", "worktree": self.wt}]})
        stem = os.path.join(task, "units", "U1", "runs", "implementer-build-r1-1")
        put(stem + ".meta.json", {"role": "implementer", "mode": "build", "started_at": stamp(start or time.time())})
        return task, stem

    def test_a_killed_run_counts_toward_cost_and_turns(self):
        now = time.time()
        task, stem = self.task(start=now)
        self.transcript(message("m1", now, tool="t1", output_tokens=10 ** 6))
        runlog.record_killed(stem, self.transcripts, self.wt, now - 1, now + 9)
        (run,) = runlog.runs(task)
        self.assertEqual((run["cost"], run["turns"], run["secs"], run["ok"]), (20.0, 2, 10.0, False))
        self.assertEqual(measure.costs(measure.role_runs(os.path.join(task, "units", "U1"))), {"implementer": 20.0})
        put(stem + ".json", {"total_cost_usd": 3, "num_turns": 4})
        self.assertEqual(runlog.runs(task)[0]["cost"], 3, "a result is what the session itself reported")

    def test_a_kill_with_no_transcript_is_still_recorded(self):
        task, stem = self.task()
        runlog.record_killed(stem, self.transcripts, self.wt, 0, 60, finished=True)
        with open(stem + ".meta.json") as fh:
            self.assertEqual(json.load(fh)["killed"], {"cost": None, "turns": None, "tokens": None, "secs": 60, "finished": True})
        self.assertEqual(runlog.runs(task)[0]["cost"], 0)

    def test_past_kills_are_kept_in_the_ledger_and_the_records_are_untouched(self):
        start = time.time() - sessions.ROLE_TIMEOUT - 60
        task, stem = self.task(start=start)
        put(stem + ".err", "")
        os.utime(stem + ".err", (start + sessions.ROLE_TIMEOUT + 1,) * 2)
        _, short = self.task("iss-2", start=start)
        put(short + ".err", "")
        os.utime(short + ".err", (start + 60,) * 2)
        self.transcript(message("m1", start + 5, tool="t1", output_tokens=10 ** 6))
        with open(stem + ".meta.json") as fh:
            before = fh.read()
        ledger = os.path.join(self.root, measure.LEDGER)
        put(ledger, {"units": [{"unit": "iss-1/U1", "cost": {"implementer": 0}}]})
        with mock.patch.object(sessions, "TRANSCRIPTS", self.transcripts), redirect_stdout(StringIO()) as out:
            measure.record_kills(self.root, apply=False)
            self.assertEqual(runlog.runs(task)[0]["cost"], 0, "nothing is written without --apply")
            measure.record_kills(self.root, apply=True)
        self.assertIn("iss-1/units/U1/runs/implementer-build-r1-1: $20.00, 2 turns", out.getvalue())
        self.assertNotIn("iss-2", out.getvalue())
        self.assertEqual(runlog.runs(task)[0]["cost"], 20.0)
        with open(stem + ".meta.json") as fh:
            self.assertEqual(fh.read(), before)
        self.assertEqual(measure.ledger(self.root)["iss-1/U1"]["cost"], {"implementer": 20.0})
        with mock.patch.object(sessions, "TRANSCRIPTS", "/nowhere"), redirect_stdout(StringIO()):
            measure.record_kills(self.root, apply=True)
        self.assertEqual(runlog.runs(task)[0]["cost"], 20.0, "a deleted transcript does not lose what was read")
        measure.write_ledger(self.root, {})
        self.assertEqual(runlog.runs(task)[0]["cost"], 20.0, "a later collect keeps the kills")

    def git(self, *argv):
        return subprocess.run(["git", "-C", self.wt, "-c", "user.name=t", "-c", "user.email=t@t", *argv], check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_the_next_session_is_told_what_the_last_one_left(self):
        self.git("init", "-q")
        self.git("commit", "-q", "--allow-empty", "-m", "base")
        task, stem = self.task()
        self.assertIsNone(unit_run.left_behind(task, "U1", self.wt), "a finished session on a clean tree")
        with open(stem + ".meta.json") as fh:
            meta = dict(json.load(fh), head=self.git("rev-parse", "HEAD"), killed={"cost": 1})
        put(stem + ".meta.json", meta)
        self.git("commit", "-q", "--allow-empty", "-m", "half of it")
        put(os.path.join(self.wt, "mutated.ts"), "x")
        left = unit_run.left_behind(task, "U1", self.wt)
        self.assertIn("killed", left["ended"])
        self.assertEqual([c.split(" ", 1)[1] for c in left["commits"]], ["half of it"])
        self.assertEqual(left["uncommitted"], ["?? mutated.ts"])
        self.assertIn("mutation", left["warning"])
        os.remove(os.path.join(self.wt, "mutated.ts"))
        put(stem + ".meta.json", dict(meta, killed={"cost": 1, "finished": True}))
        self.assertIsNone(unit_run.left_behind(task, "U1", self.wt), "killed with its work done")
        put(os.path.join(task, "units", "U1", "verdict.json"), {"status": "partial"})
        left = unit_run.left_behind(task, "U1", self.wt)
        self.assertIn("work left", left["ended"])
        self.assertNotIn("warning", left)

    def test_a_partial_session_exits_with_what_to_do(self):
        task, _ = self.task()
        put(os.path.join(task, "units", "U1", "verdict.json"), {"status": "partial", "summary": "two criteria left"})
        with self.assertRaises(SystemExit) as e:
            with mock.patch.object(unit_run, "unit", lambda *_: {"base": "HEAD"}), \
                    mock.patch.object(unit_run, "over_cap", lambda *_: False):
                unit_run.not_blocked(mock.Mock(task_dir=task, unit="U1"), mock.Mock(wt=self.wt))
        self.assertIn("two criteria left", str(e.exception))
        self.assertIn("Rerun the implementer in the same mode", str(e.exception))


if __name__ == "__main__":
    unittest.main()
