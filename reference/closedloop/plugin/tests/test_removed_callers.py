"""scripts/gates/removed-callers: a unit is not ready while the target branch gained a use of what it removes since
its base (ISS-10 U3, ejected from the merge queue twice for typecheck)."""
import json
import os
import subprocess
import tempfile
import unittest

TESTS = os.path.dirname(os.path.abspath(__file__))
GATE = os.path.join(os.path.dirname(TESTS), "scripts", "gates", "removed-callers")
ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
           GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)

SCHEMA = "model Org {\n  id String @id\n  mirrors Mirror[]\n}\n\nmodel Mirror {\n  id String @id\n}\n"
IGNORED = "model Org {\n  id String @id\n  mirrors Mirror[] @ignore\n}\n\nmodel Mirror {\n  id String @id\n  @@ignore\n}\n"


def git(cwd, *argv):
    return subprocess.run(["git", "-C", cwd, *argv], check=True, capture_output=True, text=True, env=ENV).stdout.strip()


def write(root, files):
    for path, text in files.items():
        full = os.path.join(root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as fh:
            fh.write(text)


class RemovedCallers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = os.path.realpath(self.tmp.name)
        self.origin, self.main, self.wt = (os.path.join(t, n) for n in ("origin.git", "main", "wt"))
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True, env=ENV)
        subprocess.run(["git", "clone", "-q", self.origin, self.main], check=True, env=ENV, capture_output=True)
        git(self.main, "checkout", "-q", "-b", "main")
        write(self.main, {"db/schema.prisma": SCHEMA, "src/old.ts": "export function legacyThing() {}\n",
                          "src/keep.ts": "export const kept = 1\n", "src/button/index.tsx": "const b = 1\n",
                          "src/user.ts": "import { legacyThing } from './old'\nlegacyThing()\n"})
        git(self.main, "add", "-A")
        git(self.main, "commit", "-q", "-m", "base")
        git(self.main, "push", "-q", "origin", "main")
        self.base = git(self.main, "rev-parse", "HEAD")
        subprocess.run(["git", "clone", "-q", self.origin, self.wt], check=True, env=ENV, capture_output=True)
        git(self.wt, "checkout", "-q", "-b", "unit")
        os.remove(os.path.join(self.wt, "src", "old.ts"))
        os.remove(os.path.join(self.wt, "src", "button", "index.tsx"))
        write(self.wt, {"db/schema.prisma": IGNORED, "src/user.ts": "export const done = true\n",
                        "src/keep.ts": "export const renamed = 1\n", "src/moved.ts": "export const kept = 1\n"})
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-q", "-m", "unit removes")
        self.task = os.path.join(t, "task")
        self.unit = {"id": "U1", "status": "merge", "worktree": self.wt, "base": self.base}
        self.save()

    def tearDown(self):
        self.tmp.cleanup()

    def save(self):
        os.makedirs(self.task, exist_ok=True)
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump({"task_id": "T", "units": [self.unit]}, fh)

    def main_gains(self, files):
        write(self.main, files)
        git(self.main, "add", "-A")
        git(self.main, "commit", "-q", "-m", "another task")
        git(self.main, "push", "-q", "origin", "main")

    def gate(self):
        p = subprocess.run([GATE, "--task-dir", self.task, "--unit", "U1"], capture_output=True, text=True, env=ENV)
        return p.returncode, p.stdout + p.stderr

    def test_a_caller_main_gained_after_the_base_is_found_and_old_or_moved_uses_are_not(self):
        code, out = self.gate()
        self.assertEqual(code, 0, out)
        self.assertIn("none of", out)
        # main touches a file without adding a use, and adds a use of a name the unit only moved
        self.main_gains({"src/other.ts": "export const kept2 = 1 // Mirror docs\n// Mirror\n",
                         "src/uses-kept.ts": "import { kept } from './keep'\nkept\n"})
        git(self.main, "rm", "-q", "src/other.ts")
        git(self.main, "commit", "-q", "-m", "drop")
        git(self.main, "push", "-q", "origin", "main")
        code, out = self.gate()
        self.assertEqual(code, 0, out)
        self.main_gains({"tests/mirror.test.ts": "await prisma.mirror.findMany()\nconst m: Mirror = x\n",
                         "src/late.ts": "import { legacyThing } from '../src/old'\n",
                         "src/org.ts": "org.mirrors.length\n"})
        code, out = self.gate()
        self.assertEqual(code, 1, out)
        self.assertIn("tests/mirror.test.ts on origin/main gained uses of Mirror, mirror", out)
        self.assertIn("src/late.ts on origin/main gained uses of legacyThing, module src/old.ts", out)
        self.assertIn("src/org.ts on origin/main gained uses of mirrors", out)
        self.assertIn("rebase the unit onto origin/main", out)
        self.unit["status"] = "merged"
        self.save()
        self.assertEqual(self.gate()[0], 0, "a merged unit passes")

    def test_a_deleted_module_matches_only_as_a_whole_path_segment(self):
        # The unit deletes src/button/index.tsx: './icon-button' is another module, './button/index.js' is it.
        self.main_gains({"src/icon.ts": "import { IconButton } from './icon-button'\n"})
        code, out = self.gate()
        self.assertEqual(code, 0, out)
        self.main_gains({"src/form.ts": "import B from './button'\n",
                         "src/page.ts": "import B from './button/index.js'\n"})
        code, out = self.gate()
        self.assertEqual(code, 1, out)
        self.assertIn("src/form.ts on origin/main gained uses of module src/button/index.tsx", out)
        self.assertIn("src/page.ts on origin/main gained uses of module src/button/index.tsx", out)
        self.assertNotIn("src/icon.ts", out)


if __name__ == "__main__":
    unittest.main()
