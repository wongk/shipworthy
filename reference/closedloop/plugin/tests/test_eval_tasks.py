"""Schema test for evals/tasks.json (step 5, 5.3): every trap task points at a test that exists."""
import json
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TASKS = os.path.join(ROOT, "evals", "tasks.json")
FIELDS = {"id", "kind", "step", "inputs", "command", "expected"}


def test_ids():
    """Every unittest id under tests/, as `python3 -m unittest discover -s tests` names them."""
    ids = set()

    def walk(suite):
        for t in suite:
            if isinstance(t, unittest.TestSuite):
                walk(t)
            else:
                ids.add(t.id())
    walk(unittest.TestLoader().discover(os.path.join(ROOT, "tests"), top_level_dir=os.path.join(ROOT, "tests")))
    return ids


class EvalTasks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(TASKS) as fh:
            cls.tasks = json.load(fh)["tasks"]

    def test_fields(self):
        ids = [t["id"] for t in self.tasks]
        self.assertEqual(len(ids), len(set(ids)), "duplicate task ids")
        for t in self.tasks:
            self.assertLessEqual(FIELDS, set(t), t["id"])
            self.assertIn(t["kind"], ("regression", "trap"), t["id"])
            self.assertIsInstance(t["step"], int, t["id"])
            self.assertIsInstance(t["inputs"], dict, t["id"])
            self.assertIsInstance(t["expected"], dict, t["id"])
            if t["kind"] == "regression":
                self.assertIn(t["step"], (3, 4), t["id"])
                self.assertTrue(t["command"], t["id"])
        self.assertTrue(any(t["kind"] == "regression" and t["step"] == 3 for t in self.tasks))
        self.assertTrue(any(t["kind"] == "regression" and t["step"] == 4 for t in self.tasks))

    def test_every_trap_points_at_an_existing_test(self):
        known = test_ids()
        for t in (t for t in self.tasks if t["kind"] == "trap" and not t.get("pending")):
            self.assertIn(t["test"], known, f"{t['id']} points at a test that does not exist")
            self.assertIn(t["test"], t["command"], t["id"])

    def test_pending_traps(self):
        pending = [t for t in self.tasks if t["kind"] == "trap" and t.get("pending")]
        for t in pending:
            self.assertIsNone(t["test"], f"{t['id']} is pending yet names a test")
        if pending:
            self.skipTest(f"{len(pending)} trap(s) without a test yet: " + ", ".join(t["id"] for t in pending))


if __name__ == "__main__":
    unittest.main()
