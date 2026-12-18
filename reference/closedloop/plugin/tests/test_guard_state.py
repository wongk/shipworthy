"""Tests for the guard-state PreToolUse hook."""
import json
import os
import subprocess
import unittest

HOOK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "hooks",
                    "guard-state.py")
STATE = "/r/.closedloop-ai/delivery/T1/state.json"


def run(tool, **tool_input):
    p = subprocess.run(["python3", "-I", HOOK], input=json.dumps({"tool_name": tool, "tool_input": tool_input}),
                       capture_output=True, text=True)
    return p.returncode


class GuardState(unittest.TestCase):
    def test_file_tools_blocked_on_state(self):
        for tool in ("Write", "Edit", "MultiEdit"):
            self.assertEqual(run(tool, file_path=STATE), 2, tool)

    def test_other_files_pass(self):
        self.assertEqual(run("Edit", file_path="/r/.closedloop-ai/delivery/T1/units/U1/verdict.json"), 0)
        self.assertEqual(run("Write", file_path="/r/packages/a.ts"), 0)

    def test_shell_writes_blocked(self):
        for cmd in (f"echo {{}} > {STATE}", f"sed -i '' s/a/b/ {STATE}", f"cp x {STATE}",
                    f"python3 -c 'open(\"{STATE}\",\"w\")'", f"jq . x > {STATE}"):
            self.assertEqual(run("Bash", command=cmd), 2, cmd)

    def test_shell_reads_and_transition_pass(self):
        self.assertEqual(run("Bash", command=f"cat {STATE}"), 0)
        self.assertEqual(run("Bash", command="python3 scripts/transition.py advance /r/.closedloop-ai/delivery/T1 "
                                             "--unit U1 --to build"), 0)
        self.assertEqual(run("Bash", command="git status"), 0)

    def test_waive_blocked_for_agents(self):
        self.assertEqual(run("Bash", command="python3 scripts/transition.py waive d --gate g --reason r"), 2)

    def test_lc_shell_is_guarded_too(self):
        self.assertEqual(run("mcp__lc__bash", command=f"echo {{}} > {STATE}"), 2)
        self.assertEqual(run("mcp__lc__bash", command=["git status", f"cp x {STATE}"]), 2)
        self.assertEqual(run("mcp__lc__bash", input="python3 scripts/transition.py waive d --gate g --reason r"), 2)
        self.assertEqual(run("mcp__lc__bash", command=["git status", f"cat {STATE}"]), 0)

    def test_garbage_input_blocks(self):
        p = subprocess.run(["python3", "-I", HOOK], input="not json", capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)


if __name__ == "__main__":
    unittest.main()
