"""Shared helpers for gate scripts: load the task, fetch the plan, report."""
import argparse
import json
import os
import re
import signal
import subprocess
import sys

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)
import support  # noqa: E402
import tree_hold  # noqa: E402
from support import same_sha  # noqa: E402


MOVES_TREE = ("quality", "fail-proof")  # gates that check out the base or edit files while they judge


def args():
    p = argparse.ArgumentParser()
    p.add_argument("--task-dir", required=True)
    p.add_argument("--unit")
    p.add_argument("--list", action="store_true", help="fail-proof: print the tests that need a proof")
    p.add_argument("--try", dest="try_", action="append", metavar="TEST_NAME",
                   help="fail-proof: run the named proof from proofs.json and print what it observed")
    a = p.parse_args()
    if a.unit:
        hold_tree(a)
    return a


def hold_tree(a):
    """Hold the unit's worktree for this gate's life (tree_hold.py). Stderr, so a gate's own output stays its answer."""
    try:
        units = state(a.task_dir).get("units") or []
    except (OSError, ValueError, AttributeError):
        return  # the gate itself reports an unreadable record
    wt = next((u.get("worktree") for u in units if u.get("id") == a.unit), None)
    try:
        said = tree_hold.hold(wt, os.path.basename(sys.argv[0]) in MOVES_TREE)
    except tree_hold.Busy as e:
        raise Uncomputable(f"{e} ({wt}): run the gates one after another")
    except tree_hold.Stranded as e:
        raise Uncomputable(str(e))
    if said:
        print(said, file=sys.stderr)


def state(task_dir):
    with open(os.path.join(task_dir, "state.json")) as fh:
        return json.load(fh)


def params():
    return support.plugin_params()


def plan_text(st, task_dir):
    """(text, sha256) of the task's plan (plan.task_plan); Uncomputable when it cannot be read."""
    import plan
    try:
        return plan.task_plan(st, task_dir)
    except plan.Unreadable as e:
        raise Uncomputable(str(e))


class Uncomputable(Exception):
    pass


def run_git(repo, *argv, ok=(0,), stdin=None, text=True):
    """The finished `git -C repo argv`; an exit code outside ok is Uncomputable (ok=None: any). text=False keeps
    stdout and stderr as bytes (a patch is hashed byte for byte); text is UTF-8, undecodable bytes replaced."""
    kw = {"text": True, "encoding": "utf-8", "errors": "replace"} if text else {}
    out = subprocess.run(["git", "-C", repo, *argv], capture_output=True, input=stdin, **kw)
    if ok is not None and out.returncode not in ok:
        err = out.stderr if text else out.stderr.decode("utf-8", "replace")
        raise Uncomputable(f"git {' '.join(argv)[:200]}: {err.strip()[:300]}")
    return out


def git(repo, *argv, ok=(0,)):
    """stdout of `git -C repo argv`; any exit code outside ok is Uncomputable."""
    return run_git(repo, *argv, ok=ok).stdout


def unit_of(st, uid):
    """The unit `uid` of a task record; Uncomputable when there is none."""
    u = next((x for x in st.get("units") or [] if x.get("id") == uid), None)
    if u is None:
        raise Uncomputable(f"no unit {uid!r} in state.json")
    return u


def unit_ctx():
    """(args, unit, worktree, base) for a gate judging one unit's change: --unit given, the unit on disk with a base."""
    a = args()
    if not a.unit:
        raise Uncomputable("--unit is required")
    u = unit_of(state(a.task_dir), a.unit)
    if not u.get("worktree") or not os.path.isdir(u["worktree"]):
        raise Uncomputable(f"unit {a.unit} has no worktree on disk")
    if not u.get("base"):
        raise Uncomputable(f"unit {a.unit} has no base commit")
    return a, u, u["worktree"], u["base"]


def dirty(wt):
    """A problem line when the worktree holds uncommitted changes: evidence binds to commits."""
    lines = git(wt, "status", "--porcelain").splitlines()
    if not lines:
        return []
    return [f"worktree has {len(lines)} uncommitted change(s) ({'; '.join(x.strip() for x in lines[:3])}); "
            "evidence binds to commits: commit or discard them"]


def load_doc(path, kind, missing_ok=False, strict=False, label=None):
    """The JSON document at `path`, validated as schema `kind`; None when it is absent and missing_ok. strict also
    refuses a key the schema does not declare. Uncomputable when it is absent, not JSON, or invalid."""
    from schemas import validate
    label = label or os.path.basename(path)
    if not os.path.isfile(path):
        if missing_ok:
            return None
        raise Uncomputable(f"no {label}")
    try:
        with open(path) as fh:
            doc = json.load(fh)
    except ValueError as e:
        raise Uncomputable(f"{label} is not JSON: {e}")
    errors, drift = validate(kind, doc)
    if strict:
        errors += [f"{d}: not in the schema" for d in drift]
    if errors:
        raise Uncomputable(f"{os.path.basename(path)} invalid: " + "; ".join(errors[:3]))
    return doc


def unit_doc(task_dir, uid, kind, name=None, missing_ok=False, strict=False):
    """units/<uid>/<name, default kind.json>, through load_doc."""
    name = name or f"{kind}.json"
    return load_doc(os.path.join(task_dir, "units", uid, name), kind, missing_ok, strict, label=f"units/{uid}/{name}")


from patches import glob_re  # noqa: E402,F401  one reading of globs for every gate


LINE_REF = re.compile(r":\d+|#L\d+")
EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,8}$")


def bare_path(evidence):
    """True when evidence is one path-like token with no line reference: it names a file, not what in it."""
    tokens = evidence.split()
    if len(tokens) != 1 or LINE_REF.search(tokens[0]):
        return False
    tok = tokens[0].strip("`'\"")
    return "/" in tok or bool(EXTENSION.search(tok))


def names(finding, cid):
    """True when a finding's id, text or (a plan critic's) `where` names cid as a whole token."""
    pat = re.compile(r"(?<![\w-])" + re.escape(cid) + r"(?![\w-])")
    return any(pat.search(finding.get(k) or "") for k in ("id", "text", "where"))


def sided(st, uid, review_commit):
    """Ids of the blocking findings the human sided with triage's push-back on, in the review at review_commit: the
    waivers `rebuttal:<id>` for the unit that transition.py waive bound to that review. Finding ids restart every
    round, so a waiver of another round's F-1 does not settle this one."""
    out = set()
    for w in st.get("waivers") or []:
        gate = str(w.get("gate", ""))
        if w.get("unit") == uid and gate.startswith("rebuttal:") and same_sha(w.get("review_commit"), review_commit):
            out.add(gate.split(":", 1)[1])
    return out


def finish(problems, ok_detail):
    """Print problems and exit 1, or print ok_detail and exit 0."""
    for p in problems:
        print(p)
    if problems:
        print(f"{len(problems)} problem(s)")
        sys.exit(1)
    print(ok_detail)
    sys.exit(0)


def run(fn):
    """Run a gate body; an Uncomputable or crash exits 3 (uncomputable), never 0 or 1."""
    # A stopped gate must unwind: `finally` puts the worktree back on its branch.
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda n, _: sys.exit(128 + n))
    try:
        fn()
    except SystemExit:
        raise
    except Uncomputable as e:
        print(f"uncomputable: {e}")
        sys.exit(3)
    except Exception as e:  # noqa: BLE001 - any crash is uncomputable, by contract
        print(f"uncomputable: {type(e).__name__}: {e}")
        sys.exit(3)
