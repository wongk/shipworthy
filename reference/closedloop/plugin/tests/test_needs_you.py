"""scripts/needs_you.py and its Stop hook: a session's open items come from its records, are the last thing on the
screen, and are never another session's."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, SCRIPTS)
import needs_you  # noqa: E402
import running  # noqa: E402
import transition  # noqa: E402

PR = "https://github.com/o/r/pull/7"


class NeedsYou(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "repo", ".closedloop-ai", "delivery")
        self.env = dict(os.environ, HOME=self.tmp.name, DELIVERY_TASKS_ROOT=self.root, DELIVERY_CLOSEDLOOP_SYNC="0")
        self.env.pop("DELIVERY_ROLE", None)
        self.mine, self.other = self.task("iss-1"), self.task("iss-2")

    def tearDown(self):
        self.tmp.cleanup()

    def task(self, name):
        d = os.path.join(self.root, name)
        with redirect_stdout(io.StringIO()):
            transition.main(["init", d, "--task-id", name.upper(), "--track", "change", "--repo-root", self.tmp.name])
            transition.main(["add-unit", d, "--id", "U1", "--title", "one"])
        return d

    def digest(self, d, *argv):
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "question-digest.py"), argv[0], "--task-dir", d, *argv[1:]],
                           env=self.env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def action(self, d, subject, title, blocks):
        self.digest(d, "add", "--kind", "action", "--subject", subject, "--title", title, "--question", title,
                    "--blocks", blocks, "--default", "It waits. Nothing else does.")

    def watch(self, d, **over):
        path = os.path.join(d, "units", "U1", "watch.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            json.dump(dict({"pr": PR, "labeled": "abc1234", "in_queue": False}, **over), fh)

    def titles(self, d=None):
        return [i["title"] for i in needs_you.of_tasks([d or self.mine])]

    def hook(self, message, active=False, **env):
        path = os.path.join(self.tmp.name, "session.jsonl")
        with open(path, "w") as fh:
            fh.write(json.dumps({"type": "assistant", "timestamp": "2026-01-01T00:00:00Z", "message": {"content": [
                {"type": "tool_use", "name": "Bash", "input": {
                    "command": f"python3 scripts/jobs.py launch --task-dir {self.mine} --label x -- true"}}]}}) + "\n")
        p = subprocess.run([sys.executable, "-I", os.path.join(SCRIPTS, "hooks", "needs-you-stop.py")],
                           env=dict(self.env, **env), capture_output=True, text=True, timeout=30,
                           input=json.dumps({"transcript_path": path, "stop_hook_active": active,
                                             "last_assistant_message": message}))
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        return json.loads(p.stdout) if p.stdout.strip() else None

    # the list

    def test_an_item_stays_until_answered_and_blocking_items_come_first(self):
        self.action(self.mine, "U1:label", "Pick a label.", "nothing")
        self.action(self.mine, "U1:events", "Add the events.", "U1")
        out = needs_you.block(needs_you.of_tasks([self.mine]))
        self.assertEqual(out.splitlines(), [
            "**Needs you (2):**",
            "- **ISS-1:** Add the events. Blocks U1. If you don't answer: It waits.",
            "- **ISS-1:** Pick a label. Blocks nothing yet. If you don't answer: It waits."])
        self.digest(self.mine, "answer", "--subject", "U1:events", "--answer", "added")
        self.assertEqual(self.titles(), ["Pick a label."])

    def test_a_labeled_pr_is_listed_until_it_is_queued_or_closed(self):
        self.watch(self.mine, labeled=None)
        self.assertEqual(self.titles(), [])
        self.watch(self.mine)
        self.assertEqual(self.titles(), [f"Review and queue [#7]({PR}) (one)."])
        self.watch(self.mine, in_queue=True)
        self.assertEqual(self.titles(), [])
        self.watch(self.mine)
        with open(os.path.join(self.mine, "units", "U1", "watch-last.json"), "w") as fh:
            json.dump({"verdict": "closed"}, fh)
        self.assertEqual(self.titles(), [])

    def test_an_unreadable_source_does_not_hide_the_others(self):
        self.action(self.mine, "U1:events", "Add the events.", "U1")
        self.watch(self.mine)
        os.makedirs(os.path.join(self.mine, "requirements"))
        with open(os.path.join(self.mine, "requirements", "readiness.json"), "w") as fh:
            fh.write("{not json")
        self.assertEqual(len(self.titles()), 2)

    def test_the_status_line_counts_them_with_nothing_running(self):
        self.assertEqual(running.line([]), "")
        self.assertIn("● 2 need you", running.line([], 2))

    # the hook

    def test_the_hook_shows_a_list_the_message_left_out_and_only_this_sessions(self):
        self.action(self.mine, "U1:events", "Add the events.", "U1")
        self.action(self.other, "U1:x", "Somebody else's question.", "U1")
        out = self.hook("U1 merged.")
        self.assertNotIn("decision", out)
        self.assertIn("Add the events.", out["systemMessage"])
        self.assertNotIn("Somebody", out["systemMessage"])

    def test_the_hook_is_silent_when_the_message_lists_them_or_nothing_changed(self):
        self.action(self.mine, "U1:events", "Add the events.", "U1")
        text = needs_you.block(needs_you.of_tasks([self.mine]))
        self.assertIsNone(self.hook("U1 merged.\n\n" + text))
        self.assertIsNone(self.hook("No change."))
        self.action(self.mine, "U1:label", "Pick a label.", "nothing")
        self.assertIn("Pick a label.", self.hook("No change.")["systemMessage"], "the list changed since it was shown")

    def test_a_question_with_nothing_recorded_holds_the_turn_once(self):
        ask = "The plan is ready.\n\nDo you approve changing the lint config?"
        self.assertEqual(self.hook(ask)["decision"], "block")
        self.assertIn("question-digest.py", self.hook("Still waiting on you: the label.")["reason"])
        self.assertIsNone(self.hook(ask, active=True))
        self.assertIsNone(self.hook("Both builds are running. Nothing needs you right now."))
        self.assertIsNone(self.hook("U1 merged. I don't need a decision from you."))
        self.assertIsNone(self.hook(ask, DELIVERY_ROLE="reviewer"))


if __name__ == "__main__":
    unittest.main()
