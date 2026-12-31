"""Who may move or edit a unit's worktree while others read it, and putting it back after a gate that died.

gates/quality checks the worktree out at the unit's base to compare failures, and gates/fail-proof edits files to see
a test go red. Another gate reading the tree meanwhile judges the wrong code, and a gate killed there leaves the next
role on the base (ISS-17 U2, ISS-19 U5). So every gate of a unit holds a lock in the worktree's git directory:
those two alone, the rest together. A visit to the base is noted beside it; the note outlives a killed gate, the lock
does not, so a note with a free lock means a dead gate, whose worktree is put back on its branch.
"""
import fcntl
import json
import os
import subprocess
import time

import branch_facts

WAIT = 540  # seconds; under the 10 minutes a role's shell command may take
_held = {}  # git directory -> open lock file, kept until the process ends


class Busy(Exception):
    """A gate still runs in the worktree."""


class Stranded(Exception):
    """The worktree is not on its branch and cannot be put back safely."""


def _git(wt, *argv):
    p = subprocess.run(["git", "-C", wt, *argv], capture_output=True, text=True, errors="replace")
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def git_dir(wt):
    """The worktree's own git directory; None when `wt` is not the root of one."""
    if not wt or not os.path.exists(os.path.join(wt, ".git")):
        return None
    code, out, _ = _git(wt, "rev-parse", "--absolute-git-dir")
    return out if code == 0 else None


def _note(gd):
    return os.path.join(gd, "delivery-at-base.json")


def _lock(gd, exclusive, wait):
    """The open, locked file; None when this session may not write the git directory (it then cannot move the
    worktree either)."""
    try:
        fh = open(os.path.join(gd, "delivery-gates.lock"), "a")
    except OSError:
        return None
    end = time.time() + wait
    while True:
        try:
            fcntl.flock(fh, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            return fh
        except BlockingIOError:
            if time.time() >= end:
                fh.close()
                raise Busy("another gate is still running in this worktree")
            time.sleep(0.5)


def checkout(wt, *argv, tries=20):
    """`git checkout -q argv`, waiting out another git command's index.lock; the error text, or None when done."""
    for left in range(tries, 0, -1):
        code, _, err = _git(wt, "checkout", "-q", *argv)
        if code == 0:
            return None
        if "index.lock" not in err or left == 1:
            return err[:300]
        time.sleep(0.5)


def _put_back(wt, gd):
    """Undo a dead gate's visit to the base. A line saying so, or None when there was none."""
    try:
        with open(_note(gd)) as fh:
            note = json.load(fh)
        back, base = note["back"], note["base"]
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Stranded(f"{_note(gd)} is unreadable ({e}): check that {wt} is on the unit's branch, then delete it")
    at_branch, head = _git(wt, "symbolic-ref", "-q", "--short", "HEAD")[1], _git(wt, "rev-parse", "HEAD")[1]
    if at_branch or head == back:
        os.remove(_note(gd))
        return None
    if head != base:
        raise Stranded(f"a gate that was stopped left {wt} detached, and it is now at {head[:12]}, not the base "
                       f"{base[:12]}: a commit may sit on it. Keep what is needed, then `git checkout {back}`")
    err = checkout(wt, back)
    if err:
        raise Stranded(f"a gate that was stopped left {wt} at the base {base[:12]}, and `git checkout {back}` fails: {err}")
    os.remove(_note(gd))
    return f"{wt} was left at the base by a gate that was stopped; it is back on {back}"


def hold(wt, exclusive, wait=None):
    """Hold the worktree until this process ends, after putting it back if a dead gate left it at the base (a line
    saying so, else None). Raises Busy when another gate keeps it for `wait` seconds, or Stranded."""
    gd = git_dir(wt)
    if not gd or gd in _held:
        return None
    wait = WAIT if wait is None else wait
    said = None
    if os.path.exists(_note(gd)):
        said = settle(wt, wait)
    fh = _lock(gd, exclusive, wait)
    if fh:
        _held[gd] = fh
    return said


def settle(wt, wait=0):
    """Put the worktree back if a dead gate left it at the base; a line saying so, or None. Raises Busy while any
    gate runs in it, or Stranded."""
    gd = git_dir(wt)
    if not gd:
        return None
    fh = _lock(gd, True, wait)
    try:
        return _put_back(wt, gd)
    finally:
        if fh:
            fh.close()


def on_branch(wt, branch):
    """Why the worktree is not on the unit's branch, or None. Nothing to say of a rebase in progress."""
    gd = git_dir(wt)
    if not gd or not branch or branch_facts.rebase_in_progress(wt):
        return None
    now = _git(wt, "symbolic-ref", "-q", "--short", "HEAD")[1]
    if now == branch:
        return None
    where = f"on {now}" if now else f"detached at {_git(wt, 'rev-parse', 'HEAD')[1][:12]}"
    return (f"{wt} is {where}, not on the unit's branch {branch}: a commit made there would miss the branch. Check "
            f"`git -C {wt} status` and log for work to keep, then `git -C {wt} checkout {branch}`")


def visit(wt, base, fn):
    """fn() with the worktree checked out at `base`, then back on the branch (or commit) it was on. Raises Stranded
    when it cannot be moved, cannot be put back, or was committed on meanwhile."""
    gd = git_dir(wt)
    back = _git(wt, "symbolic-ref", "-q", "--short", "HEAD")[1] or _git(wt, "rev-parse", "HEAD")[1]
    base = _git(wt, "rev-parse", f"{base}^{{commit}}")[1] or base
    try:
        with open(_note(gd), "w") as fh:
            json.dump({"back": back, "base": base}, fh)
    except OSError as e:
        raise Stranded(f"cannot note the move of {wt} to the base: {e}")
    try:
        err = checkout(wt, "--detach", base)
        if err:
            raise Stranded(f"cannot check {wt} out at the base {base[:12]}: {err}")
        return fn()
    finally:
        on, head = _git(wt, "symbolic-ref", "-q", "--short", "HEAD")[1], _git(wt, "rev-parse", "HEAD")[1]
        there = back in (on, head)  # it never left
        moved = not there and not on and head != base
        err = None if there else checkout(wt, back)
        if err:
            raise Stranded(f"{wt} is still at the base {base[:12]}, NOT on {back}: `git checkout {back}` fails: {err}. "
                           "Commit nothing there; the next gate or role puts it back")
        os.remove(_note(gd))
        if moved:
            raise Stranded(f"commit {head[:12]} was made while {wt} was at the base, so it is not on {back}: "
                           f"`git cherry-pick {head[:12]}` if it is yours, and commit nothing while a gate runs")
