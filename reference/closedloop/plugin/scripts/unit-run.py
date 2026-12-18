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
import glob
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import github  # noqa: E402
import release  # noqa: E402
from schemas import validate  # noqa: E402

PLUGIN = os.path.dirname(HERE)
LAUNCHER = os.path.join(PLUGIN, "profile", "delivery-claude")
TRANSITION = os.path.join(HERE, "transition.py")
WORKTREES = os.path.expanduser("~/.cache/delivery/worktrees")
ROLE_TIER = {"implementer": "sonnet", "test-engineer": "sonnet", "reviewer": "opus", "triage": "opus",
             "pr-shepherd": "sonnet", "release-engineer": "haiku"}
# A delta review reads only the polish commit's interdiff over a full review: no code-review fleet, so sonnet.
DELTA_TIER = "sonnet"
# An acceptance re-check reads no code the full review did not: only the criteria against the new evidence.
ACCEPTANCE_TIER = "sonnet"
ROLE_MODES = {"implementer": ("build", "rework", "polish", "rebase"), "reviewer": ("full", "delta", "acceptance"),
              "pr-shepherd": ("route", "close"), "release-engineer": ("open", "metadata")}
MODES = sorted({m for ms in ROLE_MODES.values() for m in ms})
SECRET_ENV = ("CLOSEDLOOP_API_KEY", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN")
GH_TOKENS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN")
# Roles commit; none pushes, rewrites history or talks to GitHub. The pre-push hook is the second line.
DENY = ["Bash(git push*)", "Bash(git reset*)", "Bash(git rebase*)", "Bash(git checkout*)", "Bash(git switch*)",
        "Bash(git worktree*)", "Bash(git commit --amend*)", "Bash(gh *)", "Bash(curl *)", "Bash(wget *)",
        "WebFetch", "WebSearch", "mcp__cbm__delete_project", "mcp__cbm__index_repository",
        # The PR watch, and the ready label it alone writes, are the orchestrator's (watch.py also refuses to run
        # under DELIVERY_ROLE, which every role session carries).
        "Bash(python3 */scripts/watch.py*)",
        # A headless role that parks itself never exits: nothing wakes it, and the orchestrator waits on the
        # process (ISS-3's implementer committed at 16:53 and sat until 17:34; ISS-1 U3's test engineer
        # scheduled a 20-minute wakeup). Roles run their commands in the foreground.
        "ScheduleWakeup", "Monitor", "CronCreate", "RemoteTrigger"]
# A role session past this is killed: it has stopped making progress or is waiting on itself.
ROLE_TIMEOUT = 75 * 60
FOREGROUND = ("You run headless: nothing wakes you once your turn ends. Run every command in the foreground "
              "(never run_in_background), wait for it, and end with your final message.")
ALLOW = ["Read", "Grep", "Glob", "Write", "Edit", "mcp__cbm", "Bash(git add *)", "Bash(git commit *)",
         "Bash(git diff*)", "Bash(git status*)", "Bash(git log*)", "Bash(git show*)", "Bash(git rev-parse*)",
         "Bash(git patch-id*)", "Bash(git grep*)", "Bash(pnpm *)", "Bash(npx *)", "Bash(python3 *)",
         "Bash(ls*)", "Bash(wc *)", "Bash(cp *)", "Bash(cat *)", "Bash(test *)",
         f"Bash({os.path.join(PLUGIN, 'scripts', 'gates')}/*)"]
# The implementer moves and deletes files (a move is `git mv`; Write cannot create an empty directory).
ROLE_EXTRA = {"reviewer": ["Skill", "Agent", "Task"],
              "implementer": ["Bash(git mv *)", "Bash(git rm *)", "Bash(mkdir *)",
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
    "pr-shepherd": ["Bash(gh api graphql*)", "Bash(gh api repos/*/pulls/*/comments*)", "Bash(gh pr checks*)",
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


def params():
    with open(os.path.join(PLUGIN, "config", "params.json")) as fh:
        return json.load(fh)


def sh(*cmd, cwd=None, env=None, check=True, inp=None):
    p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, input=inp)
    if check and p.returncode != 0:
        sys.exit(f"{' '.join(cmd)}: {p.stderr.strip()[-1500:] or p.stdout.strip()[-1500:]}")
    return p.stdout.strip()


def state(task_dir):
    with open(os.path.join(task_dir, "state.json")) as fh:
        return json.load(fh)


def post_pr(task_dir, uid, u):
    """Is the unit reviewing commits made after its PR opened? At merge, or at a polish entered from merge."""
    if u["status"] == "merge":
        return True
    entries = [h for h in state(task_dir).get("history", []) if h.get("unit") == uid and h.get("to") == u["status"]]
    return u["status"] == "polish" and bool(entries) and entries[-1].get("from") == "merge"


def unit(task_dir, uid):
    return next(u for u in state(task_dir)["units"] if u["id"] == uid)


def unit_dir(task_dir, uid):
    d = os.path.join(task_dir, "units", uid)
    os.makedirs(d, exist_ok=True)
    return d


def cbm(tool, args):
    p = params()["code_intelligence"]
    env = dict(os.environ, CBM_CACHE_DIR=os.path.expanduser(p["cache_dir"]))
    out = sh("npx", "-y", f"codebase-memory-mcp@{p['version']}", "cli", "--quiet", tool, env=env, inp=json.dumps(args))
    try:
        return json.loads(out)
    except ValueError:
        return out


def index(task_dir, uid, wt):
    t = time.monotonic()
    project = cbm("index_repository", {"repo_path": wt})["project"]
    status = cbm("index_status", {"project": project})
    text = status if isinstance(status, str) else json.dumps(status)
    root = next((l.split("root_path: ", 1)[1].strip() for l in text.splitlines() if "root_path: " in l), None)
    if os.path.realpath(root or "") != os.path.realpath(wt):
        sys.exit(f"index root {root!r} is not the worktree {wt}: refusing to let roles query it")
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
    sh("git", "-C", repo, "fetch", "-q", "origin", default)
    base = sh("git", "-C", repo, "rev-parse", f"origin/{default}")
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
    import release
    parent = release.parent_of(st, u)
    return f"origin/{parent['branch'] if parent else params()['repo']['default_branch']}"


def cmd_base(a):
    """The base checkout CI evidence runs in (shepherd.py evidence --at base). Never the operator's main checkout:
    it is theirs, and in ISS-15 it sat behind origin/main, so no base run was possible. Its database is its own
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
    """Carry review.json over a rebase that left the change identical (patches.same_change): archive it, and
    write it again for HEAD with `carried_from` and `carried_base`. True when carried."""
    import patches
    wt, base = u["worktree"], u["base"]
    old_base = review.get("carried_base") or review.get("base")
    old_commit = review.get("carried_from") or review.get("commit")
    if not old_base or not patches.same_change(wt, old_base, old_commit, base, "HEAD"):
        return False
    head = git_out(wt, "rev-parse", "HEAD")[1]
    diff = subprocess.run(["git", "-C", wt, "diff", "--no-color", "--no-ext-diff", f"{base}...HEAD"],
                          capture_output=True).stdout
    pid = subprocess.run(["git", "-C", wt, "patch-id", "--stable"], input=diff, capture_output=True).stdout.decode().split()
    preserve(task_dir, uid, "review")
    carried = dict(review, commit=head, base=base, patch_id=pid[0] if pid else "", carried_from=old_commit,
                   carried_base=old_base)
    write_json(os.path.join(unit_dir(task_dir, uid), "review.json"), carried)
    print(f"the rebase left the change identical to the reviewed {old_commit[:12]}: its review carries over to "
          f"{head[:12]}; no reviewer runs")
    return True


# A rework this small (lines changed since the full review it answers) is reviewed as a delta.
SMALL_REWORK = 200


def small_rework(u, review):
    """The unit is back at review from a rework whose commits since the full review it answers change at most
    SMALL_REWORK lines, and that review's commit is still on the branch."""
    wt, prior = u.get("worktree"), review.get("commit")
    if review.get("mode") != "full" or not wt or not prior:
        return False
    if git_out(wt, "merge-base", "--is-ancestor", prior, "HEAD")[0] != 0:
        return False
    code, head = git_out(wt, "rev-parse", "HEAD")
    if code or head == prior:
        return False  # no new commit: the acceptance re-check covers an evidence-only rework
    code, stat = git_out(wt, "diff", "--numstat", prior, "HEAD")
    if code:
        return False
    churn = 0
    for line in stat.splitlines():
        added, deleted = line.split("\t")[:2]
        churn += (int(added) if added.isdigit() else 0) + (int(deleted) if deleted.isdigit() else 0)
    return 0 < churn <= SMALL_REWORK


def git_out(wt, *argv):
    """(exit code, stdout) of a git command in the worktree, never opening an editor."""
    p = subprocess.run(["git", "-C", wt, *argv], capture_output=True, text=True, env=dict(os.environ, GIT_EDITOR="true"))
    return p.returncode, p.stdout.strip()


def rebasing(wt):
    return any(os.path.exists(os.path.join(wt, git_out(wt, "rev-parse", "--git-path", d)[1]))
               for d in ("rebase-merge", "rebase-apply"))


def rebase_path(task_dir, uid):
    return os.path.join(unit_dir(task_dir, uid), "rebase.json")


def cmd_rebase(a):
    u = unit(a.task_dir, a.unit)
    wt, path = u.get("worktree"), rebase_path(a.task_dir, a.unit)
    if u["status"] != "merge" or not wt:
        sys.exit(f"unit {a.unit} is {u['status']}: only a unit at merge, with its worktree, is rebased")
    if a.abort:
        if not rebasing(wt):
            sys.exit(f"no rebase in progress in {wt}")
        sh("git", "-C", wt, "rebase", "--abort")
        os.remove(path)
        print(f"rebase aborted: {u['branch']} is back at {git_out(wt, 'rev-parse', 'HEAD')[1][:12]}")
        return
    if rebasing(wt):
        sys.exit(f"a rebase is already in progress in {wt}: run role --role implementer --mode rebase, or rebase --abort")
    prior = read_json(path)
    if prior and not prior["finished"] and git_out(wt, "merge-base", "--is-ancestor", prior["onto"], "HEAD")[0] == 0:
        return finish_rebase(a.task_dir, a.unit)  # it ended, and recording it failed: pick up there
    if git_out(wt, "status", "--porcelain")[1]:
        sys.exit(f"{wt} has uncommitted changes: refusing to rebase")
    target = params()["repo"]["default_branch"]
    if u.get("stacked_on"):
        parent = unit(a.task_dir, u["stacked_on"])
        if parent["status"] not in ("merged", "reconciled", "abandoned", "superseded"):  # as transition.py rebased
            target = parent["branch"]
    sh("git", "-C", wt, "fetch", "-q", "origin", target)
    onto = sh("git", "-C", wt, "rev-parse", f"origin/{target}")
    if git_out(wt, "merge-base", "--is-ancestor", onto, "HEAD")[0] == 0:
        sys.exit(f"{u['branch']} already contains origin/{target} at {onto[:12]}: nothing to rebase")
    changed = git_out(wt, "diff", "--name-only", u["base"], onto)[1].splitlines()
    rec = {"unit": a.unit, "onto": onto, "target": target, "old_base": u["base"],
           "old_head": sh("git", "-C", wt, "rev-parse", "HEAD"), "conflicts": [], "finished": False,
           "commits": git_out(wt, "log", "--reverse", "--format=%s", f"{u['base']}..HEAD")[1].splitlines(),
           "bootstrap": any(os.path.basename(f) in BOOTSTRAP_INPUTS for f in changed),
           "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    code, out = git_out(wt, "rebase", "--onto", onto, u["base"])
    if code and not rebasing(wt):
        sys.exit(f"git rebase onto {onto[:12]}: exit {code}: {out[-800:]}")
    if code:
        rec["conflicts"] = git_out(wt, "diff", "--name-only", "--diff-filter=U")[1].splitlines()
    write_json(path, rec)
    if code:
        print(f"rebase onto origin/{target} {onto[:12]} stopped on {len(rec['conflicts'])} conflicted file(s): "
              f"{', '.join(rec['conflicts'][:10])}\nnext: role --role implementer --mode rebase")
        return
    finish_rebase(a.task_dir, a.unit)


def finish_rebase(task_dir, uid):
    """Record a rebase that ended: every commit the unit had must still be there. The worktree's packages, database
    and index come to the new base first, so a failure there leaves the unit at merge, and `rebase` resumes here."""
    u, path = unit(task_dir, uid), rebase_path(task_dir, uid)
    wt, rec = u["worktree"], read_json(path)
    if rebasing(wt):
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
          "the reviewer (a full review)")


def cmd_database(a):
    unit_database(a.task_dir, a.unit, unit(a.task_dir, a.unit)["worktree"])


def cmd_reindex(a):
    index(a.task_dir, a.unit, unit(a.task_dir, a.unit)["worktree"])


def read_json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None
    except ValueError as e:
        sys.exit(f"{path} is not JSON: {e}")


def write_json(path, doc):
    with open(path, "w") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")


def role_mode(role, status, requested, after_delta=False):
    """The mode `role` runs in for a unit at `status`; exits on one the role or the status does not allow.
    after_delta: the unit is back at review from a rework of a delta review's finding (a polish commit's finding;
    a unit polishes once). The full review still covers an ancestor, so the new interdiff takes a delta too."""
    if role in GH_ALLOW and status != "merge":
        sys.exit(f"{role} runs only on a unit at merge (its PR open or about to be); {status} is not")
    # A role run at the wrong status writes an artifact the gates then judge out of order (ISS-19 U1: triage
    # ran while the unit was still in review, because the review -> triage transition had been refused).
    at = {"reviewer": ("review", "polish", "merge"), "triage": ("triage", "merge")}.get(role)
    if at and status not in at:
        sys.exit(f"{role} runs only on a unit at {' or '.join(at)}; {status} is not")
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
    else:
        mode = requested or {"rework": "rework", "polish": "polish"}.get(status, "build")
        # A PR fix waits for polish: an implementer at merge has nothing to do (ISS-14 U2: $0.28 for nothing).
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
    if mode == "acceptance" and status != "review":
        sys.exit(f"{role} --mode acceptance runs only on a unit back at review from rework; {status} is not")
    return mode


def acceptance_basis(task_dir, uid, u):
    """(review, None) when the unit is back at review from rework with HEAD still the commit of the review it
    returns from (a full review, or an acceptance re-check resting on one): the rework changed only evidence, so
    there is no new code to review. (None, why) otherwise."""
    if u["status"] != "review" or not u.get("rework_rounds"):
        return None, f"unit {uid} is not back at review from rework"
    review = read_json(os.path.join(unit_dir(task_dir, uid), "review.json"))
    if review is None or validate("review", review)[0]:
        return None, "no valid review.json to return from"
    if review["mode"] not in ("full", "acceptance"):
        return None, f"review.json is a {review['mode']} review: an acceptance re-check rests on a full review"
    if not u.get("worktree"):
        return None, "no worktree"
    head = sh("git", "-C", u["worktree"], "rev-parse", "HEAD")
    if not same_sha(review["commit"], head):
        return None, (f"HEAD {head[:12]} is not the reviewed commit {review['commit'][:12]}: the rework changed code, "
                      "so it gets a full review")
    return review, None


def same_sha(a, b):
    a, b = (a or "").lower(), (b or "").lower()
    return min(len(a), len(b)) >= 7 and (a.startswith(b) or b.startswith(a))


def archive_round(task_dir, uid, n):
    """Keep review.json and its triage as review-r<n>.json / triage-r<n>.json. A triage.json already of a later
    round (PR findings triaged at merge, after this archive) is not round n's and stays where it is."""
    d = unit_dir(task_dir, uid)
    for kind in ("review", "triage"):
        src, dst = os.path.join(d, f"{kind}.json"), os.path.join(d, f"{kind}-r{n}.json")
        doc, kept = read_json(src), read_json(dst)
        if doc is None or (kind == "triage" and doc.get("round", n) > n):
            continue
        if kept is not None and kept != doc:
            sys.exit(f"units/{uid}/{kind}-r{n}.json exists and differs from {kind}.json: rounds collide")
        write_json(dst, doc)


def preserve(task_dir, uid, kind):
    """Keep the current <kind>.json before a run overwrites it (ISS-14 U2: a PR thread's fix disposition was
    overwritten by the next round's triage, and the shepherd could not answer the thread). It goes to
    <kind>-r<round>.json, or <kind>-r<round>-<commit>.json when that round's archive holds something else;
    release.triage_items reads every archive."""
    d = unit_dir(task_dir, uid)
    doc = read_json(os.path.join(d, f"{kind}.json"))
    if doc is None:
        return
    n, commit = doc.get("round", 1), str(doc.get("review_commit") or doc.get("commit") or "")[:12]
    for name in (f"{kind}-r{n}.json", f"{kind}-r{n}-{commit}.json"):
        kept = read_json(os.path.join(d, name))
        if kept == doc:
            return
        if kept is None:
            write_json(os.path.join(d, name), doc)
            return
    sys.exit(f"units/{uid}: {kind}.json round {n} at {commit} collides with both of its archives")


def rebased(wt, branch, base):
    """True when origin/<branch> is not an ancestor of HEAD but each of its own commits (those not on base) has a
    commit of the same subject in base..HEAD: the orchestrator's rebase, which the release engineer may push with
    --force-with-lease (ISS-14 U2: nothing told it so, and it refused). A commit someone else pushed to the
    branch has no counterpart, so it is never overwritten."""
    def git(*argv):
        return subprocess.run(["git", "-C", wt, *argv], capture_output=True, text=True)
    remote = f"origin/{branch}"
    if git("fetch", "-q", "origin", branch).returncode or git("rev-parse", "-q", "--verify", remote).returncode:
        return False
    if git("merge-base", "--is-ancestor", remote, "HEAD").returncode == 0:
        return False
    theirs = git("log", "--format=%s", remote, f"^{base}").stdout.splitlines()
    ours = set(git("log", "--format=%s", f"{base}..HEAD").stdout.splitlines())
    return bool(theirs) and all(s in ours for s in theirs)


def next_round(task_dir, uid):
    """The round of a new full review: 1 + the highest round review.json or any review archive holds, after keeping
    review.json (ISS-14 U2: the full review after a rebase ran as round 1 again, overwrote the last delta
    review, and its archive collided with round 1's)."""
    d = unit_dir(task_dir, uid)
    preserve(task_dir, uid, "review")
    rounds = [(read_json(p) or {}).get("round", 0) for p in glob.glob(os.path.join(d, "review-r*.json"))]
    return max(rounds, default=0) + 1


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
    if review["mode"] == "delta":
        # A delta after a delta (a rework of a polish commit's finding) rewrites this round: keep the last one.
        preserve(task_dir, uid, "review")
        return review["prior_commit"], review["round"] - 1, review["round"]
    n = review["round"]
    archive_round(task_dir, uid, n)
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
    if role == "pr-shepherd":
        own = "/" + os.path.join(os.path.abspath(task_dir), "units", uid) + "/**"
        allow = [r for r in allow if r not in SHEPHERD_DROP] + [f"Write({own})", f"Edit({own})"]
        tree = "/" + os.path.abspath(wt) + "/**"
        deny += ["Bash(git add*)", "Bash(git commit*)", f"Write({tree})", f"Edit({tree})"]
    return with_worktree_forms(allow + ROLE_EXTRA.get(role, []), deny, wt)


def with_worktree_forms(allow, deny, wt):
    """Every git rule also in its `git -C <worktree> ...` form, and `cd <worktree>`: roles write a command that
    way, the plain rule does not match it, and in a headless session an unmatched command is refused (ISS-3's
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
    # tree, and the gates refuse the untracked file it leaves (ISS-1 U4: a rework stopped on one it could not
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


def run_record(task_dir, uid, stem, rec):
    runs = os.path.join(unit_dir(task_dir, uid), "runs")
    os.makedirs(runs, exist_ok=True)
    write_json(os.path.join(runs, stem + ".meta.json"), rec)
    return runs


def cmd_role(a):
    p = params()
    u = unit(a.task_dir, a.unit)
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    # PR findings at merge are triaged as the next round: the full review's triage is archived first, and an
    # approving review with no findings of its own is no reason to skip them.
    pr_triage = a.role == "triage" and post_pr(a.task_dir, a.unit, u) and bool(pr_findings(a.task_dir, a.unit))
    if a.role == "triage":
        preserve(a.task_dir, a.unit, "triage")
    if a.role == "triage" and not pr_triage and trivial_triage(a.task_dir, a.unit):
        stem = f"triage-r{a.round or 1}-{int(time.time())}"
        run_record(a.task_dir, a.unit, stem, {"role": "triage", "mode": None, "tier": None, "model": None,
                                              "round": a.round or 1, "started_at": started, "short_circuit": True})
        print(f"triage: review approves with no findings; wrote an empty units/{a.unit}/triage.json, no session")
        return
    requested = a.mode
    if a.role == "reviewer" and not requested and u["status"] == "review" and acceptance_basis(a.task_dir, a.unit, u)[0]:
        requested = "acceptance"
    current = read_json(os.path.join(unit_dir(a.task_dir, a.unit), "review.json")) or {}
    if a.role == "reviewer" and u["status"] == "polish" and requested in (None, "delta") and u.get("worktree") and \
            current.get("commit") and git_out(u["worktree"], "merge-base", "--is-ancestor",
                                              current["commit"], "HEAD")[0] == 1:  # 1: not an ancestor
        # A rebase rewrote the reviewed commit. When it left the change identical, the review carries over and no
        # reviewer runs (ISS-3: a clean rebase cost a full review, ~15 minutes and $13); otherwise full review.
        if carry_review(a.task_dir, a.unit, u, current):
            return
        print(f"the reviewed commit {current['commit'][:12]} is not on the branch any more: full review")
        requested = "full"
    after_delta = a.role == "reviewer" and u["status"] == "review" and current.get("mode") == "delta"
    if a.role == "reviewer" and requested is None and u["status"] == "review" and not after_delta and \
            small_rework(u, current):
        # A small rework is reviewed as its interdiff over the full review it answers, like a polish: ISS-1
        # U3's second full review re-read all 20 files ($13, 15 minutes) for a 30-line rework.
        print(f"rework interdiff over the full review of {current['commit'][:12]} is small: delta review")
        after_delta = True
    mode = role_mode(a.role, u["status"], requested, after_delta)
    rnd, prior = a.round or 1, None
    if a.role == "triage" and not a.round and current.get("round"):
        # Triage is of the review's round (ISS-1: every triage ran as round 1, so its rules for later rounds
        # never applied and its archives collided as triage-r1-<commit>.json).
        rnd = current["round"]
    if mode == "full" and not a.round:
        rnd = next_round(a.task_dir, a.unit)
    if mode == "delta":
        prior, prior_round, rnd = delta_prior(a.task_dir, a.unit)
        if a.round and a.round != rnd:
            print(f"delta review runs as round {rnd} (after round {prior_round}), not --round {a.round}")
    if mode == "acceptance":
        basis, why = acceptance_basis(a.task_dir, a.unit, u)
        if not basis:
            sys.exit(f"reviewer --mode acceptance: {why}")
        prior = basis["commit"]
        prior_round, rnd = acceptance_prior(a.task_dir, a.unit, basis)
        print(f"HEAD is the commit round {prior_round} reviewed: acceptance re-check as round {rnd}, "
              "no /code-review:deep")
    if mode == "rebase":
        rec = read_json(rebase_path(a.task_dir, a.unit))
        if not rec or not u.get("worktree") or (u["status"] == "merge") != rebasing(u["worktree"]):
            sys.exit("implementer --mode rebase finishes what unit-run.py rebase started: run that first")
    if mode == "metadata" and not u.get("pr"):
        sys.exit("release-engineer --mode metadata edits an open PR; the unit has none")
    if pr_triage:
        _, _, rnd = delta_prior(a.task_dir, a.unit)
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
    wt = u["worktree"]
    if not wt:
        sys.exit("no worktree: run unit-run.py worktree first")
    idx_path = os.path.join(unit_dir(a.task_dir, a.unit), "index.json")
    if not os.path.exists(idx_path):
        sys.exit("no index: run unit-run.py worktree or reindex first")
    with open(idx_path) as fh:
        idx = json.load(fh)
    if not (mode == "rebase" and u["status"] == "merge"):  # mid-rebase, finish_rebase does it
        follow_branch_database(a.task_dir, a.unit, wt)
    tier = a.model or {"delta": DELTA_TIER, "acceptance": ACCEPTANCE_TIER}.get(mode, ROLE_TIER[a.role])
    model = p["models"][tier]
    message = {"task_dir": os.path.abspath(a.task_dir), "unit": a.unit, "worktree": wt, "base": u["base"],
               "cbm_project": idx["cbm_project"], "indexed_head": idx["indexed_head"], "plugin_root": PLUGIN,
               "mode": mode, "round": rnd, "foreground": FOREGROUND}
    if getattr(a, "gate_failure", None):
        # A gate or the repo's pre-push hook refused the unit's HEAD after review (ISS-1 U3: a stale
        # check:source-gates allowlist entry at push). The fix is a polish item like a triaged low finding.
        message["gate_failure"] = (a.gate_failure + "\n\nA file this fix changes that is outside files_in_scope, or a "
                                   "protected path, is a scope widening: record it in verdict.json scope_widenings "
                                   "with the reason first (ISS-1 U3's allowlist fix was refused for lacking it).")
    if mode == "delta":
        message.update(prior_commit=prior, prior_review=f"units/{a.unit}/review-r{prior_round}.json")
        if u.get("pr") and post_pr(a.task_dir, a.unit, u):
            # Fixes pushed after the PR opened answer its review threads, not the loop's triage.
            message["pr_threads"] = pr_threads(a.task_dir, a.unit, u["pr"], wt)
        else:
            message["prior_triage"] = f"units/{a.unit}/triage-r{prior_round}.json"
    if mode == "acceptance":
        message.update(prior_commit=prior, prior_review=f"units/{a.unit}/review-r{prior_round}.json",
                       prior_triage=f"units/{a.unit}/triage-r{prior_round}.json")
    if mode == "rebase":
        message["rebase"] = f"units/{a.unit}/rebase.json"
        message["rebase_in_progress"] = u["status"] == "merge"
    if pr_triage:
        message["pr_findings"] = f"units/{a.unit}/pr-threads.json"
    rulings = operator_rulings(a.task_dir, a.unit)
    if rulings:
        message["operator_rulings"] = rulings
    stem = f"{a.role}{'-' + mode if mode else ''}-r{rnd}-{int(time.time())}"
    if a.role in GH_ALLOW:
        message.update(branch=u.get("branch"), pr=u.get("pr"), depends_on=[
            {k: d.get(k) for k in ("id", "status", "branch", "pr")}
            for d in state(a.task_dir)["units"] if d["id"] in (u.get("depends_on") or [])])
    if a.role == "release-engineer" and mode == "open" and u.get("branch") and rebased(wt, u["branch"], u["base"]):
        message["rebased"] = ("the orchestrator rebased this unit onto its base: the remote branch is not an "
                              "ancestor of HEAD and every remote commit is on HEAD's branch")
    if mode == "route":
        message["events"] = unit_events(a.task_dir, a.unit, a.events, stem)
    # Only the roles that talk to GitHub keep the gh credentials.
    env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV or (a.role in GH_ALLOW and k in GH_TOKENS)}
    env.update(DELIVERY_MCP_SERVERS="cbm", MCP_TIMEOUT="180000", DELIVERY_ROLE=a.role)
    if mode == "rebase":
        env["GIT_EDITOR"] = "true"  # `git rebase --continue` keeps each commit's message
    allow, deny = permissions(a.role, a.task_dir, a.unit, wt, mode, pr_open=bool(u.get("pr")))
    cmd = [LAUNCHER, "-p", "--agent", f"delivery:{a.role}", "--model", model, "--output-format", "json",
           "--permission-mode", "default", "--allowedTools", *allow,
           "--disallowedTools", *deny, "--add-dir", os.path.abspath(a.task_dir), "--add-dir", PLUGIN,
           "--", "Your task:\n" + json.dumps(message, indent=2)]
    runs = run_record(a.task_dir, a.unit, stem, {"role": a.role, "mode": mode, "tier": tier, "model": model,
                                                 "round": rnd, "prior_commit": prior, "started_at": started})
    print(f"{a.role}{' ' + mode if mode else ''} ({tier}) in {wt}")
    before = worktree_snapshot(wt) if a.role == "pr-shepherd" else None
    t0 = time.time()
    try:
        pr = subprocess.run(cmd, cwd=wt, env=env, capture_output=True, text=True, timeout=ROLE_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        with open(os.path.join(runs, stem + ".err"), "w") as fh:
            fh.write((e.stderr or b"").decode("utf-8", "replace") if isinstance(e.stderr, bytes) else (e.stderr or ""))
        sys.exit(f"{a.role}: killed after {ROLE_TIMEOUT // 60} minutes; read units/{a.unit}/verdict.json and the "
                 "worktree to see what it finished, then rerun the role")
    with open(os.path.join(runs, stem + ".json"), "w") as fh:
        fh.write(pr.stdout)
    with open(os.path.join(runs, stem + ".err"), "w") as fh:
        fh.write(pr.stderr)
    if before is not None and worktree_snapshot(wt) != before:
        head, status = worktree_snapshot(wt)
        sys.exit(f"pr-shepherd changed the worktree (HEAD {before[0][:12]} -> {head[:12]}; status: "
                 f"{status.splitlines()[:5]}): the shepherd never fixes code. Discard its change; the finding "
                 "goes through triage and the unit's fix path")
    try:
        r = json.loads(pr.stdout)
    except ValueError:
        sys.exit(f"{a.role}: exit {pr.returncode}; see units/{a.unit}/runs/{stem}.err")
    print(f"{a.role}: turns={r.get('num_turns')} cost=${r.get('total_cost_usd') or 0:.2f} "
          f"secs={int(time.time() - t0)} models={list((r.get('modelUsage') or {}).keys())} "
          f"result={str(r.get('result'))[:400]}")
    if a.role == "release-engineer":
        stale = stale_pr_body(a.task_dir, a.unit, wt)
        if stale:
            sys.exit(f"release-engineer: {stale}")
    if mode == "rebase" and u["status"] == "merge":
        finish_rebase(a.task_dir, a.unit)


def cmd_teardown(a):
    p = params()
    u = unit(a.task_dir, a.unit)
    if u["status"] not in ("reconciled", "abandoned", "superseded"):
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
    decisions = {d: line for d, line in re.findall(r"^- (D-\d+): (.+)$", text, re.M)}
    fields = P.outline_fields(P.section(text, "Outline") or [])
    goals = {}
    for g in re.finditer(r"^- (U\d+): (.+)$", "\n".join(P.section(text, "Outline") or []), re.M):
        goals.setdefault(g.group(1), g.group(2))
    cited = sorted(set(re.findall(r"\bD-\d+\b", own)), key=lambda d: int(d[2:]))
    cons = [f"{d}: {decisions[d]}" for d in cited if d in decisions]
    records = fields.get("Records relied on", "")
    for slug in sorted(set(re.findall(r"\bDOC-\d+\b", own))):
        note = re.search(rf"{slug} \(([^)]*)\)", records)
        decided = record_decision(a.task_dir, slug)
        cons.append(f"{slug} ({note.group(1) if note else 'approved record'}): " + (decided or "follow it as written"))
    findings = read_json(os.path.join(a.task_dir, "critic", "findings.json")) or {}
    for f in findings.get("findings", []):
        where = f.get("where", "")
        # A finding on this unit, or a plan-wide one (it names no unit): both are the implementer's to settle.
        if f.get("grade") in ("blocking", "should_fix") and (re.search(rf"\b{uid}\b", where)
                                                              or not re.search(r"\bU\d+\b", where)):
            cons.append(f"Plan critic {f['id']} ({f['grade']}; settle it in this unit: fix it, or dispute it in "
                        f"verdict.json with evidence): {f['text']}")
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
    errors, _ = validate("brief", brief)
    if errors:
        sys.exit(f"brief for {uid} is invalid: {errors[0]}")
    d = unit_dir(a.task_dir, uid)
    with open(os.path.join(d, "brief.json"), "w") as fh:
        json.dump(brief, fh, indent=2)
    print(f"OK unit {uid} brief: plan v{brief['plan_version']}, base {u['base'][:12]}, "
          f"{len(brief['acceptance_criteria'])} criteria, {len(cons)} constraint(s)")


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


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("worktree", "brief", "database", "reindex", "base", "rebase", "role", "teardown"))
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
    a = ap.parse_args()
    if a.cmd == "role" and not a.role:
        ap.error("role needs --role")
    {"worktree": cmd_worktree, "brief": cmd_brief, "database": cmd_database, "reindex": cmd_reindex, "base": cmd_base, "rebase": cmd_rebase,
     "role": cmd_role, "teardown": cmd_teardown}[a.cmd](a)


if __name__ == "__main__":
    main()
