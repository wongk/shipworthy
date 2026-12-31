"""Tests for measure.py: the ledger of merged units and the trials judged from it.
Run: python3 -m unittest discover -s tests"""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

os.environ["DELIVERY_CLOSEDLOOP_SYNC"] = "0"  # never move real ClosedLoop issues from a test
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import github  # noqa: E402
import measure  # noqa: E402
import support  # noqa: E402
import transition  # noqa: E402

PR = {"opened": "2026-12-20T03:00:00Z", "merged": "2026-12-20T08:00:00Z", "last_commit": "2026-12-20T06:00:00Z",
      "pr_lines": 500, "pr_threads": 4}


def write(path, doc):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump(doc, fh)


def row(n, built, model="claude-opus-5-6", **over):
    return dict({"unit": f"iss-{n}/U1", "built": built, "reviewed": built, "build_model": model, "fleet_findings": 2,
                 "review_lines": 1000, "pr_threads": 1, "pr_lines": 1000, "cost": {"implementer": 5, "reviewer": 15},
                 "pr_fixes": 1}, **over)


class Collect(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.join(tmp.name, "delivery")
        self.repo = os.path.join(tmp.name, "repo")
        os.makedirs(self.repo)
        self.git("init", "-q")
        self.base = self.commit("a\n")
        self.head = self.commit("a\nb\nc\n")
        self.task = os.path.join(self.root, "iss-1")
        self.unit = {"id": "U1", "status": "reconciled", "pr": "https://github.com/o/r/pull/1", "rework_rounds": 1}
        self.save()
        d = os.path.join(self.task, "units", "U1")
        a, b = self.head, "b" * 40
        for n, (role, mode, usd) in enumerate((("implementer", "build", 6), ("reviewer", "full", 10),
                                               ("implementer", "rework", 2), ("reviewer", "full", 10),
                                               ("reviewer", "delta", 1))):
            stem = os.path.join(d, "runs", f"{role}-{mode}-r{n}")
            write(stem + ".meta.json", {"role": role, "mode": mode, "model": "claude-opus-5-6", "effort": "high",
                                        "started_at": f"2026-12-20T0{n}:30:00Z"})
            write(stem + ".json", {"total_cost_usd": usd, "duration_ms": 60000})
        f = lambda i, sev, source="code-review": {"id": i, "severity": sev, "source": source}
        write(os.path.join(d, "review-r1.json"), {"round": 1, "commit": a, "base": self.base, "mode": "full",
                                                  "findings": [f("F-1", "high"), f("F-2", "high", "acceptance")]})
        write(os.path.join(d, "review.json"), {"round": 2, "commit": b, "mode": "full", "findings": [
            f("F-1", "medium"), f("F-2", "low"), f("F-3", "high"), f("F-4", "medium")]})
        write(os.path.join(d, "responses.json"), {"review_commit": b, "items": [
            {"finding": "F-1", "response": "accept"}, {"finding": "F-2", "response": "accept"}]})
        write(os.path.join(d, "triage.json"), {"round": 2, "review_commit": b, "items": [
            {"finding": "F-3", "disposition": "decline"}, {"finding": "thread-9", "disposition": "fix"}]})

    def git(self, *argv):
        return subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t", *argv], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, text):
        with open(os.path.join(self.repo, "f"), "w") as fh:
            fh.write(text)
        self.git("add", "f")
        self.git("commit", "-qm", "x")
        return self.git("rev-parse", "HEAD")

    def save(self):
        write(os.path.join(self.task, "state.json"), {
            "track": "change", "repo_root": self.repo, "units": [self.unit],
            "history": [{"at": "2026-12-20T00:00:00Z", "unit": "U1", "to": "build"}]})

    def collect(self, facts=PR, **kw):
        with mock.patch.object(measure, "pr_facts", side_effect=facts if callable(facts) else lambda *_: facts):
            return measure.collect(self.root, **kw)

    def test_a_row_holds_what_the_unit_took_and_what_its_reviews_and_pr_caught(self):
        rows, added, left = self.collect()
        self.assertEqual((added, left), (["iss-1/U1"], []))
        r = rows["iss-1/U1"]
        want = {"review_lines": 2, "first_findings": 2, "fleet_findings": 1, "repeat_full_runs": 1,
                "repeat_full_cost": 10, "repeat_full_acted": 1, "repeat_delta_runs": 1, "unruled": 1, "pr_fixes": 1,
                "cost": {"implementer": 8, "reviewer": 21}, "build_to_pr_hours": 3, "pr_to_merge_hours": 5,
                "last_commit_to_merge_hours": 2, "first_pass_merged": False, "build_model": "claude-opus-5-6",
                "build_effort": "high"}
        self.assertEqual({k: r[k] for k in want}, want)

    def test_a_row_counts_the_gates_test_runs_apart_from_the_prs(self):
        runs = os.path.join(self.task, "units", "U1", "runs")
        said = "**Targeted test proof** for commit `a`: 3 files, 2 passed, {} failed, 0 not run\nTotal test proof time: 90s\n"
        since = "Tests since a: 2 files, {} failed, 0 not run\nTotal test proof time: 60s\n"
        for name, text in (("gate-tests-1", since.format(1)), ("gate-tests-2", since.format(0)), ("gate-tests-3", "killed"),
                           ("test-proof-4", said.format(2))):
            with open(os.path.join(runs, name + ".log"), "w") as fh:
                fh.write(text)
        row = self.collect()[0]["iss-1/U1"]
        self.assertEqual([row[k] for k in ("gate_test_minutes", "gate_test_failures", "pr_proof_failures")], [2.0, 1, 1])

    def test_a_measured_unit_keeps_its_row_after_its_records_are_gone(self):
        first = self.collect()[0]
        os.remove(os.path.join(self.task, "units", "U1", "review.json"))
        self.assertEqual(self.collect()[0], first)
        os.remove(os.path.join(self.task, "state.json"))
        self.assertEqual(self.collect(refresh=True)[0], first)

    def test_a_unit_github_cannot_give_is_named_and_measured_at_the_next_collect(self):
        def down(*_):
            raise github.GhError("no network")
        _, added, left = self.collect(down)
        self.assertEqual(added, [])
        self.assertIn("iss-1/U1: GhError no network", left)
        self.assertEqual(self.collect()[1], ["iss-1/U1"])

    def test_an_unmerged_unit_is_not_measured(self):
        self.unit["status"] = "polish"
        self.save()
        self.assertEqual(self.collect()[1], [])

    def test_a_damaged_ledger_is_never_overwritten(self):
        path = os.path.join(self.root, measure.LEDGER)
        with open(path, "w") as fh:
            fh.write("{broken")
        with self.assertRaises(ValueError):
            self.collect()
        with open(path) as fh:
            self.assertEqual(fh.read(), "{broken")


class Trials(unittest.TestCase):
    TRIAL = {"id": "t", "status": "running", "since": "2026-12-22", "metrics": ["fleet_findings_per_kloc", "unit_cost"],
             "sample": {"kind": "merged_units", "by": "built", "build_model": "claude-opus", "need": 5}}

    def test_a_unit_built_after_the_change_on_another_model_is_in_neither_group(self):
        rows = [row(1, "2026-12-21", "claude-sonnet-5-5"), row(2, "2026-12-23"), row(3, "2026-12-23", "claude-sonnet-5-6")]
        before, after = measure.groups(rows, self.TRIAL)
        self.assertEqual([r["unit"] for r in before + after], ["iss-1/U1", "iss-2/U1"])

    def test_an_effort_trial_compares_with_the_units_since_the_last_change(self):
        trial = {"since": "2026-12-28", "sample": {"kind": "merged_units", "by": "built", "before_since": "2026-12-22",
                                                   "build_effort": "medium"}}
        rows = [row(1, "2026-12-20"), row(2, "2026-12-23"), row(3, "2026-12-29", build_effort="high"),
                row(4, "2026-12-29", build_effort="medium")]
        before, after = measure.groups(rows, trial)
        self.assertEqual([r["unit"] for r in before + after], ["iss-2/U1", "iss-4/U1"])

    def test_a_wait_over_a_day_off_says_nothing_of_the_time_to_merge(self):
        at = lambda day, wait: {"merged": f"2026-12-{day}T18:00:00Z", "pr_to_merge_hours": wait}
        with mock.patch.object(support, "load", lambda path: {"days_off": ["2026-12-25"]}):
            for r, want in ((at(25, 1), None), (at(27, 60), None), (at(27, 3), 3), (at(23, 3), 3)):
                self.assertEqual(measure.value(r, "pr_to_merge_hours"), want, r)

    def test_a_difference_is_clear_only_when_enough_units_show_it(self):
        old = [row(n, "2026-12-20", fleet_findings=8 + n % 2) for n in range(6)]
        new = [row(n, "2026-12-23", fleet_findings=1 + n % 2) for n in range(10, 16)]
        got = measure.compare(old + new, self.TRIAL, {})["metrics"]
        self.assertEqual(got["fleet_findings_per_kloc"]["before"], 8.5)
        self.assertTrue(got["fleet_findings_per_kloc"]["clear"])
        self.assertFalse(got["unit_cost"]["clear"])
        few = measure.compare(old + new[:2], self.TRIAL, {})["metrics"]["fleet_findings_per_kloc"]
        self.assertEqual((few["range"], few["clear"]), (None, False))

    def test_a_trial_is_announced_once_when_its_sample_fills(self):
        at = lambda n: measure.sample("", self.TRIAL, [row(i, "2026-12-23") for i in range(n)], {})
        self.assertEqual(len(measure.newly_ready({"t": at(4)}, {"t": at(5)})), 1)
        self.assertEqual(measure.newly_ready({"t": at(5)}, {"t": at(6)}), [])
        self.assertEqual(measure.newly_ready({"t": at(3)}, {"t": at(4)}), [])

    def test_a_shadow_trial_counts_its_track_and_its_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            entry = lambda gate, result, at="2026-12-23": json.dumps(
                {"at": at, "gate": gate, "unit": "U1", "result": result}) + "\n"
            for task, text in (("a", entry("g", "pass") + entry("g", "fail")), ("b", entry("g", "pass")),
                               ("c", entry("g", "fail", "2026-12-01") + entry("other", "fail"))):
                os.makedirs(os.path.join(tmp, task))
                with open(os.path.join(tmp, task, "shadow-gates.jsonl"), "w") as fh:
                    fh.write(text)
            tracks = {os.path.join(tmp, t): {"track": k} for t, k in (("a", "fix"), ("b", "change"), ("c", "fix"))}
            trial = {"since": "2026-12-22", "sample": {"gate": "g", "track": "fix", "per": "task"}}
            self.assertEqual(measure.shadow_sample(tmp, trial, tracks), (1, 1))

    def test_a_tasks_trial_counts_closed_tasks_started_since_with_enough_units(self):
        trial = {"since": "2026-12-22", "sample": {"kind": "tasks", "min_units": 1, "tracks": ["change"]}}
        st = lambda at="2026-12-23", stage="closed", track="change": {"history": [{"at": at}], "stage": stage,
                                                                       "track": track}
        tasks = {"/r/iss-1": st(), "/r/iss-2": st("2026-12-01"), "/r/iss-3": st(stage="units"), "/r/iss-4": st(track="fix"),
                 "/r/iss-9": st()}
        self.assertEqual(measure.tasks_sample([row(n, "2026-12-23") for n in range(1, 5)], trial, tasks), ["iss-1"])

    def test_every_configured_trial_can_be_counted_and_compared(self):
        seen = set()
        with tempfile.TemporaryDirectory() as tmp:
            for t in support.load(measure.TRIALS)["trials"]:
                self.assertNotIn(t["id"], seen)
                seen.add(t["id"])
                self.assertIn(t["status"], ("running", "proposed", "judged"))
                self.assertTrue(t["question"] and t["decide"])
                s = t["sample"]
                if s["kind"] != "manual":
                    self.assertRegex(t["since"], re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$"))
                measure.sample(tmp, t, [], {})
                full = row(1, "2026-12-01", **{k: 1 for k in t.get("metrics", []) if k not in measure.RATIOS
                                              and not k.endswith("_cost")}, repeat_full_cost=1, repeat_delta_cost=1)
                for name in t.get("metrics", []):
                    self.assertIsNotNone(measure.metric([full], name), f"{t['id']}: {name}")


class Hook(unittest.TestCase):
    def test_a_failed_measurement_is_printed_and_never_raised(self):
        for run in (mock.Mock(side_effect=subprocess.TimeoutExpired("measure", 1)),
                    mock.Mock(return_value=mock.Mock(returncode=1, stdout="", stderr="boom"))):
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"DELIVERY_CLOSEDLOOP_SYNC": "1"}), contextlib.redirect_stdout(out), \
                    mock.patch.object(transition.subprocess, "run", run):
                transition.measure_units("/r/iss-1")
            self.assertIn("NOT MEASURED", out.getvalue())
            self.assertEqual(run.call_args[0][0][-1], "/r")


if __name__ == "__main__":
    unittest.main()
