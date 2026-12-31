"""Tests for the build and hygiene gates: bootstrap-assert, quality, scope-check, tamper-check, size-budget,
fail-proof. Each gate gets a clean fixture that passes, every evals/step-4-delivery.md 4.1 trap (exit 1), and an
uncomputable case (exit 3). Run: python3 -m unittest discover -s tests"""
import importlib.machinery
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATES = os.path.join(ROOT, "scripts", "gates")

FAKE_RUNNER = r'''#!/usr/bin/env python3
"""Fake pnpm/npx: answers biome, typecheck, the repo's test picks and vitest from markers in the worktree, and
`prisma migrate status` from FAKE_MIGRATE_STATUS (pending | error | unset: up to date)."""
import json
import os
import subprocess
import sys
import time

args = sys.argv[1:]
cwd = os.getcwd()
if "--dir" in args:
    cwd = os.path.join(cwd, args[args.index("--dir") + 1])
if os.environ.get("FAKE_RUNNER_LOG"):
    with open(os.environ["FAKE_RUNNER_LOG"], "a") as fh:
        fh.write(cwd + " " + " ".join(args) + "\n")


def read(p):
    try:
        with open(os.path.join(cwd, p)) as fh:
            return fh.read()
    except OSError:
        return ""


def tree():
    for d, dirs, files in os.walk(cwd):
        dirs[:] = [x for x in dirs if x not in (".git", "node_modules")]
        for f in files:
            yield read(os.path.relpath(os.path.join(d, f), cwd))


if args[:4] == ["exec", "prisma", "migrate", "status"]:
    status = os.environ.get("FAKE_MIGRATE_STATUS")
    if status == "pending":
        print("3 migrations found in prisma/migrations\nFollowing migration have not yet been applied:\n"
              "20261209000000_add_issue_number\n\nTo apply migrations in production run prisma migrate deploy.")
        sys.exit(1)
    if status == "error":
        print("Error: P1001: Can't reach database server at `localhost:5432`")
        sys.exit(1)
    print("3 migrations found in prisma/migrations\n\nDatabase schema is up to date!")
    sys.exit(0)
if "typecheck:affected" in args:
    if any("TYPE_ERROR" in t for t in tree()):
        print("pkg/src/math.ts(2,3): error TS2322: Type 'string' is not assignable to type 'number'.")
        sys.exit(2)
    print("typecheck ok")
    sys.exit(0)
if "biome" in args:
    files = [a for a in args[args.index("check") + 1:] if not a.startswith("-")]
    with open(os.path.join(cwd, ".biome-args"), "w") as fh:
        fh.write("\n".join(files))
    bad = [f for f in files if "BIOME_ERROR" in read(f)]
    for f in bad:
        print(f + ":1:1 lint/suspicious/noDebugger")
    sys.exit(1 if bad else 0)
if "e2e:host" in args and "--project=auth" in args:  # the host runner refuses a Clerk-gated project
    print("e2e:host serves chromium and local-trusted only; run: e2e/run-containerized.sh -- --project=auth")
    sys.exit(2)
if "playwright" in args or "e2e:host" in args:  # one spec: red while the production file carries a mutant
    mutant = "MUTANT" in read("pkg/src/math.ts")
    print("Running 1 test using 1 worker")
    if mutant:  # "CRASH": the mutant breaks the page, which times out asserting nothing
        print("    TimeoutError: page.goto: Timeout 30000ms exceeded." if "CRASH" in read("pkg/src/math.ts")
              else "    Error: expect(received).toBe(expected) // Object.is equality")
    print("  1 failed" if mutant else "  1 passed (1.2s)")
    sys.exit(1 if mutant else 0)
if "scripts/verify.ts" in args:
    print("pnpm check:gates")
    sys.exit(0)
if args == ["check:gates"]:
    sys.exit(1 if os.environ.get("FAKE_CHECK") else 0)
if args and args[0] == "--import" and any(a.endswith("tests_since.mjs") for a in args):  # the repo's picks since a commit
    mode = os.environ.get("FAKE_TESTS")
    if mode == "cannot":
        print("cannot pick the tests")
        sys.exit(4)
    if mode == "docker":
        print("Docker is not running, and these tests need a database, so nothing was built and there is no proof.")
        sys.exit(1)
    commit, *again = args[3:]
    diff = subprocess.run(["git", "diff", "--name-only", commit, "HEAD", "--", "pkg"], capture_output=True, text=True)
    changed = diff.stdout.split()
    files = subprocess.run(["git", "ls-files", "pkg/*.test.ts"], capture_output=True, text=True).stdout.split()
    if not any(f.endswith(".ts") and ".test." not in f for f in changed):  # a changed source file reaches every test
        files = [f for f in files if f in changed or f in again]
    bad, report = [], os.path.abspath(sys.argv[0]) + ".report-0.json"
    run = ["pnpm", "--dir", "pkg", *(["exec", "tsx", "--test"] if mode == "node" else ["run", "test"])]
    argv = [*run, "--reporter=json", "--outputFile=" + report, *(os.path.join(cwd, f) for f in files)]
    print("$ NODE_ENV='test' DATABASE_URL='postgresql://gone' " + " ".join(argv))
    print("$ vitest run --reporter=json " + " ".join(files), flush=True)
    if mode == "node":
        bad = [f for f in files if "RED" in read(f)]
    elif files:
        subprocess.run(argv)
        with open(report) as fh:
            bad = [os.path.relpath(r["name"], cwd) for r in json.load(fh)["testResults"] if r["status"] == "failed"]
        os.remove(report)
    skipped = ["pkg/src/skipped.test.ts"] if mode == "skipped" else []
    print(f"Tests since {commit}: {len(files)} files, {len(bad)} failed, {len(skipped)} not run")
    if bad or skipped:
        print("\nNot proven:\n" + "\n".join(["- failed " + f for f in bad] + [
            "- not run " + f + " (every test in it was skipped here)" for f in skipped]))
    print("Total test proof time: 1s")
    sys.exit(1 if bad or skipped else 0)
if "--test" in args:  # node's own runner: an exit code, no JSON
    red = [a for a in args if ".test." in a and "RED" in read(a)]
    print("not ok 1 - adds" if red else "ok 1 - adds")
    sys.exit(1 if red else 0)
if "vitest" in args or args[2:4] == ["run", "test"]:
    if "--leave" in args:
        with open(os.path.join(cwd, "pkg/src/math.test.ts"), "a") as fh:
            fh.write("// left behind\n")
    files = [a for a in args if ".test." in a]
    once = os.path.abspath(sys.argv[0]) + ".failed-once"

    def red(f):  # "CROWDED" fails only beside another test file; "ONCE" fails only the first run
        text = read(f)
        return "RED" in text or ("CROWDED" in text and len(files) > 1) or ("ONCE" in text and not os.path.exists(once))

    # "SLOW" is over its limit unless the run raises it; "HUNG" is over any limit; "LATE" then fails an assertion
    limit = next((int(a.split("=", 1)[1]) for a in args if a.startswith("--testTimeout=")), 5000)
    marks = {f: read(f) + (read(os.path.join(os.path.dirname(f), "dep.ts")) if "./dep" in read(f) else "") for f in files}
    over = {f: "HUNG" in marks[f] or ("JAMMED" in marks[f] and len(files) > 1) or ("SLOW" in marks[f] and limit < 8000) for f in files}
    was_red = {f: red(f) or over[f] or "LATE" in marks[f] for f in files}
    if any("ONCE" in read(f) for f in files):
        open(once, "w").close()
    report = next((a.split("=", 1)[1] for a in args if a.startswith("--outputFile=")), None)
    if report:  # `--reporter=json`: "RED" fails test "adds", "NEWRED" also fails "new case"
        results = [{"name": os.path.join(cwd, f), "status": "failed" if was_red[f] else "passed",
                    "assertionResults": [{"fullName": "adds", "status": "failed" if was_red[f] else "passed",
                                          "failureMessages": [f"Error: Test timed out in {limit}ms.\\nIf this is"
                                                              if over[f] else "AssertionError"] if was_red[f] else []},
                                         {"fullName": "new case",
                                          "status": "failed" if "NEWRED" in read(f) else "passed"}]}
                   for f in files]
        with open(report, "w") as fh:
            json.dump({"testResults": results}, fh)
        sys.exit(1 if any(r["status"] == "failed" for r in results) else 0)
    pattern = args[args.index("-t") + 1] if "-t" in args else None
    if pattern == "nomatch":
        print(" \x1b[2m Test Files \x1b[22m \x1b[33m1 skipped\x1b[39m (1)")
        print("\x1b[2m      Tests \x1b[22m \x1b[33m0 passed\x1b[39m\x1b[2m | \x1b[22m2 skipped (2)")
        sys.exit(0)
    if any(was_red.values()) or "MUTANT" in read("pkg/src/math.ts"):
        for f in files:
            if was_red[f]:
                print(" \x1b[31mFAIL\x1b[39m  " + f + " > adds")
        if any(over.values()):
            print("Error: Test timed out in 5000ms.")
        if "CRASH" in read("pkg/src/math.ts"):  # the mutant breaks the module: the test errors, asserting nothing
            print("TypeError: Cannot read properties of undefined (reading 'x')")
        else:
            print("AssertionError: expected 3 to be 2 // Object.is equality")
        print(" \x1b[2m Test Files \x1b[22m \x1b[1m\x1b[31m1 failed\x1b[39m\x1b[22m (1)")
        print("\x1b[2m      Tests \x1b[22m \x1b[1m\x1b[31m1 failed\x1b[39m\x1b[22m\x1b[2m | \x1b[22m\x1b[33m1 skipped\x1b[39m (2)")
        sys.exit(1)
    print(" \x1b[2m Test Files \x1b[22m \x1b[1m\x1b[32m1 passed\x1b[39m\x1b[22m (1)")
    print("\x1b[2m      Tests \x1b[22m \x1b[1m\x1b[32m1 passed\x1b[39m\x1b[22m\x1b[2m | \x1b[22m\x1b[33m1 skipped\x1b[39m (2)")
    sys.exit(0)
print("fake runner: unhandled", args)
sys.exit(99)
'''

MATH = "export function add(a: number, b: number) {\n  return a + b;\n}\n"
MATH_TEST = ('import { expect, it } from "vitest";\nimport { add } from "./math";\n\n'
             'it("adds", () => {\n  expect(add(1, 2)).toBe(3);\n});\n')
DOUBLE = "export function double(x: number) { return add(x, x); }"
DOUBLE_TEST = 'it("doubles", () => {\n  expect(double(2)).toBe(4);\n});\n'


class GateCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.wt = os.path.join(root, "wt")
        self.task = os.path.join(root, "task")
        self.bin = os.path.join(root, "bin")
        for d in (self.wt, self.task, self.bin):
            os.makedirs(d)
        for name in ("pnpm", "npx", "node"):
            path = os.path.join(self.bin, name)
            with open(path, "w") as fh:
                fh.write(FAKE_RUNNER)
            os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        self.env = dict(os.environ, PATH=self.bin + os.pathsep + os.environ["PATH"],
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
        for var in ("FAKE_TESTS", "FAKE_CHECK", "FAKE_MIGRATE_STATUS", "FAKE_RUNNER_LOG", "DELIVERY_ROLE"):
            self.env.pop(var, None)
        self.env.pop("DELIVERY_MAIN_CHECKOUT", None)
        self.git("init", "-q", "-b", "main")
        self.files({
            ".gitignore": "node_modules/\n.env*\npackages/database/generated/\n.biome-args\n",
            "package.json": '{"name": "root", "private": true}\n',
            "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
            "tsconfig.json": "{}\n",
            "pkg/package.json": '{"name": "pkg", "devDependencies": {"vitest": "1.0.0"}}\n',
            "pkg/src/math.ts": MATH,
            "pkg/src/math.test.ts": MATH_TEST,
            "pkg/src/__snapshots__/math.test.ts.snap": "exports[`adds 1`] = `3`;\n",
            "pkg/src/fixtures/input.json": '{"a": 1}\n',
            "pkg/src/golden/out.txt": "3\n",
            "docs/notes.md": "notes\n",
            "scripts/lint/run-test-proof.ts": "// the repo's proof command\n",
            "packages/database/prisma/schema.prisma": "datasource db {\n  provider = \"postgresql\"\n}\n",
        })
        self.base = self.commit("base")
        self.brief = {
            "task_id": "T1", "unit_id": "U1", "role": "implementer", "track": "fix", "goal": "double",
            "base_commit": self.base, "acceptance_criteria": ["AC-1: doubles a number"], "read_first": [],
            "files_in_scope": ["pkg/src/**"], "out_of_scope": [], "constraints": [], "output_skeleton": "s",
        }
        self.verdict = {
            "task_id": "T1", "unit_id": "U1", "status": "done", "commit": self.base, "summary": "s",
            "criteria": [], "deviations": [], "scope_widenings": [], "test_edits": [], "assumptions": [],
            "questions": [], "disputes": [], "followups": [],
        }
        self.proofs = {"task_id": "T1", "unit_id": "U1", "commit": self.base, "proofs": []}

    def tearDown(self):
        self.tmp.cleanup()

    def fresh(self, i):
        """A new fixture for every subtest after the first."""
        if i:
            self.tearDown()
            self.setUp()

    def git(self, *args):
        out = subprocess.run(["git", "-C", self.wt, *args], env=self.env, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def files(self, mapping):
        for rel, text in mapping.items():
            path = os.path.join(self.wt, rel)
            if text is None:
                os.remove(path)
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(text)

    def read(self, rel):
        with open(os.path.join(self.wt, rel)) as fh:
            return fh.read()

    def commit(self, msg="change", mapping=None):
        if mapping:
            self.files(mapping)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", msg)
        return self.git("rev-parse", "HEAD").strip()

    def clean_change(self):
        """The unit's change: a production function and a test for it."""
        return self.commit("double", {
            "pkg/src/math.ts": MATH + DOUBLE + "\n",
            "pkg/src/math.test.ts": MATH_TEST.replace('import { add } from "./math";',
                                                      'import { add, double } from "./math";')
            + "\n" + DOUBLE_TEST,
        })

    def gate(self, name, base=None, docs=("brief", "verdict", "proofs"), status=None, pr=None, waivers=(), **env):
        state = {"waivers": list(waivers), "units": [{"id": "U1", "worktree": self.wt, "base": base or self.base,
                            "head": self.git("rev-parse", "HEAD").strip(), **({"status": status} if status else {}),
                            **({"pr": pr} if pr else {})}]}
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump(state, fh)
        unit_dir = os.path.join(self.task, "units", "U1")
        os.makedirs(unit_dir, exist_ok=True)
        for kind in ("brief", "verdict", "proofs"):
            path = os.path.join(unit_dir, f"{kind}.json")
            if kind in docs:
                with open(path, "w") as fh:
                    json.dump(getattr(self, kind), fh)
            elif os.path.exists(path):
                os.remove(path)
        out = subprocess.run([os.path.join(GATES, name), "--task-dir", self.task, "--unit", "U1"],
                             env=dict(self.env, **env), capture_output=True, text=True, timeout=120)
        return out.returncode, out.stdout + out.stderr

    def assertGate(self, name, code, **kw):
        got, out = self.gate(name, **kw)
        self.assertEqual(got, code, out)
        return out


class BootstrapAssertTests(GateCase):
    def setUp(self):
        super().setUp()
        self.main = os.path.join(self.tmp.name, "main")
        self.populate(self.main, 20)
        self.populate(self.wt, 20)
        self.env["DELIVERY_MAIN_CHECKOUT"] = self.main

    def populate(self, root, n):
        for i in range(n):
            os.makedirs(os.path.join(root, "node_modules", ".pnpm", f"pkg{i}@1.0.0"), exist_ok=True)
        for f in ("apps/app/.env.local", "packages/database/.env"):
            os.makedirs(os.path.dirname(os.path.join(root, f)), exist_ok=True)
            with open(os.path.join(root, f), "w") as fh:
                fh.write("X=1\n")
        os.makedirs(os.path.join(root, "packages/database/generated/client"), exist_ok=True)

    def test_clean_worktree_passes(self):
        out = self.assertGate("bootstrap-assert", 0)
        self.assertIn("20/20", out)

    def test_pnpm_far_below_main_fails(self):
        import shutil
        shutil.rmtree(os.path.join(self.wt, "node_modules"))
        self.populate(self.wt, 5)
        self.assertIn("5 of the main checkout's 20", self.assertGate("bootstrap-assert", 1))

    def test_missing_env_file_fails(self):
        os.remove(os.path.join(self.wt, "packages/database/.env"))
        self.assertIn("missing packages/database/.env", self.assertGate("bootstrap-assert", 1))

    def test_no_generated_prisma_client_fails(self):
        import shutil
        shutil.rmtree(os.path.join(self.wt, "packages/database/generated"))
        self.assertIn("Prisma client", self.assertGate("bootstrap-assert", 1))

    def test_uncommitted_change_fails(self):
        self.files({"pkg/src/math.ts": MATH + "// wip\n"})
        self.assertIn("uncommitted", self.assertGate("bootstrap-assert", 1))

    def test_main_checkout_without_deps_is_uncomputable(self):
        self.env["DELIVERY_MAIN_CHECKOUT"] = os.path.join(self.tmp.name, "nowhere")
        self.assertGate("bootstrap-assert", 3)


class QualityTests(GateCase):
    def test_clean_change_passes(self):
        self.clean_change()
        out = self.assertGate("quality", 0)
        self.assertIn("1 test file(s)", out)
        self.assertEqual(sorted(self.read(".biome-args").split()), ["pkg/src/math.test.ts", "pkg/src/math.ts"])

    def test_type_error_in_changed_file_fails(self):
        self.commit("bad type", {"pkg/src/math.ts": MATH + 'export const n: number = "s"; // TYPE_ERROR\n'})
        out = self.assertGate("quality", 1)
        self.assertIn("typecheck: failed", out)
        self.assertIn("TS2322", out)

    def test_biome_error_in_changed_file_fails(self):
        self.commit("lint", {"pkg/src/math.ts": MATH + "debugger; // BIOME_ERROR\n"})
        out = self.assertGate("quality", 1)
        self.assertIn("biome: failed", out)
        self.assertIn("noDebugger", out)

    def test_red_related_test_fails(self):
        self.commit("red", {"pkg/src/math.test.ts": MATH_TEST + "// RED\n"})
        out = self.assertGate("quality", 1)
        self.assertIn("tests: failed: pkg/src/math.test.ts", out)
        self.assertIn("AssertionError", out)

    def test_a_failure_the_base_shares_is_pre_existing(self):
        # ISS-13 U2: after a rebase, a test main had broken failed the unit's gate though the unit never
        # touched it. The base fails the same test, so it is reported and the gate passes.
        red = self.commit("red on main", {"pkg/src/math.test.ts": MATH_TEST + "// RED\n"})
        self.commit("double", {"pkg/src/math.ts": MATH + DOUBLE + "\n"})
        out = self.assertGate("quality", 0, base=red)
        self.assertIn("1 failure(s) pre-existing at base", out)
        self.assertIn("pkg/src/math.test.ts > adds", out)
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD").strip(), "main")

    def at_base_by_a_dead_gate(self):
        head = self.clean_change()
        gd = os.path.join(self.wt, ".git")
        with open(os.path.join(gd, "delivery-at-base.json"), "w") as fh:
            json.dump({"back": "main", "base": self.base}, fh)
        self.git("checkout", "-q", "--detach", self.base)
        return head

    def test_a_worktree_a_killed_gate_left_at_the_base_is_put_back(self):
        # ISS-19 U5: the gate was killed during the comparison, and the next role committed onto the base.
        head = self.at_base_by_a_dead_gate()
        self.assertGate("size-budget", 0)
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD").strip(), "main")
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), head)
        self.assertFalse(os.path.exists(os.path.join(self.wt, ".git", "delivery-at-base.json")))

    def test_a_commit_made_at_the_base_is_never_left_behind_silently(self):
        self.at_base_by_a_dead_gate()
        stray = self.commit("stray", {"docs/notes.md": "stray\n"})
        self.assertIn(stray[:12], self.assertGate("size-budget", 3))
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), stray)

    def test_a_terminated_quality_gate_returns_to_the_branch(self):
        red = self.commit("red on main", {"pkg/src/math.test.ts": MATH_TEST + "// RED\n"})
        self.commit("double", {"pkg/src/math.ts": MATH + DOUBLE + "\n"})
        self.gate("size-budget", base=red)  # writes the record
        slow = os.path.join(self.bin, "npx")
        for name in ("pnpm", "npx"):  # hangs only once the worktree is at the base
            with open(os.path.join(self.bin, name), "w") as fh:
                fh.write(FAKE_RUNNER.replace("args = sys.argv[1:]", "args = sys.argv[1:]\n"
                         "if subprocess.run(['git', 'symbolic-ref', '-q', 'HEAD'], capture_output=True).returncode:\n"
                         f"    open({slow + '.there'!r}, 'w').close()\n    time.sleep(60)", 1))
        p = subprocess.Popen([os.path.join(GATES, "quality"), "--task-dir", self.task, "--unit", "U1"], env=self.env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        end = time.time() + 40
        while not os.path.exists(slow + ".there") and p.poll() is None and time.time() < end:
            time.sleep(0.1)
        self.assertTrue(os.path.exists(slow + ".there"), "the gate never reached the base")
        lock = os.path.join(self.wt, ".git", "index.lock")
        open(lock, "w").close()  # another git command holds the index as the gate returns
        p.terminate()
        time.sleep(1)
        os.remove(lock)
        self.assertNotEqual(p.wait(timeout=20), 0)
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD").strip(), "main")

    def test_gates_wait_for_one_that_moves_the_worktree(self):
        import fcntl
        self.clean_change()
        with open(os.path.join(self.wt, ".git", "delivery-gates.lock"), "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                state = {"units": [{"id": "U1", "worktree": self.wt, "base": self.base}]}
                with open(os.path.join(self.task, "state.json"), "w") as out:
                    json.dump(state, out)
                p = subprocess.Popen([os.path.join(GATES, "size-budget"), "--task-dir", self.task, "--unit", "U1"],
                                     env=self.env, stdout=subprocess.PIPE, text=True)
                with self.assertRaises(subprocess.TimeoutExpired):
                    p.wait(timeout=2)
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
            self.assertIn("size ok", p.communicate(timeout=20)[0])

    def test_a_new_failure_beside_a_base_failure_still_fails(self):
        red = self.commit("red on main", {"pkg/src/math.test.ts": MATH_TEST + "// RED\n"})
        self.commit("double", {"pkg/src/math.ts": MATH + DOUBLE + "\n",
                               "pkg/src/math.test.ts": MATH_TEST + "// RED NEWRED\n"})
        out = self.assertGate("quality", 1, base=red)
        self.assertIn("tests: failed: ", out)
        self.assertNotIn("pre-existing", out)
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD").strip(), "main")

    def test_a_test_that_fails_only_beside_the_whole_set_is_flaky(self):
        # ISS-12 U1: a 25 s test with a 30 s limit timed out beside 209 other files. The base was judged on that
        # file alone and passed, so the unit was blamed for it.
        base = self.commit("slow on main", {"pkg/src/slow.test.ts": MATH_TEST + "// CROWDED\n"})
        self.commit("double", {"pkg/src/math.ts": MATH + DOUBLE + "\n"})
        out = self.assertGate("quality", 0, base=base)
        self.assertIn("1 failure(s) flaky (passed on a rerun): pkg/src/slow.test.ts", out)

    def test_a_failure_gone_on_the_rerun_is_flaky_and_named(self):
        base = self.commit("flaky on main", {"pkg/src/slow.test.ts": MATH_TEST + "// ONCE\n"})
        self.commit("double", {"pkg/src/math.ts": MATH + DOUBLE + "\n"})
        out = self.assertGate("quality", 0, base=base)
        self.assertIn("1 failure(s) flaky (passed on a rerun): pkg/src/slow.test.ts", out)

    def test_a_flaky_test_the_unit_wrote_fails(self):
        for marker in ("CROWDED", "ONCE"):
            with self.subTest(marker=marker):
                self.commit("flaky " + marker, {"pkg/src/math.ts": MATH + DOUBLE + f"// {marker}\n",
                                                "pkg/src/slow.test.ts": MATH_TEST + f"// {marker}\n"})
                self.never_judged()
                self.assertNotIn("flaky", self.assertGate("quality", 1))

    def test_a_test_the_unit_wrote_that_only_times_out_beside_the_whole_set_is_flaky(self):
        # ISS-33 U2: a test file the unit changed took 1.9 s alone and ran over 5 s beside the whole set at load 35;
        # that refused the excuse for every other failure too.
        self.commit("jammed", {"pkg/src/math.ts": MATH + DOUBLE + "\n", "pkg/src/slow.test.ts": MATH_TEST + "// JAMMED\n"})
        self.assertIn("1 failure(s) flaky (passed on a rerun): pkg/src/slow.test.ts", self.assertGate("quality", 0))

    def test_a_refused_excuse_says_why_and_names_every_failure(self):
        base = self.commit("slow on main", {"pkg/src/slow.test.ts": MATH_TEST + "// CROWDED\n"})
        self.commit("break", {"pkg/src/math.ts": MATH + DOUBLE + "\n", "pkg/src/math.test.ts": MATH_TEST + "// RED\n"})
        out = self.assertGate("quality", 1, base=base)
        self.assertIn("tests: failed: pkg/src/math.test.ts, pkg/src/slow.test.ts", out)
        self.assertIn("NOT EXCUSED: fails alone too, and the base passes it: pkg/src/math.test.ts > adds", out)
        self.commit("crowded", {"pkg/src/math.test.ts": MATH_TEST, "pkg/src/slow.test.ts": MATH_TEST + "// CROWDED \n// x\n"})
        self.never_judged()
        self.assertIn("NOT EXCUSED: passed on a rerun, but in a file this unit changed", self.assertGate("quality", 1, base=base))

    def test_a_test_over_its_time_limit_even_alone_is_slow(self):
        # ISS-33: an untouched component test took 5 to 8 s alone, at the base as well, against a 5 s limit.
        base = self.commit("slow on main", {"pkg/src/slow.test.ts": MATH_TEST + "// SLOW\n"})
        self.commit("double", {"pkg/src/math.ts": MATH + DOUBLE + "\n"})
        out = self.assertGate("quality", 0, base=base)
        self.assertIn("1 failure(s) slow (only over its time limit; passed with a longer one): "
                      "pkg/src/slow.test.ts > adds", out)
        self.assertNotIn("pre-existing", out)

    def test_a_slow_test_does_not_hide_a_failure(self):
        for marker, why in (("HUNG", "over any limit"), ("SLOW LATE", "an assertion fails once it has the time")):
            with self.subTest(why):
                base = self.commit("passes on main " + marker, {"pkg/src/slow.test.ts":
                                   "import './dep';\n" + MATH_TEST})
                # The unit's change makes an untouched test fail: a file it imports carries the marker.
                self.commit("break " + marker, {"pkg/src/dep.ts": f"// {marker}\n",
                                                "pkg/src/math.ts": MATH + DOUBLE + "\n"})
                self.assertIn("tests: failed: ", self.assertGate("quality", 1, base=base))
                self.git("rm", "-q", "pkg/src/dep.ts", "pkg/src/slow.test.ts")
                self.git("commit", "-q", "-m", "reset " + marker)

    def test_a_slow_test_the_unit_wrote_fails(self):
        self.commit("slow", {"pkg/src/math.ts": MATH + DOUBLE + "\n", "pkg/src/slow.test.ts": MATH_TEST + "// SLOW\n"})
        self.assertNotIn("slow (only", self.assertGate("quality", 1))

    def test_a_regression_beside_a_flaky_test_still_fails(self):
        base = self.commit("slow on main", {"pkg/src/slow.test.ts": MATH_TEST + "// CROWDED\n"})
        self.commit("break", {"pkg/src/math.ts": MATH + DOUBLE + "\n", "pkg/src/math.test.ts": MATH_TEST + "// RED\n"})
        self.assertIn("tests: failed: ", self.assertGate("quality", 1, base=base))

    def test_whitespace_error_fails(self):
        self.commit("ws", {"pkg/src/math.ts": MATH + "export const k = 1;   \n"})
        self.assertIn("git diff --check", self.assertGate("quality", 1))

    def never_judged(self):
        """The next quality run is the unit's first again."""
        path = os.path.join(self.task, "units", "U1", "tested.json")
        if os.path.exists(path):
            os.remove(path)

    def test_after_the_first_run_only_what_changed_since_is_tested(self):
        self.clean_change()
        self.assertIn(f"1 test file(s) for the change since {self.base[:12]}", self.assertGate("quality", 0))
        first = self.git("rev-parse", "HEAD").strip()
        self.commit("other test", {"pkg/src/other.test.ts": MATH_TEST})
        self.assertIn(f"1 test file(s) for the change since {first[:12]}", self.assertGate("quality", 0))
        self.assertIn("tests already passed at", self.assertGate("quality", 0))
        base = first
        for why in ("the base moved", "the judged commit left the branch"):
            with self.subTest(why):
                self.git("commit", "-q", "--amend", "-m", "rewritten") if why.startswith("the judged") else None
                self.assertIn(f"1 test file(s) for the change since {base[:12]}", self.assertGate("quality", 0, base=base))

    def test_a_failed_file_is_run_again_until_it_passes(self):
        self.commit("red", {"pkg/src/math.test.ts": MATH_TEST + "// RED\n", "pkg/src/math.ts": MATH + DOUBLE + "\n"})
        self.assertGate("quality", 1)
        self.commit("elsewhere", {"docs/notes.md": "more\n"})
        self.assertIn("tests: failed: pkg/src/math.test.ts", self.assertGate("quality", 1))
        self.commit("fixed", {"pkg/src/math.test.ts": MATH_TEST})
        self.assertGate("quality", 0)
        self.commit("elsewhere again", {"docs/notes.md": "even more\n"})
        self.assertIn("0 test file(s) for the change", self.assertGate("quality", 0))

    def test_a_test_file_that_did_not_run_fails(self):
        self.clean_change()
        out = self.assertGate("quality", 1, FAKE_TESTS="skipped")
        self.assertIn("tests: pkg/src/skipped.test.ts: not run (every test in it was skipped here)", out)

    def test_a_run_that_tested_nothing_is_uncomputable_and_never_hides_another_problem(self):
        self.clean_change()
        self.assertIn("Docker is not running", self.assertGate("quality", 3, FAKE_TESTS="docker"))
        self.commit("lint", {"pkg/src/math.ts": MATH + "debugger; // BIOME_ERROR\n"})
        out = self.assertGate("quality", 1, FAKE_TESTS="docker")
        self.assertIn("biome: failed", out)
        self.assertIn("tests: not judged: the test run stopped", out)

    def test_a_branch_the_repo_cannot_pick_tests_for_is_sent_to_a_rebase(self):
        self.clean_change()
        self.assertIn("unit-run.py rebase", self.assertGate("quality", 3, FAKE_TESTS="cannot"))

    def test_a_push_check_the_base_fails_too_is_pre_existing(self):
        base = self.commit("checks", {"scripts/verify.ts": "// push checks\n"})
        self.clean_change()
        out = self.assertGate("quality", 0, base=base, FAKE_CHECK="fail")
        self.assertIn("repo push check pnpm check:gates", out)

    def test_a_failure_of_nodes_own_runner_is_judged_by_its_exit_code(self):
        red = self.commit("red on main", {"pkg/src/math.test.ts": MATH_TEST + "// RED\n"})
        self.commit("double", {"pkg/src/math.ts": MATH + DOUBLE + "\n"})
        self.assertIn("1 failure(s) pre-existing at base", self.assertGate("quality", 0, base=red, FAKE_TESTS="node"))
        self.assertIn("the base passes it: pkg/src/math.test.ts", self.assertGate("quality", 1, FAKE_TESTS="node"))

    def test_uncommitted_change_fails(self):
        self.clean_change()
        self.files({"pkg/src/math.ts": MATH + "// wip\n"})
        self.assertIn("uncommitted", self.assertGate("quality", 1))

    def test_unknown_base_is_uncomputable(self):
        self.clean_change()
        self.assertGate("quality", 3, base="deadbeefdeadbeef")

    def test_a_rerun_uses_the_units_database_only_at_the_branchs_migrations(self):
        # The proof brings its own database; a failed file is rerun against the unit's, which can be behind.
        self.clean_change()
        out = self.assertGate("quality", 0, FAKE_MIGRATE_STATUS="pending")
        self.assertIn("quality ok: 2 linted, typecheck, 1 test file(s)", out)
        self.commit("red", {"pkg/src/math.test.ts": MATH_TEST + "// RED\n"})
        out = self.assertGate("quality", 3, FAKE_MIGRATE_STATUS="pending")
        for said in ("pending migrations", "unit-run.py database", "20261209000000_add_issue_number"):
            self.assertIn(said, out)
        self.assertIn("cannot tell whether the unit database", self.assertGate("quality", 3, FAKE_MIGRATE_STATUS="error"))
        log = os.path.join(self.tmp.name, "runner.log")
        self.assertGate("quality", 1, FAKE_RUNNER_LOG=log)
        with open(log) as fh:
            self.assertIn(os.path.realpath(os.path.join(self.wt, "packages/database")) + " exec prisma migrate status", fh.read())

    def test_timeout_is_a_failure_not_a_pass(self):
        loader = importlib.machinery.SourceFileLoader("quality_gate", os.path.join(GATES, "quality"))
        spec = importlib.util.spec_from_loader("quality_gate", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        mod.TIMEOUT = 1
        started = time.monotonic()
        problem = mod.check("tests", "sleep 30 | cat", self.wt, shell=True)
        self.assertLess(time.monotonic() - started, 15)
        self.assertIn("timed_out", problem)


class ScopeCheckTests(GateCase):
    def test_in_scope_generated_and_widened_files_pass(self):
        self.verdict["scope_widenings"] = [{"path": "docs/notes.md", "reason": "documents the new helper"}]
        self.clean_change()
        self.commit("more", {"pnpm-lock.yaml": "lockfileVersion: '9.0'\n# x\n", "docs/notes.md": "notes 2\n"})
        self.assertIn("scope ok: 4 files, 1 widening", self.assertGate("scope-check", 0))

    def test_file_outside_scope_not_widened_fails(self):
        self.clean_change()
        self.commit("stray", {"docs/notes.md": "notes 2\n"})
        self.assertIn("docs/notes.md is outside files_in_scope", self.assertGate("scope-check", 1))

    def test_widening_without_reason_does_not_count(self):
        self.verdict["scope_widenings"] = [{"path": "docs/notes.md", "reason": "  "}]
        self.commit("stray", {"docs/notes.md": "notes 2\n"})
        self.assertIn("has no reason", self.assertGate("scope-check", 1))

    def test_protected_path_in_scope_fails_unless_widened(self):
        self.brief["files_in_scope"] = ["pkg/src/**", ".github/**"]
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n"})
        self.assertIn("protected path", self.assertGate("scope-check", 1))
        self.verdict["scope_widenings"] = [{"path": ".github/workflows/ci.yml", "reason": "new CI step"}]
        self.assertGate("scope-check", 0)

    def test_single_star_stays_in_one_directory(self):
        self.brief["files_in_scope"] = ["pkg/*.ts"]
        self.clean_change()
        self.assertIn("pkg/src/math.ts is outside", self.assertGate("scope-check", 1))

    def test_uncommitted_change_fails(self):
        self.files({"pkg/src/new.ts": "x\n"})
        self.assertIn("uncommitted", self.assertGate("scope-check", 1))

    def test_widening_past_the_limit_returns_the_unit_to_the_planner(self):
        # Revision 5.1: past the widening limit the plan's scope is wrong; the unit goes back to the planner.
        paths = [f"docs/n{i}.md" for i in range(6)]
        self.verdict["scope_widenings"] = [{"path": p, "reason": "documents the helper"} for p in paths[:5]]
        self.commit("docs", {p: "n\n" for p in paths[:5]})
        self.assertGate("scope-check", 0)
        self.verdict["scope_widenings"].append({"path": paths[5], "reason": "documents the helper"})
        self.commit("more docs", {paths[5]: "n\n"})
        self.assertIn("return to the planner: 6 scope widenings are past the widening limit of 5",
                      self.assertGate("scope-check", 1))

    def test_a_granted_contest_holds_while_no_file_is_added(self):
        # ISS-15 U1: hygiene's eight-line commit in one test file voided the grant triage had just given.
        paths = [f"docs/n{i}.md" for i in range(6)]
        self.verdict["scope_widenings"] = [{"path": p, "reason": "the new column"} for p in paths]
        self.commit("docs", {p: "n\n" for p in paths})
        grant = {"gate": "scope-check", "unit": "U1", "commit": "a" * 40, "paths": paths}
        self.commit("cleanup", {paths[0]: "n\nmore\n"})
        self.assertIn("triage granted these files at aaaaaaaaaaaa", self.assertGate("scope-check", 0, waivers=[grant]))
        for other in (dict(grant, unit="U2"), dict(grant, gate="tamper-check"), dict(grant, paths=paths[1:]),
                      {k: v for k, v in grant.items() if k != "paths"}):
            self.assertIn("return to the planner", self.assertGate("scope-check", 1, waivers=[other]))
        self.commit("stray", {"other/x.md": "x\n"})
        out = self.assertGate("scope-check", 1, waivers=[grant])
        self.assertIn("other/x.md is outside files_in_scope", out)
        self.assertNotIn("return to the planner", out)
        self.verdict["scope_widenings"].append({"path": "other/x.md", "reason": "one more"})
        self.assertIn("7 scope widenings are past", self.assertGate("scope-check", 1, waivers=[grant]))

    def test_a_planned_protected_file_is_not_a_widening_of_the_plan(self):
        # ISS-18 U2: biome.jsonc, in the unit's scope, needed a row as a protected path and counted as the sixth.
        paths = [f"docs/n{i}.md" for i in range(5)] + [".github/workflows/ci.yml"]
        self.brief["files_in_scope"] = ["pkg/src/**", ".github/workflows/ci.yml"]
        self.verdict["scope_widenings"] = [{"path": p, "reason": "the helper's callers"} for p in paths]
        self.commit("docs", {p: "n\n" for p in paths})
        self.assertIn("6 widening(s), 5 the implementer's own", self.assertGate("scope-check", 0))
        self.brief["files_in_scope"] = ["pkg/src/**"]
        self.assertIn("6 scope widenings are past", self.assertGate("scope-check", 1))

    def test_widening_across_a_component_boundary_returns_the_unit_to_the_planner(self):
        self.brief["files_in_scope"] = ["apps/web/**"]
        self.commit("web", {"apps/web/page.ts": "x\n", "apps/web/lib/util.ts": "y\n"})
        self.verdict["scope_widenings"] = [{"path": "apps/web/lib/util.ts", "reason": "shared helper"}]
        self.assertGate("scope-check", 0)
        self.commit("auth", {"packages/auth/session.ts": "z\n"})
        self.verdict["scope_widenings"].append({"path": "packages/auth/session.ts", "reason": "the session helper"})
        self.assertIn("return to the planner: widening packages/auth/session.ts crosses a component boundary into "
                      "packages/auth", self.assertGate("scope-check", 1))
        # ISS-17 U3: the operator had approved the path, and each new commit was refused for it again.
        approve = lambda path, unit="U1": {"gate": f"machinery:{path}", "unit": unit}
        for w in (approve("packages/auth/other.ts"), approve("packages/auth/session.ts", "U2")):
            self.assertGate("scope-check", 1, waivers=[w])
        self.assertIn("2 widening(s), 0 the implementer's own",
                      self.assertGate("scope-check", 0, waivers=[approve("packages/auth/session.ts")]))

    def test_widenings_a_finding_or_a_ruling_asked_for_do_not_count(self):
        # ISS-6 U2: 16 of 19 widenings were review fixes and an operator ruling; only 3 were the implementer's.
        paths = [f"docs/n{i}.md" for i in range(8)]
        self.commit("docs", {p: "n\n" for p in paths})
        own = [{"path": p, "reason": "documents the helper"} for p in paths[:4]]
        self.verdict["scope_widenings"] = own + [
            {"path": paths[4], "reason": "Review F-5: caller of the trimmed hook"},
            {"path": paths[5], "reason": "orphaned", "source": "pr-thread-11"},
            {"path": paths[6], "reason": "operator asked", "source": "U1: restore the scroller check"},
            {"path": paths[7], "reason": "Review F-9: never triaged fix"}]
        unit = os.path.join(self.task, "units", "U1")
        os.makedirs(os.path.join(self.task, "inbox", "answered"), exist_ok=True)
        os.makedirs(unit, exist_ok=True)
        with open(os.path.join(unit, "triage-r1.json"), "w") as fh:
            json.dump({"items": [{"finding": "F-5", "disposition": "fix"}, {"finding": "F-9", "disposition": "decline"}]}, fh)
        with open(os.path.join(unit, "triage.json"), "w") as fh:
            json.dump({"items": [{"finding": "pr-thread-11", "disposition": "fix"}]}, fh)
        # Accepted under accept/contest, so in no triage (ISS-6 U3).
        own[3]["reason"] = "F-13: the board test the finding asked for"
        with open(os.path.join(unit, "responses-r1.json"), "w") as fh:
            json.dump({"items": [{"finding": "F-13", "response": "accept"}, {"finding": "F-9", "response": "contest"}]}, fh)
        with open(os.path.join(self.task, "inbox", "answered", "U1-q.json"), "w") as fh:
            json.dump({"subject": "U1: restore the scroller check", "answer": "yes"}, fh)
        self.assertIn("8 widening(s), 4 the implementer's own", self.assertGate("scope-check", 0))
        self.verdict["scope_widenings"][6]["source"] = "U1: a ruling nobody gave"
        self.verdict["scope_widenings"][3]["reason"] = "documents the helper"
        self.assertIn("6 scope widenings are past the widening limit of 5", self.assertGate("scope-check", 1))

    def test_the_test_engineers_files_are_not_the_implementers_widenings(self):
        # ISS-18 U3: two tests-first files, recorded as the gate asks, made four widenings six.
        self.brief["files_in_scope"] = ["apps/web/**", "docs/in/**"]
        self.commit("implementer's test", {"docs/own.test.ts": "x\n"})
        start = self.git("rev-parse", "HEAD").strip()
        self.commit("tests first", {"apps/api/a.test.ts": "one\ntwo\nthree\n", "docs/b.test.ts": "t\n",
                                    "docs/own.test.ts": "y\n"})
        end = self.git("rev-parse", "HEAD").strip()
        self.git("mv", "docs/b.test.ts", "docs/c.test.ts")
        docs = [f"docs/n{i}.md" for i in range(4)]
        self.commit("build", {p: "n\n" for p in docs})
        paths = docs + ["docs/own.test.ts", "docs/c.test.ts", "apps/api/a.test.ts"]
        self.verdict["scope_widenings"] = [{"path": p, "reason": "needed"} for p in paths]
        out = self.assertGate("scope-check", 1)
        self.assertIn("7 scope widenings are past", out)
        self.assertIn("apps/api/a.test.ts crosses a component boundary", out)
        unit = os.path.join(self.task, "units", "U1")
        os.makedirs(unit, exist_ok=True)
        with open(os.path.join(unit, "test-engineer-runs.json"), "w") as fh:
            json.dump([{"mode": "first", "from": start, "to": end}, {"mode": "hygiene", "from": "0" * 40, "to": end}], fh)
        self.assertIn("7 widening(s), 5 the implementer's own", self.assertGate("scope-check", 0))

    def test_the_widening_limit_is_reported_not_returned_once_the_pr_is_open(self):
        # ISS-6 U2: returned to the planner at merge, after two human approvals.
        paths = [f"docs/n{i}.md" for i in range(6)]
        self.verdict["scope_widenings"] = [{"path": p, "reason": "documents the helper"} for p in paths]
        self.commit("docs", {p: "n\n" for p in paths})
        self.assertGate("scope-check", 1, status="rework")
        # A rework triage reopened after merge -> polish (ISS-6 U3): the PR is open and reviewed.
        self.assertIn("reported, not returned to the planner at rework",
                      self.assertGate("scope-check", 0, status="rework", pr="https://github.com/a/b/pull/1"))
        out = self.assertGate("scope-check", 0, status="polish")
        self.assertIn("reported, not returned to the planner at polish: 6 scope widenings are past", out)
        self.commit("stray", {"other/x.md": "x\n"})
        self.assertIn("other/x.md is outside files_in_scope", self.assertGate("scope-check", 1, status="polish"))

    def test_missing_brief_is_uncomputable(self):
        self.clean_change()
        self.assertGate("scope-check", 3, docs=("verdict",))


class TamperCheckTests(GateCase):
    def test_added_test_passes(self):
        self.clean_change()
        self.commit("exit", {"pkg/src/cli.ts": "if (process.argv.length > 9) process.exit(1);\n"})
        self.assertIn("tamper ok", self.assertGate("tamper-check", 0))

    def test_removing_lines_this_change_added_passes(self):
        self.clean_change()
        self.commit("tmp", {"pkg/src/math.test.ts": self.read("pkg/src/math.test.ts")
                            + 'it.skip("tmp", () => {\n  expect(1).toBe(1);\n});\n'})
        self.clean_change()
        self.assertGate("tamper-check", 0)

    def test_production_lines_saying_assert_or_should_are_not_assertions(self):
        self.clean_change()
        self.commit("prod", {"pkg/src/guard.ts": "export const shouldRender = true;\nexport function assertOk() {}\n"})
        self.commit("prod2", {"pkg/src/guard.ts": "export const visible = true;\n"})
        self.assertGate("tamper-check", 0)

    def test_removed_assertion_fails(self):
        self.commit("drop", {"pkg/src/math.test.ts": MATH_TEST.replace("  expect(add(1, 2)).toBe(3);\n", "")})
        self.assertIn("removed line(s) hold an assertion", self.assertGate("tamper-check", 1))

    def test_weakened_assertion_fails(self):
        self.commit("weaken", {"pkg/src/math.test.ts": MATH_TEST.replace(".toBe(3)", ".toBeTruthy()")})
        self.assertIn("removed line(s) hold an assertion", self.assertGate("tamper-check", 1))

    def test_recorded_test_edit_may_rewrite_but_not_drop_assertions(self):
        self.verdict["test_edits"] = [{"file": "pkg/src/math.test.ts", "reason": "add now saturates",
                                       "criterion": "AC-1"}]
        self.commit("rewrite", {"pkg/src/math.test.ts": MATH_TEST.replace(".toBe(3)", ".toEqual(3)")})
        self.assertGate("tamper-check", 0)
        self.commit("drop", {"pkg/src/math.test.ts": MATH_TEST.replace("  expect(add(1, 2)).toBe(3);\n", "")})
        self.assertIn("assertions decrease from 1 to 0", self.assertGate("tamper-check", 1))

    def test_a_retired_test_file_may_go_only_when_its_row_says_retire(self):
        # ISS-6 U2 retired a flag arm and its pager tests, and a deleted test file read as assertions 1 -> 0.
        self.verdict["test_edits"] = [{"file": "pkg/src/math.test.ts", "reason": "covered the removed add arm",
                                       "criterion": "AC-1"}]
        self.commit("retire", {"pkg/src/math.test.ts": None})
        self.assertIn("assertions decrease from 1 to 0", self.assertGate("tamper-check", 1))
        self.verdict["test_edits"][0]["retire"] = True
        self.assertIn("retired assertions (the reviewer confirms each): pkg/src/math.test.ts 1->0",
                      self.assertGate("tamper-check", 0))
        self.verdict["test_edits"][0]["criterion"] = ""
        self.assertIn("not in verdict.json test_edits with a criterion", self.assertGate("tamper-check", 1))

    def test_added_skip_or_only_fails(self):
        for i, marker in enumerate(('it.skip("adds"', 'it.only("adds"', 'describe.skip("x"', 'xit("adds"',
                                    'it.todo("later"')):
            with self.subTest(marker=marker):
                self.fresh(i)
                self.commit(marker, {"pkg/src/math.test.ts": MATH_TEST + marker + ", () => {});\n"})
                self.assertIn("added `", self.assertGate("tamper-check", 1))

    def test_production_code_calling_skip_or_only_is_not_a_disabled_test(self):
        # cr-41347: `.skip(` / `.only(` in production code (a query builder, a stream) failed the gate.
        self.clean_change()
        self.commit("prod", {"pkg/src/query.ts": "export const page = (q) => q.skip(10).only(['id']);\n"})
        self.assertGate("tamper-check", 0)
        self.commit("helper", {"pkg/src/__tests__/helpers.ts": "export const later = it.skip;\nit.skip('x', () => {});\n"})
        self.assertIn("added `", self.assertGate("tamper-check", 1))

    def test_pre_existing_snapshot_fixture_or_golden_change_fails(self):
        for i, path in enumerate(("pkg/src/__snapshots__/math.test.ts.snap", "pkg/src/fixtures/input.json",
                                  "pkg/src/golden/out.txt")):
            with self.subTest(path=path):
                self.fresh(i)
                self.commit("regen", {path: "changed\n"})
                self.assertIn("pre-existing snapshot, fixture or golden", self.assertGate("tamper-check", 1))
                self.verdict["test_edits"] = [{"file": path, "reason": "regenerated", "criterion": "AC-1"}]
                self.assertGate("tamper-check", 0)

    def test_new_snapshot_passes(self):
        self.commit("snap", {"pkg/src/__snapshots__/new.test.ts.snap": "exports[`x`] = `1`;\n"})
        self.assertGate("tamper-check", 0)

    def test_config_change_fails_unless_widened(self):
        self.commit("tsconfig", {"tsconfig.json": '{"compilerOptions": {"strict": false}}\n'})
        self.assertIn("tsconfig.json: lint, type or test config changed", self.assertGate("tamper-check", 1))
        self.verdict["scope_widenings"] = [{"path": "tsconfig.json", "reason": "new path alias"}]
        self.assertGate("tamper-check", 0)

    def test_uncommitted_change_fails(self):
        self.files({"pkg/src/math.ts": MATH + "// wip\n"})
        self.assertIn("uncommitted", self.assertGate("tamper-check", 1))

    def test_invalid_verdict_is_uncomputable(self):
        del self.verdict["test_edits"]
        self.assertGate("tamper-check", 3)


class SizeBudgetTests(GateCase):
    def test_small_change_passes(self):
        self.clean_change()
        self.assertIn("size ok: 7 lines, below the target of 1000 to 2000 (cap 4000)", self.assertGate("size-budget", 0))

    def test_churn_over_budget_fails(self):
        self.commit("big", {"pkg/src/big.ts": "".join(f"export const v{i} = {i};\n" for i in range(4001))})
        self.assertIn("return to the planner: churn 4001 lines is over the hard cap of 4000",
                      self.assertGate("size-budget", 1, status="build"))
        # With the PR open the change has been reviewed in public: over the cap is the operator's question.
        for past in ({"status": "merge"}, {"status": "rework", "pr": "https://github.com/a/b/pull/1"}):
            self.assertNotIn("return to the planner", self.assertGate("size-budget", 1, **past))

    def test_churn_is_reported_against_the_target(self):
        # Revision 5.1 <PR size budget>: target 1,000 to 2,000 lines, reported; a hard cap of 4,000, enforced.
        self.commit("big", {"pkg/src/big.ts": "".join(f"export const v{i} = {i};\n" for i in range(2500))})
        self.assertIn("2500 lines, above the target of 1000 to 2000", self.assertGate("size-budget", 0))

    def test_generated_code_does_not_count(self):
        self.commit("gen", {"pnpm-lock.yaml": "".join(f"pkg{i}: 1.0.{i}\n" for i in range(4500)),
                            "apps/desktop/.generated/client.ts": "".join(f"// {i}\n" for i in range(4500))})
        out = self.assertGate("size-budget", 0)
        self.assertIn("size ok: 0 lines", out)
        self.assertIn("9001 generated line(s) not counted", out)  # the fixture's lockfile had one line

    def test_deleted_files_do_not_count(self):
        self.commit("big", {"pkg/src/big.ts": "".join(f"export const v{i} = {i};\n" for i in range(4000))})
        base = self.git("rev-parse", "HEAD").strip()
        self.commit("rm", {"pkg/src/big.ts": None})
        self.assertIn("size ok: 0 lines", self.assertGate("size-budget", 0, base=base))

    def test_uncommitted_change_fails(self):
        self.files({"pkg/src/math.ts": MATH + "// wip\n"})
        self.assertIn("uncommitted", self.assertGate("size-budget", 1))

    def test_unknown_base_is_uncomputable(self):
        self.assertGate("size-budget", 3, base="deadbeefdeadbeef")


class FailProofTests(GateCase):
    def setUp(self):
        super().setUp()
        self.clean_change()
        self.double_line = self.read("pkg/src/math.ts").split("\n").index(DOUBLE) + 1
        self.proofs["proofs"] = [self.proof()]

    def proof(self, **kw):
        p = {"test_file": "pkg/src/math.test.ts", "test_name": "doubles",
             "command": "pnpm vitest run pkg/src/math.test.ts -t doubles",
             "mutation": {"file": "pkg/src/math.ts", "original": DOUBLE,
                          "replacement": "export function double(x: number) { return add(x, x) + 1; } // MUTANT"},
             "observed_pass": "1 passed", "observed_fail": "1 failed"}
        p.update(kw)
        return p

    def cite(self, *names):
        self.verdict["criteria"] = [{"id": "AC-1", "claim": "met", "evidence": " ".join(f"'{n}'" for n in names)}]

    def assertRestored(self):
        self.assertEqual(self.read("pkg/src/math.ts"), MATH + DOUBLE + "\n")

    def test_valid_proof_passes_and_restores(self):
        self.assertIn("fail-proof ok: 1 proof(s) of 1 added test(s)", self.assertGate("fail-proof", 0))
        self.assertRestored()
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_a_proof_is_tried_without_editing_the_production_file_by_hand(self):
        # ISS-6 U7: the hook refused the test engineer's hand edit of the mutation, so no proof was written.
        self.gate("fail-proof")  # writes state.json and proofs.json
        cache = os.path.join(self.task, "units", "U1", "proof-cache.json")
        if os.path.exists(cache):
            os.remove(cache)
        out = subprocess.run([os.path.join(GATES, "fail-proof"), "--task-dir", self.task, "--unit", "U1",
                              "--try", "doubles"], env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("observed_pass: ", out.stdout)
        self.assertIn("1 passed", out.stdout.split("observed_pass: ")[1].split("\n")[0])
        self.assertIn("1 failed", out.stdout.split("observed_fail: ")[1].split("\n")[0])
        self.assertRestored()
        self.assertFalse(os.path.exists(cache), "a try proves nothing for the gate")
        out = subprocess.run([os.path.join(GATES, "fail-proof"), "--task-dir", self.task, "--unit", "U1",
                              "--try", "nothing"], env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 1)
        self.assertIn("no vitest proof of that test_name", out.stdout + out.stderr)

    def test_added_test_without_proof_fails(self):
        self.proofs["proofs"] = []
        self.assertIn("`doubles`: sampled test and it has no proof", self.assertGate("fail-proof", 1))

    def test_a_mutant_that_only_crashes_the_test_is_no_proof(self):
        # Revision 5.1: the test must fail on its assertion. A mutation that breaks the module makes any test in the
        # file fail, asserting nothing about the behavior.
        mutation = dict(self.proof()["mutation"],
                        replacement="export function double(x: number) { return add(x, x); } // MUTANT CRASH")
        self.proofs["proofs"] = [self.proof(mutation=mutation)]
        self.assertIn("not on an assertion", self.assertGate("fail-proof", 1))
        self.assertRestored()

    def test_test_green_under_mutation_fails(self):
        mutation = dict(self.proof()["mutation"], replacement="export function double(x: number) { return x + x; }")
        self.proofs["proofs"] = [self.proof(mutation=mutation)]
        self.assertIn("stays green", self.assertGate("fail-proof", 1))
        self.assertRestored()

    def test_pattern_matching_zero_tests_fails(self):
        self.proofs["proofs"] = [self.proof(command="pnpm vitest run pkg/src/math.test.ts -t nomatch")]
        self.assertIn("exactly 1 passed and 0 failed", self.assertGate("fail-proof", 1))
        self.assertRestored()

    def test_mutation_left_in_tree_fails(self):
        lines = self.read("pkg/src/math.ts").split("\n")
        lines[self.double_line - 1] = self.proof()["mutation"]["replacement"]
        self.files({"pkg/src/math.ts": "\n".join(lines)})
        self.assertIn("proofs run only on a clean tree", self.assertGate("fail-proof", 1))

    def test_run_that_leaves_the_tree_dirty_fails(self):
        self.proofs["proofs"] = [self.proof(command="pnpm vitest run pkg/src/math.test.ts -t doubles --leave")]
        self.assertIn("the tree is not clean after the proof", self.assertGate("fail-proof", 1))
        self.assertRestored()

    def test_moved_guarded_code_keeps_the_proof_valid(self):
        moved = DOUBLE + "\n\n" + MATH
        self.commit("move double to the top", {"pkg/src/math.ts": moved})
        self.assertIn("fail-proof ok", self.assertGate("fail-proof", 0))
        self.assertEqual(self.read("pkg/src/math.ts"), moved)

    def test_deleted_guarded_code_fails(self):
        self.commit("rewrite double", {"pkg/src/math.ts": MATH + DOUBLE.replace("add(x, x)", "2 * x") + "\n"})
        self.assertIn("the guarded code is gone; re-prove", self.assertGate("fail-proof", 1))

    def test_duplicated_guarded_code_is_ambiguous(self):
        twice = MATH + DOUBLE + "\n" + DOUBLE + "\n"
        self.commit("duplicate double", {"pkg/src/math.ts": twice})
        self.assertIn("occurs 2 times", self.assertGate("fail-proof", 1))
        self.assertEqual(self.read("pkg/src/math.ts"), twice)

    def test_multi_line_original_disambiguates(self):
        twice = MATH + DOUBLE + "\n" + DOUBLE + "\n"
        self.commit("duplicate double", {"pkg/src/math.ts": twice})
        mutation = {"file": "pkg/src/math.ts", "original": "}\n" + DOUBLE,
                    "replacement": "}\n" + self.proof()["mutation"]["replacement"]}
        self.proofs["proofs"] = [self.proof(mutation=mutation)]
        self.assertGate("fail-proof", 0)
        self.assertEqual(self.read("pkg/src/math.ts"), twice)

    def test_proof_located_by_line_number_is_refused(self):
        mutation = dict(self.proof()["mutation"], line=self.double_line)
        self.proofs["proofs"] = [self.proof(mutation=mutation)]
        self.assertIn("mutation.line: not in the schema", self.assertGate("fail-proof", 3))

    def test_command_must_be_a_vitest_run_of_the_test_file(self):
        for cmd in ("pnpm test", "node vitest pkg/src/math.test.ts", "pnpm vitest run pkg/src/other.test.ts"):
            with self.subTest(cmd=cmd):
                self.proofs["proofs"] = [self.proof(command=cmd)]
                self.assertIn("is not a pnpm/npx vitest invocation", self.assertGate("fail-proof", 1))

    def test_regex_test_call_is_not_a_declaration(self):
        self.commit("re", {"pkg/src/math.test.ts": self.read("pkg/src/math.test.ts")
                           + 'const ok = /a/.test("abc");\n'})
        self.assertGate("fail-proof", 0)

    def test_criteria_tests_and_a_stable_sample_need_proofs_and_unchanged_proofs_are_not_rerun(self):
        """ISS-5 U3 proved all 24 added tests (45 minutes) and the gate re-ran every proof at each step."""
        names = [f"case {i}" for i in range(12)]
        self.commit("more tests", {"pkg/src/extra.test.ts": "".join(f'it("{n}", () => {{}});\n' for n in names)})
        self.cite("doubles", "case 3")
        out = self.assertGate("fail-proof", 1)
        listed = subprocess.run([os.path.join(GATES, "fail-proof"), "--task-dir", self.task, "--unit", "U1", "--list"],
                                env=self.env, capture_output=True, text=True).stdout
        self.assertIn("critical pkg/src/extra.test.ts `case 3`", listed)
        self.assertIn("critical pkg/src/math.test.ts `doubles`", listed)
        self.assertLess(len(listed.splitlines()), 13)
        self.assertIn("`case 3`: a criterion cites this test", out)
        self.assertEqual(subprocess.run([os.path.join(GATES, "fail-proof"), "--task-dir", self.task, "--unit", "U1",
                                         "--list"], env=self.env, capture_output=True, text=True).stdout, listed)
        unsampled = [n for n in names if n != "case 3" and f"`{n}`" not in listed]
        self.assertTrue(unsampled)
        self.assertNotIn(f"`{unsampled[0]}`", out)

    def test_a_proof_already_passed_is_not_rerun_while_its_files_are_unchanged(self):
        self.assertIn("0 unchanged", self.assertGate("fail-proof", 0))
        self.assertIn("1 unchanged", self.assertGate("fail-proof", 0))
        self.commit("touch the test", {"pkg/src/math.test.ts": self.read("pkg/src/math.test.ts") + "// note\n"})
        self.assertIn("0 unchanged", self.assertGate("fail-proof", 0))

    def test_missing_proofs_is_uncomputable(self):
        self.assertGate("fail-proof", 3, docs=("brief", "verdict"))

    def test_an_e2e_proof_is_accepted_from_its_record_while_its_files_are_unchanged(self):
        """ISS-34: a Playwright spec could never pass this gate, which re-runs only vitest."""
        spec = "e2e/math.spec.ts"
        self.commit("spec", {spec: 'test("doubles in the page", async () => {});\n'})
        e2e = self.proof(test_file=spec, test_name="doubles in the page",
                         command=f"pnpm playwright test {spec} -g 'doubles in the page'")
        self.proofs["proofs"] = [self.proof(), e2e]
        self.cite("doubles", "doubles in the page")
        self.assertIn("an end-to-end proof with no record", self.assertGate("fail-proof", 1))
        out = subprocess.run(["python3", os.path.join(os.path.dirname(GATES), "e2e-proof.py"), "--task-dir",
                              self.task, "--unit", "U1"], env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("OK recorded", out.stdout)
        self.assertRestored()
        self.assertIn("fail-proof ok: 2 proof(s) of 2 added test(s)", self.assertGate("fail-proof", 0))
        self.commit("edit spec", {spec: 'test("doubles in the page", async () => { await 1; });\n'})
        self.assertIn("changed since its end-to-end record", self.assertGate("fail-proof", 1))

    def test_an_e2e_spec_the_lane_cannot_run_is_covered_by_a_vitest_proof_of_the_same_mutation(self):
        """ISS-34: the local lane cannot sign in, so the spec cannot run here at all."""
        spec = "e2e/math.spec.ts"
        self.commit("spec", {spec: 'test("doubles in the page", async () => {});\n'})
        e2e = self.proof(test_file=spec, test_name="doubles in the page", covered_by="doubles",
                         not_run_because="the local lane cannot sign in",
                         command=f"pnpm playwright test {spec} -g 'doubles in the page'")
        self.proofs["proofs"] = [self.proof(), e2e]
        self.cite("doubles", "doubles in the page")
        self.assertIn("1 end-to-end spec(s) never run here", self.assertGate("fail-proof", 0))
        other = dict(self.proof()["mutation"], replacement="export function double(x: number) { return 0; }")
        self.proofs["proofs"] = [self.proof(), dict(e2e, mutation=other)]
        self.assertIn("proves a different mutation", self.assertGate("fail-proof", 1))
        self.proofs["proofs"] = [self.proof(), dict(e2e, not_run_because="")]
        self.assertIn("needs not_run_because", self.assertGate("fail-proof", 1))

    def test_a_test_no_mutation_reaches_is_covered_by_a_proof_of_the_same_mutation(self):
        """ISS-10 U3: a test of the unit's migrated database stays green under any mutation of the migration."""
        self.commit("schema test", {"pkg/src/math.test.ts": self.read("pkg/src/math.test.ts")
                                    + '\nit("reads the live schema", () => {\n  expect(1).toBe(1);\n});\n'})
        self.cite("doubles", "reads the live schema")
        live = self.proof(test_name="reads the live schema", covered_by="doubles",
                          not_run_because="it reads the migrated database, which the mutation does not change",
                          command="pnpm vitest run pkg/src/math.test.ts -t 'reads the live schema'")
        self.proofs["proofs"] = [self.proof(), live]
        out = self.assertGate("fail-proof", 0)
        self.assertIn("1 test(s) no mutation reaches, covered by a proof of the same mutation", out)
        self.proofs["proofs"] = [self.proof(), dict(live, covered_by="reads the live schema")]
        self.assertIn("names no vitest proof", self.assertGate("fail-proof", 1))
        self.proofs["proofs"] = [self.proof(), dict(live, not_run_because="")]
        self.assertIn("needs not_run_because", self.assertGate("fail-proof", 1))

    def test_a_cover_the_sample_left_out_is_still_found_and_run(self):
        """ISS-34 U1: the cover was neither cited nor sampled, so the gate filtered it out before the lookup."""
        spec = "e2e/math.spec.ts"
        self.commit("cover and spec", {
            "pkg/src/math.test.ts": self.read("pkg/src/math.test.ts")
            + '\nit("doubles twice", () => {\n  expect(double(double(1))).toBe(4);\n});\n',
            spec: 'test("doubles in the page", async () => {});\n'})
        self.cite("doubles in the page")
        cover = self.proof(test_name="doubles twice", command="pnpm vitest run pkg/src/math.test.ts -t 'doubles twice'")
        e2e = self.proof(test_file=spec, test_name="doubles in the page", covered_by="doubles twice",
                         not_run_because="the local lane cannot sign in",
                         command=f"pnpm playwright test {spec} -g 'doubles in the page'")
        self.proofs["proofs"] = [self.proof(), cover, e2e]
        out = self.assertGate("fail-proof", 0)
        self.assertIn("fail-proof ok: 3 proof(s) of 3 added test(s)", out)
        self.assertIn("1 end-to-end spec(s) never run here", out)

    def test_the_host_runner_records_a_proof_and_its_refusal_names_the_container_runner(self):
        """product-repo #3: e2e on the host takes minutes; Docker took up to an hour."""
        spec = "e2e/math.spec.ts"
        old = {spec: 'test("doubles in the page", async () => {});\n'}
        self.commit("spec", old)
        host = f"pnpm e2e:host -- --project=chromium --project=local-trusted {spec} -g 'doubles in the page'"
        e2e = self.proof(test_file=spec, test_name="doubles in the page", command=host)
        self.proofs["proofs"] = [e2e]
        self.cite("doubles in the page")
        self.gate("fail-proof")  # writes state.json and proofs.json
        run = lambda: subprocess.run(["python3", os.path.join(os.path.dirname(GATES), "e2e-proof.py"), "--task-dir",
                                      self.task, "--unit", "U1"], env=self.env, capture_output=True, text=True,
                                     timeout=120)
        out = run()  # a base from before the host runner has no e2e:host script
        self.assertIn("predates the host runner", out.stdout)
        self.commit("host runner", {"package.json": '{"name": "root", "private": true, "scripts": {"e2e:host": "x"}}\n'})
        out = run()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.proofs["proofs"] = [dict(e2e, command=host.replace("--project=chromium", "--project=auth"))]
        self.gate("fail-proof")
        out = run()
        self.assertEqual(out.returncode, 1)
        self.assertIn("host runner refused it", out.stdout)
        self.assertIn("run-containerized.sh", out.stdout)
        self.assertRestored()

    def test_an_e2e_proof_must_fail_on_its_assertion(self):
        spec = "e2e/math.spec.ts"
        self.commit("spec", {spec: 'test("doubles in the page", async () => {});\n'})
        mutation = dict(self.proof()["mutation"],
                        replacement="export function double(x: number) { return add(x, x); } // MUTANT CRASH")
        self.proofs["proofs"] = [self.proof(test_file=spec, test_name="doubles in the page", mutation=mutation,
                                            command=f"pnpm playwright test {spec} -g 'doubles in the page'")]
        self.gate("fail-proof")  # writes state.json and proofs.json
        out = subprocess.run(["python3", os.path.join(os.path.dirname(GATES), "e2e-proof.py"), "--task-dir",
                              self.task, "--unit", "U1"], env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("not on an assertion", out.stdout)
        self.assertRestored()

    def test_an_e2e_proof_that_stays_green_is_not_recorded(self):
        spec = "e2e/math.spec.ts"
        self.commit("spec", {spec: 'test("doubles in the page", async () => {});\n'})
        mutation = dict(self.proof()["mutation"], replacement="export function double(x: number) { return x + x; }")
        self.proofs["proofs"] = [self.proof(test_file=spec, test_name="doubles in the page", mutation=mutation,
                                            command=f"pnpm playwright test {spec} -g 'doubles in the page'")]
        self.gate("fail-proof")  # writes state.json and proofs.json
        out = subprocess.run(["python3", os.path.join(os.path.dirname(GATES), "e2e-proof.py"), "--task-dir",
                              self.task, "--unit", "U1"], env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("stays green", out.stdout)
        self.assertRestored()


if __name__ == "__main__":
    unittest.main()
