"""What git and gh say about a unit's worktree and PR: the facts transition.py's `rebased` and `human-merged`
records rest on. Each function only reads (a fetch aside) and returns plain values; transition.py decides what they
allow and refuses the rest, so nothing here is taken from the caller.
"""
import json
import os
import subprocess


def git(wt, *argv):
    """(exit code, stripped stdout) of a git command in the worktree."""
    p = subprocess.run(["git", "-C", wt, *argv], capture_output=True, text=True)
    return p.returncode, p.stdout.strip()


RULE_FILES = (":(glob)**/AGENTS.md", ":(glob)**/CLAUDE.md")


def rules_changed(wt, branch):
    """(origin/<branch>'s commit, the AGENTS.md and CLAUDE.md files it changed since HEAD forked from it), after a
    fetch that may fail (the last one fetched then answers). (None, []) when git cannot tell."""
    git(wt, "fetch", "-q", "origin", branch)
    code, tip = git(wt, "rev-parse", "-q", "--verify", f"origin/{branch}^{{commit}}")
    if code:
        return None, []
    code, names = git(wt, "diff", "--name-only", f"HEAD...{tip}", "--", *RULE_FILES)
    return (None, []) if code else (tip, names.splitlines())


# After unit-run.py rebase

def rebase_in_progress(wt):
    return any(os.path.exists(os.path.join(wt, git(wt, "rev-parse", "--git-path", name)[1]))
               for name in ("rebase-merge", "rebase-apply"))


def uncommitted(wt):
    return bool(git(wt, "status", "--porcelain")[1])


def fork_point(wt, target):
    """(exit code, commit) of HEAD's merge base with target."""
    return git(wt, "merge-base", "HEAD", target)


def contains(wt, old, new):
    """True when `old` is an ancestor of `new`."""
    return not git(wt, "merge-base", "--is-ancestor", old, new)[0]


def merge_commits(wt, base):
    return git(wt, "rev-list", "--merges", f"{base}..HEAD")[1]


def commit_count(wt, base):
    return git(wt, "rev-list", "--count", f"{base}..HEAD")[1]


# After the human merged a unit's PR

def pr_merge_view(pr, wt):
    """(gh pr view's state, mergeCommit, headRefOid and mergedBy, None) or (None, gh's error) for the PR.
    $DELIVERY_GH names the gh binary."""
    gh = os.environ.get("DELIVERY_GH", "gh")
    p = subprocess.run([gh, "pr", "view", str(pr), "--json", "state,mergeCommit,headRefOid,mergedBy"],
                       cwd=wt, capture_output=True, text=True)
    try:
        view = json.loads(p.stdout) if p.returncode == 0 else None
    except ValueError:
        view = None
    return (view, None) if view else (None, (p.stderr or p.stdout).strip()[:300])


def on_remote_branch(wt, commit, branch):
    """(True, None) when `commit` is on origin/<branch> after fetching it, else (False, git's error)."""
    f = subprocess.run(["git", "-C", wt, "fetch", "-q", "origin", branch], capture_output=True, text=True)
    anc = subprocess.run(["git", "-C", wt, "merge-base", "--is-ancestor", commit or "-", f"origin/{branch}"],
                         capture_output=True, text=True)
    if f.returncode != 0 or anc.returncode != 0:
        return False, (f.stderr or anc.stderr).strip()[:200]
    return True, None


def changed_files(wt, a, b):
    """The files that differ between two commits, or None when git cannot tell."""
    d = subprocess.run(["git", "-C", wt, "diff", "--name-only", a, b], capture_output=True, text=True)
    return d.stdout.split() if d.returncode == 0 else None
