"""One context pack per unit: the files, decisions and conventions every role on the unit starts from.

Usage:
  context-pack.py --task-dir DIR --unit U [--force]    write units/<U>/context-pack.{md,json}; print the .md path

Built once per unit, before its first role session, from the unit's brief.json and its worktree at the unit's base;
rebuilt only when the brief or the base changed (or --force). unit-run.py builds it before a role runs while params
context_pack.enabled is true, and names it in the role's message.

What it holds (all read at the unit's base, so every role sees the same starting point):
  files        every file the scope globs match, with its line count and its top-level exports; globs that match
               nothing yet (files the unit will create)
  tests        the test files in scope
  conventions  every AGENTS.md and CLAUDE.md on the path from the repository root to a scoped file
  decisions    the brief's constraints: plan decisions (D-n), approved records (DOC-n), plan critic findings
  dependencies the units this one depends on: their state and the files their change touched

Builders (implementer) work from it. Checkers (reviewer, test engineer, triage) start from it and explore further
wherever their job is to verify, because a gap in the pack would otherwise become every role's blind spot.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import testcode  # noqa: E402
import triggers  # noqa: E402
from support import read_json_or_none as read_json  # noqa: E402

MAX_EXPORTS = 12
MAX_FILES = 200


def git(wt, *argv, ok=(0,), raw=False):
    out = subprocess.run(["git", "-C", wt, *argv], capture_output=True)
    if out.returncode not in ok:
        sys.exit(f"git {' '.join(argv[:3])}: {out.stderr.decode(errors='replace').strip()[:300]}")
    return out.stdout if raw else out.stdout.decode()


def sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def build(task_dir, uid):
    st = read_json(os.path.join(task_dir, "state.json")) or {}
    unit = next((u for u in st.get("units") or [] if u["id"] == uid), None)
    if unit is None:
        sys.exit(f"no unit {uid}")
    udir = os.path.join(task_dir, "units", uid)
    brief_path = os.path.join(udir, "brief.json")
    brief = read_json(brief_path)
    if brief is None:
        sys.exit(f"units/{uid}/brief.json is missing: write the brief first (unit-run.py brief)")
    wt, base = unit.get("worktree"), unit.get("base") or brief.get("base_commit")
    if not wt or not os.path.isdir(wt) or not base:
        sys.exit(f"unit {uid} has no worktree or base: run unit-run.py worktree first")
    tracked = git(wt, "ls-tree", "-r", "--name-only", base).splitlines()
    globs = brief.get("files_in_scope") or []
    matched, empty = [], []
    for g in globs:
        hits = [p for p in tracked if triggers.glob_match(p, [g])]
        (matched.extend(hits) if hits else empty.append(g))
    matched = sorted(dict.fromkeys(matched))[:MAX_FILES]
    files = []
    for p in matched:
        blob = git(wt, "show", f"{base}:{p}", ok=(0, 128), raw=True)
        if b"\0" in blob:  # an image or font in scope: listed, with no lines or exports to read
            files.append({"path": p, "lines": None, "exports": [], "test": False, "binary": True})
            continue
        text = blob.decode("utf-8", "replace")
        test = testcode.is_test_code(p)
        exports = [] if test else [l.strip()[:140] for l in text.splitlines() if triggers.EXPORT.match(l)][:MAX_EXPORTS]
        files.append({"path": p, "lines": text.count("\n"), "exports": exports, "test": test})
    conventions = set()
    for p in matched + [g.split("*")[0].rstrip("/") + "/x" for g in empty]:
        parts = p.split("/")[:-1]
        for i in range(len(parts) + 1):
            for name in ("AGENTS.md", "CLAUDE.md"):
                cand = "/".join(parts[:i] + [name])
                if cand in tracked:
                    conventions.add(cand)
    deps = []
    for d in unit.get("depends_on") or []:
        du = next((u for u in st.get("units") or [] if u["id"] == d), {})
        touched = []
        if du.get("merge_commit"):
            touched = git(wt, "diff", "--name-only", f"{du['merge_commit']}^", du["merge_commit"], ok=(0, 128)).split()
        deps.append({"id": d, "status": du.get("status"), "pr": du.get("pr"), "merge_commit": du.get("merge_commit"),
                     "touched": touched[:60]})
    pack = {"task_id": st.get("task_id"), "unit_id": uid, "base": base, "brief_sha256": sha(brief_path),
            "goal": brief.get("goal"), "acceptance_criteria": brief.get("acceptance_criteria") or [],
            "files": files, "new_paths": empty, "tests": [f["path"] for f in files if f["test"]],
            "conventions": sorted(conventions), "decisions": brief.get("constraints") or [],
            "read_first": brief.get("read_first") or [], "dependencies": deps}
    return pack


def render(pack):
    out = [f"# Context pack: {pack['task_id']} {pack['unit_id']}", "",
           f"Built at base `{pack['base'][:12]}` from brief.json. Builders work from it; checkers start from it and "
           "explore further wherever they verify.", "", f"**Goal.** {pack['goal']}", "", "## Acceptance criteria", ""]
    out += [f"- {c}" for c in pack["acceptance_criteria"]] + ["", "## Read first", ""]
    out += [f"- {r}" for r in pack["read_first"]] + ["", "## Files in scope", ""]
    for f in pack["files"]:
        size = "binary" if f.get("binary") else f"{f['lines']} lines"
        out.append(f"- `{f['path']}` ({size}){' test' if f['test'] else ''}")
        out += [f"  - `{e}`" for e in f["exports"]]
    if pack["new_paths"]:
        out += ["", "Scope globs with no file yet (the unit creates them):", ""]
        out += [f"- `{g}`" for g in pack["new_paths"]]
    out += ["", "## Conventions", ""] + ([f"- `{c}`" for c in pack["conventions"]] or ["- none on these paths"])
    out += ["", "## Decisions and constraints", ""] + ([f"- {d}" for d in pack["decisions"]] or ["- none"])
    out += ["", "## Dependencies", ""]
    out += [f"- {d['id']} ({d['status']}{', ' + d['pr'] if d['pr'] else ''}): touched "
            + (", ".join(f"`{t}`" for t in d["touched"][:20]) or "nothing merged yet") for d in pack["dependencies"]] \
        or ["- none"]
    return "\n".join(out) + "\n"


def ensure(task_dir, uid, force=False):
    """The pack's .md path, built when missing or stale (brief or base changed)."""
    udir = os.path.join(task_dir, "units", uid)
    md, js = os.path.join(udir, "context-pack.md"), os.path.join(udir, "context-pack.json")
    old = read_json(js)
    st = read_json(os.path.join(task_dir, "state.json")) or {}
    unit = next((u for u in st.get("units") or [] if u["id"] == uid), {})
    brief_path = os.path.join(udir, "brief.json")
    if not force and old and os.path.exists(md) and os.path.exists(brief_path) and \
            old.get("brief_sha256") == sha(brief_path) and old.get("base") == unit.get("base"):
        return md, False
    pack = build(task_dir, uid)
    with open(js, "w") as fh:
        json.dump(pack, fh, indent=2)
    with open(md, "w") as fh:
        fh.write(render(pack))
    return md, True


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--task-dir", required=True)
    p.add_argument("--unit", required=True)
    p.add_argument("--force", action="store_true")
    a = p.parse_args(argv)
    md, built = ensure(a.task_dir, a.unit, a.force)
    print(f"{'built' if built else 'current'}: {md}")
    return 0

