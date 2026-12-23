"""Tests for the pre-push PreToolUse hook. Run: python3 -m unittest discover -s tests"""
import json
import os
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(ROOT, "scripts", "hooks", "pre-push-guard.py")
GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
GATES = {"build": ["a", "shared"], "hygiene": ["b", "shared"], "review": ["c", "off"], "merge": ["m"]}


def git(cwd, *argv):
    return subprocess.run(["git", "-C", cwd, *argv], check=True, capture_output=True, text=True,
                          env=GIT_ENV).stdout.strip()


class PrePush(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = cls.tmp.name
        cls.wt = os.path.join(root, "wt")
        cls.elsewhere = os.path.join(root, "elsewhere")
        os.makedirs(os.path.join(cls.wt, "src"))
        os.makedirs(cls.elsewhere)
        subprocess.run(["git", "init", "-q", cls.wt], check=True, env=GIT_ENV)
        git(cls.wt, "commit", "-q", "--allow-empty", "-m", "one")
        cls.old = git(cls.wt, "rev-parse", "HEAD")
        git(cls.wt, "commit", "-q", "--allow-empty", "-m", "two")
        cls.head = git(cls.wt, "rev-parse", "HEAD")
        cls.tasks = os.path.join(root, "tasks")
        os.makedirs(os.path.join(cls.tasks, "T1"))
        cls.config = os.path.join(root, "gates.json")
        with open(cls.config, "w") as fh:
            json.dump({"steps": GATES, "enabled": {g: 4 for g in ("a", "b", "c", "shared", "m")}}, fh)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.set_unit()

    def set_unit(self, status="merge", **gate_over):
        gates = {g: {"result": "pass", "commit": self.head, "at": "2026-12-09T00:00:00Z", "detail": ""}
                 for g in ("a", "b", "c", "shared")}
        for g, rec in gate_over.items():
            if rec is None:
                gates.pop(g)
            else:
                gates[g] = dict(gates[g], **rec)
        state = {"task_id": "T1", "units": [
            {"id": "U0", "status": "build", "worktree": self.elsewhere + "-other", "gates": {}},
            {"id": "U1", "status": status, "worktree": self.wt, "gates": gates}]}
        with open(os.path.join(self.tasks, "T1", "state.json"), "w") as fh:
            json.dump(state, fh)

    def hook(self, command, cwd=None, raw=None):
        stdin = raw if raw is not None else json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd or self.wt})
        return self.run_hook(stdin)

    def lc_hook(self, command, cwd=None, session_cwd=None):
        """An mcp__lc__bash call: command is a string or a list, its directory is tool_input.cwd."""
        tool_input = {"command": command}
        if cwd is not None:
            tool_input["cwd"] = cwd
        return self.run_hook(json.dumps({"tool_name": "mcp__lc__bash", "tool_input": tool_input,
                                         "cwd": session_cwd or self.elsewhere}))

    def run_hook(self, stdin):
        env = dict(os.environ, DELIVERY_TASKS_ROOT=self.tasks, DELIVERY_GATES_CONFIG=self.config)
        p = subprocess.run(["python3", "-I", HOOK], input=stdin, capture_output=True, text=True, env=env)
        return p.returncode, p.stdout, p.stderr

    def assertBlocked(self, command, cwd=None, contains=None):
        code, out, err = self.hook(command, cwd)
        self.assertEqual(code, 2, f"{command!r}: {out}{err}")
        if contains:
            self.assertIn(contains, err)

    def assertAllowed(self, command, cwd=None):
        code, out, err = self.hook(command, cwd)
        self.assertEqual((code, out, err), (0, "", ""), command)

    def test_not_a_unit_worktree(self):
        self.set_unit(status="build")
        self.assertAllowed("git push origin main", cwd=self.elsewhere)
        self.assertAllowed("gh stack push", cwd=self.elsewhere)

    def test_cleared_unit_may_push(self):
        for status in ("merge", "merged", "reconciled"):
            self.set_unit(status=status)
            self.assertAllowed("git push -u origin feature")
        self.set_unit(c={"result": "waived"})
        self.assertAllowed("git push")

    def test_unit_before_merge_is_refused(self):
        for status in ("build", "hygiene", "review", "triage", "rework", "parked"):
            self.set_unit(status=status)
            self.assertBlocked("git push", contains=f"T1/U1 is at {status}")

    def test_step_gate_not_passed_at_head(self):
        for gate in ("a", "b", "c", "shared"):
            self.set_unit(**{gate: {"commit": self.old}})
            self.assertBlocked("git push", contains=f"gate {gate} passed at {self.old[:12]}, not at HEAD")
            self.set_unit(**{gate: {"result": "fail"}})
            self.assertBlocked("git push", contains=f"gate {gate} last recorded fail")
            self.set_unit(**{gate: None})
            self.assertBlocked("git push", contains=f"gate {gate} has no recorded result")

    def test_a_gate_enabled_after_the_unit_passed_its_steps_waits_for_the_next_commit(self):
        # ISS-6 U1, U2: gates enabled while the units waited at merge blocked every push and PR write.
        with open(self.config) as fh:
            cfg = json.load(fh)
        try:
            with open(self.config, "w") as fh:
                json.dump(dict(cfg, enabled_at={"c": "2026-12-10T00:00:00Z"}), fh)
            self.set_unit(c=None)  # the others passed at HEAD on December 9
            self.assertAllowed("git push")
            self.set_unit(c=None, a={"at": "2026-12-11T00:00:00Z"}, b={"at": "2026-12-11T00:00:00Z"},
                          shared={"at": "2026-12-11T00:00:00Z"})
            self.assertBlocked("git push", contains="gate c has no recorded result")
            self.set_unit(c=None, a={"commit": self.old}, b={"commit": self.old}, shared={"commit": self.old})
            self.assertBlocked("git push", contains="gate c has no recorded result")
        finally:
            with open(self.config, "w") as fh:
                json.dump(cfg, fh)

    def test_a_shadow_gate_is_never_owed(self):
        # cr-41347: transition.py logs a shadow gate and never records it, and clearance still asked for its result.
        with open(self.config) as fh:
            cfg = json.load(fh)
        try:
            with open(self.config, "w") as fh:
                json.dump(dict(cfg, shadow=["c"]), fh)
            self.set_unit(c=None)
            self.assertAllowed("git push")
        finally:
            with open(self.config, "w") as fh:
                json.dump(cfg, fh)

    def test_disabled_and_later_step_gates_are_not_required(self):
        self.set_unit()
        self.assertAllowed("git push")

    def test_push_forms_are_caught(self):
        self.set_unit(status="review")
        wt = self.wt
        for cmd, cwd in ((f"cd {wt} && git push", self.elsewhere),
                         (f"git -C {wt} push origin feature", self.elsewhere),
                         (f"git -C {wt}/src push", self.elsewhere),
                         (f"echo hi; git -C {wt} push -u origin feature", self.elsewhere),
                         (f"bash -c 'cd {wt} && git push'", self.elsewhere),
                         (f"FOO=1 git -C {wt} push", self.elsewhere),
                         ("gh stack push", wt),
                         ("git -c push.default=current push", wt),
                         ("git status && git push", wt),
                         ("git fetch\ngit push", wt),
                         ("git push", os.path.join(wt, "src")),
                         ("cd src && git push 2>&1 | tail -1", wt),
                         (f"bash -lc 'cd {wt} && git push'", self.elsewhere),
                         (f"sh -ec 'git -C {wt} push'", self.elsewhere),
                         ("env -i git push", wt),
                         ("sudo -u me git push", wt),
                         (f"env -C {wt} git push", self.elsewhere),
                         ("for b in x; do git push; done", wt),
                         ("if true; then git push; fi", wt),
                         ("{ git push; }", wt),
                         ("! git push", wt),
                         ("time -p git push", wt)):
            self.assertBlocked(cmd, cwd=cwd, contains="T1/U1 is at review")

    def test_gh_stack_commands_that_push_are_caught(self):
        self.set_unit(status="review")
        for cmd in ("gh stack link 6 7", "gh stack link dep feature", "gh stack submit --auto", "gh stack sync"):
            self.assertBlocked(cmd, contains="T1/U1 is at review")
        self.assertAllowed("gh stack view --json")
        self.set_unit(status="merge")
        self.assertAllowed("gh stack link 6 7")

    def test_non_push_commands_pass(self):
        self.set_unit(status="build")
        for cmd in ("git status", "git commit -m 'push later'", "git log --grep push", "echo git push",
                    "git stash push -m wip", f"cd {self.elsewhere} && git push", "pnpm test"):
            self.assertAllowed(cmd)

    def test_unreadable_state_blocks_a_push_only(self):
        bad = os.path.join(self.tasks, "T2")
        os.makedirs(bad, exist_ok=True)
        with open(os.path.join(bad, "state.json"), "w") as fh:
            fh.write("{not json")
        try:
            self.assertBlocked("git push", cwd=self.elsewhere, contains="cannot read")
            self.assertAllowed("git status", cwd=self.elsewhere)
        finally:
            os.remove(os.path.join(bad, "state.json"))

    def test_garbage_input_blocks(self):
        code, _, _ = self.hook(None, raw="not json")
        self.assertEqual(code, 2)

    def test_registered_on_every_shell_tool(self):
        with open(os.path.join(ROOT, "hooks", "hooks.json")) as fh:
            entries = json.load(fh)["hooks"]["PreToolUse"]
        for tool in ("Bash", "mcp__lc__bash"):
            cmds = [h["command"] for e in entries if tool in e["matcher"].split("|") for h in e["hooks"]]
            self.assertTrue(any("scripts/hooks/pre-push-guard.py" in c for c in cmds), (tool, cmds))

    def test_lc_bash_string_push_is_refused(self):
        self.set_unit(status="review")
        code, _, err = self.lc_hook("git push origin feature", cwd=self.wt)
        self.assertEqual(code, 2, err)
        self.assertIn("T1/U1 is at review", err)
        code, _, err = self.lc_hook("git push", cwd="src", session_cwd=self.wt)
        self.assertEqual(code, 2, err)
        code, _, err = self.lc_hook(f"git -C {self.wt} push")
        self.assertEqual(code, 2, err)

    def test_lc_bash_array_push_is_refused(self):
        self.set_unit(status="review")
        code, _, err = self.lc_hook(["git status", "git log -1", "git push -u origin feature"], cwd=self.wt)
        self.assertEqual(code, 2, err)
        self.assertIn("T1/U1 is at review", err)

    def test_lc_bash_interactive_input_push_is_refused(self):
        self.set_unit(status="review")
        stdin = json.dumps({"tool_name": "mcp__lc__bash", "cwd": self.wt,
                            "tool_input": {"action": "send", "id": "s1", "input": "git push"}})
        code, _, err = self.run_hook(stdin)
        self.assertEqual(code, 2, err)

    def test_lc_bash_non_push_array_is_allowed(self):
        self.set_unit(status="build")
        self.assertEqual(self.lc_hook(["git status", "git stash push -m wip", "pnpm test"], cwd=self.wt),
                         (0, "", ""))
        self.assertEqual(self.lc_hook(["git status", "git push"], cwd=self.elsewhere), (0, "", ""))

    def test_lc_bash_push_at_merge_refused_when_head_moved_past_the_gates(self):
        # The gates passed at the reviewed commit; a PR fix was committed after it and is not reviewed yet.
        self.set_unit(status="merge", **{g: {"commit": self.old} for g in ("a", "b", "c", "shared")})
        code, _, err = self.lc_hook(["git push"], cwd=self.wt)
        self.assertEqual(code, 2, err)
        self.assertIn(f"passed at {self.old[:12]}, not at HEAD {self.head[:12]}", err)
        self.set_unit(status="merge")
        self.assertEqual(self.lc_hook(["git push"], cwd=self.wt), (0, "", ""))


if __name__ == "__main__":
    unittest.main()
