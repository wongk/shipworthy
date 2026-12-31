"""scripts/jobs.py and the Stop hook: detached work cannot end unnoticed (ISS-5, ISS-8: waiters ran out or
were never attached, and finished work sat for up to an hour)."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")


class Jobs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.task = os.path.join(self.tmp.name, "repo", ".closedloop-ai", "delivery", "iss-1")
        os.makedirs(self.task)
        self.env = dict(os.environ, DELIVERY_JOBS_DIR=os.path.join(self.tmp.name, "jobs"),
                        HOME=self.tmp.name)
        self.env.pop("DELIVERY_ROLE", None)

    def tearDown(self):
        self.tmp.cleanup()

    def jobs(self, *argv, timeout=60):
        return subprocess.run([sys.executable, os.path.join(SCRIPTS, "jobs.py"), *argv], env=self.env,
                              capture_output=True, text=True, timeout=timeout)

    def hook(self, transcript, active=False):
        p = subprocess.run([sys.executable, "-I", os.path.join(SCRIPTS, "hooks", "jobs-stop.py")], env=self.env,
                           input=json.dumps({"transcript_path": transcript, "stop_hook_active": active}),
                           capture_output=True, text=True, timeout=30)
        return json.loads(p.stdout) if p.stdout.strip() else None

    def transcript(self):
        path = os.path.join(self.tmp.name, "session.jsonl")
        with open(path, "w") as fh:
            fh.write(json.dumps({"type": "assistant", "timestamp": "2026-01-01T00:00:00Z", "message": {"content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": f"python3 scripts/jobs.py launch "
                                                                     f"--task-dir {self.task} --label x -- true"}}]}}) + "\n")
        return path

    def test_await_returns_when_a_job_ends_and_reports_it_once(self):
        out = self.jobs("launch", "--task-dir", self.task, "--unit", "U1", "--label", "build", "--",
                        "echo building; exit 4")
        self.assertEqual(out.returncode, 0, out.stderr)
        out = self.jobs("await", "--task-dir", self.task, "--ceiling", "30")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("DONE", out.stdout)
        self.assertIn("(exit 4)", out.stdout)
        self.assertIn("| building", out.stdout)
        out = self.jobs("await", "--task-dir", self.task, "--ceiling", "5")
        self.assertIn("no job running and none unreported", out.stdout)

    def test_await_stops_at_its_ceiling_and_says_to_await_again(self):
        self.jobs("launch", "--task-dir", self.task, "--label", "slow", "--", "sleep 60")
        t = time.time()
        out = self.jobs("await", "--task-dir", self.task, "--ceiling", "2")
        self.assertEqual(out.returncode, 3)
        self.assertIn("Await again now", out.stdout)
        self.assertLess(time.time() - t, 30)

    def test_a_job_whose_last_output_has_no_newline_ends_done(self):
        # cr-41347: the end marker landed mid-line after `printf x` and the job read as DIED.
        self.jobs("launch", "--task-dir", self.task, "--label", "partial", "--", "printf 'no newline'")
        out = self.jobs("await", "--task-dir", self.task, "--ceiling", "30")
        self.assertIn("DONE", out.stdout)
        self.assertIn("(exit 0)", out.stdout)
        self.assertIn("| no newline", out.stdout)

    def test_a_job_that_died_without_its_end_line_is_reported(self):
        self.jobs("launch", "--task-dir", self.task, "--label", "killed", "--", "sleep 60")
        job = json.load(open([os.path.join(self.env["DELIVERY_JOBS_DIR"], f) for f in
                              os.listdir(self.env["DELIVERY_JOBS_DIR"]) if f.startswith("j-")][0]))
        os.killpg(job["pid"], 9)
        time.sleep(0.5)
        out = self.jobs("await", "--task-dir", self.task, "--ceiling", "20")
        self.assertIn("DIED", out.stdout)

    def test_a_pid_given_to_another_process_is_not_the_job(self):
        self.jobs("launch", "--task-dir", self.task, "--label", "slow", "--", "sleep 60")
        (path,) = [os.path.join(self.env["DELIVERY_JOBS_DIR"], f) for f in os.listdir(self.env["DELIVERY_JOBS_DIR"])]
        with open(path) as fh:
            job = json.load(fh)
        self.addCleanup(os.killpg, job["pid"], 9)
        self.assertTrue(job["process_start"])
        self.assertIn("running", self.jobs("status").stdout)
        for change, said in (({"process_start": "Mon Jan 1 00:00:00 2024"}, "died UNREPORTED"),
                             ({"process_start": None}, "running UNREPORTED"),  # recorded before the start time was kept
                             ({"process_start": None, "reported": True, "ended": "died", "exit": None}, "")):
            with open(path, "w") as fh:
                json.dump(dict(job, **change), fh)
            out = self.jobs("status").stdout
            self.assertTrue(out.startswith(said) if said else out == "", out)

    def test_the_stop_hook_blocks_an_unwatched_job_and_allows_a_watched_one(self):
        transcript = self.transcript()
        self.assertIsNone(self.hook(transcript))  # nothing launched yet
        self.jobs("launch", "--task-dir", self.task, "--label", "slow", "--", "sleep 30")
        block = self.hook(transcript)
        self.assertEqual(block["decision"], "block")
        self.assertIn("jobs.py await", block["reason"])
        self.assertIn("iss-1", block["reason"])
        self.assertIsNone(self.hook(transcript, active=True))  # never twice in a row
        waiter = subprocess.Popen([sys.executable, os.path.join(SCRIPTS, "jobs.py"), "await", "--task-dir", self.task,
                                   "--ceiling", "20"], env=self.env, stdout=subprocess.DEVNULL)
        time.sleep(1.5)
        try:
            self.assertIsNone(self.hook(transcript))
        finally:
            waiter.terminate()
            waiter.wait()
        other = os.path.join(self.tmp.name, "other.jsonl")
        open(other, "w").close()
        self.assertIsNone(self.hook(other))  # a session that owns no task is never held


if __name__ == "__main__":
    unittest.main()
