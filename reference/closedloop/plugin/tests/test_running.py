"""Tests for scripts/running.py: reading the loop's work out of the process table."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import running  # noqa: E402

TASK = "/repo/.closedloop-ai/delivery/iss-21"
# ps prints a multi-line argument on one line, as `ps -ww` does on macOS
BRIEF = json.dumps({"task_dir": TASK, "unit": "U2", "mode": "full", "round": 2}, indent=2).replace("\n", " ")
PS = "\n".join([
    f"  100     1    12:03 /usr/bin/python3 /p/delivery/scripts/unit-run.py role --task-dir {TASK} --unit U2 "
    "--role reviewer",
    f"  101   100    12:01 claude --settings s.json -p --agent delivery:reviewer --model m --add-dir {TASK} "
    f"-- Your task: {BRIEF}",
    f"  200     1  1-02:00:05 python3 /p/delivery/scripts/transition.py advance {TASK} --unit U1 --to review",
    f"  201   200    10:00 /opt/homebrew/Python.app/Contents/MacOS/Python /p/delivery/scripts/gates/fail-proof "
    f"--task-dir {TASK} --unit U1",
    f"  210     1  2:23:12 /opt/homebrew/Python.app/Contents/MacOS/Python scripts/transition.py advance "
    f"{TASK} --unit U2 --to review",
    f"  300     1     0:40 python3 /p/delivery/scripts/unit-run.py reindex --task-dir {TASK} --unit U5",
    f"  400     1     3:00 python3 /p/delivery/scripts/transition.py status {TASK}",
    f"  500     1     5:00 claude -p --agent delivery:planner --add-dir {TASK} -- Your task: {{}}",
    "  600     1     5:00 grep --agent delivery:planner",
])


class Parse(unittest.TestCase):
    def setUp(self):
        self.rows = {r["pid"]: r for r in running.parse(PS)}

    def test_a_role_session_is_read_from_its_brief(self):
        r = self.rows[101]
        self.assertEqual((r["task"], r["unit"], r["what"], r["mode"], r["round"], r["secs"]),
                         ("iss-21", "U2", "reviewer", "full", "2", 721))
        self.assertEqual(running.label(r), "reviewer full r2")

    def test_the_script_a_role_runs_under_is_not_listed_twice(self):
        self.assertNotIn(100, self.rows)

    def test_gates_and_setup_steps_are_listed(self):
        self.assertEqual((self.rows[200]["unit"], self.rows[200]["what"], self.rows[200]["secs"]),
                         ("U1", "gates→review (fail-proof)", 93605))
        self.assertNotIn(201, self.rows)

    def test_the_macos_framework_python_is_recognized(self):
        self.assertEqual((self.rows[210]["unit"], self.rows[210]["what"], self.rows[210]["secs"]),
                         ("U2", "gates→review", 8592))
        self.assertEqual((self.rows[300]["unit"], self.rows[300]["what"]), ("U5", "reindex"))

    def test_quick_reads_and_lookalikes_are_not(self):
        self.assertNotIn(400, self.rows)
        self.assertNotIn(600, self.rows)

    def test_a_planning_role_has_no_unit(self):
        self.assertEqual((self.rows[500]["task"], self.rows[500]["unit"]), ("iss-21", "plan"))


class Owned(unittest.TestCase):
    """A session sees the work of tasks its own tool calls launched or moved, until another session acts on them.
    A path its tool results quote (this script's table, ps, a log) or an ls in a tool call does not count: every
    session's status line showed every session's work."""

    def call(self, at, command, result=None):
        lines = [json.dumps({"type": "assistant", "timestamp": at, "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": command}}]}})]
        if result:
            lines.append(json.dumps({"type": "user", "timestamp": at, "message": {"content": [
                {"type": "tool_result", "content": result}]}}))
        return "\n".join(lines) + "\n"

    def test_the_latest_session_to_act_on_a_task_owns_it(self):
        import tempfile
        from unittest import mock
        rows = running.parse(PS)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(running, "CLAIMS", os.path.join(d, "claims")):
            mine, other = os.path.join(d, "mine.jsonl"), os.path.join(d, "other.jsonl")
            with open(mine, "w") as fh:
                fh.write(self.call("2026-01-01T10:00:00Z", f"T={TASK}; python3 scripts/unit-run.py role --task-dir $T "
                                                           "--unit U2 --role reviewer"))
            with open(other, "w") as fh:
                fh.write(self.call("2026-01-01T11:00:00Z", f"ls {TASK}/units; python3 scripts/transition.py --help",
                                   result=f"iss-21 U2 reviewer {TASK}"))
            self.assertEqual(len(running.owned(rows, mine)), len(rows))
            self.assertEqual(running.owned(rows, other), [])
            with open(other, "a") as fh:
                fh.write(self.call("2026-01-01T12:00:00Z", f"python3 scripts/transition.py advance {TASK} --unit U1"))
            self.assertEqual(len(running.owned(rows, other)), len(rows))
            self.assertEqual(running.owned(rows, mine), [])  # handed over: the later session owns it
            self.assertEqual(running.owned(rows, os.path.join(d, "none.jsonl")), [])

    def test_a_role_session_carries_its_worktree(self):
        brief = json.dumps({"task_dir": TASK, "unit": "U3", "worktree": "/wt/iss-21-u3"})
        rows = running.parse(f"  7  1  0:05 claude -p --agent delivery:implementer -- Your task: {brief}")
        self.assertEqual(rows[0]["cwd"], "/wt/iss-21-u3")


class Line(unittest.TestCase):
    def test_nothing_running_prints_nothing(self):
        self.assertEqual(running.line([]), "")

    def test_a_quiet_session_is_flagged(self):
        rows = [dict(r, idle=1000) for r in running.parse(PS) if r["pid"] == 101]
        self.assertIn("idle 16m", running.line(rows))
        rows[0]["idle"] = 30
        self.assertNotIn("idle", running.line(rows))


if __name__ == "__main__":
    unittest.main()
