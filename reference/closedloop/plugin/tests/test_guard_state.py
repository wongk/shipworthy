"""Tests for the guard-state PreToolUse hook."""
import json
import os
import subprocess
import unittest

HOOK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "hooks",
                    "guard-state.py")
STATE = "/r/.closedloop-ai/delivery/T1/state.json"


def run(tool, role="implementer", **tool_input):
    env = {k: v for k, v in os.environ.items() if k != "DELIVERY_ROLE"}
    if role:
        env["DELIVERY_ROLE"] = role
    p = subprocess.run(["python3", "-I", HOOK], input=json.dumps({"tool_name": tool, "tool_input": tool_input}),
                       capture_output=True, text=True, env=env)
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

    def test_a_transition_run_does_not_clear_a_write_beside_it(self):
        task = "/r/.closedloop-ai/delivery/T1"
        for cmd in (f"python3 scripts/transition.py show {task} && echo {{}} > {STATE}",
                    f"python3 scripts/transition.py show {task}; cp x {STATE}",
                    f"echo '# transition.py' > {STATE}",
                    f"python3 scripts/transition.py show {task} > {STATE}",
                    f"python3 scripts/transition.py show {task} | tee {STATE}"):
            self.assertEqual(run("Bash", command=cmd), 2, cmd)
        self.assertEqual(run("Bash", command=f"python3 scripts/transition.py show {task} && cat {STATE}"), 0)
        self.assertEqual(run("Bash", command=f"python3 scripts/arch-run.py critic {task} --state {STATE}"), 0)

    def test_dropping_or_abandoning_prd_work_is_blocked_for_roles(self):
        for cmd, want in (("drop --dir d --requirement R-1 --by k --reason r", 2), ("close --dir d --abandon", 2),
                          ("status --dir d", 0)):
            cmd = f"python3 scripts/prd-close.py {cmd}"
            self.assertEqual(run("Bash", role=None, command=cmd), 0)
            self.assertEqual(run("Bash", command=cmd), want, cmd)

    def test_waive_blocked_for_roles_and_recorded_by_the_orchestrator(self):
        cmd = "python3 scripts/transition.py waive d --gate g --by kris --reason r"
        self.assertEqual(run("Bash", command=cmd), 2)
        self.assertEqual(run("Bash", role=None, command=cmd), 0)
        cmd = "python3 scripts/transition.py amend-requirement d --issue ISS-7 --old a --new b --by kris --ruling r"
        self.assertEqual(run("Bash", command=cmd), 2)
        self.assertEqual(run("Bash", role=None, command=cmd), 0)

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
