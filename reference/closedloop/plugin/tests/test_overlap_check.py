"""Tests for the overlap-check gate (step 5): a clean plan passes and every trap in its 5.1 row fails."""
import io
import json
import os
os.environ["DELIVERY_CLOSEDLOOP_SYNC"] = "0"  # never move real ClosedLoop issues from a test
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATE = os.path.join(ROOT, "scripts", "gates", "overlap-check")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import transition  # noqa: E402

REPO_FILES = {
    "src/server.ts": "export function serverThing() {}\n",
    "src/client/view.ts": "import { serverThing } from '../server'\n",
    "lib/server.ts": "export const other = 1\n",
    "apps/a/package.json": "{}\n",
    "apps/b/package.json": "{}\n",
    "apps/b/main.ts": "\n",
    "pnpm-lock.yaml": "lockfileVersion: 9\n",
    "packages/database/prisma/schema.prisma": 'model Branch {\n  id String @id\n  @@map("branches")\n}\n',
    "packages/database/prisma/migrations/20260101_init/migration.sql": "select 1;\n",
    "apps/desktop/.generated/routes.ts": "\n",
}

FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
if os.environ.get("FAKE_GH_FAIL"):
    sys.stderr.write("HTTP 502")
    sys.exit(1)
if sys.argv[1:3] == ["pr", "list"]:
    print(open(os.environ["FAKE_GH_PRS"]).read())
elif sys.argv[1:3] == ["api", "--paginate"]:
    print("\\n".join(json.load(open(os.environ["FAKE_GH_DIFF"]))[sys.argv[3].split("/")[-2]]))
"""


def plan(u1_scope, u2_scope, u2_deps="none", u2_callers="nothing deleted, moved or reshaped", u1_tasks="",
         u2_tasks="", overlaps=""):
    return f"""# Implementation Plan: Demo

## Outline

**Goal:** demo.

## Acceptance Criteria

| ID | Criterion | Source |
|----|-----------|--------|
| AC-001 | x | ISS-1 |

## Tasks

### U1: One

- **Scope:** {u1_scope}
- **Criteria:** AC-001
- **Depends on:** none
- **Size:** ~300 lines
- **Introduces:** none
- **Callers checked:** nothing deleted, moved or reshaped

- [ ] **T-1.1**: one {u1_tasks}

### U2: Two

- **Scope:** {u2_scope}
- **Criteria:** AC-001
- **Depends on:** {u2_deps}
- **Size:** ~300 lines
- **Introduces:** none
- **Callers checked:** {u2_callers}

- [ ] **T-2.1**: two {u2_tasks}
{overlaps}
"""


class OverlapCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.repo = os.path.join(t, "repo")
        for path, body in REPO_FILES.items():
            os.makedirs(os.path.dirname(os.path.join(self.repo, path)), exist_ok=True)
            with open(os.path.join(self.repo, path), "w") as fh:
                fh.write(body)
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        subprocess.run(["git", "-C", self.repo, "add", "-A"], check=True)
        subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"],
                       check=True)
        self.root = os.path.join(t, "delivery")
        self.task = os.path.join(self.root, "T1")
        self.t("init", self.task, "--task-id", "T1", "--track", "change", "--repo-root", self.repo,
               "--source", "ISS-1")
        gh = os.path.join(t, "gh")
        with open(gh, "w") as fh:
            fh.write(FAKE_GH)
        os.chmod(gh, os.stat(gh).st_mode | stat.S_IEXEC)
        self.prs_file = os.path.join(t, "prs.json")
        self.diff_file = os.path.join(t, "diff.json")
        self.prs([])
        self.env = dict(os.environ, DELIVERY_GH=gh, FAKE_GH_PRS=self.prs_file, FAKE_GH_DIFF=self.diff_file)

    def tearDown(self):
        self.tmp.cleanup()

    def t(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = transition.main(list(argv))
        self.assertEqual(code, 0, buf.getvalue())

    def prs(self, prs, diffs=None):
        with open(self.prs_file, "w") as fh:
            json.dump(prs, fh)
        with open(self.diff_file, "w") as fh:
            json.dump(diffs or {}, fh)

    def use(self, text, task=None):
        task = task or self.task
        path = os.path.join(task, "plan.md")
        with open(path, "w") as fh:
            fh.write(text)
        self.t("set-plan", task, "--path", path)

    def gate(self, *extra, **env):
        p = subprocess.run([GATE, "--task-dir", self.task, *extra], capture_output=True, text=True,
                           env=dict(self.env, **env))
        return p.returncode, p.stdout + p.stderr

    def fails(self, *needles):
        code, out = self.gate()
        self.assertEqual(code, 1, out)
        for n in needles:
            self.assertIn(n, out)
        return out

    def passes(self):
        code, out = self.gate()
        self.assertEqual(code, 0, out)
        return out

    def other_task(self, scope, status="build", source="ISS-2"):
        other = os.path.join(self.root, "T2")
        self.t("init", other, "--task-id", "T2", "--track", "fix", "--repo-root", self.repo, "--source", source)
        self.t("add-unit", other, "--id", "U1", "--title", "theirs")
        os.makedirs(os.path.join(other, "units", "U1"))
        with open(os.path.join(other, "units", "U1", "brief.json"), "w") as fh:
            json.dump({"files_in_scope": scope}, fh)
        with open(os.path.join(other, "state.json")) as fh:
            st = json.load(fh)
        st["units"][0]["status"] = status
        with open(os.path.join(other, "state.json"), "w") as fh:
            json.dump(st, fh)
        return other

    # clean

    def test_clean_plan_passes(self):
        self.use(plan("`src/server.ts`", "`apps/b/main.ts`, `src/newdir/**`"))
        self.prs([{"number": 5, "headRefName": "x", "files": [{"path": "README.md"}]}])
        out = self.passes()
        self.assertIn("no unrecorded overlap: 2 open unit(s)", out)
        self.assertIn("1 open PR(s)", out)

    def test_no_plan_at_intake_compares_sources_only(self):
        out = self.passes()
        self.assertIn("no plan recorded", out)

    # a. this task's units

    def test_shared_exported_symbol_without_depends_on_fails(self):
        self.use(plan("`src/server.ts`", "`src/client/**`",
                      u2_callers="`serverThing` — 1 inbound caller, changed in U2"))
        self.fails("U1 and U2 both touch symbol serverThing (src/server.ts)")

    def test_shared_symbol_ordered_by_depends_on_passes(self):
        self.use(plan("`src/server.ts`", "`src/client/**`", u2_deps="U1",
                      u2_callers="`serverThing` — 1 inbound caller, changed in U2"))
        self.assertIn("1 overlapping pair(s) ordered or stacked", self.passes())

    def test_shared_symbol_marked_stacked_passes(self):
        self.use(plan("`src/server.ts`", "`src/client/**`",
                      u2_callers="`serverThing` — 1 inbound caller, changed in U2",
                      overlaps="\n## Overlaps\n\n- U1 ~ U2: stacked — U2 reads the new return shape\n"))
        self.passes()
        self.use(plan("`src/server.ts`", "`src/client/**`",
                      u2_callers="`serverThing` — 1 inbound caller, changed in U2",
                      overlaps="\n## Overlaps\n\n- U1 ~ U2: they touch the same thing\n"))
        self.fails("marked stacked")

    def test_shared_migration_folder_fails(self):
        self.use(plan("`packages/database/prisma/migrations/*_iss1_a_*/**`",
                      "`packages/database/prisma/migrations/*_iss1_b_*/**`"))
        self.fails("U1 and U2 both touch migration packages/database/prisma/migrations")

    def test_shared_lockfile_fails(self):
        self.use(plan("`apps/a/package.json`", "`apps/b/package.json`"))
        self.fails("U1 and U2 both touch lockfile pnpm-lock.yaml")

    def test_shared_generated_file_fails(self):
        self.use(plan("`apps/desktop/.generated/**`", "`apps/desktop/.generated/routes.ts`"))
        self.fails("U1 and U2 both touch generated apps/desktop/.generated/routes.ts")

    def test_shared_table_fails(self):
        self.use(plan("`src/server.ts`", "`apps/b/main.ts`", u1_tasks="writes `Branch` rows",
                      u2_tasks="reads `branches`"))
        self.fails("U1 and U2 both touch table Branch (packages/database/prisma/schema.prisma)")

    def test_finished_unit_no_longer_overlaps(self):
        self.use(plan("`apps/a/package.json`", "`apps/b/package.json`"))
        self.t("add-unit", self.task, "--id", "U1", "--title", "one")
        self.t("advance", self.task, "--unit", "U1", "--to", "abandoned")
        self.passes()

    # c. a basename is not a path

    def test_bare_basename_is_not_an_overlap(self):
        # Neither scope names a file that exists at the root; both are the bare basename server.ts. U2 traces
        # `server.ts`, a basename, and an open PR changes lib/server.ts, another directory's server.ts.
        self.use(plan("`server.ts`", "`server.ts`, `src/server.ts`", u2_callers="`server.ts` — 0 callers"))
        self.prs([{"number": 8, "headRefName": "y", "files": [{"path": "lib/server.ts"}]}])
        self.passes()

    # b. in-flight work

    def test_open_pr_overlap_fails_unless_recorded(self):
        self.prs([{"number": 77, "headRefName": "someone/else", "files": [{"path": "src/server.ts"}]}])
        self.use(plan("`src/server.ts`", "`apps/b/main.ts`"))
        self.fails("U1 overlaps open PR #77 (someone/else) on file src/server.ts")
        self.use(plan("`src/server.ts`", "`apps/b/main.ts`",
                      overlaps="\n## Overlaps\n\n- U1 ~ PR #77: it renames a different function; rebase after it\n"))
        self.passes()

    def test_own_unit_pr_is_not_an_overlap(self):
        self.prs([{"number": 12, "headRefName": "t1-u1", "files": [{"path": "src/server.ts"}]}])
        self.use(plan("`src/server.ts`", "`apps/b/main.ts`"))
        self.t("add-unit", self.task, "--id", "U1", "--title", "one")
        self.t("set-unit", self.task, "--unit", "U1", "--field", "branch", "--value", "t1-u1")
        self.passes()

    def test_large_pr_file_list_is_read_in_full(self):
        files = [{"path": f"docs/{i}.md"} for i in range(100)]
        self.prs([{"number": 9, "headRefName": "big", "files": files}],
                 diffs={"9": [f["path"] for f in files] + ["src/server.ts"]})
        self.use(plan("`src/server.ts`", "`apps/b/main.ts`"))
        self.fails("U1 overlaps open PR #9 (big) on file src/server.ts")

    def test_other_in_flight_task_overlap_fails_unless_recorded(self):
        self.other_task(["src/**"])
        self.use(plan("`src/server.ts`", "`apps/b/main.ts`"))
        self.fails("U1 overlaps task T2 unit U1 (build) on file src/server.ts")
        self.use(plan("`src/server.ts`", "`apps/b/main.ts`",
                      overlaps="\n## Overlaps\n\n- U1 ~ task T2: T2 only adds a comment there\n"))
        self.passes()

    def test_reconciled_unit_of_another_task_is_not_in_flight(self):
        self.other_task(["src/**"], status="reconciled")
        self.use(plan("`src/server.ts`", "`apps/b/main.ts`"))
        self.passes()

    def test_duplicate_source_fails_at_intake(self):
        self.other_task(["lib/**"], source="ISS-1")
        self.fails("task T2 also delivers ISS-1: duplicate work")

    def test_a_document_two_tasks_cite_is_duplicate_work_only_when_both_split_it(self):
        self.other_task(["lib/**"], source="DOC-1")
        path = os.path.join(self.task, "state.json")
        with open(path) as fh:
            st = json.load(fh)
        for source, code in ((["ISS-1", "DOC-1"], 0), (["PRD-2", "DOC-1"], 0), (["DOC-1", "ISS-1"], 1)):
            with open(path, "w") as fh:
                json.dump(dict(st, source=source), fh)
            self.assertEqual(self.gate()[0], code, source)

    # uncomputable

    def test_unreadable_github_is_uncomputable(self):
        self.use(plan("`src/server.ts`", "`apps/b/main.ts`"))
        code, out = self.gate(FAKE_GH_FAIL="1")
        self.assertEqual(code, 3, out)
        self.assertIn("HTTP 502", out)

    def test_cut_off_pr_list_is_uncomputable(self):
        self.prs([{"number": n, "headRefName": f"b{n}", "files": []} for n in range(200)])
        self.use(plan("`src/server.ts`", "`apps/b/main.ts`"))
        code, out = self.gate()
        self.assertEqual(code, 3, out)
        self.assertIn("cut off", out)


if __name__ == "__main__":
    unittest.main()
