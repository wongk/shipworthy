"""transition.py human-merged: the human merged a unit's PR before the loop's merge route reached it (ISS-10 U3,
merged from polish with an unreviewed 2-line test fix). Facts come from gh and git; merge-verify is waived at that
head only, and merged -> reconciled then passes it."""
import json
import os
import subprocess
import sys
import unittest

TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(TESTS), "scripts"))
sys.path.insert(0, TESTS)
from test_transition import Base, executable  # noqa: E402

ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
           GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
GH = '#!/bin/sh\necho "$FAKE_PR_VIEW"\n'


def git(cwd, *argv):
    return subprocess.run(["git", "-C", cwd, *argv], check=True, capture_output=True, text=True, env=ENV).stdout.strip()


class HumanMerged(Base):
    def setUp(self):
        super().setUp()
        root = os.path.realpath(self.tmp.name)
        origin, self.wt = os.path.join(root, "origin.git"), os.path.join(root, "wt")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", origin], check=True, env=ENV)
        subprocess.run(["git", "clone", "-q", origin, self.wt], check=True, env=ENV, capture_output=True)
        git(self.wt, "checkout", "-q", "-b", "main")
        open(os.path.join(self.wt, "a.ts"), "w").write("export const a = 1\n")
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-q", "-m", "base")
        git(self.wt, "push", "-q", "origin", "main")
        self.base = git(self.wt, "rev-parse", "HEAD")
        git(self.wt, "checkout", "-q", "-b", "unit")
        open(os.path.join(self.wt, "a.ts"), "w").write("export const a = 2\n")
        git(self.wt, "commit", "-qam", "build")
        self.reviewed = git(self.wt, "rev-parse", "HEAD")
        open(os.path.join(self.wt, "a.test.ts"), "w").write("test('a')\n")
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-q", "-m", "polish: the low finding")
        self.head = git(self.wt, "rev-parse", "HEAD")
        git(self.wt, "checkout", "-q", "main")
        git(self.wt, "merge", "-q", "--squash", "unit")
        git(self.wt, "commit", "-q", "-m", "squash (#7)")
        self.merge = git(self.wt, "rev-parse", "HEAD")
        git(self.wt, "push", "-q", "origin", "main")
        git(self.wt, "checkout", "-q", "unit")
        self.init(track="change")
        st = self.state()
        st["stage"] = "units"
        st["units"] = [{"id": "U1", "title": "t", "status": "polish", "depends_on": [], "parked_from": None,
                        "branch": "unit", "worktree": self.wt, "pr": "7", "base": self.base, "head": self.reviewed,
                        "reviewed_patch": None, "merge_commit": None, "churn": 0, "rework_rounds": 0, "gates": {}}]
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(st, fh)
        os.makedirs(os.path.join(self.task, "units", "U1"))
        with open(os.path.join(self.task, "units", "U1", "review.json"), "w") as fh:
            json.dump({"commit": self.reviewed, "verdict": "approve", "findings": []}, fh)
        os.environ["DELIVERY_GH"] = executable(os.path.join(root, "bin", "gh"), GH)
        self.view(state="OPEN")

    def tearDown(self):
        for k in ("DELIVERY_GH", "FAKE_PR_VIEW", "DELIVERY_ROLE"):
            os.environ.pop(k, None)
        super().tearDown()

    def view(self, **over):
        doc = {"state": "MERGED", "mergeCommit": {"oid": self.merge}, "headRefOid": self.head,
               "mergedBy": {"login": "kris"}}
        doc.update(over)
        os.environ["FAKE_PR_VIEW"] = json.dumps(doc)

    def test_a_pr_the_human_merged_at_polish_is_recorded_from_github_with_its_unreviewed_files(self):
        code, out = self.run_t("human-merged", self.task, "--unit", "U1", "--reason", "Kris: do not re-review")
        self.assertEqual(code, 1)
        self.assertIn("is OPEN, not MERGED", out)
        self.view(headRefOid=self.reviewed)
        code, out = self.run_t("human-merged", self.task, "--unit", "U1", "--reason", "r")
        self.assertIn("the record would describe another commit", out)
        self.view(mergeCommit={"oid": self.reviewed})
        code, out = self.run_t("human-merged", self.task, "--unit", "U1", "--reason", "r")
        self.assertIn("is not on origin/main", out)
        self.view()
        os.environ["DELIVERY_ROLE"] = "implementer"
        code, out = self.run_t("human-merged", self.task, "--unit", "U1", "--reason", "r")
        self.assertIn("may not run it", out)
        os.environ.pop("DELIVERY_ROLE")
        code, out = self.run_t("human-merged", self.task, "--unit", "U1", "--reason", "Kris: do not re-review")
        self.assertEqual(code, 0, out)
        self.assertIn(f"merged by kris at polish; unreviewed after {self.reviewed[:12]}: a.test.ts", out)
        st = self.state()
        (u,) = st["units"]
        self.assertEqual((u["status"], u["merge_commit"], u["head"]), ("merged", self.merge, self.head))
        (w,) = st["waivers"]
        self.assertEqual((w["gate"], w["unit"], w["commit"], w["by"]), ("merge-verify", "U1", self.head,
                                                                        "kris (merged the PR)"))
        self.assertEqual(st["history"][-1]["human_merge"]["unreviewed"], ["a.test.ts"])
        code, out = self.run_t("human-merged", self.task, "--unit", "U1", "--reason", "r")
        self.assertIn("is merged", out, "recorded once")
        # merged -> reconciled runs merge-verify, which the waiver at this head answers
        self.set_config(enabled=["record-valid", "units-done", "merge-verify"], steps={"merged": ["merge-verify"]})
        open(os.path.join(self.gates, "merge-verify"), "w").write("#!/bin/sh\necho reviewed edit differs\nexit 1\n")
        os.chmod(os.path.join(self.gates, "merge-verify"), 0o755)
        code, out = self.run_t("advance", self.task, "--unit", "U1", "--to", "reconciled")
        self.assertEqual(code, 0, out)
        self.assertIn("GATE merge-verify waived", out)

    def test_a_review_of_the_merged_head_records_its_patch_for_merge_verify(self):
        review = os.path.join(self.task, "units", "U1", "review.json")
        with open(review, "w") as fh:
            json.dump({"commit": self.head, "verdict": "approve", "findings": [], "patch_hash": "sha256:abc"}, fh)
        self.view()
        code, out = self.run_t("human-merged", self.task, "--unit", "U1", "--reason", "r")
        self.assertEqual(code, 0, out)
        self.assertIn("the review covers the merged head", out)
        st = self.state()
        self.assertEqual((st["units"][0]["reviewed_patch"], st["waivers"]), ("sha256:abc", []))

    def test_a_review_of_the_merged_head_without_its_patch_waives_merge_verify(self):
        review = os.path.join(self.task, "units", "U1", "review.json")
        with open(review, "w") as fh:
            json.dump({"commit": self.head, "verdict": "approve", "findings": []}, fh)
        self.view()
        code, out = self.run_t("human-merged", self.task, "--unit", "U1", "--reason", "r")
        self.assertEqual(code, 0, out)
        self.assertIn("its patch cannot be read", out)
        st = self.state()
        self.assertIsNone(st["units"][0]["reviewed_patch"])
        (w,) = st["waivers"]
        self.assertEqual((w["gate"], w["commit"]), ("merge-verify", self.head))


if __name__ == "__main__":
    unittest.main()
