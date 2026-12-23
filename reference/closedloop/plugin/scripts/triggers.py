#!/usr/bin/env python3
"""Stage triggers: every conditional stage declares one, and it runs only when its trigger fires.

Usage:
  triggers.py check --task-dir DIR --unit U --trigger hygiene|security|rereview [--json]
  triggers.py track-floor --task-dir DIR [--unit U] [--json]

Exit for `check`: 0 the trigger fired (the stage runs), 10 absent (the stage is skipped, and says why), 3 the
trigger cannot be computed (never a silent skip: the stage runs).

Triggers (Revision 5.1, Model and cost policy):
  hygiene    the unit's change adds or alters tests or comments: a test file added or modified, or a comment
             line added or changed in any file. Deleted files do not count. Holds the hygiene step and fail-proof.
  security   a changed path matches params security_sensitive_paths, the change adds a dependency, or it adds
             an external interface (params triggers.external_interface_paths). Scanner findings are
             not an input.
  rereview   the patch changed since its review (the diff of base...HEAD differs from base...reviewed commit).

`track-floor` computes the minimum track from objective signals (params track_floor): at a unit, from its diff;
for the task after planning, from every unit's files_in_scope in the plan; at intake, from the repository paths
the source documents name. Rules a script cannot judge (a new external integration) are reported as unchecked.

Holdout (params holdout): when enabled, a stage in holdout.stages is skipped on a stable random share of
low-risk units (track fix or change, and the security trigger absent) to measure what later stages catch without
it. Safety stages (holdout.never) are never held out. Off by default; the skip is recorded as a holdout.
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
import patches  # noqa: E402
from patches import glob_re  # noqa: E402  one reading of globs, the gates' own
from support import params, read_json_or_none as read_json  # noqa: E402
import testcode  # noqa: E402  one reading of test code
PLUGIN = os.path.dirname(HERE)
EXIT_FIRED, EXIT_ABSENT, EXIT_UNCOMPUTABLE = 0, 10, 3
RANK = {"fix": 0, "change": 1, "capability": 2}
COMMENT = re.compile(r"^\s*(//|/\*|\*(?!\*)|\*/|#(?!!)|<!--|\{/\*)")
CODE_EXT = re.compile(r"\.(ts|tsx|js|jsx|mjs|cjs|py|sh|go|rs|java|kt|rb|sql|prisma|css|scss|yml|yaml)$")
EXPORT = re.compile(r"^\s*export\s+(?!\*\s+from)")
DEP_SECTIONS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")


class Uncomputable(Exception):
    pass


def git(wt, *argv):
    out = subprocess.run(["git", "-C", wt, *argv], capture_output=True, text=True)
    if out.returncode != 0:
        raise Uncomputable(f"git {' '.join(argv[:3])}: {out.stderr.strip()[:300]}")
    return out.stdout


def glob_match(path, globs):
    """The first of `globs` that matches path, read as scope-check reads it (patches.glob_re), or None."""
    for g in globs or []:
        if glob_re(g).match(path):
            return g
    return None


def task_and_unit(task_dir, uid):
    st = read_json(os.path.join(task_dir, "state.json"))
    if st is None:
        raise Uncomputable(f"{task_dir}: no state.json")
    unit = next((u for u in st.get("units") or [] if u["id"] == uid), None) if uid else None
    if uid and unit is None:
        raise Uncomputable(f"no unit {uid}")
    return st, unit


def changes(wt, base, head="HEAD"):
    """[(status, path)] and the unified diff of base...head (renames as modifications of the new path)."""
    names = git(wt, "diff", "--name-status", "--no-renames", f"{base}...{head}")
    files = []
    for line in names.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            files.append((parts[0][0], parts[-1]))
    diff = git(wt, "diff", "--no-color", "--no-ext-diff", "-U0", f"{base}...{head}")
    return files, diff


def per_file_lines(diff):
    """{path: [(sign, text)]} of added and removed lines in a unified diff."""
    out, cur = {}, None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            cur = line[6:] if line.startswith("+++ b/") else None
            if cur:
                out.setdefault(cur, [])
        elif line.startswith("--- "):
            continue
        elif cur and line[:1] in "+-" and not line.startswith(("+++", "---")):
            out[cur].append((line[0], line[1:]))
    return out


def unit_diff(unit):
    wt, base = unit.get("worktree"), unit.get("base")
    if not wt or not base or not os.path.isdir(wt):
        raise Uncomputable("the unit has no worktree or base yet")
    return changes(wt, base)


def hygiene(st, unit):
    files, diff = unit_diff(unit)
    reasons = [f"test file {'added' if s == 'A' else 'changed'}: {p}" for s, p in files
               if s in "AM" and testcode.is_test_code(p)]
    lines = per_file_lines(diff)
    for s, p in files:
        if s == "D" or testcode.is_test_code(p) or not CODE_EXT.search(p):
            continue
        n = sum(1 for _, text in lines.get(p, []) if COMMENT.match(text))
        if n:
            reasons.append(f"{n} comment line(s) added or changed: {p}")
    return bool(reasons), reasons or [f"no test file and no comment line added or changed in {len(files)} file(s)"]


def new_dependencies(wt, base, files):
    """`name in path` for every dependency a package.json in the change adds."""
    out = []
    for s, p in files:
        if not p.endswith("package.json") or s == "D":
            continue
        try:
            now = json.loads(git(wt, "show", f"HEAD:{p}"))
        except (Uncomputable, ValueError):
            continue
        try:
            before = json.loads(git(wt, "show", f"{base}:{p}")) if s != "A" else {}
        except (Uncomputable, ValueError):
            before = {}
        for sec in DEP_SECTIONS:
            for name in sorted(set(now.get(sec) or {}) - set(before.get(sec) or {})):
                out.append(f"{name} in {p}")
    return out


def security(st, unit):
    p = params()
    files, _ = unit_diff(unit)
    reasons = []
    for s, path in files:
        g = glob_match(path, p.get("security_sensitive_paths"))
        if g:
            reasons.append(f"security-sensitive path {path} ({g})")
    reasons += [f"new dependency {d}" for d in new_dependencies(unit["worktree"], unit["base"], files)]
    ext = (p.get("triggers") or {}).get("external_interface_paths") or []
    reasons += [f"new external interface {path}" for s, path in files if s == "A" and glob_match(path, ext)]
    return bool(reasons), reasons or [f"no security-sensitive path, dependency or external interface in "
                                      f"{len(files)} file(s)"]


def rereview(st, unit, task_dir):
    """Fired when the patch changed since review. A base that only moved under it is the checks' to judge."""
    review = read_json(os.path.join(task_dir, "units", unit["id"], "review.json"))
    if not review or not review.get("commit"):
        return True, ["no review recorded"]
    wt = unit.get("worktree")
    if not wt:
        raise Uncomputable("the unit has no worktree")
    reasons = []
    reviewed_base = review.get("carried_base") or review.get("base") or unit["base"]
    reviewed_commit = review.get("carried_from") or review["commit"]
    now_patch = git(wt, "diff", "--no-color", "--no-ext-diff", f"{unit['base']}...HEAD")
    then_patch = git(wt, "diff", "--no-color", "--no-ext-diff", f"{reviewed_base}...{reviewed_commit}")
    if strip_index(now_patch) != strip_index(then_patch):
        reasons.append(f"the patch changed since the review of {reviewed_commit[:12]}")
    return bool(reasons), reasons or ["the patch is as reviewed"]


def strip_index(patch):
    """A patch without its `index <blob>..<blob>` lines: a rebase changes the blob ids of an identical change."""
    return "\n".join(l for l in patch.splitlines() if not l.startswith("index "))


def holdout(st, unit, name):
    """(held_out, reason): a stable sample of low-risk units skips `name` when params holdout is enabled."""
    h = params().get("holdout") or {}
    if not h.get("enabled") or name not in (h.get("stages") or []) or name in (h.get("never") or []):
        return False, None
    if st.get("track") not in ("fix", "change"):
        return False, None
    try:
        if security(st, unit)[0]:
            return False, None
    except Uncomputable:
        return False, None
    num, den = (int(x) for x in str(h.get("share", "1/10")).split("/"))
    digest = int(hashlib.sha256(f"{st['task_id']}:{unit['id']}:{name}".encode()).hexdigest(), 16)
    if digest % den < num:
        return True, f"held out ({h.get('share')} of low-risk units skip {name}; params holdout)"
    return False, None


def fired(trigger, task_dir, uid):
    """(fired, reasons) of one trigger; Uncomputable when it cannot be computed."""
    st, unit = task_and_unit(task_dir, uid)
    if unit is None:
        raise Uncomputable(f"trigger {trigger} is per unit")
    if trigger in ("hygiene", "security"):
        held, why = holdout(st, unit, trigger)
        if held:
            return False, [why]
        return (hygiene if trigger == "hygiene" else security)(st, unit)
    if trigger == "rereview":
        return rereview(st, unit, task_dir)
    raise Uncomputable(f"unknown trigger {trigger}")


# track floor

def rule_track(rules, rule):
    """The track a floor rule raises to: the list it is in (params track_floor), or None when it is in neither."""
    return "capability" if rule in rules.get("capability_if", []) else "change" if rule in rules.get("change_if", []) \
        else None


def floor_from_paths(paths, rules, protected):
    """[(track, reason)] from paths alone (scope globs or changed files). Each rule raises to the track whose list
    names it (Revision 5.1 Tracks: Fix has no interface or schema change; Capability is a new service,
    infrastructure, data store or external integration). A migration rules out Fix, so it is Change; a lint ledger
    entry is neither (ISS-11, 13, 8, 6: every Change task came out Capability on one)."""
    out = []
    infra = rules.get("infrastructure_paths") or []
    for p in paths:
        t = rule_track(rules, "a migration")
        if t and re.search(r"(^|/)migrations?/", p):
            out.append((t, f"a migration: {p}"))
        t = rule_track(rules, "a new package or app")
        if t and re.fullmatch(r"(apps|packages)/[^/]+/package\.json", p):
            out.append((t, f"a new package or app: {p}"))
        t, g = rule_track(rules, "infrastructure configuration"), glob_match(p, infra)
        if t and g:
            out.append((t, f"infrastructure configuration: {p} ({g})"))
        t, g = rule_track(rules, "any protected path"), glob_match(p, protected)
        if t and g:
            out.append((t, f"a protected path: {p} ({g})"))
    return out


def track_floor(task_dir, uid=None):
    """{'floor': track, 'reasons': [...], 'unchecked': [...], 'from': what was read}."""
    p = params()
    rules = p.get("track_floor") or {"capability_if": [], "change_if": []}
    rules = dict(rules, capability_if=rules.get("capability_if") or [], change_if=rules.get("change_if") or [])
    protected = p.get("protected_paths") or []
    st, unit = task_and_unit(task_dir, uid)
    found = []
    if unit:
        files, diff = unit_diff(unit)
        source = f"the diff of {uid}"
        added = {path for s, path in files if s == "A"}
        found += [f for f in floor_from_paths([path for _, path in files], rules, protected)
                  if not f[1].startswith("a new package") or f[1].split(": ", 1)[1] in added]
        t = rule_track(rules, "a new dependency")
        if t:
            found += [(t, f"a new dependency: {d}") for d in new_dependencies(unit["worktree"], unit["base"], files)]
        lines = per_file_lines(diff)
        t_export = rule_track(rules, "an exported interface changes")
        if t_export:
            for s, path in files:
                if testcode.is_test_code(path) or not path.startswith("packages/") or not CODE_EXT.search(path):
                    continue
                if any(EXPORT.match(text) for _, text in lines.get(path, [])):
                    found.append((t_export, f"an exported interface changes: {path}"))
        size = next((r for r in rules.get("capability_if", []) + rules.get("change_if", [])
                     if re.fullmatch(r"more than \d+ changed lines", r)), None)
        if size:
            limit = int(re.search(r"\d+", size).group())
            try:  # counted as size-budget and the release body count it
                n = patches.churn(unit["worktree"], unit["base"], p.get("generated_paths") or ())[0]
            except RuntimeError as e:
                raise Uncomputable(str(e))
            if n > limit:
                found.append((rule_track(rules, size), f"more than {limit} changed lines: {n}"))
    elif st.get("stage") in ("plan", "units", "close", "closed") and (st.get("plan") or {}).get("path"):
        import plan as P
        path = st["plan"]["path"]
        path = path if os.path.isabs(path) else os.path.join(task_dir, path)
        with open(path) as fh:
            text = fh.read()
        scope = sorted({g for u in P.units(text) for g in u.get("scope") or []})
        source = f"the plan's files_in_scope ({len(scope)} glob(s))"
        root = os.path.expanduser(st.get("repo_root") or "")
        # A package.json the plan names is new only when the repository does not have it yet.
        found += [f for f in floor_from_paths(scope, rules, protected)
                  if not f[1].startswith("a new package") or not os.path.exists(os.path.join(root, f[1].split(": ", 1)[1]))]
    else:
        named = set()
        for f in sorted(os.listdir(os.path.join(task_dir, "requirements", "sources"))) \
                if os.path.isdir(os.path.join(task_dir, "requirements", "sources")) else []:
            with open(os.path.join(task_dir, "requirements", "sources", f), errors="replace") as fh:
                named |= set(re.findall(r"`?((?:apps|packages|\.github|scripts)/[\w./\[\]-]+)`?", fh.read()))
        source = f"the paths the source documents name ({len(named)})"
        found += floor_from_paths(sorted(named), rules, protected)
    unchecked = [r for r in rules["capability_if"] + rules["change_if"] if r == "a new external integration"]
    found = list(dict.fromkeys(found))
    floor = max((t for t, _ in found), key=lambda t: RANK[t], default="fix")
    return {"floor": floor, "reasons": [r for _, r in found], "unchecked": unchecked, "from": source,
            "track": st.get("track")}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--task-dir", required=True)
    c.add_argument("--unit", required=True)
    c.add_argument("--trigger", required=True, choices=("hygiene", "security", "rereview"))
    c.add_argument("--json", action="store_true")
    t = sub.add_parser("track-floor")
    t.add_argument("--task-dir", required=True)
    t.add_argument("--unit")
    t.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    try:
        if a.cmd == "track-floor":
            res = track_floor(a.task_dir, a.unit)
            if a.json:
                print(json.dumps(res, indent=2))
            else:
                print(f"floor {res['floor']} (track {res['track']}) from {res['from']}")
                for r in res["reasons"]:
                    print(f"  {r}")
                for r in res["unchecked"]:
                    print(f"  unchecked: {r} (judged by the architect and planner)")
            return 0
        on, reasons = fired(a.trigger, a.task_dir, a.unit)
    except Uncomputable as e:
        print(f"uncomputable: {e}")
        return EXIT_UNCOMPUTABLE
    if a.json:
        print(json.dumps({"trigger": a.trigger, "fired": on, "reasons": reasons}))
    else:
        print(f"{a.trigger}: {'FIRED' if on else 'ABSENT'}")
        for r in reasons:
            print(f"  {r}")
    return EXIT_FIRED if on else EXIT_ABSENT


if __name__ == "__main__":
    sys.exit(main())
