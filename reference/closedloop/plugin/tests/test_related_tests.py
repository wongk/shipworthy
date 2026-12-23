"""Tests for scripts/related-tests.py `select`: the guard-test class whose scan root is built from the
test file's own location. Run: python3 -m unittest tests.test_related_tests"""
import importlib.machinery
import importlib.util
import os
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_loader = importlib.machinery.SourceFileLoader("related_tests", os.path.join(ROOT, "scripts", "related-tests.py"))
rt = importlib.util.module_from_spec(importlib.util.spec_from_loader("related_tests", _loader))
_loader.exec_module(rt)

CHANGED = "apps/api/app/agent-sessions/service/component-usage.ts"

# The shape of product-repo's apps/api/__tests__/branch-current-pr-pointer-inventory.test.ts, which
# the selector missed on 2026-12-14: it walks all of apps/api from a root built off its own location.
INVENTORY = '''import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";
const API_ROOT = join(import.meta.dirname, "..");
const REPO_ROOT = join(API_ROOT, "..", "..");
const COUNTS = { "apps/api/app/branches/branch-service.ts": 6 };
function walk(dir) { for (const e of readdirSync(dir)) walk(join(dir, e)); }
walk(API_ROOT);
'''


class RuntimeRootGuards(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, cwd)

    def select(self, tests, changed=(CHANGED,)):
        """Write each test (path -> source) and the changed files, then select for the change."""
        for path, src in {**{c: "export const x = 1;\n" for c in changed}, **tests}.items():
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "w") as fh:
                fh.write(src)
        files = [*tests, *changed]
        unit, _ = rt.select(list(changed), files, rt.Packages(files))
        return unit

    def test_a_guard_scanning_its_package_from_its_own_path_is_selected(self):
        unit = self.select({"apps/api/__tests__/inventory.test.ts": INVENTORY})
        self.assertEqual(unit, {"apps/api/__tests__/inventory.test.ts": "scans apps/api (built from its own path)"})

    def test_the_close_variants_resolve_relative_to_the_test(self):
        fs = 'import { readdirSync } from "node:fs";\n'
        tests = {
            "apps/api/__tests__/a.test.ts": fs + 'const R = path.resolve(__dirname, "../app");',
            "apps/api/__tests__/b.test.ts": fs + 'const R = fileURLToPath(new URL("../app/", import.meta.url));',
            "apps/api/__tests__/c.test.ts": fs + 'const R = join(dirname(fileURLToPath(import.meta.url)), "..", `app`);',
            "apps/api/app/agent-sessions/__tests__/d.test.ts": fs + "const R = path.posix.join(__dirname, '..', 'service',);",
        }
        self.assertEqual(sorted(self.select(tests)), sorted(tests))

    def test_a_root_that_misses_the_change_or_is_not_static_is_not_selected(self):
        fs = 'import { readdirSync } from "node:fs";\n'
        unit = self.select({
            # resolves to apps/api/lib: a sibling of the change, not above it
            "apps/api/__tests__/sibling.test.ts": fs + 'const R = join(import.meta.dirname, "../lib");',
            # a computed segment: not resolvable statically, stays missed
            "apps/api/__tests__/computed.test.ts": fs + 'const R = join(import.meta.dirname, "..", name);',
            # the root is built from its own path but nothing reads the tree
            "apps/api/__tests__/no-fs.test.ts": 'const R = join(import.meta.dirname, "..");',
            # resolves to the repo root: a base for named files, not counted as a scan
            "apps/api/__tests__/repo-root.test.ts": fs + 'const R = join(import.meta.dirname, "../../..");',
            # leaves the repo
            "apps/api/__tests__/outside.test.ts": fs + 'const R = join(import.meta.dirname, "../../../..");',
        })
        self.assertEqual(unit, {})

    def test_a_helper_with_a_runtime_root_selects_its_importers(self):
        unit = self.select({
            "apps/api/__tests__/scan-harness.ts": INVENTORY,
            "apps/api/__tests__/uses-harness.test.ts": 'import { walk } from "./scan-harness";\n',
        })
        self.assertEqual(unit, {"apps/api/__tests__/uses-harness.test.ts":
                                "via apps/api/__tests__/scan-harness.ts (helper scans apps/api (built from its own path))"})

    def test_literal_guard_roots_still_work(self):
        src = 'import { readdirSync } from "node:fs";\nreaddirSync("apps/api/app/agent-sessions");\n'
        unit = self.select({"tools/guard.test.ts": src})
        self.assertEqual(unit, {"tools/guard.test.ts": "scans apps/api/app/agent-sessions"})


class ChangedFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, cwd)

    def git(self, *argv):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *argv], check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_a_rename_changes_both_its_old_and_new_path(self):
        # A test still importing the old path is the one the rename breaks.
        self.git("init", "-q")
        os.makedirs("src")
        with open("src/a.ts", "w") as fh:
            fh.write("export const a = 1;\nexport const b = 2;\nexport const c = 3;\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        base = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "-b", "feature")
        self.git("mv", "src/a.ts", "src/b.ts")
        self.git("commit", "-q", "-m", "rename")
        changed, _ = rt.changed_files(base, False)
        self.assertEqual(changed, ["src/a.ts", "src/b.ts"])


if __name__ == "__main__":
    unittest.main()
