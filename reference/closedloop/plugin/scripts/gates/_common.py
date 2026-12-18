"""Shared helpers for gate scripts: load the task, fetch the plan, report."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)


def args():
    p = argparse.ArgumentParser()
    p.add_argument("--task-dir", required=True)
    p.add_argument("--unit")
    p.add_argument("--list", action="store_true", help="fail-proof: print the tests that need a proof")
    return p.parse_args()


def state(task_dir):
    with open(os.path.join(task_dir, "state.json")) as fh:
        return json.load(fh)


def params():
    with open(os.path.join(os.path.dirname(SCRIPTS), "config", "params.json")) as fh:
        return json.load(fh)


def plan_text(st, task_dir):
    """(text, sha256) of the task's plan: the ClosedLoop version recorded by set-plan, or the local file."""
    plan = st["plan"]
    if plan.get("slug"):
        import closedloop
        text, version, sha = closedloop.Client().content(plan["slug"])
        if plan.get("version") and version != plan["version"]:
            raise Uncomputable(f"{plan['slug']} is at v{version}, set-plan recorded v{plan['version']}; run set-plan again")
        return text, sha
    if plan.get("path"):
        path = plan["path"] if os.path.isabs(plan["path"]) else os.path.join(task_dir, plan["path"])
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        return text, hashlib.sha256(text.encode()).hexdigest()
    raise Uncomputable("no plan recorded; run transition.py set-plan")


class Uncomputable(Exception):
    pass


def git(repo, *argv, ok=(0,)):
    """stdout of `git -C repo argv`; any exit code outside ok is Uncomputable."""
    out = subprocess.run(["git", "-C", repo, *argv], capture_output=True, text=True)
    if out.returncode not in ok:
        raise Uncomputable(f"git {' '.join(argv[:3])}: {out.stderr.strip()[:300]}")
    return out.stdout


def glob_re(glob):
    """fnmatch-style glob where `*` and `?` stay inside one path segment and `**` crosses directories
    (the same reading as scope-check)."""
    out, i = "", 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif glob.startswith("**", i):
            out, i = out + ".*", i + 2
        elif glob[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif glob[i] == "?":
            out, i = out + "[^/]", i + 1
        else:  # `[` and `]` are literal: Next.js route segments ([orgSlug]) are paths, not character classes
            out, i = out + re.escape(glob[i]), i + 1
    return re.compile(out + r"\Z")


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
    """True when a finding's id or text names cid as a whole token."""
    pat = re.compile(r"(?<![\w-])" + re.escape(cid) + r"(?![\w-])")
    return bool(pat.search(finding["id"]) or pat.search(finding["text"]))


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
