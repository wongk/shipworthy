#!/usr/bin/env python3
"""Drive one unit through the delivery loop: its worktree, its index, and each role's headless session.

Usage:
  unit-run.py worktree --task-dir DIR --unit U [--branch NAME]   cut the worktree from origin/<default>,
                                                                 bootstrap it, index it, record it
  unit-run.py brief    --task-dir DIR --unit U                   units/<U>/brief.json from the recorded plan (after
                                                                 worktree, before advance --to build)
  unit-run.py database --task-dir DIR --unit U                   (re)create the unit's own migrated test database
  unit-run.py reindex  --task-dir DIR --unit U                   re-index at a stage boundary
  unit-run.py base     --task-dir DIR --unit U                   a detached checkout of the PR's base at
                                                                 origin/<base>, bootstrapped, with its own
                                                                 database: where shepherd.py evidence --at base
                                                                 runs. Reused and moved to the new tip later
  unit-run.py rebase   --task-dir DIR --unit U [--abort]         a unit at merge whose base moved under it (a
                                                                 conflict, a queue ejection): rebase its branch.
                                                                 Clean: bootstrap, database and index, then records
                                                                 it (transition.py rebased). On conflicts it
                                                                 stops in the rebase for `role --role implementer
                                                                 --mode rebase`, which finishes it the same way;
                                                                 --abort puts the branch back
  unit-run.py role     --task-dir DIR --unit U --role R [--mode M] [--round N] [--model TIER] [--events FILE]
                                                                 run one role; the mode defaults from the unit's
                                                                 status: implementer build|rework|polish (or
                                                                 rebase, asked for: see above), reviewer
                                                                 full, or delta (sonnet) on a polish commit or a
                                                                 unit at merge (with its PR's review threads in
                                                                 units/<U>/pr-threads.json), or acceptance (sonnet)
                                                                 on a unit back from rework whose HEAD is still the
                                                                 reviewed commit (only evidence changed);
                                                                 pr-shepherd route (the unit's poll.py events,
                                                                 --events) or close (replies after the fix is
                                                                 pushed); release-engineer open (push, open the PR;
                                                                 a PR already open: push, then re-apply its title
                                                                 and body) or metadata (regenerate the open PR's
                                                                 title and body, gh pr edit). A release engineer
                                                                 run fails while the open PR's body describes a
                                                                 head other than the PR's. First it migrates the unit
                                                                 database to the branch's pending migrations
  unit-run.py teardown --task-dir DIR --unit U                   after reconcile: drop the index, the worktrees
                                                                 and the databases

State moves only through transition.py; this script never advances a unit. It never pushes: only the release
engineer pushes and opens the pull request, at merge, and the pre-push and pr guards check it.
"""
import argparse
import dataclasses
import glob
import json
import os
import re
import shlex
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import amend  # noqa: E402
import branch_facts as facts  # noqa: E402
import budget  # noqa: E402
import clearance  # noqa: E402
import context_pack  # noqa: E402
import github  # noqa: E402
import patches  # noqa: E402
import pr_proof  # noqa: E402
import release  # noqa: E402
import routing  # noqa: E402
import runlog  # noqa: E402
import sessions  # noqa: E402
import stacking  # noqa: E402
import support  # noqa: E402
import testcode  # noqa: E402
import tree_hold  # noqa: E402
import unit_records  # noqa: E402
from support import plugin_params as params, read_json_or_exit as read_json, same_sha, write_json  # noqa: E402
from schemas import UNIT_CLOSED, UNIT_TERMINAL, validate  # noqa: E402
from sessions import sh  # noqa: E402
from unit_records import archive_round, next_round, preserve  # noqa: E402

PLUGIN = sessions.PLUGIN
LAUNCHER = sessions.LAUNCHER
TRANSITION = sessions.TRANSITION
WORKTREES = sessions.WORKTREES
# The implementer writes the code on opus: on sonnet at medium effort its first reviews found 4.2 defects per 1,000
# lines, against 2.3 for gen-1 builds on opus and fable (24 and 147 PRs, measured 2026-12-22). Its effort is on trial
# (config/trials.json implementer-opus-medium).
ROLE_TIER = {"implementer": "opus", "test-engineer": "sonnet", "reviewer": "opus", "triage": "opus",
             "pr-shepherd": "sonnet", "release-engineer": "haiku"}
# Modes with less to do than their role's main job. A delta review reads only an interdiff over a full review (a large
# one runs on the role's tier: session_tier); an acceptance re-check reads only the criteria against the new evidence;
# the implementer's modes that build nothing apply named small fixes, move a branch or write a record.
MODE_TIER = {"delta": "sonnet", "acceptance": "sonnet", "polish": "sonnet", "rebase": "sonnet", "respond": "sonnet",
             "summary": "sonnet", "evidence": "sonnet"}
# respond: the implementer accepts or contests each review finding (Revision 5.1); rebuttal: the reviewer answers
# triage's push-back on a blocking finding; first: the test engineer writes the tests a brief marks tests-first,
# before the implementer builds. summary: the implementer rewrites only verdict.json's pr_summary for an open PR, no
# commit (ISS-6 #17: a reviewer's thread on the body's Breaking changes had no path at merge). evidence: it
# rewrites only the evidence and assumption text of verdict.json at an unchanged HEAD, which a re-check then judges.
ROLE_MODES = {"implementer": ("build", "rework", "polish", "rebase", "respond", "summary", "evidence"),
              "reviewer": ("full", "delta", "acceptance", "rebuttal"), "test-engineer": ("hygiene", "first"),
              "pr-shepherd": ("route", "close"), "release-engineer": ("open", "metadata")}
MODES = sorted({m for ms in ROLE_MODES.values() for m in ms} | {"contest"})  # contest: triage's, on gate contests
# Roles commit; none pushes, rewrites history or talks to GitHub. The pre-push hook is the second line.
DENY = ["Bash(git push*)", "Bash(git reset*)", "Bash(git rebase*)", "Bash(git checkout*)", "Bash(git switch*)",
        "Bash(git worktree*)", "Bash(git commit --amend*)", "Bash(gh *)", "Bash(curl *)", "Bash(wget *)",
        "WebFetch", "WebSearch", *sessions.CBM_WRITES,
        # The PR watch, and the ready label it alone writes, are the orchestrator's (watch.py also refuses to run
        # under DELIVERY_ROLE, which every role session carries).
        "Bash(python3 */scripts/watch.py*)", "Bash(python3 */scripts/pr_proof.py*)",
        *sessions.PARKING]
FOREGROUND = ("You run headless: nothing wakes you once your turn ends. Run every command in the foreground "
              "(never run_in_background), wait for it, and end with your final message.")
ALLOW = ["Read", "Grep", "Glob", "Write", "Edit", "mcp__cbm", "Bash(git add *)", "Bash(git commit *)",
         "Bash(git diff*)", "Bash(git status*)", "Bash(git log*)", "Bash(git show*)", "Bash(git rev-parse*)",
         "Bash(git patch-id*)", "Bash(git grep*)", "Bash(pnpm *)", "Bash(npx *)", "Bash(python3 *)",
         "Bash(ls*)", "Bash(wc *)", "Bash(cp *)", "Bash(cat *)", "Bash(test *)",
         f"Bash({os.path.join(PLUGIN, 'scripts', 'gates')}/*)"]
# The implementer moves and deletes files (a move is `git mv`; Write cannot create an empty directory).
ROLE_EXTRA = {"reviewer": ["Skill", "Agent", "Task"],
              "implementer": ["Bash(git mv *)", "Bash(git rm *)", "Bash(mkdir *)", "Bash(date)",
                              # Web e2e: `pnpm e2e:host` first (covered by `pnpm *`: minutes, no image build);
                              # the containerized stack for what the host refuses (Clerk-gated, visual).
                              "Bash(e2e/run-containerized.sh *)", "Bash(./e2e/run-containerized.sh *)",
                              # The Clerk-free run the brief names (no live-Clerk spec selected).
                              "Bash(CLERK_SECRET_KEY= e2e/run-containerized.sh *)",
                              # The source gates as CI's lint job runs them: the ratchet compares with main.
                              "Bash(SOURCE_GATE_BASE_REF=origin/main pnpm check:source-gates*)"]}
# The implementer's rebase mode resolves the conflicts unit-run.py rebase stopped at: it may take a side and
# continue, never start, skip or abandon a rebase.
REBASE_LIFT = ("Bash(git rebase*)", "Bash(git checkout*)")
REBASE_ALLOW = ["Bash(git rebase --continue)", "Bash(git checkout --ours *)", "Bash(git checkout --theirs *)"]
REBASE_DENY = ["Bash(git rebase --abort*)", "Bash(git rebase --skip*)", "Bash(git rebase --quit*)",
               "Bash(git rebase --onto*)", "Bash(git rebase -i*)", "Bash(git rebase --edit-todo*)"]
# Base changes after which the worktree's installed packages and generated clients are stale.
BOOTSTRAP_INPUTS = ("pnpm-lock.yaml", "package.json", "schema.prisma", "migration.sql")
# The two roles that talk to GitHub. Each gets only the gh commands its job needs, in place of the blanket
# `gh *` deny; anything not allowed is still denied (a headless session cannot ask). Deny beats allow, so the
# narrow denies below hold inside an allowed prefix.
GH_ALLOW = {
    "release-engineer": ["Bash(git push *)", "Bash(gh pr create *)", "Bash(gh pr view*)", "Bash(gh stack *)"],
    # issues/*/comments: the one PR comment answering a review body or a PR comment finding (pr-guard checks it like
    # a thread reply; ISS-6 U2's answer to a human review was refused by the permission prompt).
    "pr-shepherd": ["Bash(gh api graphql*)", "Bash(gh api repos/*/pulls/*/comments*)",
                    "Bash(gh api repos/*/issues/*/comments*)", "Bash(gh pr checks*)",
                    "Bash(gh run view*)", "Bash(gh pr view*)"],
}
GH_DENY = {
    # --force-with-lease stays allowed: it is how a rebased unit (orchestrator rebase on a conflict) is pushed,
    # and it refuses when the remote moved. Bare --force and -f are denied.
    "release-engineer": ["Bash(git push --force)", "Bash(git push --force *)", "Bash(git push * --force)",
                         "Bash(git push * --force *)", "Bash(git push -f*)", "Bash(git push * -f*)",
                         "Bash(git push *+*)", "Bash(git push --delete*)", "Bash(git push *--delete*)",
                         "Bash(gh pr merge*)", "Bash(gh stack merge*)", "Bash(gh stack unstack*)"],
    "pr-shepherd": ["Bash(gh pr merge*)"],
}
# The release engineer's metadata path (a failed PR metadata check) changes only the open PR's title and body:
# exactly `gh pr edit <n> --title <t> --body-file <f>`, which the pr guard checks like `gh pr create`. It pushes
# nothing and opens nothing. A push to an already-open PR (mode open, `pr` set) applies the same edit after it,
# so the PR body never describes an older head; opening a new PR may not edit at all.
EDIT_RULE = "Bash(gh pr edit * --title * --body-file *)"
EDIT_DENY = ["Bash(gh pr edit *--add-*)", "Bash(gh pr edit *--remove-*)", "Bash(gh pr edit *--base*)",
             "Bash(gh pr edit * --body *)", "Bash(gh pr edit * -b *)"]
GH_ALLOW_MODE = {("release-engineer", "metadata"): [EDIT_RULE, "Bash(gh pr view*)"]}
GH_DENY_MODE = {("release-engineer", "open"): ["Bash(gh pr edit*)"], ("release-engineer", "metadata"): EDIT_DENY}
# The shepherd routes; it never fixes. It writes only its own unit directory and cannot stage or commit.
SHEPHERD_DROP = ("Write", "Edit", "Bash(git add *)", "Bash(git commit *)", "Bash(cp *)")
PAGE = github.PAGE
# Roles may not run gh, so the driver reads the PR's review threads for a delta review at merge.
PR_THREADS_QUERY = """query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      url
      headRefOid
      %s
    }
  }
}""" % github.THREAD_FIELDS
PENDING_MIGRATIONS = re.compile(r"have not yet been applied", re.I)


def state(task_dir):
    with open(os.path.join(task_dir, "state.json")) as fh:
        return json.load(fh)


def post_pr(task_dir, uid, u):
    """Is the unit reviewing commits made after its PR opened? At merge, or at a polish once the unit has gone from
    merge to polish: a polish that triage reopened after that one is still answering the PR (ISS-6 U3)."""
    if u["status"] == "merge":
        return True
    return u["status"] == "polish" and any(h.get("unit") == uid and (h.get("from"), h.get("to")) == ("merge", "polish")
                                           for h in state(task_dir).get("history", []))


def unit(task_dir, uid):
    return next(u for u in state(task_dir)["units"] if u["id"] == uid)


def unit_dir(task_dir, uid):
    d = os.path.join(task_dir, "units", uid)
    os.makedirs(d, exist_ok=True)
    return d


def cbm(tool, args):
    p = params()["code_intelligence"]
    return sessions.cbm(sessions.npx_cbm(p["version"]), os.path.expanduser(p["cache_dir"]), tool, args)


def index(task_dir, uid, wt):
    t = time.monotonic()
    project = sessions.index_project(wt, cbm, "worktree")
    head = sh("git", "-C", wt, "rev-parse", "HEAD")
    rec = {"cbm_project": project, "indexed_head": head, "indexed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "secs": round(time.monotonic() - t, 1)}
    with open(os.path.join(unit_dir(task_dir, uid), "index.json"), "w") as fh:
        json.dump(rec, fh, indent=2)
    print(f"indexed {wt} at {head[:12]} as {project} in {rec['secs']}s")
    return rec


def db_urls(task_dir, uid, suffix=""):
    """(name, the main checkout's URL, the unit's URL, the server's admin URL). `suffix` names another database of
    the unit's (`_base`: its base checkout's)."""
    from urllib.parse import urlsplit, urlunsplit
    p = params()
    db = p["repo"]["unit_database"]
    main_env = os.path.join(os.path.expanduser(p["repo"]["root"]), db["env_file"])
    with open(main_env) as fh:
        line = next(l for l in fh if l.startswith(db["env_key"] + "="))
    url = line.split("=", 1)[1].strip().strip('"')
    name = "".join(ch if ch.isalnum() else "_" for ch in f"delivery_{state(task_dir)['task_id']}_{uid}{suffix}".lower())
    parts = urlsplit(url)
    return (name, url, urlunsplit(parts._replace(path="/" + name)), urlunsplit(parts._replace(path="/postgres")))


def db_execute(wt, admin_url, sql):
    p = params()["repo"]["unit_database"]
    env = dict(os.environ, **{p["env_key"]: admin_url})
    return subprocess.run(["pnpm", "exec", "prisma", "db", "execute", "--stdin"], cwd=os.path.join(wt, p["prisma_dir"]),
                          env=env, input=sql, capture_output=True, text=True)


def unit_database(task_dir, uid, wt, suffix="", record="database.json"):
    """Give the unit its own migrated database, so its integration tests never touch the shared dev database
    (which other worktrees, on other commits, also use) and never depend on its migration state."""
    p = params()["repo"]["unit_database"]
    name, _, unit_url, admin = db_urls(task_dir, uid, suffix)
    r = db_execute(wt, admin, f'CREATE DATABASE "{name}";')
    if r.returncode != 0 and "already exists" not in (r.stdout + r.stderr):
        sys.exit(f"create database {name}: {(r.stderr or r.stdout).strip()[-800:]}")
    key = p["env_key"] + "="
    rewired = []
    for root, dirs, files in os.walk(wt):
        dirs[:] = [d for d in dirs if d not in ("node_modules", ".git", ".next", "dist")]
        if root[len(wt):].count(os.sep) > 3:
            dirs[:] = []
        for f in files:
            path = os.path.join(root, f)
            if not f.startswith(".env") or f.endswith(".example"):
                continue
            with open(path) as fh:
                text = fh.read()
            if not any(l.startswith(key) for l in text.splitlines()):
                continue
            # The bootstrap symlinks env files from the main checkout; write a worktree-only copy instead.
            text = "\n".join(f'{key}"{unit_url}"' if l.startswith(key) else l for l in text.splitlines()) + "\n"
            os.unlink(path)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(text)
            rewired.append(os.path.relpath(path, wt))
    migrate_deploy(wt, name)
    with open(os.path.join(unit_dir(task_dir, uid), record), "w") as fh:
        json.dump({"name": name, "env_files": rewired}, fh, indent=2)
    print(f"database {name} migrated; {len(rewired)} env file(s) point at it")


def tests_first(task_dir, uid, wt):
    """{test file: the assertion lines a `mode: first` session added to it, and the commit its span ended at}."""
    out = {}
    for run in read_json(os.path.join(unit_dir(task_dir, uid), "test-engineer-runs.json")) or []:
        if run.get("mode") != "first" or not run.get("from") or run.get("from") == run.get("to"):
            continue
        if not all(testcode.is_commit(wt, c) for c in (run["from"], run["to"])):
            continue
        for path, (added, _) in testcode.file_diffs(wt, run["from"], run["to"]).items():
            asserts = [ln for ln in added if testcode.ASSERTION.search(ln)]
            if testcode.is_test_file(path) and asserts:
                out[path] = (asserts, run["to"])
    return out


def restore_tests_first(task_dir, uid, wt):
    """Put back each tests-first file a later commit cut an assertion from (removal-scope's rule; verdict.json
    test_edits excepted), as it stood when its span ended, in one commit. ISS-10 U3: the hygiene pass deleted
    a tests-first file as a duplicate and cut an assertion from another, and removal-scope refused hygiene."""
    edits = {e.get("file") for e in (read_json(os.path.join(unit_dir(task_dir, uid), "verdict.json")) or {})
             .get("test_edits") or []}
    restored = []
    for path, (asserts, to) in sorted(tests_first(task_dir, uid, wt).items()):
        names = testcode.tests_first_names(wt, to, path, edits)
        if names is None:
            continue
        def text_at(commit):
            for name in reversed(names):
                p = subprocess.run(["git", "-C", wt, "show", f"{commit}:{name}"], capture_output=True, text=True)
                if p.returncode == 0:
                    return p.stdout
            return ""
        def holds(commit):
            return set(asserts) <= set(text_at(commit).split("\n"))
        if holds("HEAD"):
            continue
        # As it stood just before the first commit that cut one, so later edits that kept them stay.
        later = git_out(wt, "rev-list", "--reverse", f"{to}..HEAD", "--", *names)[1].split()
        cut = next((c for c in later if not holds(c)), None)
        good = f"{cut}^" if cut else to
        full = os.path.join(wt, names[-1])
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as fh:
            fh.write(text_at(good))
        restored.append(names[-1])
    if restored:
        sh("git", "-C", wt, "add", "--", *restored)
        code, out = git_all(wt, "commit", "-q", "-m", f"{state(task_dir)['task_id'].upper()}: restore tests-first "
                            "tests cut after the build", "--", *restored)
        if code != 0:
            # Never leave a refused restore staged: the next session would build on it.
            sh("git", "-C", wt, "reset", "-q", "HEAD", "--", *restored)
            for path in restored:
                if git_out(wt, "cat-file", "-e", f"HEAD:{path}")[0] == 0:
                    sh("git", "-C", wt, "checkout", "-q", "HEAD", "--", path)
                else:
                    os.unlink(os.path.join(wt, path))
            sys.exit(f"restoring tests-first tests cut after the build ({', '.join(restored)}) was refused by the commit "
                     "hook; the worktree is as it was. If the change was meant, list each file in verdict.json "
                     f"test_edits with its criterion:\n{out[-1500:]}")
        for path in restored:
            print(f"RESTORED {path}: a tests-first test changes only through verdict.json test_edits")
    return restored


def database_env(task_dir, uid, env):
    """Point a role session's environment at the unit's own database (params repo.unit_database env_key), or, with
    none recorded, drop the key so nothing in the session reaches the shared dev database. ISS-10 U3: the
    integration tests skip without DATABASE_URL, the headless test engineer was denied every command that set it
    (`VAR=... cmd`, `env`, `export`, sourcing .env), and fail-proof was left with no proofs."""
    p = params()["repo"].get("unit_database")
    if not p:
        return
    env.pop(p["env_key"], None)
    db = read_json(os.path.join(unit_dir(task_dir, uid), "database.json"))
    if not db:
        return
    name, _, unit_url, _ = db_urls(task_dir, uid)
    if db.get("name") == name and name.startswith("delivery_"):
        env[p["env_key"]] = unit_url


def migrate_deploy(wt, name):
    p = params()["repo"]["unit_database"]
    m = subprocess.run(["pnpm", "exec", "prisma", "migrate", "deploy"], cwd=os.path.join(wt, p["prisma_dir"]),
                       capture_output=True, text=True)
    if m.returncode != 0:
        sys.exit(f"migrate deploy into {name}: {(m.stderr or m.stdout).strip()[-800:]}")


def follow_branch_database(task_dir, uid, wt):
    """Apply the branch's pending migrations to the unit database, so no role tests against a stale schema (a
    branch cut from, or rebased onto, a newer main carries migrations the database was never given)."""
    p = params()["repo"].get("unit_database")
    if not p:
        return
    db = read_json(os.path.join(unit_dir(task_dir, uid), "database.json"))
    if db is None:
        # Without its own database the unit's env files name the shared dev database: never migrate that.
        sys.exit(f"unit {uid} has no units/{uid}/database.json: run unit-run.py database first")
    s = subprocess.run(["pnpm", "exec", "prisma", "migrate", "status"], cwd=os.path.join(wt, p["prisma_dir"]),
                       capture_output=True, text=True)
    out = s.stdout + s.stderr
    if s.returncode == 0:
        return
    lines = out.splitlines()
    at = next((i for i, l in enumerate(lines) if PENDING_MIGRATIONS.search(l)), None)
    if at is None:
        sys.exit(f"prisma migrate status for {db['name']}: exit {s.returncode}; cannot tell whether the unit "
                 f"database is at the branch's migrations:\n{out.strip()[-800:]}")
    names = []
    for l in lines[at + 1:]:
        if not l.strip():
            break
        names.append(l.strip())
    migrate_deploy(wt, db["name"])
    print(f"database {db['name']}: applied {len(names)} pending migration(s): {', '.join(names)}")


def transition(*args):
    print(sh(sys.executable, TRANSITION, *args))


def cmd_worktree(a):
    p = params()
    st = state(a.task_dir)
    repo = os.path.expanduser(p["repo"]["root"])
    default = p["repo"]["default_branch"]
    u = unit(a.task_dir, a.unit)
    if u.get("worktree"):
        sys.exit(f"unit {a.unit} already has worktree {u['worktree']}")
    parent = u.get("stacked_on") and unit(a.task_dir, u["stacked_on"])
    if parent and parent["status"] not in UNIT_CLOSED and parent["status"] != "merge":
        sys.exit(f"unit {a.unit} is stacked on {parent['id']}, which is {parent['status']}: cut its worktree once "
                 f"{parent['id']}'s PR is open (merge), from the branch as it was reviewed")
    onto = stacking.rebase_target(parent, default)
    sh("git", "-C", repo, "fetch", "-q", "origin", default)
    base = sh("git", "-C", repo, "rev-parse", f"origin/{default}" if onto == default else f"refs/heads/{onto}")
    branch = a.branch or f"delivery/{st['task_id'].lower()}-{a.unit.lower()}"
    wt = os.path.join(WORKTREES, f"{st['task_id'].lower()}-{a.unit.lower()}")
    os.makedirs(WORKTREES, exist_ok=True)
    sh("git", "-C", repo, "worktree", "add", "-q", "-b", branch, wt, base)
    for field, value in (("worktree", wt), ("branch", branch), ("base", base)):
        transition("set-unit", a.task_dir, "--unit", a.unit, "--field", field, "--value", value)
    bootstrap(a.task_dir, a.unit, wt)
    index(a.task_dir, a.unit, wt)


def bootstrap(task_dir, uid, wt, suffix=""):
    """Run the repo's bootstrap in the worktree, then give it the unit's own migrated database (`suffix` `_base`:
    the base checkout and its database)."""
    p = params()
    print(f"bootstrapping {wt}")
    boot = subprocess.run([os.path.join(wt, p["repo"]["bootstrap"])], cwd=wt, capture_output=True, text=True)
    log = f"bootstrap{suffix}.log"
    with open(os.path.join(unit_dir(task_dir, uid), log), "w") as fh:
        fh.write(boot.stdout + boot.stderr)
    if boot.returncode != 0:
        sys.exit(f"bootstrap exited {boot.returncode}; see units/{uid}/{log}")
    # Ignored files the bootstrap generates that the repo's own pre-push lint still scans (step 4: 2,302 Biome
    # errors from the Desktop mesh bundle). Nothing a unit runs needs them.
    for rel in p["repo"].get("bootstrap_remove", []):
        if os.path.exists(os.path.join(wt, rel)):
            os.remove(os.path.join(wt, rel))
            print(f"removed bootstrap output {rel} (params repo.bootstrap_remove)")
    if p["repo"].get("unit_database"):
        unit_database(task_dir, uid, wt, suffix, f"database{suffix}.json")


def base_ref(st, u):
    """origin/<the branch the unit's PR targets>: a stacked unit's unmerged parent, else the default branch."""
    return "origin/" + stacking.pr_base(st, u, params()["repo"]["default_branch"])


def cmd_base(a):
    """The base checkout CI evidence runs in (shepherd.py evidence --at base). Never the operator's main checkout:
    it is theirs, and in ISS-12 it sat behind origin/main, so no base run was possible. Its database is its own
    (`_base`), never the shared dev database."""
    p = params()
    st, u = state(a.task_dir), unit(a.task_dir, a.unit)
    repo = os.path.expanduser(p["repo"]["root"])
    ref = base_ref(st, u)
    sh("git", "-C", repo, "fetch", "-q", "origin")
    tip = sh("git", "-C", repo, "rev-parse", ref)
    rec_path = os.path.join(unit_dir(a.task_dir, a.unit), "base.json")
    rec = read_json(rec_path)
    wt = rec["worktree"] if rec else os.path.join(WORKTREES, f"{st['task_id'].lower()}-{a.unit.lower()}-base")
    if rec and os.path.isdir(wt):
        if rec["commit"] == tip and rec["ref"] == ref:
            print(f"base checkout {wt} already at {ref} {tip[:12]}")
            return
        changed = sh("git", "-C", wt, "diff", "--name-only", rec["commit"], tip).splitlines()
        sh("git", "-C", wt, "checkout", "-q", "--detach", tip)
        if any(os.path.basename(f) in BOOTSTRAP_INPUTS for f in changed):
            bootstrap(a.task_dir, a.unit, wt, "_base")
        elif p["repo"].get("unit_database"):
            migrate_deploy(wt, db_urls(a.task_dir, a.unit, "_base")[0])
    else:
        os.makedirs(WORKTREES, exist_ok=True)
        sh("git", "-C", repo, "worktree", "add", "-q", "--detach", wt, tip)
        bootstrap(a.task_dir, a.unit, wt, "_base")
    write_json(rec_path, {"worktree": wt, "ref": ref, "commit": tip})
    print(f"base checkout {wt} at {ref} {tip[:12]}; recorded in units/{a.unit}/base.json")


def carry_review(task_dir, uid, u, review):
    """Carry review.json over a rebase that only moved the change (patches.only_rebased): archive it, and write it
    again for HEAD with `carried_from`, `carried_base` and the new verbatim `patch_hash`. True when carried. A file
    main changed under the unit does not stop it: the build gates, CI and the merge queue test the result."""
    wt, base = u["worktree"], u["base"]
    old_base = review.get("carried_base") or review.get("base")
    old_commit = review.get("carried_from") or review.get("commit")
    if not old_base or not patches.only_rebased(wt, old_base, old_commit, base, "HEAD"):
        return False
    head = git_out(wt, "rev-parse", "HEAD")[1]
    try:
        phash = patches.patch_hash(wt, base, head)
    except RuntimeError as e:
        print(f"cannot carry the review over the rebase ({e})")
        return False
    preserve(task_dir, uid, "review")
    carried = {k: v for k, v in review.items() if k != "patch_id"}
    carried.update(commit=head, base=base, patch_hash=phash, carried_from=old_commit, carried_base=old_base)
    write_json(os.path.join(unit_dir(task_dir, uid), "review.json"), carried)
    print(f"the rebase only moved the change reviewed at {old_commit[:12]}: its review carries over to {head[:12]}; "
          "no reviewer runs")
    return True


def rebased_basis(task_dir, uid, u, prior):
    """(base, tree) for a delta over `prior`, a reviewed commit a rebase took off the branch: the base it was reviewed
    on, and git's own merge of it into the unit's new base, which `git diff <tree> HEAD` compares with. (None, None)
    when no full or carried review of `prior` on another base is on record, or git cannot merge it."""
    wt = u["worktree"]
    for path in unit_records.newest_first(unit_dir(task_dir, uid), "review"):
        doc = read_json(path)
        if not isinstance(doc, dict) or not same_sha(doc.get("commit"), prior) or not doc.get("base") or \
                not (doc.get("mode") == "full" or doc.get("carried_from")) or same_sha(doc["base"], u["base"]):
            continue
        try:
            return doc["base"], patches.automatic_merge(wt, doc["base"], prior, u["base"])[0]
        except RuntimeError as e:
            print(f"no interdiff over the rebase: {e}")
    return None, None


def off_branch(wt, commit):
    """True when git says `commit` is not an ancestor of HEAD: a rebase rewrote it."""
    return git_out(wt, "merge-base", "--is-ancestor", commit, "HEAD")[0] == 1


# An interdiff over this many lines is new code in bulk: its delta review runs on the full reviewer's model.
SMALL_REWORK = 200


def interdiff_lines(wt, prior):
    """Lines changed by the commits since `prior`; None when it is not on the branch, there is no new commit (the
    acceptance re-check covers an evidence-only rework) or git cannot say."""
    if not wt or not prior or git_out(wt, "merge-base", "--is-ancestor", prior, "HEAD")[0] != 0:
        return None
    code, head = git_out(wt, "rev-parse", "HEAD")
    if code or head == prior:
        return None
    return diff_lines(wt, prior)


def diff_lines(wt, since):
    """Lines changed between `since`, a commit or a tree, and HEAD; None when git cannot say."""
    code, stat = git_out(wt, "diff", "--numstat", since, "HEAD")
    if code:
        return None
    return sum(int(n) for line in stat.splitlines() for n in line.split("\t")[:2] if n.isdigit())


def rework_review(task_dir, uid, u, review):
    """How the unit, back at review from a rework of the full `review`, is reviewed: {mode, fixes, lines, full_reviews,
    why}, kept in the run's record; None when there is no interdiff to read. The full review is repeated only past
    params unit_loop.full_rereview: a review that led to many fixes likely missed some too."""
    lines = interdiff_lines(u.get("worktree"), review.get("commit")) if review.get("mode") == "full" else None
    if not lines:
        return None
    rule = params()["unit_loop"]["full_rereview"]
    fixes = len(owed_fixes(task_dir, uid, review["commit"]))
    docs = unit_records.distinct_rounds(unit_dir(task_dir, uid), "review")
    fulls = len({d["commit"] for d in docs if d.get("mode") == "full" and not d.get("carried_from")})
    size = f"{fixes} fix(es), {lines} lines"
    if fixes < rule["min_fixes"] or lines <= rule["over_lines"]:
        mode, why = "delta", f"{size}: a full review is repeated at {rule['min_fixes']} fixes over {rule['over_lines']} lines"
    elif fulls > rule["per_unit"]:
        mode, why = "delta", f"{size}, but the unit has had its {rule['per_unit']} repeated full review(s)"
    else:
        mode, why = "full", f"{size}: enough was wrong that the first review likely missed some"
    return {"mode": mode, "fixes": fixes, "lines": lines, "full_reviews": fulls, "why": why}


def session_tier(role, mode, lines=None):
    """The model tier of a session. lines: the size of the interdiff a delta review reads."""
    if mode == "delta" and (lines or 0) > SMALL_REWORK:
        return ROLE_TIER[role]
    return MODE_TIER.get(mode, ROLE_TIER[role])


def git_out(wt, *argv):
    """(exit code, stdout) of a git command in the worktree, never opening an editor."""
    p = subprocess.run(["git", "-C", wt, *argv], capture_output=True, text=True, env=dict(os.environ, GIT_EDITOR="true"))
    return p.returncode, p.stdout.strip()


def git_all(wt, *argv):
    """(exit code, stdout and stderr) of a git command in the worktree."""
    p = subprocess.run(["git", "-C", wt, *argv], capture_output=True, text=True)
    return p.returncode, (p.stdout + p.stderr).strip()


def rebase_path(task_dir, uid):
    return os.path.join(unit_dir(task_dir, uid), "rebase.json")


def mid_rebase(task_dir, u):
    """Is the unit's rebase still to be finished and recorded? A unit at merge in rebase mode always is; recording it
    moves the unit's base off the one it started from."""
    rec = read_json(rebase_path(task_dir, u["id"]))
    return u["status"] == "merge" or bool(rec and not rec["finished"] and rec["old_base"] == u["base"])


def unsettled(task_dir, u, head):
    """What a unit at polish still has to settle at HEAD before a rebase, or None. Findings, fixes and evidence are
    tied to the commit they were made at, and a review carried over a rebase goes straight to merge."""
    d = unit_dir(task_dir, u["id"])
    review, triage = read_json(os.path.join(d, "review.json")) or {}, read_json(os.path.join(d, "triage.json")) or {}
    owed = owed_fixes(task_dir, u["id"], head)
    if owed and not ledger_answers(task_dir, u["id"], owed):
        return f"{len(owed)} fix(es) owed: run the implementer"
    if not same_sha(review.get("commit") or "-", head) or review.get("carried_from"):
        return None
    if not owed and review.get("findings") and not same_sha(triage.get("review_commit") or "-", head):
        return f"{len(review['findings'])} finding(s) of the review not triaged: advance to triage"
    if routing.evidence_unchecked(review, read_json(os.path.join(d, EVIDENCE_REFRESH)) or {}):
        return "evidence rewritten and not re-checked: run the reviewer"
    return None


def cmd_rebase(a):
    u = unit(a.task_dir, a.unit)
    wt, path = u.get("worktree"), rebase_path(a.task_dir, a.unit)
    if u["status"] not in ("merge", "polish") or not wt:
        sys.exit(f"unit {a.unit} is {u['status']}: only a unit at merge or polish, with its worktree, is rebased")
    if a.abort:
        if not facts.rebase_in_progress(wt):
            sys.exit(f"no rebase in progress in {wt}")
        sh("git", "-C", wt, "rebase", "--abort")
        os.remove(path)
        print(f"rebase aborted: {u['branch']} is back at {git_out(wt, 'rev-parse', 'HEAD')[1][:12]}")
        return
    if facts.rebase_in_progress(wt):
        sys.exit(f"a rebase is already in progress in {wt}: run role --role implementer --mode rebase, or rebase --abort")
    prior = read_json(path)
    if prior and not prior["finished"] and mid_rebase(a.task_dir, u) and git_out(wt, "merge-base", "--is-ancestor", prior["onto"], "HEAD")[0] == 0:
        return finish_rebase(a.task_dir, a.unit)  # it ended, and recording it failed: pick up there
    if git_out(wt, "status", "--porcelain")[1]:
        sys.exit(f"{wt} has uncommitted changes: refusing to rebase")
    first = u["status"] == "polish" and unsettled(a.task_dir, u, git_out(wt, "rev-parse", "HEAD")[1])
    if first:
        sys.exit(f"unit {a.unit}: {first} first, then rebase; the rebase would lose it")
    target = stacking.rebase_target(u.get("stacked_on") and unit(a.task_dir, u["stacked_on"]),
                                    params()["repo"]["default_branch"])
    sh("git", "-C", wt, "fetch", "-q", "origin", target)
    remote = f"origin/{u['branch']}"
    theirs = git_out(wt, "fetch", "-q", "origin", u["branch"])[0] == 0 and patches.moved_base(
        wt, u["base"], "HEAD", remote, f"origin/{target}")
    onto = theirs or sh("git", "-C", wt, "rev-parse", f"origin/{target}")
    if not theirs and git_out(wt, "merge-base", "--is-ancestor", onto, "HEAD")[0] == 0:
        sys.exit(f"{u['branch']} already contains origin/{target} at {onto[:12]}: nothing to rebase")
    changed = git_out(wt, "diff", "--name-only", u["base"], onto)[1].splitlines()
    rec = {"unit": a.unit, "onto": onto, "target": target, "old_base": u["base"],
           "old_head": sh("git", "-C", wt, "rev-parse", "HEAD"), "conflicts": [], "finished": False,
           "commits": git_out(wt, "log", "--reverse", "--format=%s", f"{u['base']}..HEAD")[1].splitlines(),
           "bootstrap": any(os.path.basename(f) in BOOTSTRAP_INPUTS for f in changed),
           "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    # GitHub already rebased the branch (the PRs above a merged one of its stack) and changed nothing else: take its
    # commits. The same rebase made here would have other ids, and a second push, CI run and test proof (ISS-14 U13).
    write_json(path, rec)  # before the branch moves: a run killed after it resumes above
    code, out = git_out(wt, *(["reset", "-q", "--hard", remote] if theirs else ["rebase", "--onto", onto, u["base"]]))
    if code and not facts.rebase_in_progress(wt):
        sys.exit(f"git {'reset to ' + remote if theirs else 'rebase onto ' + onto[:12]}: exit {code}: {out[-800:]}")
    if code:
        rec["conflicts"] = git_out(wt, "diff", "--name-only", "--diff-filter=U")[1].splitlines()
    write_json(path, rec)
    if code:
        print(f"rebase onto origin/{target} {onto[:12]} stopped on {len(rec['conflicts'])} conflicted file(s): "
              f"{', '.join(rec['conflicts'][:10])}\nnext: role --role implementer --mode rebase")
        return
    if theirs:
        print(f"GitHub had already rebased {u['branch']} onto {onto[:12]} and changed nothing else: the worktree is now at "
              f"the PR's own head, {git_out(wt, 'rev-parse', 'HEAD')[1][:12]}, so there is nothing to push unless a gate "
              "needs a fix. If the PR still conflicts, run rebase again once the unit is back at merge")
    finish_rebase(a.task_dir, a.unit)


def finish_rebase(task_dir, uid):
    """Record a rebase that ended: every commit the unit had must still be there. The worktree's packages, database
    and index come to the new base first, so a failure there leaves the unit on its old base, and `rebase` resumes here."""
    u, path = unit(task_dir, uid), rebase_path(task_dir, uid)
    wt, rec = u["worktree"], read_json(path)
    if facts.rebase_in_progress(wt):
        sys.exit(f"unit {uid}: the rebase is not finished ({wt}): run the implementer in rebase mode again, or "
                 "rebase --abort and put it to the operator")
    if git_out(wt, "merge-base", "--is-ancestor", rec["onto"], "HEAD")[0]:
        sys.exit(f"unit {uid}: HEAD does not contain {rec['onto'][:12]}, the commit it was rebased onto")
    ours = git_out(wt, "log", "--format=%s", f"{rec['onto']}..HEAD")[1].splitlines()
    lost = [s for s in rec["commits"] if s not in ours]
    if lost:
        sys.exit(f"unit {uid}: the rebase dropped {len(lost)} of the unit's commits ({'; '.join(lost[:5])}): an "
                 "escalation for the digest, not a merge")
    if git_out(wt, "status", "--porcelain")[1]:
        sys.exit(f"unit {uid}: {wt} has uncommitted changes: the rebase is not recorded; commit them, then rerun rebase")
    if rec["bootstrap"]:
        bootstrap(task_dir, uid, wt)
    else:
        follow_branch_database(task_dir, uid, wt)
    index(task_dir, uid, wt)
    transition("rebased", task_dir, "--unit", uid)
    rec.update(finished=True, new_head=git_out(wt, "rev-parse", "HEAD")[1])
    write_json(path, rec)
    print("next: the build gates; a failure the new base causes goes to role --role implementer --mode rebase; then "
          "the reviewer, which reads only what the rebase changed beyond moving the unit (nothing, when that is all)")


def cmd_database(a):
    unit_database(a.task_dir, a.unit, unit(a.task_dir, a.unit)["worktree"])


def cmd_reindex(a):
    index(a.task_dir, a.unit, unit(a.task_dir, a.unit)["worktree"])


def role_mode(role, status, requested, after_delta=False):
    """The mode `role` runs in for a unit at `status`; exits on one the role or the status does not allow.
    after_delta: the unit is back at review from a rework of a delta review's finding (a polish commit's finding;
    a unit polishes once). The full review still covers an ancestor, so the new interdiff takes a delta too."""
    if requested == "contest":
        # Triage rules on a role's contest of a failed gate, at whatever step the gate failed.
        if role != "triage":
            sys.exit("--mode contest is triage's: it rules on gate contests")
        return "contest"
    if role in GH_ALLOW and status != "merge":
        sys.exit(f"{role} runs only on a unit at merge (its PR open or about to be); {status} is not")
    # A role run at the wrong status writes an artifact the gates then judge out of order (ISS-11 U1: triage
    # ran while the unit was still in review, because the review -> triage transition had been refused).
    at = {"reviewer": ("review", "polish", "merge"), "triage": ("triage", "merge")}.get(role)
    if (role, requested) in (("reviewer", "rebuttal"), ("implementer", "respond")):
        at = ("triage",)
    if at and status not in at:
        sys.exit(f"{role} runs only on a unit at {' or '.join(at)}; {status} is not")
    if status == "triage" and role in ("implementer", "reviewer") and requested not in ("respond", "rebuttal"):
        sys.exit(f"{role} at triage runs only as {'respond' if role == 'implementer' else 'rebuttal'}")
    modes = ROLE_MODES.get(role)
    if not modes:
        if requested:
            sys.exit(f"--mode does not apply to {role}")
        return None
    if role == "reviewer":
        # At merge, the only thing left to review is a fix pushed after the PR opened (PR review feedback).
        mode = requested or ("delta" if status in ("polish", "merge") or (after_delta and status == "review") else "full")
    elif role == "pr-shepherd":
        mode = requested or "route"
    elif role == "release-engineer":
        mode = requested or "open"
    elif role == "test-engineer":
        mode = requested or "hygiene"
        if mode == "first" and status != "build":
            sys.exit(f"{role} --mode first writes tests before the implementer builds: the unit must be at build; "
                     f"{status} is not")
    elif requested == "respond":
        mode = requested
    elif requested == "summary":
        mode = requested
        if status not in ("polish", "merge"):
            sys.exit(f"{role} --mode summary rewrites an open PR's summary: the unit must be at polish or merge; "
                     f"{status} is not")
    elif requested == "evidence":
        mode = requested
        if status not in ("polish", "merge"):
            sys.exit(f"{role} --mode evidence runs only on a unit at polish or merge, whose review covers HEAD; "
                     f"{status} is not")
    else:
        mode = requested or {"rework": "rework", "polish": "polish"}.get(status, "build")
        # A PR fix waits for polish: an implementer at merge has nothing to do (ISS-13 U2: $0.28 for nothing).
        if status == "merge" and mode != "rebase":
            sys.exit(f"{role} does not run at merge: advance the unit to polish for a PR fix, or unit-run.py rebase")
        if mode == "rebase" and status not in ("merge", "polish"):
            sys.exit(f"{role} --mode rebase runs only on a unit being rebased (at merge, or polish after); {status} is not")
    if mode not in modes:
        sys.exit(f"{role} has no mode {mode!r}; it has {', '.join(modes)}")
    if mode == "polish" and status != "polish":
        sys.exit(f"{role} --mode polish runs only on a unit at polish; {status} is not")
    if mode == "delta" and status not in ("polish", "merge") and not (after_delta and status == "review"):
        sys.exit(f"{role} --mode delta runs only on a unit at polish or merge, or back at review from a rework of a "
                 f"delta review's finding; {status} is not")
    if mode == "acceptance" and status not in ("review", "polish"):
        sys.exit(f"{role} --mode acceptance runs only on a unit back at review from rework, or at polish after "
                 f"--mode evidence; {status} is not")
    return mode


def acceptance_basis(task_dir, uid, u):
    """(review, None) when the unit is back at review from rework with HEAD still the commit of the review it
    returns from: the rework changed only evidence, so there is no new code to review. (None, why) otherwise. Any mode
    of review will do: a delta rests on a full review of its own prior commit, and review-coverage checks both
    (ISS-18 U2: a delta review's one finding was the operator's to decide, and no review could follow). A unit at
    polish qualifies when its evidence was rewritten at HEAD (`--mode evidence`)."""
    if u["status"] == "polish":
        refresh = read_json(os.path.join(unit_dir(task_dir, uid), EVIDENCE_REFRESH)) or {}
        if not u.get("worktree") or refresh.get("commit") != git_out(u["worktree"], "rev-parse", "HEAD")[1]:
            return None, f"unit {uid} is at polish and its evidence was not rewritten at HEAD (--mode evidence)"
    elif u["status"] != "review" or not u.get("rework_rounds"):
        return None, f"unit {uid} is not back at review from rework"
    review = read_json(os.path.join(unit_dir(task_dir, uid), "review.json"))
    if review is None or validate("review", review)[0]:
        return None, "no valid review.json to return from"
    if not u.get("worktree"):
        return None, "no worktree"
    head = sh("git", "-C", u["worktree"], "rev-parse", "HEAD")
    if not same_sha(review["commit"], head):
        return None, (f"HEAD {head[:12]} is not the reviewed commit {review['commit'][:12]}: the rework changed code, "
                      "so it gets a full or a delta review")
    return review, None


def merged_below(st, u):
    """[(base, head)] of the merged units `u` was stacked on, nearest first."""
    by_id, out = {x["id"]: x for x in st["units"]}, []
    below = by_id.get(u.get("stacked_on"))
    while below and below["status"] in ("merged", "reconciled") and (below["base"], below["head"]) not in out:
        out.append((below["base"], below["head"]))
        below = by_id.get(below.get("stacked_on"))
    return out


def rebased(wt, branch, base, below=()):
    """True when origin/<branch> is not an ancestor of HEAD but each of its own commits (those not on base) has a
    commit of the same subject in base..HEAD: the orchestrator's rebase, which the release engineer may push with
    --force-with-lease (ISS-13 U2: nothing told it so, and it refused). A stacked branch also carries the commits of
    the units under it (`below`, as merged_below gives them), which reach main as one squash (ISS-14 U13). A commit
    someone else pushed to the branch has no counterpart, so it is never overwritten."""
    def git(*argv):
        return subprocess.run(["git", "-C", wt, *argv], capture_output=True, text=True)
    remote = f"origin/{branch}"
    if git("fetch", "-q", "origin", branch).returncode or git("rev-parse", "-q", "--verify", remote).returncode:
        return False
    if git("merge-base", "--is-ancestor", remote, "HEAD").returncode == 0:
        return False
    theirs = git("log", "--format=%s", remote, f"^{base}").stdout.splitlines()
    ours = {s for start, end in [(base, "HEAD"), *below]
            for s in git("log", "--format=%s", f"{start}..{end}").stdout.splitlines()}
    return bool(theirs) and all(s in ours for s in theirs)


def acceptance_prior(task_dir, uid, review):
    """(prior round, acceptance round) for an acceptance re-check of `review`'s commit. Archives the review it
    returns from, and its triage, as round n; the re-check runs as round n+1. An acceptance review.json that
    triage has not disposed of yet is that round's own earlier run: it reruns as the same round."""
    n = review["round"]
    triage = read_json(os.path.join(unit_dir(task_dir, uid), "triage.json")) or {}
    if review["mode"] == "acceptance" and triage.get("round") != n:
        return n - 1, n
    archive_round(task_dir, uid, n)
    return n, n + 1


def delta_prior(task_dir, uid):
    """(prior_commit, prior round, delta round) for a delta review. Archives the full review it rests on, and that
    review's triage, as review-r<n>.json / triage-r<n>.json, so review-coverage can bind the delta to it. A
    triage.json already of a later round (PR findings triaged at merge, after this archive) is not the full
    review's and stays where it is."""
    d = unit_dir(task_dir, uid)
    review = read_json(os.path.join(d, "review.json"))
    if review is None or validate("review", review)[0]:
        sys.exit("no valid review.json: a delta review rests on a full review of an earlier commit")
    if review.get("carried_from"):
        # A polish after a clean rebase is a delta over the commit the review was carried to, as the next round
        # (ISS-6 U1: it ran as the carried review's round, over the pre-rebase prior, and the gate refused it).
        preserve(task_dir, uid, "review")
        preserve(task_dir, uid, "triage")
        return review["commit"], review["round"], review["round"] + 1
    if review["mode"] == "delta":
        # A delta after a delta (a rework of a polish commit's finding) rewrites this round: keep the last one.
        preserve(task_dir, uid, "review")
        n = review["round"]
        return review["prior_commit"], unit_records.full_round(d, review["prior_commit"], n - 1), n
    n = review["round"]
    archive_round(task_dir, uid, n)
    under = unit_records.rests_on_delta(d, review)
    if under:
        # No full review covers this commit: the interdiff starts at the one the re-checked delta rests on.
        return under["prior_commit"], unit_records.full_round(d, under["prior_commit"], under["round"] - 1), n + 1
    return review["commit"], n, n + 1


def trivial_triage(task_dir, uid):
    """An approving review with no findings needs no triage session: write its empty triage.json. True when written."""
    d = unit_dir(task_dir, uid)
    review = read_json(os.path.join(d, "review.json"))
    if review is None or validate("review", review)[0] or review["verdict"] != "approve" or review["findings"]:
        return False
    write_json(os.path.join(d, "triage.json"), {
        "task_id": review["task_id"], "unit_id": review["unit_id"], "round": review["round"],
        "review_commit": review["commit"], "items": []})
    return True


def accept_contest(p):
    """True when the unit loop runs the Revision 5.1 triage contract (params unit_loop.accept_contest)."""
    return bool((p.get("unit_loop") or {}).get("accept_contest"))


def contested(task_dir, uid):
    """(review, responses, contested ids) under the accept/contest contract; exits when the implementer has not
    answered the current review. With nothing contested, writes triage.json with no items: triage has nothing to rule
    on, and no session runs."""
    d = unit_dir(task_dir, uid)
    review = read_json(os.path.join(d, "review.json"))
    responses = read_json(os.path.join(d, "responses.json"))
    if review is None or validate("review", review)[0]:
        sys.exit(f"units/{uid}/review.json is missing or invalid: nothing to triage")
    if responses is None or validate("responses", responses)[0] or \
            not same_sha(responses.get("review_commit"), review["commit"]):
        sys.exit(f"units/{uid}/responses.json does not answer the current review: run "
                 f"`unit-run.py role --role implementer --mode respond` first (Revision 5.1: the implementer accepts "
                 "or contests each finding, and triage rules only on contests)")
    ids = [i["finding"] for i in responses["items"] if i["response"] == "contest"]
    if not ids:
        write_json(os.path.join(d, "triage.json"), {
            "task_id": review["task_id"], "unit_id": review["unit_id"], "round": review["round"],
            "review_commit": review["commit"], "items": []})
    return review, responses, ids


def owed_fixes(task_dir, uid, head):
    """The fixes owed at HEAD: findings the implementer accepted in a responses.json of a review of HEAD, and items a
    triage of HEAD marked fix (review findings and PR threads), each once. Nothing was committed since they were
    ruled, so none is made yet (ISS-6 U3: polish acted only on triage's fix items, made no commit for the three
    findings the implementer accepted, and a second delta review of the same commit approved with none)."""
    if not head:
        return []
    d = unit_dir(task_dir, uid)
    findings = unit_records.review_findings(d)
    out, seen = [], set()
    # An acceptance re-check of HEAD carries forward every finding still open: one it dropped was settled by evidence.
    review = read_json(os.path.join(d, "review.json")) or {}
    rechecked = review.get("mode") == "acceptance" and same_sha(review.get("commit") or "-", head)
    still_open = {f["id"] for f in review.get("findings") or []}

    def add(commit, fid, source, extra):
        if fid in seen or (rechecked and (commit, fid) in findings and fid not in still_open):
            return
        seen.add(fid)
        f = findings.get((commit, fid)) or {}
        out.append(dict({"finding": fid, "source": source, "severity": f.get("severity")}, **extra))
    for path in [unit_records.current(d, "responses")] + unit_records.archives(d, "responses"):
        doc = read_json(path) or {}
        if same_sha(doc.get("review_commit") or "-", head):
            for it in doc.get("items") or []:
                if it.get("response") == "accept":
                    add(doc["review_commit"], it["finding"], "accepted", {})
    for (commit, fid), it in unit_records.triage_by_review(d).items():
        if same_sha(commit or "-", head) and it.get("disposition") == "fix":
            add(commit, fid, "triage", {"pr_thread": fid not in {k[1] for k in findings if k[0] == commit}})
    return out


def ledger_answers(task_dir, uid, owed):
    """Whether the reviewer may re-check the fixes owed without a commit: verdict.json was corrected after they were
    ruled (ledger_corrected), and no re-check has followed. A PR thread is no finding of the review, so it needs one."""
    d = unit_dir(task_dir, uid)
    review, refresh = (read_json(os.path.join(d, n)) or {} for n in ("review.json", EVIDENCE_REFRESH))
    return bool(review) and routing.evidence_unchecked(review, refresh) and not any(o.get("pr_thread") for o in owed)


def blocking_push_backs(task_dir, uid):
    """Ids of the blocking findings triage pushed back on, from triage.json of the current review."""
    d = unit_dir(task_dir, uid)
    review, triage = read_json(os.path.join(d, "review.json")), read_json(os.path.join(d, "triage.json"))
    if not review or not triage or not same_sha(triage.get("review_commit"), review.get("commit")):
        return []
    blocking = {f["id"] for f in review["findings"] if f["severity"] == "blocking"}
    return [i["finding"] for i in triage["items"] if i["disposition"] == "push_back" and i["finding"] in blocking]


def test_engineer_run(task_dir, uid, mode, before, after):
    """Record one test-engineer session's span of commits (units/<U>/test-engineer-runs.json, unit-run.py only):
    the removal-scope gate holds what it changed to test code and comments the unit added."""
    path = os.path.join(unit_dir(task_dir, uid), "test-engineer-runs.json")
    runs = read_json(path) or []
    runs.append({"mode": mode, "from": before, "to": after,
                 "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    write_json(path, runs)


def out_of_scope(task_dir, uid, wt, base, start):
    """The removal-scope problems of the test-engineer session that just ended (its span start..HEAD). With any,
    its commits go: the worktree is reset to `start` and the span dropped from test-engineer-runs.json, so nothing is
    built on work outside its scope (ISS-10 U4: shell edits to production files that the test-scope hook, which
    sees only file tools, could not refuse, found by the gate only after the build sat on them)."""
    head = git_out(wt, "rev-parse", "HEAD")[1]
    if not base or not start or head == start:
        return []
    problems = testcode.span_problems(wt, base, {"mode": "session", "from": start, "to": head})
    if problems:
        subprocess.run(["git", "-C", wt, "reset", "-q", "--hard", start], check=True)
        subprocess.run(["git", "-C", wt, "clean", "-qfd"], check=True)
        path = os.path.join(unit_dir(task_dir, uid), "test-engineer-runs.json")
        write_json(path, [r for r in read_json(path) or [] if not (r.get("from") == start and r.get("to") == head)])
    return problems


def pr_threads(task_dir, uid, pr, wt):
    """Write the PR's review threads and review bodies to units/<uid>/pr-threads.json, keeping the findings the
    PR shepherd routed into it; return its relative path."""
    path = os.path.join(unit_dir(task_dir, uid), "pr-threads.json")
    try:
        owner, repo, number = github.pr_ref(pr, wt)
        data = github.graphql(PR_THREADS_QUERY, wt, owner=owner, repo=repo, number=number)
        pull = (data.get("repository") or {}).get("pullRequest")
        if not pull:
            sys.exit(f"gh api graphql for PR {pr}: no such pull request visible: {json.dumps(data)[:300]}")
        cut = github.truncated(pull)
        if cut:
            # lc-debt: one page of PAGE per connection; paginate with cursors if a PR ever outgrows it.
            sys.exit(f"PR {pr} has more than {PAGE} {cut[0]}: refusing to give the reviewer a partial list")
        doc = github.threads_doc(pull, read_json(path))
    except github.GhError as e:
        sys.exit(f"unit {uid}: {e}")
    except (KeyError, TypeError) as e:
        sys.exit(f"gh api graphql for PR {pr}: unexpected response ({type(e).__name__}: {e})")
    rel = f"units/{uid}/pr-threads.json"
    github.write_json(path, doc)
    print(f"{rel}: {len(doc['threads'])} review thread(s), {len(doc['reviews'])} review(s) with a body, from {doc['pr']}")
    return rel


def pr_findings(task_dir, uid):
    """The PR shepherd's findings for a unit (pr-threads.json `findings`); [] when there are none."""
    doc = read_json(os.path.join(unit_dir(task_dir, uid), "pr-threads.json")) or {}
    return doc.get("findings") or []


def operator_rulings(task_dir, uid):
    """The operator's answers to the digest questions about this unit (inbox/answered/, subject `<U>:...`)."""
    rulings = []
    for path in sorted(glob.glob(os.path.join(task_dir, "inbox", "answered", "*.json"))):
        item = read_json(path) or {}
        if str(item.get("subject", "")).startswith(f"{uid}:") and item.get("answer"):
            rulings.append({k: item.get(k) for k in ("subject", "question", "answer")})
    return rulings


def split_commits(st, uid):
    """The commits a split has the unit's implementer take files from: the built work it takes over (its `split_from`),
    and the base a unit that was cut puts files back to."""
    out = []
    for u in (st or {}).get("units") or []:
        cut = u.get("split_from") or {}
        if u["id"] == uid and cut:
            out += [cut["commit"], cut["base"]]
        elif cut.get("unit") == uid:
            out += [cut["base"]]
    return list(dict.fromkeys(out))


def permissions(role, task_dir, uid, wt, mode=None, pr_open=False):
    """(allowed, disallowed) tool rules for one role's session. pr_open: the unit's PR is already open."""
    allow, deny = list(ALLOW), list(DENY)
    if (role, mode) == ("implementer", "rebase"):
        deny = [d for d in deny if d not in REBASE_LIFT] + REBASE_DENY
        allow += REBASE_ALLOW
    if (role, mode) in GH_ALLOW_MODE:
        deny = [d for d in deny if d != "Bash(gh *)"]
        allow += GH_ALLOW_MODE[(role, mode)]
        deny += GH_DENY[role] + GH_DENY_MODE.get((role, mode), [])
    elif role in GH_ALLOW:
        deny = [d for d in deny if d != "Bash(gh *)" and not (role == "release-engineer" and d == "Bash(git push*)")]
        allow += GH_ALLOW[role]
        mode = mode or ROLE_MODES[role][0]
        if (role, mode) == ("release-engineer", "open") and pr_open:
            allow.append(EDIT_RULE)
            deny += GH_DENY[role] + EDIT_DENY
        else:
            deny += GH_DENY[role] + GH_DENY_MODE.get((role, mode), [])
    if role == "implementer" and mode in ("build", "rework", "polish"):
        allow += [f"Bash(git restore --source={c} *)" for c in split_commits(read_json(os.path.join(task_dir, "state.json")), uid)]
    if role == "implementer" and mode in ("summary", "evidence"):
        tree = "/" + os.path.abspath(wt) + "/**"
        deny += ["Bash(git add*)", "Bash(git commit*)", "Bash(git push*)", f"Write({tree})", f"Edit({tree})"]
    if role == "pr-shepherd":
        own = "/" + os.path.join(os.path.abspath(task_dir), "units", uid) + "/**"
        allow = [r for r in allow if r not in SHEPHERD_DROP] + [f"Write({own})", f"Edit({own})"]
        tree = "/" + os.path.abspath(wt) + "/**"
        deny += ["Bash(git add*)", "Bash(git commit*)", f"Write({tree})", f"Edit({tree})"]
    return with_worktree_forms(allow + ROLE_EXTRA.get(role, []), deny, wt)


def with_worktree_forms(allow, deny, wt):
    """Every git rule also in its `git -C <worktree> ...` form, and `cd <worktree>`: roles write a command that
    way, the plain rule does not match it, and in a headless session an unmatched command is refused (ISS-8's
    first test-engineer run had every git call blocked). Deny rules get the same form, so `-C` opens no way
    around them; only this worktree's path is added, so `-C` reaches no other checkout."""
    wt = os.path.abspath(wt)

    def forms(rules):
        out = []
        for r in rules:
            m = re.match(r"Bash\(git (.+)\)$", r)
            if m:
                out += [f"Bash(git -C {wt} {m.group(1)})", f"Bash(git -C {wt}/ {m.group(1)})"]
        return out

    # A role may delete a file of this worktree by its absolute path: a measurement test has to run inside the
    # tree, and the gates refuse the untracked file it leaves (ISS-5 U4: a rework stopped on one it could not
    # remove). No `..`, no option after the path, no recursive form.
    rm = [f"Bash(rm {wt}/*)"]
    rm_deny = ["Bash(rm *..*)", "Bash(rm * -*)", "Bash(rm -*)"]
    return (allow + forms(allow) + [f"Bash(cd {wt})", f"Bash(cd {wt}/*)"] + rm,
            deny + forms(deny) + rm_deny)


def stale_pr_body(task_dir, uid, wt):
    """Why the unit's open PR body does not describe the PR's head (release.py body's `Describes head` line),
    or None. No PR yet: nothing to check. An unreadable PR fails closed."""
    pr = unit(task_dir, uid).get("pr")
    if not pr:
        return None
    try:
        doc = github.gh_json(["pr", "view", str(pr), "--json", "body,headRefOid"], wt)
    except github.GhError as e:
        return f"cannot read PR {pr} to confirm its body describes its head: {e}"
    head, said = doc.get("headRefOid") or "", release.body_head(doc.get("body"))
    if not head or not said or not head.startswith(said):
        return (f"PR {pr} body describes head {(said or 'none')[:12]}, but the PR's head is {head[:12] or 'unknown'}: "
                "the body is stale. Rerun with --mode metadata to regenerate and apply it")
    return None


def worktree_snapshot(wt):
    """(HEAD, porcelain status) of a worktree: what a role that may not change code must leave as it found."""
    return sh("git", "-C", wt, "rev-parse", "HEAD"), sh("git", "-C", wt, "status", "--porcelain")


def unit_events(task_dir, uid, path, stem):
    """Copy this unit's poll.py events (JSON lines) next to the run's record; return the copy's relative path."""
    try:
        with open(path) as fh:
            events = [json.loads(line) for line in fh if line.strip()]
    except (OSError, ValueError) as e:
        sys.exit(f"--events {path}: {e}")
    mine = [e for e in events if isinstance(e, dict) and e.get("unit") == uid]
    if not mine:
        sys.exit(f"--events {path} has no event for unit {uid}: nothing to route")
    runs = os.path.join(unit_dir(task_dir, uid), "runs")
    os.makedirs(runs, exist_ok=True)
    with open(os.path.join(runs, stem + ".events.jsonl"), "w") as fh:
        fh.writelines(json.dumps(e) + "\n" for e in mine)
    return f"units/{uid}/runs/{stem}.events.jsonl"


def sandbox_settings(role, task_dir, uid):
    """Claude Code settings that sandbox a role session's Bash (params `sandbox`), or None when the role is not
    listed. The worktree (cwd), temp and the --add-dir folders are writable by default; deny wins over any allow
    (probed on 2.1.353), so the deny list names what in the task folder is not the role's: the record, the plan,
    other units' folders, and the files only unit-run.py writes."""
    p = params().get("sandbox") or {}
    if role not in (p.get("roles") or []):
        return None
    task = os.path.abspath(task_dir)
    own = os.path.join(task, "units", uid)
    deny = [PLUGIN, os.path.join(task, "state.json"), os.path.join(task, "inbox")]
    deny += sorted(glob.glob(os.path.join(task, "plan*.md")))
    deny += [d for d in sorted(glob.glob(os.path.join(task, "units", "*"))) if os.path.isdir(d) and d != own]
    deny += [os.path.join(own, n) for n in ("runs", "test-engineer-runs.json", "database.json", "brief.json")]
    # Unix sockets in the sandbox's own temp dir (TMPDIR=/tmp/claude-<uid>): tsx opens its IPC pipe there, and the
    # repo's pre-commit hook runs tsx, so without it the role could not commit (ISS-10 U7, listen EPERM). A
    # directory here allows the sockets under it (probed on 2.1.353).
    tmp = f"/tmp/claude-{os.getuid()}"
    sockets = [os.path.expanduser(x) for x in p.get("unix_sockets") or []] + [tmp, os.path.realpath("/tmp") + tmp[4:]]
    return {"sandbox": {
        "enabled": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False,
        "failIfUnavailable": True,
        "filesystem": {"denyWrite": deny},
        "network": {"allowLocalBinding": True, "strictAllowlist": True,
                    "allowedDomains": list(p.get("allowed_domains") or []),
                    "allowUnixSockets": list(dict.fromkeys(sockets))}}}


def run_record(task_dir, uid, stem, rec):
    runs = os.path.join(unit_dir(task_dir, uid), "runs")
    os.makedirs(runs, exist_ok=True)
    write_json(os.path.join(runs, stem + ".meta.json"), rec)
    return runs


def role_effort(role):
    """The effort in the role's agent definition, which every mode of it runs at; None when it names none."""
    with open(os.path.join(PLUGIN, "agents", role + ".md")) as fh:
        m = re.search(r"^effort: *(\S+)", fh.read().split("\n---", 1)[0], re.M)
    return m.group(1) if m else None


def gate_contests_at_head(task_dir, uid, u):
    """The unit's contests of contestable gates at its HEAD, each with the gate's recorded failure there."""
    allowed = support.gates().get("contestable") or []
    doc = read_json(os.path.join(unit_dir(task_dir, uid), "gate-contests.json")) or {}
    head = git_out(u["worktree"], "rev-parse", "HEAD")[1] if u.get("worktree") else ""
    out = []
    for item in doc.get("items") or []:
        if item.get("gate") in allowed and head and head.startswith(str(item.get("commit") or "-")):
            rec = (u.get("gates") or {}).get(item["gate"]) or {}
            out.append(dict(item, gate_result=rec.get("result"), gate_detail=rec.get("detail")))
    return out


def contest_rulings_missing(task_dir, uid, contests):
    """Contests triage left without a valid ruling at their commit."""
    doc = read_json(os.path.join(unit_dir(task_dir, uid), "gate-rulings.json"))
    if doc is None or validate("gate_rulings", doc)[0]:
        return [c["gate"] for c in contests]
    ruled = {(i["gate"], i["commit"]) for i in doc["items"]}
    return [c["gate"] for c in contests if (c["gate"], c["commit"]) not in ruled]


LOCAL_FAILURE = "local-failure.json"
EVIDENCE_REFRESH = "evidence-refresh.json"  # the ledger evidence rewritten at a commit (--mode evidence)
LOCAL_TIMEOUT = 1800


def cmd_local_failure(a):
    """Run a command in the unit's worktree, with the unit's database, up to --runs times until one fails, and record
    the failure (units/<U>/local-failure.json: HEAD, command, exit, output tail). A record at the reviewed HEAD opens
    merge -> polish (transition.py merge_routes), and the polish implementer is given it as its gate failure.
    ISS-10 U3: its integration tests deadlocked when run together, a lane the PR's CI never runs, and the loop
    had no way to send a defect it found itself back to polish. Nothing is recorded when every run passes."""
    if not a.command:
        sys.exit("local-failure needs the command after --")
    u = unit(a.task_dir, a.unit)
    wt = u.get("worktree")
    if not wt or not os.path.isdir(wt):
        sys.exit(f"unit {a.unit} has no worktree on disk")
    if git_out(wt, "status", "--porcelain")[1]:
        sys.exit("the worktree has uncommitted changes: a failure is recorded against a commit")
    head = git_out(wt, "rev-parse", "HEAD")[1]
    env = sessions.scrubbed_env()
    database_env(a.task_dir, a.unit, env)
    runs = max(1, a.runs or 1)
    for n in range(1, runs + 1):
        try:
            p = subprocess.run(a.command, cwd=wt, env=env, capture_output=True, text=True, timeout=LOCAL_TIMEOUT)
            code, out = p.returncode, p.stdout + p.stderr
        except subprocess.TimeoutExpired as e:
            # On a timeout the streams are bytes even with text=True.
            text = lambda b: b.decode("utf-8", "replace") if isinstance(b, bytes) else (b or "")
            code, out = None, f"timed out after {LOCAL_TIMEOUT}s\n" + (text(e.stdout) + text(e.stderr))[-4000:]
        except FileNotFoundError as e:
            sys.exit(f"cannot run {a.command[0]}: {e}")
        if code != 0:
            tail = "\n".join(out.rstrip().splitlines()[-60:])
            write_json(os.path.join(unit_dir(a.task_dir, a.unit), LOCAL_FAILURE), {
                "commit": head, "command": a.command, "exit": code, "run": n, "runs": runs,
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "output": tail})
            print(f"RECORDED a failure at {head[:12]} on run {n} of {runs} (exit {code}) in units/{a.unit}/"
                  f"{LOCAL_FAILURE}: merge -> polish is open, and the polish implementer is given it")
            return
    print(f"passed {runs} of {runs} run(s) at {head[:12]}: nothing recorded")


def local_failure_at(task_dir, uid, head):
    rec = read_json(os.path.join(unit_dir(task_dir, uid), LOCAL_FAILURE))
    return rec if rec and head and rec.get("commit") == head and rec.get("exit") != 0 else None


@dataclasses.dataclass
class RoleRun:
    """One role session as cmd_role decided it: what the command builder and the checks after the session read.
    prior_base and interdiff_from are a delta's over a rebase (rebased_basis).
    prior_round, current (review.json as read), owed, pr_triage and contests are the decisions the brief rests on;
    summary_before, before and te_from are what a check after the session compares with."""
    unit: dict
    mode: str
    rnd: int
    prior: str = None
    prior_round: int = None
    prior_base: str = None
    interdiff_from: str = None
    current: dict = None
    rereview: dict = None
    owed: list = None
    pr_triage: bool = False
    contests: list = None
    started: str = None
    tier: str = None
    model: str = None
    wt: str = None
    stem: str = None
    message: dict = None
    summary_before: dict = None
    before: tuple = None
    te_from: str = None


def triage_short_circuit(a, p, u, started):
    """(pr_triage, contests) for the run, after archiving what a triage or respond session overwrites; None when
    triage needs no session (its empty triage.json is written, and the run recorded)."""
    # PR findings at merge are triaged as the next round: the full review's triage is archived first, and an
    # approving review with no findings of its own is no reason to skip them.
    on_contest = a.role == "triage" and a.mode == "contest"
    pr_triage = a.role == "triage" and not on_contest and post_pr(a.task_dir, a.unit, u) and \
        bool(pr_findings(a.task_dir, a.unit))
    if a.role == "triage" and not on_contest:
        preserve(a.task_dir, a.unit, "triage")
    if a.role == "implementer" and a.mode == "respond":
        # The findings accepted at an earlier review stay remedies (scope-check) and fixes owed (ISS-6 U3: the
        # next respond run overwrote the round that accepted F-13).
        preserve(a.task_dir, a.unit, "responses")
    if a.role == "triage" and not on_contest and not pr_triage and trivial_triage(a.task_dir, a.unit):
        stem = f"triage-r{a.round or 1}-{int(time.time())}"
        run_record(a.task_dir, a.unit, stem, {"role": "triage", "mode": None, "tier": None, "model": None,
                                              "round": a.round or 1, "started_at": started, "short_circuit": True})
        print(f"triage: review approves with no findings; wrote an empty units/{a.unit}/triage.json, no session")
        return None
    contests = None
    if a.role == "triage" and not on_contest and not pr_triage and accept_contest(p):
        _, _, contests = contested(a.task_dir, a.unit)
        if not contests:
            stem = f"triage-r{a.round or 1}-{int(time.time())}"
            run_record(a.task_dir, a.unit, stem, {"role": "triage", "mode": None, "tier": None, "model": None,
                                                  "round": a.round or 1, "started_at": started,
                                                  "short_circuit": True})
            print(f"triage: the implementer accepted every finding; wrote an empty units/{a.unit}/triage.json, "
                  "no session")
            return None
    return pr_triage, contests


def choose_mode(a, u):
    """(mode, review.json as read, rework_review's record or None) for the run; None when a rebase left the reviewed change identical and the
    review carries over, so no reviewer runs."""
    requested = a.mode
    if a.role == "reviewer" and not requested and u["status"] in ("review", "polish") and acceptance_basis(a.task_dir, a.unit, u)[0]:
        requested = "acceptance"
    current = read_json(os.path.join(unit_dir(a.task_dir, a.unit), "review.json")) or {}
    under = unit_records.rests_on_delta(unit_dir(a.task_dir, a.unit), current)
    if a.role == "reviewer" and u["status"] == "polish" and requested in (None, "delta") and u.get("worktree") and \
            current.get("commit") and off_branch(u["worktree"], current["commit"]):
        # A rebase rewrote the reviewed commit. When it only moved the change, the review carries over and no reviewer
        # runs (ISS-8: a clean rebase cost a full review, ~15 minutes and $13). When it took a conflict resolution
        # or a repair, a delta review reads that and nothing else: the six full reviews such rebases got, for 11 to
        # 302 changed lines, all approved with nothing above medium (measured 2026-12-22).
        if carry_review(a.task_dir, a.unit, u, current):
            return None
        prior = current["prior_commit"] if current.get("mode") == "delta" and not current.get("carried_from") \
            else (under or {}).get("prior_commit") or current["commit"]
        if rebased_basis(a.task_dir, a.unit, u, prior)[0]:
            print(f"the rebase changed more than the base of {current['commit'][:12]}: delta review of what it changed")
            requested = "delta"
        else:
            print(f"the reviewed commit {current['commit'][:12]} is not on the branch, and no full review of it on "
                  "an earlier base is on record: full review")
            requested = "full"
    rereview = None
    after_delta = a.role == "reviewer" and u["status"] == "review" and \
        (current.get("mode") == "delta" or bool(under))
    if a.role == "reviewer" and requested is None and u["status"] == "review" and not after_delta:
        # A rework is reviewed as its interdiff over the full review it answers, like a polish. A second full review
        # reads the whole unit again: 128 of 159 findings of repeated ones were on code no commit had changed, most
        # declined (measured 2026-12-22 over 26 units).
        rereview = rework_review(a.task_dir, a.unit, u, current)
        if rereview:
            print(f"rework over the full review of {current['commit'][:12]}: {rereview['why']}; {rereview['mode']} review")
            after_delta = rereview["mode"] == "delta"
    return role_mode(a.role, u["status"], requested, after_delta), current, rereview


def choose_round(a, u, run):
    """Set the run's round, prior commit and the fixes owed at HEAD, archiving the round a delta or acceptance
    review rests on; exits on a run whose inputs are missing."""
    mode, current = run.mode, run.current
    head = git_out(u["worktree"], "rev-parse", "HEAD")[1] if os.path.isdir(u.get("worktree") or "") else ""
    run.owed = owed = owed_fixes(a.task_dir, a.unit, head) if u["status"] in ("review", "polish") else []
    if a.role == "reviewer" and (mode in ("full", "delta") or u["status"] == "polish") and owed and \
            not (mode == "acceptance" and ledger_answers(a.task_dir, a.unit, owed)):
        sys.exit(f"{len(owed)} fix(es) owed at HEAD {head[:12]} are not made "
                 f"({', '.join(o['finding'] + ' ' + o['source'] for o in owed)}): nothing was committed since they "
                 "were accepted or ruled, so a review would read the same commit again. Run the implementer "
                 "(rework or polish) to make them, or rerun triage with the operator's ruling to drop one")
    rnd, prior = a.round or 1, None
    if a.role == "triage" and not a.round and current.get("round"):
        # Triage is of the review's round (ISS-5: every triage ran as round 1, so its rules for later rounds
        # never applied and its archives collided as triage-r1-<commit>.json).
        rnd = current["round"]
    if mode == "full" and not a.round:
        rnd = next_round(a.task_dir, a.unit)
    if mode == "delta":
        prior, run.prior_round, rnd = delta_prior(a.task_dir, a.unit)
        if off_branch(u["worktree"], prior):
            run.prior_base, run.interdiff_from = rebased_basis(a.task_dir, a.unit, u, prior)
        if a.round and a.round != rnd:
            print(f"delta review runs as round {rnd} (after round {run.prior_round}), not --round {a.round}")
    if mode == "acceptance":
        basis, why = acceptance_basis(a.task_dir, a.unit, u)
        if not basis:
            sys.exit(f"reviewer --mode acceptance: {why}")
        prior = basis["commit"]
        run.prior_round, rnd = acceptance_prior(a.task_dir, a.unit, basis)
        print(f"HEAD is the commit round {run.prior_round} reviewed: acceptance re-check as round {rnd}, "
              "no /code-review:deep")
    if mode == "rebase":
        rec = read_json(rebase_path(a.task_dir, a.unit))
        if not rec or not u.get("worktree") or mid_rebase(a.task_dir, u) != facts.rebase_in_progress(u["worktree"]):
            sys.exit("implementer --mode rebase finishes what unit-run.py rebase started: run that first")
    if mode == "metadata" and not u.get("pr"):
        sys.exit("release-engineer --mode metadata edits an open PR; the unit has none")
    if run.pr_triage:
        _, _, rnd = delta_prior(a.task_dir, a.unit)
    run.rnd, run.prior = rnd, prior


def ready_worktree(a, u, mode):
    """(worktree, index record) the session runs in, brought up to date; exits when either is missing."""
    if mode == "route" and not a.events:
        # The watch's last `act` verdict names its events file (watch-loop.sh keeps it whole).
        last = os.path.join(unit_dir(a.task_dir, a.unit), "watch-last.json")
        try:
            with open(last) as fh:
                a.events = json.load(fh).get("events_file")
        except (OSError, ValueError):
            pass
        if not a.events:
            sys.exit("pr-shepherd route needs --events: the events_file of the watch's act verdict")
        print(f"events from the watch's last verdict: {a.events}")
    if a.role == "pr-shepherd" and read_json(os.path.join(unit_dir(a.task_dir, a.unit), "base.json")):
        # The shepherd runs its base evidence in the base checkout and cannot move it: bring it to the tip first
        # (ISS-6 U6: it sat at the base of a run whose fetch failed, and the shepherd escalated).
        cmd_base(argparse.Namespace(task_dir=a.task_dir, unit=a.unit))
    wt = u["worktree"]
    if not wt:
        sys.exit("no worktree: run unit-run.py worktree first")
    try:
        said = tree_hold.settle(wt)
    except tree_hold.Busy:
        sys.exit(f"a gate still runs in {wt}: wait for it, or stop it, before a role works there")
    except tree_hold.Stranded as e:
        sys.exit(str(e))
    off = tree_hold.on_branch(wt, u.get("branch"))
    if said:
        print(said)
    if off:
        sys.exit(f"{a.role} not started: {off}")
    idx_path = os.path.join(unit_dir(a.task_dir, a.unit), "index.json")
    if not os.path.exists(idx_path):
        sys.exit("no index: run unit-run.py worktree or reindex first")
    with open(idx_path) as fh:
        idx = json.load(fh)
    if not (mode == "rebase" and mid_rebase(a.task_dir, u)):  # mid-rebase, finish_rebase does it
        follow_branch_database(a.task_dir, a.unit, wt)
    return wt, idx


def delta_brief(a, u, run):
    out = dict(prior_commit=run.prior, prior_review=unit_records.archived(a.unit, "review", run.prior_round),
               fixes=owed_fixes(a.task_dir, a.unit, run.current.get("commit")))
    if run.prior_base:
        out.update(prior_base=run.prior_base, interdiff_from=run.interdiff_from)
    if u.get("pr") and post_pr(a.task_dir, a.unit, u):
        # Fixes pushed after the PR opened answer its review threads, not the loop's triage.
        out["pr_threads"] = pr_threads(a.task_dir, a.unit, u["pr"], run.wt)
    else:
        out["prior_triage"] = unit_records.archived(a.unit, "triage", run.prior_round)
    return out


def acceptance_brief(a, u, run):
    return dict(**({"fixes": run.owed} if run.owed else {}), prior_commit=run.prior, prior_review=unit_records.archived(a.unit, "review", run.prior_round),
                prior_triage=unit_records.archived(a.unit, "triage", run.prior_round))


def rebase_brief(a, u, run):
    return {"rebase": f"units/{a.unit}/rebase.json", "rebase_in_progress": mid_rebase(a.task_dir, u)}


def triage_brief(a, u, run):
    out = {}
    if run.pr_triage:
        out["pr_findings"] = f"units/{a.unit}/pr-threads.json"
    if run.contests:
        out.update(responses=f"units/{a.unit}/responses.json", contested=run.contests)
    return out


def contest_brief(a, u, run):
    open_contests = gate_contests_at_head(a.task_dir, a.unit, u)
    if not open_contests:
        sys.exit(f"no contest of a contestable gate at HEAD in units/{a.unit}/gate-contests.json: nothing to rule on")
    return dict(contests=open_contests, rulings=f"units/{a.unit}/gate-rulings.json")


def fixes_brief(a, u, run):
    # Every fix owed, not only triage's: under accept/contest triage lists only the contested findings.
    run.verdict_before = read_json(os.path.join(unit_dir(a.task_dir, a.unit), "verdict.json"))
    return dict(fixes=run.owed, from_merge=post_pr(a.task_dir, a.unit, u))


def respond_brief(a, u, run):
    return {"review": f"units/{a.unit}/review.json"}


def summary_brief(a, u, run):
    """Also keeps verdict.json as it was, which the check after the session compares with."""
    if not u.get("pr"):
        sys.exit("implementer --mode summary rewrites an open PR's summary; the unit has no PR")
    out = {"summary_only": (f"Rewrite only `pr_summary` in units/{a.unit}/verdict.json (why, highlights, "
                            "review_focus, breaking_changes) to describe this unit's diff at HEAD; change no "
                            "other field and no file in the worktree, and commit nothing")}
    run.summary_before = read_json(os.path.join(unit_dir(a.task_dir, a.unit), "verdict.json"))
    # What triage ruled the description must say (evidence `pr_summary.<field>: ...`), any round.
    owed = [{"finding": fid, "evidence": it.get("evidence")}
            for fid, it in sorted(unit_records.triage_items(unit_dir(a.task_dir, a.unit)).items())
            if it.get("disposition") == "fix" and str(it.get("evidence") or "").startswith("pr_summary.")]
    if owed:
        out["description_fixes"] = owed
    return out


def evidence_brief(a, u, run):
    """Also keeps verdict.json as it was, which the check after the session compares with."""
    if not a.facts:
        sys.exit("implementer --mode evidence needs --facts: which rows are out of date, and what now shows each claim")
    review = read_json(os.path.join(unit_dir(a.task_dir, a.unit), "review.json")) or {}
    head = git_out(run.wt, "rev-parse", "HEAD")[1]
    if not same_sha(review.get("commit"), head):
        sys.exit(f"the review does not cover HEAD {head[:12]}: new commits go through polish, not --mode evidence")
    run.summary_before = read_json(os.path.join(unit_dir(a.task_dir, a.unit), "verdict.json"))
    return {"evidence_only": (f"Rewrite only `criteria[].evidence` and `assumptions[].text` in units/{a.unit}/verdict.json "
                              "where they are out of date at HEAD; change no claim, id or other field and no file in "
                              "the worktree, and commit nothing"), "facts": a.facts}


def rebuttal_brief(a, u, run):
    pushed = blocking_push_backs(a.task_dir, a.unit)
    if not pushed:
        sys.exit("reviewer --mode rebuttal answers triage's push-back on a blocking finding; triage.json has none")
    return dict(triage=f"units/{a.unit}/triage.json", responses=f"units/{a.unit}/responses.json", pushed_back=pushed)


# What each mode adds to the role's brief (None: triage, the one role without modes). Only rework and polish are
# shared, and only by the implementer.
MODE_BRIEF = {"delta": delta_brief, "acceptance": acceptance_brief, "rebase": rebase_brief, None: triage_brief,
              "contest": contest_brief, "rework": fixes_brief, "polish": fixes_brief, "respond": respond_brief,
              "summary": summary_brief, "evidence": evidence_brief, "rebuttal": rebuttal_brief}


def role_message(a, p, u, run, idx):
    """The role's brief, and the run's stem; writes what the brief points at (PR threads, the context pack, the
    unit's events, tests-first tests restored)."""
    mode, wt = run.mode, run.wt
    message = {"task_dir": os.path.abspath(a.task_dir), "unit": a.unit, "worktree": wt, "base": u["base"],
               "cbm_project": idx["cbm_project"], "indexed_head": idx["indexed_head"], "plugin_root": PLUGIN,
               "mode": mode, "round": run.rnd, "foreground": FOREGROUND}
    local = local_failure_at(a.task_dir, a.unit, git_out(wt, "rev-parse", "HEAD")[1]) \
        if a.role == "implementer" and mode == "polish" and not getattr(a, "gate_failure", None) else None
    if local:
        a.gate_failure = (f"`{shlex.join(local['command'])}` failed at HEAD (exit {local['exit']}, run {local['run']} of "
                          f"{local['runs']}; units/{a.unit}/{LOCAL_FAILURE}):\n{local['output']}")
    if getattr(a, "gate_failure", None):
        # A gate or the repo's pre-push hook refused the unit's HEAD after review (ISS-5 U3: a stale
        # check:source-gates allowlist entry at push). The fix is a polish item like a triaged low finding.
        message["gate_failure"] = (a.gate_failure + "\n\nA file this fix changes that is outside files_in_scope, or a "
                                   "protected path, is a scope widening: record it in verdict.json scope_widenings "
                                   "with the reason first (ISS-5 U3's allowlist fix was refused for lacking it).")
    if mode in MODE_BRIEF:
        message.update(MODE_BRIEF[mode](a, u, run))
    rulings = operator_rulings(a.task_dir, a.unit)
    if rulings:
        message["operator_rulings"] = rulings
    amended = amend.rulings(a.task_dir)
    if amended:
        # ISS-30: the ticket kept a speed limit the operator had replaced after the plan was written.
        message["requirement_rulings"] = {
            "rulings": [{k: r[k] for k in ("issue", "edits", "ruling", "at")} for r in amended],
            "how": "The operator changed these requirements after the requirements step, and the ticket now carries the "
                   "`new` text. Where the plan, brief.json or an acceptance criterion still says the `old`, the new text "
                   "is the requirement: build to it, and judge by it. The outdated wording itself is not a defect, a "
                   "question or a reason to re-plan. Criterion ids stay as the brief numbers them."}
    default = p["repo"]["default_branch"]
    tip, changed = facts.rules_changed(wt, default)
    if changed:
        # ISS-35 U1: a reviewer's request was declined on a comment ban that main had replaced 90 minutes before.
        message["newer_rules"] = {"files": changed, "how": (
            f"{default} changed these rule files after this branch forked, so your worktree's copies, and any already in "
            f"your context, are out of date. Read what changed with `git diff HEAD...{tip} -- <file>` and the whole file "
            f"with `git show {tip}:<file>`. {default}'s text is the rule: follow it, and cite only it. Where it names a "
            "script or gate your worktree does not have, use the worktree's.")}
    if (p.get("context_pack") or {}).get("enabled") and os.path.exists(os.path.join(unit_dir(a.task_dir, a.unit), "brief.json")):
        # One pack per unit, built before its first role session and rebuilt only when the brief or base changed.
        pack = context_pack.ensure(a.task_dir, a.unit)[0]
        message["context_pack"] = os.path.relpath(pack, a.task_dir)
    run.stem = stem = f"{a.role}{'-' + mode if mode else ''}-r{run.rnd}-{int(time.time())}"
    if a.role == "implementer" and mode in ("build", "rework", "polish"):
        before = left_behind(a.task_dir, a.unit, wt)
        if before:
            message["previous_session"] = before
    if a.role in GH_ALLOW:
        message.update(branch=u.get("branch"), pr=u.get("pr"), depends_on=[
            {k: d.get(k) for k in ("id", "status", "branch", "pr")}
            for d in state(a.task_dir)["units"] if d["id"] in (u.get("depends_on") or [])])
    if a.role == "release-engineer" and mode == "open" and u.get("branch") and \
            rebased(wt, u["branch"], u["base"], merged_below(state(a.task_dir), u)):
        message["rebased"] = ("the orchestrator rebased this unit onto its base: the remote branch is not an "
                              "ancestor of HEAD and every remote commit is on HEAD's branch or a merged unit's under it")
    if mode == "route":
        message["events"] = unit_events(a.task_dir, a.unit, a.events, stem)
    if a.role == "test-engineer" and mode == "hygiene":
        restore_tests_first(a.task_dir, a.unit, wt)
        kept = sorted(testcode.names_since(wt, to, path)[-1]
                      for path, (_, to) in tests_first(a.task_dir, a.unit, wt).items())
        if kept:
            message["tests_first"] = kept
    return message


def left_behind(task_dir, uid, wt):
    """What the implementer session before this one left unfinished, or None: it was killed at its time limit, stopped
    before it with status `partial`, or left files uncommitted. ISS-37 U1's killed session left its own test mutation
    in a production file, and nothing told the next one."""
    d = unit_dir(task_dir, uid)
    metas = [m for m in map(read_json, glob.glob(os.path.join(d, "runs", "implementer-*.meta.json"))) if m]
    if not metas:
        return None
    last = max(metas, key=lambda m: m.get("started_at") or "")
    killed = last.get("killed") and not last["killed"].get("finished")
    partial = (read_json(os.path.join(d, "verdict.json")) or {}).get("status") == "partial"
    dirty = git_out(wt, "status", "--porcelain")[1].splitlines()
    if not (killed or partial or dirty):
        return None
    out = {"ended": "killed at its time limit" if killed else "stopped before its time limit, with work left" if partial
           else "ended with files uncommitted", "started_at": last.get("started_at"), "uncommitted": dirty}
    if last.get("head"):
        out["commits"] = git_out(wt, "log", "--oneline", f"{last['head']}..HEAD")[1].splitlines()
    if dirty:
        out["warning"] = ("nobody checked the uncommitted files, and one may hold a deliberate mutation or a debug edit: "
                          "read `git diff` of each before you build on it or commit it, and restore what is not the work")
    return out


def plan_role(a):
    """The session `role` is to run, as a RoleRun; None when no session is needed. Archives what the session
    overwrites and exits on a run the unit's state does not allow."""
    p = params()
    u = unit(a.task_dir, a.unit)
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    triage = triage_short_circuit(a, p, u, started)
    if triage is None:
        return None
    chosen = choose_mode(a, u)
    if chosen is None:
        return None
    run = RoleRun(unit=u, mode=chosen[0], rnd=None, current=chosen[1], rereview=chosen[2], pr_triage=triage[0], contests=triage[1],
                  started=started)
    choose_round(a, u, run)
    run.wt, idx = ready_worktree(a, u, run.mode)
    run.tier = a.model or session_tier(a.role, run.mode, diff_lines(run.wt, run.interdiff_from)
                                       if run.interdiff_from else interdiff_lines(run.wt, run.prior))
    run.model = p["models"][run.tier]
    run.message = role_message(a, p, u, run, idx)
    return run


def role_command(a, run):
    """(argv, env) of the session: the role's credentials, database and tool rules, and its sandbox settings."""
    u, mode, wt = run.unit, run.mode, run.wt
    # Only the roles that talk to GitHub keep the gh credentials.
    env = sessions.scrubbed_env(keep=sessions.GH_TOKENS if a.role in GH_ALLOW else ())
    env.update(DELIVERY_MCP_SERVERS="cbm", MCP_TIMEOUT="180000", DELIVERY_ROLE=a.role)
    database_env(a.task_dir, a.unit, env)
    if mode == "rebase":
        env["GIT_EDITOR"] = "true"  # `git rebase --continue` keeps each commit's message
    if a.role == "test-engineer":  # scripts/hooks/test-scope.py: its removal scope is what the unit added
        env.update(DELIVERY_WORKTREE=wt, DELIVERY_BASE=u["base"])
    allow, deny = permissions(a.role, a.task_dir, a.unit, wt, mode, pr_open=bool(u.get("pr")))
    sandbox, spath = sandbox_settings(a.role, a.task_dir, a.unit), None
    if sandbox:
        spath = os.path.join(unit_dir(a.task_dir, a.unit), "runs", run.stem + ".settings.json")
        os.makedirs(os.path.dirname(spath), exist_ok=True)
        write_json(spath, sandbox)
        # e.g. no Chromium in it: the test engineer leaves e2e proofs to the orchestrator
        run.message["sandboxed"] = True
    if a.role == "implementer" and mode in ("build", "rework", "polish"):
        at = [time.strftime("%H:%M", time.localtime(time.time() + s))
              for s in (sessions.ROLE_TIMEOUT - sessions.WRAP_UP, sessions.ROLE_TIMEOUT)]
        run.message["time_limit"] = {"wrap_up_at": at[0], "killed_at": at[1], "clock": "local time, as `date` prints it"}
    cmd = sessions.command(LAUNCHER, a.role, run.model, allow, deny, [os.path.abspath(a.task_dir), PLUGIN],
                           settings=spath, brief=run.message)
    return cmd, env


def finished_work(a, run, t0):
    """Whether an implementer killed at its limit had finished: this session's verdict.json says done at HEAD, and the
    worktree is clean (ISS-19 U6, ISS-35 U1: both sat in a last test run the quality gate repeats)."""
    path = os.path.join(unit_dir(a.task_dir, a.unit), "verdict.json")
    if a.role != "implementer" or not os.path.exists(path) or os.path.getmtime(path) < t0:
        return False
    v = read_json(path) or {}
    head, dirty = git_out(run.wt, "rev-parse", "HEAD"), git_out(run.wt, "status", "--porcelain")
    return v.get("status") == "done" and head[0] == dirty[0] == 0 and same_sha(v.get("commit") or "", head[1]) and not dirty[1]


def launch_role(a, run, cmd, env):
    """(process, start time) of the session, after the budget gate and its run record; records a test engineer's
    span, and exits on a session killed at the timeout."""
    mode, wt = run.mode, run.wt
    budget.gate_launch(a.task_dir, a.unit, a.role)  # stops at a limit params limits.enforce lists
    runs = run_record(a.task_dir, a.unit, run.stem, {"role": a.role, "mode": mode, "tier": run.tier,
                                                     "model": run.model, "effort": role_effort(a.role), "round": run.rnd,
                                                     "prior_commit": run.prior, "started_at": run.started,
                                                     "head": git_out(wt, "rev-parse", "HEAD")[1] or None,
                                                     "plugin": git_out(PLUGIN, "rev-parse", "HEAD")[1] or None,
                                                     **({"rereview": run.rereview} if run.rereview else {}),
                                                     **({"description_fixes": []} if mode == "summary" else {})})
    print(f"{a.role}{' ' + mode if mode else ''} ({run.tier}) in {wt}")
    run.before = worktree_snapshot(wt) if a.role == "pr-shepherd" or mode in ("summary", "evidence") else None
    run.te_from = git_out(wt, "rev-parse", "HEAD")[1] if a.role == "test-engineer" else None
    t0 = time.time()
    try:
        proc = sessions.run(cmd, wt, env)
    except subprocess.TimeoutExpired as e:
        if run.te_from:
            test_engineer_run(a.task_dir, a.unit, mode, run.te_from, git_out(wt, "rev-parse", "HEAD")[1])
        with open(os.path.join(runs, run.stem + ".err"), "w") as fh:
            fh.write((e.stderr or b"").decode("utf-8", "replace") if isinstance(e.stderr, bytes) else (e.stderr or ""))
        done = finished_work(a, run, t0)
        runlog.record_killed(os.path.join(runs, run.stem), sessions.TRANSCRIPTS, wt, t0, time.time(),
                             **({"finished": True} if done else {}))
        if done:
            note = (f"killed after {sessions.ROLE_TIMEOUT // 60} minutes with its work finished: verdict.json is done at "
                    "HEAD and the worktree is clean, so the gates decide")
            print(f"{a.role}: {note}")
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": note}), ""), t0
        sys.exit(f"{a.role}: killed after {sessions.ROLE_TIMEOUT // 60} minutes; read units/{a.unit}/verdict.json "
                 "and the worktree to see what it finished, then rerun the role"
                 + (": its brief will name the commits and uncommitted files left" if a.role == "implementer" else ""))
    if run.te_from:
        test_engineer_run(a.task_dir, a.unit, mode, run.te_from, git_out(wt, "rev-parse", "HEAD")[1])
    sessions.save(runs, run.stem, proc)
    return proc, t0


# Checks after the session. Each takes (args, run) and exits on a session that broke its role's rules; one
# returning True ends the run there.

def test_engineer_scope(a, run):
    problems = out_of_scope(a.task_dir, a.unit, run.wt, run.unit["base"], run.te_from)
    if problems:
        sys.exit("test-engineer: its commits went outside its scope, and the worktree is reset to "
                 f"{run.te_from[:12]} (the commit before the session):\n  " + "\n  ".join(problems) +
                 "\nrerun the role; a type the tests need that the build adds is the implementer's, so a test "
                 "that cannot compile yet is expected in mode first")


def summary_only(a, run):
    """verdict.json is restored by hand unless the session changed only its pr_summary, and gave breaking_changes."""
    vpath = os.path.join(unit_dir(a.task_dir, a.unit), "verdict.json")
    after = read_json(vpath) or {}
    strip = lambda d: {k: v for k, v in (d or {}).items() if k != "pr_summary"}
    if worktree_snapshot(run.wt) != run.before or strip(after) != strip(run.summary_before):
        write_json(vpath, run.summary_before)
        sys.exit("implementer --mode summary changed more than verdict.json's pr_summary: verdict.json is "
                 "restored; discard any worktree change and rerun")
    if not str((after.get("pr_summary") or {}).get("breaking_changes") or "").strip():
        # ISS-6 U2: the first summary run left it out, and the body said "Not recorded".
        write_json(vpath, run.summary_before)
        sys.exit("implementer --mode summary left pr_summary.breaking_changes empty: write the unit's own "
                 "contract changes, or `None.`; verdict.json is restored, rerun")
    # What the pr guard reads before the shepherd may answer a description fix (release.description_problems).
    meta = os.path.join(unit_dir(a.task_dir, a.unit), "runs", run.stem + ".meta.json")
    write_json(meta, dict(read_json(meta) or {}, description_fixes=[
        o["finding"] for o in run.message.get("description_fixes") or []]))
    print("implementer summary: pr_summary rewritten; run the release engineer's metadata mode to update the PR")
    return True


def evidence_only(a, run):
    """verdict.json is restored unless the session changed only evidence and assumption text; the rewrite is recorded
    at HEAD, which opens merge -> polish for the acceptance re-check (routing.evidence_unchecked)."""
    d = unit_dir(a.task_dir, a.unit)
    vpath, before = os.path.join(d, "verdict.json"), run.summary_before

    def rest(doc):
        out = dict(doc or {})
        for key, field in (("criteria", "evidence"), ("assumptions", "text")):
            out[key] = [{k: v for k, v in row.items() if k != field} for row in out.get(key) or []]
        return out
    why = None
    try:
        with open(vpath) as fh:
            after = json.load(fh)
        errors = validate("verdict", after)[0]
        if worktree_snapshot(run.wt) != run.before or rest(after) != rest(before):
            why = "changed more than evidence and assumption text"
        elif errors:
            why = f"left verdict.json invalid ({errors[0]})"
        elif after == before:
            why = "changed nothing"
    except (OSError, ValueError, AttributeError, TypeError) as e:
        why = f"left verdict.json unreadable ({e})"
    if why:
        write_json(vpath, before)
        sys.exit(f"implementer --mode evidence {why}: verdict.json is restored; discard any worktree change and rerun")
    review = read_json(os.path.join(d, "review.json"))
    write_json(os.path.join(d, EVIDENCE_REFRESH), {"commit": run.before[0], "round": review["round"], "at": run.started})
    at_merge = unit(a.task_dir, a.unit)["status"] == "merge"
    print("implementer evidence: the ledger's evidence is rewritten and unchecked. Next: "
          + ("transition.py advance --to polish, " if at_merge else "") + "the reviewer (acceptance mode), advance --to merge, then the release engineer's metadata mode")
    return True


def shepherd_hands_off(a, run):
    if worktree_snapshot(run.wt) != run.before:
        head, status = worktree_snapshot(run.wt)
        sys.exit(f"pr-shepherd changed the worktree (HEAD {run.before[0][:12]} -> {head[:12]}; status: "
                 f"{status.splitlines()[:5]}): the shepherd never fixes code. Discard its change; the finding "
                 "goes through triage and the unit's fix path")


def contest_ruled(a, run):
    missing = contest_rulings_missing(a.task_dir, a.unit, run.message["contests"])
    if missing:
        sys.exit(f"triage --mode contest left {', '.join(missing)} without a ruling in units/{a.unit}/gate-rulings.json")
    print(f"triage ruled on {len(run.message['contests'])} gate contest(s): for each grant, run transition.py "
          "grant-contest")


def pr_body_current(a, run):
    stale = stale_pr_body(a.task_dir, a.unit, run.wt)
    if stale:
        sys.exit(f"release-engineer: {stale}")


def pushed(a, run):
    """An open run that ends without the PR at the worktree's HEAD exits non-zero: ISS-19 U2's stopped at a refused
    preflight and exited 0, and the shepherd and the watch were started with nothing pushed."""
    pr = unit(a.task_dir, a.unit).get("pr")
    if not pr:
        sys.exit("release-engineer: no PR was opened or recorded: its report above says why. Start nothing else on it")
    head = sh("git", "-C", run.wt, "rev-parse", "HEAD")
    try:
        live = github.gh_json(["pr", "view", str(pr), "--json", "headRefOid"], run.wt).get("headRefOid") or "unknown"
    except github.GhError as e:
        sys.exit(f"release-engineer: cannot read PR {pr} to confirm the push: {e}")
    if live != head:
        sys.exit(f"release-engineer: PR {pr} is at {live[:12]}, not at the worktree's {head[:12]}: nothing was pushed. Its "
                 "report above says why. Start nothing else on it")


def test_proof_owed(a, run):
    """Say whether the PR still needs the repo's test proof, which only the orchestrator's session can run."""
    try:
        why = pr_proof.owed(a.task_dir, a.unit)
    except github.GhError as e:
        why = f"cannot tell ({e})"
    if why:
        print(f"TEST PROOF OWED: {why}. Start the watch now, not the proof: the proof runs last, and the watch returns "
              "`act` with a `proof_due` item when nothing else is left on the PR")


def rebase_finished(a, run):
    finish_rebase(a.task_dir, a.unit)


def responses_answer_the_review(a, run):
    """responses.json is valid and of the current review when the session ends. An accept needs no reason or evidence,
    so one that leaves them out gets them empty; anything else wrong is set aside, so it is never archived as the
    round's answers (ISS-33 U1: ten accepts without `evidence` failed triage, then blocked the next round)."""
    d = unit_dir(a.task_dir, a.unit)
    path = os.path.join(d, "responses.json")
    try:
        with open(path) as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        sys.exit(f"implementer --mode respond wrote no units/{a.unit}/responses.json: rerun it")
    except ValueError as e:
        sys.exit(f"implementer --mode respond: responses.json is not JSON ({e}); set aside as "
                 f"{unit_records.reject(a.task_dir, a.unit, 'responses')}: rerun it")
    items = doc.get("items") if isinstance(doc, dict) else None
    bare = [i for i in items if isinstance(i, dict) and i.get("response") == "accept"
            and any(i.get(k) is None for k in ("reason", "evidence"))] if isinstance(items, list) else []
    for i in bare:
        i.update({k: "" for k in ("reason", "evidence") if i.get(k) is None})
    if bare:
        write_json(path, doc)
    errors = validate("responses", doc)[0]
    if errors:
        sys.exit(f"implementer --mode respond: responses.json is invalid ({'; '.join(errors[:3])}); set aside as "
                 f"{unit_records.reject(a.task_dir, a.unit, 'responses')}: rerun it")
    if not same_sha(doc["review_commit"], (run.current or {}).get("commit") or "-"):
        sys.exit(f"implementer --mode respond: responses.json answers the review of {doc['review_commit'][:12]}, not "
                 "the current one: rerun it")


def ledger_corrected(a, run):
    """A polish that corrected verdict.json and committed nothing: the fixes may have asked only for its words, so it is
    recorded for an acceptance re-check, where the reviewer keeps any fix that needs code (ISS-17 U6: a commit would
    have made the timings the text reports out of date, and no review could run without one)."""
    d = unit_dir(a.task_dir, a.unit)
    review, after = (read_json(os.path.join(d, n)) or {} for n in ("review.json", "verdict.json"))
    head, status = worktree_snapshot(run.wt)

    def words(doc):
        return {k: v for k, v in (doc or {}).items() if k != "commit"}
    if not run.owed or any(o.get("pr_thread") for o in run.owed) or status or \
            not same_sha(review.get("commit") or "-", head) or words(after) == words(run.verdict_before):
        return
    write_json(os.path.join(d, EVIDENCE_REFRESH), {"commit": head, "round": review["round"], "at": run.started})
    print("implementer polish: no commit, and verdict.json was corrected. Next: the reviewer (acceptance mode), which "
          "keeps any fix that needs code")


def questions_in_policy(a, run):
    from schemas import question_problems
    asked = question_problems(read_json(os.path.join(unit_dir(a.task_dir, a.unit), "verdict.json")))
    if asked:
        sys.exit("implementer: verdict.json asks outside the escalation policy (references/escalation.md):\n  "
                 + "\n  ".join(asked) + "\nRerun the implementer to decide these and log them as assumptions, or "
                 "to name the policy row each blocking question falls under")


def over_cap(wt, base):
    p = params()
    try:
        return patches.churn(wt, base, p.get("generated_paths") or [])[0] > p["budgets"]["pr_hard_lines"]
    except RuntimeError:
        return False


def not_blocked(a, run):
    """A blocked or partial implementer exits non-zero: ISS-17 U2's exited 0, and the next role was started on it."""
    v = read_json(os.path.join(unit_dir(a.task_dir, a.unit), "verdict.json")) or {}
    if v.get("status") == "blocked":
        sys.exit(f"implementer: BLOCKED (units/{a.unit}/verdict.json): {str(v.get('summary') or 'no summary')[:600]}\n"
                 "Clear what blocks it, then rerun the implementer; start no other role on this unit before that")
    if v.get("status") == "partial" and over_cap(run.wt, unit(a.task_dir, a.unit)["base"]):
        sys.exit(f"implementer: PARTIAL and over the size cap (units/{a.unit}/verdict.json): "
                 f"{str(v.get('summary') or 'no summary')[:600]}\nIf only the size is left, do not rerun it: try the next "
                 "transition, whose size-budget failure returns the unit to the planner to be cut (references/"
                 "orchestrator.md, \"Back to the planner\"). If work is left too, rerun the implementer in the same mode "
                 "first")
    if v.get("status") == "partial":
        sys.exit(f"implementer: PARTIAL (units/{a.unit}/verdict.json): {str(v.get('summary') or 'no summary')[:600]}\n"
                 "It stopped before its time limit with work left. Rerun the implementer in the same mode: its brief will "
                 "name what this session left. Start no other role on this unit before that")


# (applies, check), in order. ON_EXIT reads what the session left on disk, whatever it printed; ON_RESULT runs
# once the session returned a result.
ON_EXIT = [(lambda a, run: bool(run.te_from), test_engineer_scope),
           (lambda a, run: run.mode == "summary", summary_only),
           (lambda a, run: run.mode == "evidence", evidence_only),
           (lambda a, run: a.role == "pr-shepherd", shepherd_hands_off)]
ON_RESULT = [(lambda a, run: run.mode == "contest", contest_ruled),
             (lambda a, run: a.role == "release-engineer", pr_body_current),
             (lambda a, run: a.role == "release-engineer" and run.mode == "open", pushed),
             (lambda a, run: a.role == "release-engineer", test_proof_owed),
             (lambda a, run: run.mode == "rebase" and mid_rebase(a.task_dir, run.unit), rebase_finished),
             (lambda a, run: run.mode == "respond", responses_answer_the_review),
             (lambda a, run: a.role == "implementer", questions_in_policy),
             (lambda a, run: a.role == "implementer" and run.mode in ("build", "rework", "polish", "rebase"), not_blocked),
             (lambda a, run: a.role == "implementer" and run.mode == "polish", ledger_corrected)]


def after(checks, a, run):
    """True when a check ended the run."""
    return any(applies(a, run) and check(a, run) for applies, check in checks)


def cmd_role(a):
    run = plan_role(a)
    if run is None:
        return
    cmd, env = role_command(a, run)
    if a.role == "release-engineer" and run.unit.get("pr"):
        # Keeps a proof the PR already holds, whoever ran it: the regenerated body carries it over.
        try:
            pr_proof.owed(a.task_dir, a.unit)
        except github.GhError as e:
            sys.exit(f"release-engineer: cannot read the PR's test proof, which a new body would drop: {e}")
    proc, t0 = launch_role(a, run, cmd, env)
    if after(ON_EXIT, a, run):
        return
    r = sessions.result(proc, a.role, f"units/{a.unit}/runs/{run.stem}.err")
    sessions.report(a.role, r, t0)
    after(ON_RESULT, a, run)


def cmd_teardown(a):
    p = params()
    u = unit(a.task_dir, a.unit)
    if u["status"] not in UNIT_TERMINAL:
        sys.exit(f"unit {a.unit} is {u['status']}: teardown only after reconcile")
    idx_path = os.path.join(unit_dir(a.task_dir, a.unit), "index.json")
    if os.path.exists(idx_path):
        with open(idx_path) as fh:
            print(cbm("delete_project", {"project": json.load(fh)["cbm_project"]}))
    base = read_json(os.path.join(unit_dir(a.task_dir, a.unit), "base.json"))
    base_wt = base["worktree"] if base and os.path.isdir(base["worktree"]) else None
    for suffix in ("", "_base"):
        wt = u.get("worktree") if os.path.isdir(u.get("worktree") or "") else base_wt
        if os.path.exists(os.path.join(unit_dir(a.task_dir, a.unit), f"database{suffix}.json")) and wt:
            name, _, _, admin = db_urls(a.task_dir, a.unit, suffix)
            r = db_execute(wt, admin, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE);')
            print(f"dropped database {name}" if r.returncode == 0 else f"drop database {name} failed: {r.stderr[-300:]}")
    if base_wt:
        sh("git", "-C", os.path.expanduser(p["repo"]["root"]), "worktree", "remove", "--force", base_wt)
        print(f"removed base checkout {base_wt}")
    if u.get("worktree") and os.path.isdir(u["worktree"]):
        sh("git", "-C", os.path.expanduser(p["repo"]["root"]), "worktree", "remove", "--force", u["worktree"])
        print(f"removed {u['worktree']}; branch {u['branch']} kept")


def cmd_brief(a):
    """Write units/<U>/brief.json for the implementer from the recorded plan: the unit's criteria, scope and
    tasks, every decision (D-n) and approved record (DOC-n) its section cites, the plan critic's open findings on
    it, and its base commit. Run after `worktree` (the base comes from there) and before `advance --to build`."""
    import plan as P
    st = state(a.task_dir)
    uid = a.unit
    u = unit(a.task_dir, uid)
    if not u.get("base"):
        sys.exit(f"unit {uid} has no base commit: run unit-run.py worktree first")
    plan_path = (st.get("plan") or {}).get("path") or os.path.join(a.task_dir, "plan.md")
    with open(plan_path if os.path.isabs(plan_path) else os.path.join(a.task_dir, plan_path)) as fh:
        text = fh.read()
    pu = next((x for x in P.units(text) if x["id"] == uid), None)
    if pu is None:
        sys.exit(f"plan has no ### {uid}: under ## Tasks")
    m = re.search(rf"^### {uid}:.*?(?=^### |^## |\Z)", text, re.M | re.S)
    own = m.group(0)
    acs = dict(re.findall(r"^\| (AC-\d+) \| (.+?) \|", text, re.M))
    decisions = {d.group(1): d.group(2) for line in P.section(text, "Decisions") or [] for d in [P.H3_DEC.match(line)]
                 if d}
    fields = P.outline_fields(P.section(text, "Outline") or [])
    goals = {}
    for line in fields.get("Units", "").splitlines():
        g = re.match(r"^- (U\d+[a-z]?)\s*(?:\u2014|:|-)\s*(.+)$", line)
        if g:
            goals.setdefault(g.group(1), g.group(2))
    cited = sorted(set(re.findall(r"\bD-\d+\b", own)), key=lambda d: int(d[2:]))
    cons = [f"{d}: {decisions[d]}" for d in cited if d in decisions]
    records = fields.get("Records relied on", "")
    for slug in sorted(set(re.findall(r"\bDOC-\d+\b", own))):
        note = re.search(rf"{slug} \(([^)]*)\)", records)
        decided = record_decision(a.task_dir, slug)
        cons.append(f"{slug} ({note.group(1) if note else 'approved record'}): " + (decided or "follow it as written"))
    findings = read_json(os.path.join(a.task_dir, "critic", "findings.json")) or {}
    named = list(pu["scope"])  # paths this unit was told to change
    for f in findings.get("findings", []):
        where = f.get("where", "")
        # A finding on this unit, or a plan-wide one (it names no unit): both are the implementer's to settle.
        if f.get("grade") in ("blocking", "should_fix") and (re.search(rf"\b{uid}\b", where)
                                                              or not re.search(r"\bU\d+\b", where)):
            cons.append(f"Plan critic {f['id']} ({f['grade']}; settle it in this unit: fix it, or dispute it in "
                        f"verdict.json with evidence): {f['text']}")
            named += re.findall(r"[\w.@*/\[\]()-]*[\w*]", f["text"])
    cons += split_constraints(st, uid)
    ask = unapproved_machinery(st, uid, named)
    if ask:
        cons.append(f"Protected, and not approved for this unit: {', '.join(ask)}. Do not change them by any means, a "
                    "script of your own included, whatever a finding above asks. When the work needs one, leave it "
                    "and say so in verdict.json: the operator decides.")
    oos = fields.get("Out of scope", "")
    others = [f"Work of {k} ({goals[k]})" for k in sorted(goals) if k != uid]
    brief = {"task_id": st["task_id"], "unit_id": uid, "role": "implementer", "track": st["track"],
             "title": pu["title"], "goal": goals.get(uid) or pu["title"], "base_commit": u["base"],
             "acceptance_criteria": [f"{c}: {acs.get(c, '')}".rstrip(": ") for c in pu["criteria"]],
             "read_first": [f".closedloop-ai/delivery/{os.path.basename(os.path.abspath(a.task_dir))}/plan.md "
                            f"(sections: Outline, Decisions, Tasks ### {uid}, Implementation Notes, Risks & "
                            "Constraints, Test Plan)"],
             "files_in_scope": pu["scope"], "out_of_scope": ([f"Plan-wide: {oos}"] if oos else []) + others,
             "constraints": cons, "output_skeleton": "skeletons/verdict.json",
             "plan_version": (st.get("plan") or {}).get("version")}
    if pu.get("tests_first"):
        brief["tests_first"] = pu["tests_first"]
    errors, _ = validate("brief", brief)
    if errors:
        sys.exit(f"brief for {uid} is invalid: {errors[0]}")
    d = unit_dir(a.task_dir, uid)
    with open(os.path.join(d, "brief.json"), "w") as fh:
        json.dump(brief, fh, indent=2)
    print(f"OK unit {uid} brief: plan v{brief['plan_version']}, base {u['base'][:12]}, "
          f"{len(brief['acceptance_criteria'])} criteria, {len(cons)} constraint(s)")
    if ask:
        print(f"ASK the operator before {uid} builds: its scope or a critic finding names protected path(s) "
              f"{', '.join(ask)}. If the unit must change one, put it in the next digest; on a yes record "
              f"`transition.py waive --gate machinery:<path> --unit {uid}` and rerun brief")


def split_constraints(st, uid):
    """What a split means for the unit's implementer: the built work it takes over, or the part it gives up."""
    out = []
    cut = next(u for u in st["units"] if u["id"] == uid).get("split_from")
    if cut:
        src, commit, base = cut["unit"], cut["commit"], cut["base"]
        out.append(f"This unit was cut out of {src}, which already built its work at {commit} (over {base}). Do not write "
                   f"it again. For each file this unit owns: when `git diff {base} HEAD -- <path>` is empty, or shows only "
                   f"the part {src} kept, take it whole with `git restore --source={commit} -- <path>` (`git rm` one that "
                   f"commit deleted); otherwise apply by hand what `git diff {base} {commit} -- <path>` shows. Then check "
                   f"it against what {src} finally kept, and finish what it lacks. Tests come over with their "
                   "assertions unchanged: a changed one is a test_edits row.")
        carried = sorted(clearance.carried_machinery(st, uid, built=False))
        if carried:
            out.append(f"Protected, and approved for {src} exactly as built there: {', '.join(carried)}. Take each only "
                       f"with `git restore --source={commit} -- <path>` (`git rm` one deleted there). Any other content "
                       "needs a new approval: leave the file and say so in verdict.json.")
    for u in st["units"]:
        given = u.get("split_from") or {}
        if given.get("unit") == uid:
            out.append(f"This unit was cut: {u['id']} ({u['title']}) takes over part of what is built here, from "
                       f"{given['commit']}, where all of it is kept. Take out of this branch, in new commits, everything "
                       f"the plan now gives {u['id']}: `git restore --source={given['base']} -- <path>` for a file that "
                       "existed at the base, `git rm` for one this unit added, an edit for one both units change. What "
                       "stays must work and be tested without it. Do not redo what stays. In verdict.json keep only this "
                       "brief's criteria and the widenings still used, and give each test file taken out or cut a "
                       f"test_edits row: its criterion, and the reason 'moved to {u['id']}'.")
    return out


def unapproved_machinery(st, uid, paths):
    """The params machinery_paths files among `paths` the human has not approved for the unit, each once. Asked when
    the brief is written (ISS-19 U1: a critic finding asked for a lint rule edit, and the question came only after
    the build had made it)."""
    from patches import glob_re
    pats = [glob_re(g) for g in params().get("machinery_paths") or []]
    approved = clearance.approved_machinery(st, uid) | set(clearance.carried_machinery(st, uid, built=False))
    return [p for p in dict.fromkeys(paths) if p not in approved and any(r.match(p) for r in pats)]


def record_decision(task_dir, slug):
    """What the local record published as `slug` chose: the first paragraph of its ## Recommendation (else ## Decision)."""
    for path in glob.glob(os.path.join(task_dir, "records", "*.md")):
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        if re.search(rf"\*\*Status:\*\*[^\n|]*published as {slug}\b", text):
            for head in ("Recommendation", "Decision"):  # what was chosen, else what was decided
                m = re.search(rf"^## {head}\s*\n+(.+?)(?:\n\n|\Z)", text, re.M | re.S)
                if m:
                    return " ".join(m.group(1).split())
            return None
    return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("worktree", "brief", "database", "reindex", "base", "rebase", "role", "teardown",
                                    "local-failure"))
    ap.add_argument("--abort", action="store_true", help="rebase: give up the rebase in progress")
    ap.add_argument("--task-dir", required=True)
    ap.add_argument("--unit", required=True)
    ap.add_argument("--branch")
    ap.add_argument("--role", choices=sorted(ROLE_TIER))
    ap.add_argument("--mode", choices=MODES)
    ap.add_argument("--round", type=int)
    ap.add_argument("--model", choices=("haiku", "sonnet", "opus", "fable"))
    ap.add_argument("--events", help="pr-shepherd route: a file of poll.py event lines")
    ap.add_argument("--gate-failure", help="implementer polish: a refusal to fix (a gate's or the pre-push hook's "
                                           "output), quoted as the item")
    ap.add_argument("--facts", help="implementer evidence: which ledger rows are out of date, and what shows each claim")
    ap.add_argument("--runs", type=int, help="local-failure: run up to this many times until one fails")
    argv = sys.argv[1:] if argv is None else argv
    command = argv[argv.index("--") + 1:] if "--" in argv else []
    a = ap.parse_args(argv[:argv.index("--")] if "--" in argv else argv)
    a.command = command
    if a.cmd == "role" and not a.role:
        ap.error("role needs --role")
    {"worktree": cmd_worktree, "brief": cmd_brief, "database": cmd_database, "reindex": cmd_reindex, "base": cmd_base, "rebase": cmd_rebase,
     "role": cmd_role, "teardown": cmd_teardown, "local-failure": cmd_local_failure}[a.cmd](a)


if __name__ == "__main__":
    main()
