#!/usr/bin/env python3
"""The only writer of a task's state.json.

An agent asks for an advance; this script runs the exit gates of the current
stage or step and moves the task or unit only when every enforced gate passes.
A gate that is missing, crashes or exits other than 0/1 is uncomputable, which
fails the transition. Results are bound to the unit's HEAD commit.

Unit lifecycle:
  planned -> build -> hygiene -> review -> triage -> merge -> merged -> reconciled
  triage -> rework -> review           a fix item of medium or higher severity, or changes_requested with
                                       any fix; counts against REWORK_LIMIT
  triage -> polish -> merge            the review approves and every fix item is low: the implementer
                                       applies them in one commit, which build, hygiene and a delta review
                                       (of the interdiff only) must pass; does not count against REWORK_LIMIT
  polish -> triage                     the delta review of the polish commit has findings
  triage -> polish -> merge            again, when that delta review approves and its fix items are all low; at
                                       most POLISH_LIMIT polishes per review cycle, then rework
  merge -> polish                      HEAD moved past the reviewed commit (fixes for PR review threads):
                                       they are gated as a polish, then the unit returns to merge
  merge -> polish (rebased)            `rebased`, not `advance`: the branch was rebased onto its moved base; the
                                       new base is recorded, and the rebased commits get a full review
  triage -> merge                      the review approves and triage marks nothing fix
  merge -> merged                      refused while review.json requests changes, unless the human waives
                                       review-verdict (after adding a follow-up unit for its findings)
Where a triaged review may go is decided from review.json and triage.json (triage_routes, polish_routes).

Usage:
  transition.py init     <task_dir> --task-id ID --track T --repo-root R [--source SLUG ...]
  transition.py add-unit <task_dir> --id U --title T [--depends-on U1 ...]
  transition.py set-unit <task_dir> --unit U --field branch|worktree|pr|base|merge_commit|churn --value V
  transition.py set-plan <task_dir> (--path FILE | --slug PLN-n)
  transition.py sync-status <task_dir>                 move the source issues' ClosedLoop status forward to the task's
                                                     (IN_PROGRESS, IN_REVIEW with every open unit's PR up, DONE at close);
                                                     every successful advance does this itself
  transition.py plan-revised <task_dir> --version N --sha256 H [--path FILE]
                                         (stage units, after a re-plan: runs the plan gates on the new
                                         version, records it, marks every planned unit rebrief_needed)
  transition.py approve-record <task_dir> --slug DOC-n   (records only what ClosedLoop says: APPROVED, and its version)
  transition.py advance  <task_dir> --to STAGE          (plan -> units is refused until the plan text's outline
                                                     has been asked in a digest: question-digest.py)
  transition.py advance  <task_dir> --unit U --to STATUS
  transition.py rebased  <task_dir> --unit U             (after unit-run.py rebase: merge -> polish, new base)
  transition.py recheck  <task_dir> --unit U             (at merge: rerun the gates recorded before the last commit)
  transition.py waive    <task_dir> --gate G [--unit U] --reason R   (human only: needs a terminal)
  transition.py show     <task_dir>
"""
import argparse
import datetime
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from schemas import TRACKS, UNIT_STATUSES, validate  # noqa: E402

PLUGIN = os.path.dirname(HERE)
GATES_DIR = os.environ.get("DELIVERY_GATES_DIR", os.path.join(HERE, "gates"))
GATES_CONFIG = os.environ.get("DELIVERY_GATES_CONFIG", os.path.join(PLUGIN, "config", "gates.json"))
GATE_TIMEOUT = 600
REWORK_LIMIT = 2
REWORK_GRANT = "rework-limit"  # the waiver kind `allow-rework` records: one more round, on the human's yes
POLISH_LIMIT = 2

STAGE_NEXT = {
    "intake": {"fix": ["units", "plan"], "change": ["requirements"], "capability": ["requirements"],
               "operate": ["investigate"]},
    "requirements": ["plan", "close"],  # close: a task that only writes a PRD's issues, once they are published
    "plan": ["units"],
    "investigate": ["plan", "units", "close"],
    "units": ["close"],
    "close": ["closed"],
    "closed": [],
}
UNIT_NEXT = {
    "planned": ["build"],
    "build": ["hygiene"],
    "hygiene": ["review"],
    "review": ["triage"],
    "triage": ["rework", "polish", "merge"],
    "rework": ["review"],
    "polish": ["merge", "triage"],
    "merge": ["merged", "polish"],
    "merged": ["reconciled"],
}
TERMINAL = ("reconciled", "abandoned", "superseded")
NO_GATE = ("parked", "abandoned", "superseded")
# title: the PR title's description; the orchestrator shortens a plan heading that does not fit repo.pr.title_max
# (ISS-1 U1: the release engineer shortened it twice into its opposite, "Stop unversioned ... storage").
SETTABLE = ("branch", "worktree", "pr", "base", "merge_commit", "churn", "stacked_on", "title")
# Not a gate script: the waiver name for leaving merge under a review that requests changes.
REVIEW_VERDICT = "review-verdict"


class Refused(Exception):
    pass


def read_json_if(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def state_path(task_dir):
    return os.path.join(task_dir, "state.json")


class Locked:
    """Exclusive lock on the task dir for the read-modify-write of state.json."""

    def __init__(self, task_dir):
        self.path = os.path.join(task_dir, "state.lock")

    def __enter__(self):
        self.fh = open(self.path, "w")
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


def load(task_dir):
    with open(state_path(task_dir)) as fh:
        state = json.load(fh)
    errors, _ = validate("state", state)
    if errors:
        raise Refused("state.json is invalid; it was not written by this script:\n  " + "\n  ".join(errors))
    return state


def save(task_dir, state):
    errors, drift = validate("state", state)
    if errors or drift:
        raise Refused("refusing to write an invalid state:\n  " + "\n  ".join(errors + drift))
    fd, tmp = tempfile.mkstemp(dir=task_dir, prefix=".state.", suffix=".json")
    with os.fdopen(fd, "w") as fh:
        json.dump(state, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, state_path(task_dir))


def unit_of(state, uid):
    for u in state["units"]:
        if u["id"] == uid:
            return u
    raise Refused(f"no unit {uid!r}")


def head_of(unit):
    if not unit or not unit.get("worktree"):
        return None
    out = subprocess.run(["git", "-C", unit["worktree"], "rev-parse", "HEAD"], capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else None


def builtin(name, task_dir, state, unit):
    if name == "record-valid":
        errors, _ = validate("state", state)
        return ("pass", "state valid") if not errors else ("fail", errors[0])
    if name == "units-done":
        if not state["units"]:
            return "fail", "no units"
        open_units = [u["id"] for u in state["units"] if u["status"] not in TERMINAL]
        return ("pass", "all units terminal") if not open_units else ("fail", f"open: {open_units}")
    return None


def run_gate(name, task_dir, state, unit):
    """Return (result, detail) for one gate."""
    for w in state["waivers"]:
        if w["gate"] == name and w["unit"] == (unit["id"] if unit else None):
            return "waived", f"waived by {w['by']}: {w['reason']}"
    b = builtin(name, task_dir, state, unit)
    if b:
        return b
    exe = next((p for p in (os.path.join(GATES_DIR, name + ext) for ext in ("", ".py", ".sh"))
                if os.path.isfile(p) and os.access(p, os.X_OK)), None)
    if not exe:
        return "uncomputable", f"no gate script {name} in {GATES_DIR}"
    with open(GATES_CONFIG) as fh:
        timeout = json.load(fh).get("timeouts", {}).get(name, GATE_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        return "uncomputable", f"gates.json timeouts.{name} is not a positive number of seconds"
    cmd = [exe, "--task-dir", task_dir] + (["--unit", unit["id"]] if unit else [])
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "uncomputable", f"timed out after {timeout}s"
    except OSError as e:
        return "uncomputable", str(e)
    lines = out.stdout.strip().splitlines() or out.stderr.strip().splitlines() or [""]
    tail = lines[-1][:500]
    if out.returncode == 1 and len(lines) > 1 and re.fullmatch(r"\d+ problem\(s\)", lines[-1]):
        # A failing gate's last line is only its count: the record and the REFUSED line carry the problems.
        tail = f"{lines[-1]}: " + " | ".join(lines[:-1])[:1500]
    return {0: "pass", 1: "fail"}.get(out.returncode, "uncomputable"), tail


# Gates whose answer depends only on the unit's commit (the tree), not on files the roles write beside it.
COMMIT_ONLY = {"quality"}


def run_gates(names, task_dir, state, unit):
    """Run each enforced gate; return ({name: gate_record}, failures, not_enforced)."""
    with open(GATES_CONFIG) as fh:
        enabled = json.load(fh)["enabled"]
    commit = head_of(unit)
    records, failures, skipped = {}, [], []
    for name in names:
        if name not in enabled:
            skipped.append(name)
            continue
        last = ((unit or {}).get("gates") or {}).get(name) or {}
        if name in COMMIT_ONLY and commit and last.get("result") == "pass" and same_sha(last.get("commit") or "", commit):
            # Passed at this very commit: its answer cannot have changed (ISS-1 U3 re-ran the whole quality
            # gate, 8 minutes, on a retried move whose only failure was another gate).
            records[name] = dict(last, detail=f"reused: passed at this commit {last.get('at')}: {last.get('detail')}"
                                 if not str(last.get("detail", "")).startswith("reused") else last["detail"])
            continue
        result, detail = run_gate(name, task_dir, state, unit)
        records[name] = {"result": result, "commit": commit, "at": now(), "detail": detail}
        if result not in ("pass", "waived"):
            failures.append(f"{name}: {result}: {detail}")
    return records, failures, skipped


def gate_names(kind, key):
    with open(GATES_CONFIG) as fh:
        return json.load(fh)[kind].get(key, [])


def advance_stage(task_dir, state, to):
    cur = state["stage"]
    nxt = STAGE_NEXT[cur]
    allowed = nxt.get(state["track"], []) if isinstance(nxt, dict) else nxt
    if to not in allowed:
        raise Refused(f"stage {cur} -> {to} not allowed for track {state['track']}; allowed: {allowed}")
    if state["status"] != "active":
        raise Refused(f"task is {state['status']}")
    if cur == "plan" and to == "units":
        outline_was_asked(task_dir, state)
    names = gate_names("stages", cur) + (["issues-published"] if (cur, to) == ("requirements", "close") else [])
    records, failures, skipped = run_gates(names, task_dir, state, None)
    state["stage_gates"].update(records)
    return cur, records, failures, skipped


def outline_was_asked(task_dir, state):
    """Refused unless the current plan text's outline has reached the operator in a digest. The outline is for
    veto and nothing waits on an answer, so having asked is enough; question-digest.py asks it once per plan text
    while the task is in stage plan, and its digests are the record."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("question_digest", os.path.join(HERE, "question-digest.py"))
    qd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(qd)
    try:
        asked, item = qd.outline_asked(task_dir, state)
    except qd.Rejected as e:
        raise Refused(f"plan -> units: cannot tell whether the outline was asked: {e}")
    if not asked:
        root = os.path.dirname(os.path.abspath(task_dir))
        raise Refused(f"plan -> units: the plan outline has not reached the operator ({item}); run "
                      f"`scripts/question-digest.py --root {root} --wake-id <wake> --task-dir {task_dir}` and ask its digest (the outline "
                      "is for veto: asking is enough, no answer is awaited), then advance")


def reviewed_patch(task_dir, uid):
    """(patch_id, None) from the unit's review.json, or (None, why) when it cannot be read."""
    path = os.path.join(task_dir, "units", uid, "review.json")
    try:
        with open(path) as fh:
            patch = json.load(fh).get("patch_id")
    except FileNotFoundError:
        return None, f"no {path}: the review that passed is not recorded"
    except (ValueError, AttributeError) as e:
        return None, f"{path} is unreadable: {e}"
    if not isinstance(patch, str) or not patch.strip():
        return None, f"{path} has no patch_id"
    return patch, None


def same_sha(a, b):
    a, b = (a or "").lower(), (b or "").lower()
    return min(len(a), len(b)) >= 7 and (a.startswith(b) or b.startswith(a))


def unit_doc(task_dir, uid, kind):
    """A unit's review.json or triage.json, valid against its schema, or Refused: a unit is not routed blind."""
    rel = f"units/{uid}/{kind}.json"
    try:
        with open(os.path.join(task_dir, "units", uid, f"{kind}.json")) as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        raise Refused(f"no {rel}: cannot tell where the unit goes")
    except ValueError as e:
        raise Refused(f"{rel} is not JSON ({e}): cannot tell where the unit goes")
    errors, _ = validate(kind, doc)
    if errors:
        raise Refused(f"{rel} is invalid ({errors[0]}): cannot tell where the unit goes")
    return doc


def polishes(task_dir, uid):
    """How many times triage has sent the unit to polish since its last review cycle began: a review outside
    polish, or a polish opened from merge (a PR fix, a rebase)."""
    try:
        with open(state_path(task_dir)) as fh:
            history = json.load(fh)["history"]
    except FileNotFoundError:
        return 0
    n = 0
    for h in reversed([h for h in history if h["unit"] == uid and h["from"] != h["to"]]):
        if h["to"] == "review" or (h["from"], h["to"]) == ("merge", "polish"):
            break
        n += (h["from"], h["to"]) == ("triage", "polish")
    return n


def triage_routes(task_dir, uid):
    """(statuses a triaged unit may move to, why)."""
    review = unit_doc(task_dir, uid, "review")
    triage = unit_doc(task_dir, uid, "triage")
    severity = {f["id"]: f["severity"] for f in review["findings"]}

    def counted(i):
        # A late finding (on lines the last rework left alone, or a re-raise) cannot reopen rework on its own: a
        # medium one goes in a polish (ISS-1 U2, U5: each full re-review found new mediums in code earlier rounds
        # had already read, and every unit hit the rework limit).
        # lc-debt: `late` is triage's claim, not checked against the interdiff; upgrade: a gate diffing each late
        # finding's file:line against the previous review commit.
        s = severity.get(i["finding"], "unknown")
        return "low" if i.get("late") and s == "medium" else s
    fixes = [counted(i) for i in triage["items"] if i["disposition"] == "fix"]
    approve = review["verdict"] == "approve"
    if approve and not fixes:
        return ["merge"], "the review approves and triage marks nothing fix"
    if approve and fixes and review["mode"] == "delta" and all(s in ("low", "medium") for s in fixes) \
            and polishes(task_dir, uid) < POLISH_LIMIT:
        # A medium finding on a polish commit is nearly always the polish's own fix left half done (ISS-1 U5,
        # a PR thread): another polish finishes it; a full rework cycle re-reviews the whole branch for it.
        return ["polish"], f"the delta review approves and its {len(fixes)} fix item(s) are low or medium: polish"
    if approve and all(s == "low" for s in fixes):
        if review["mode"] == "delta" and polishes(task_dir, uid) >= POLISH_LIMIT:
            return ["rework"], f"these low fixes are findings on the last of {POLISH_LIMIT} polishes"
        return ["polish"], f"the review approves and all {len(fixes)} fix item(s) are low: polish, not rework"
    if not fixes:
        return ["rework", "merge"], "changes requested, and triage marks nothing fix"
    worst = [s for s in fixes if s != "low"]
    return ["rework"], (f"{len(worst)} fix item(s) are {'/'.join(sorted(set(worst)))}" if worst
                        else "the review requests changes")


def polish_routes(task_dir, uid):
    """(statuses a polished unit may move to, why)."""
    review = unit_doc(task_dir, uid, "review")
    triage = unit_doc(task_dir, uid, "triage")
    if same_sha(review["commit"], triage["review_commit"]):
        return ["triage"], ("review.json is still the review polish started from: review the polish commit "
                            "(a delta review) before it merges")
    if review["verdict"] == "approve" and not review["findings"]:
        return ["merge"], "the review of the polish commit approves with no findings"
    if review.get("carried_from") and review["verdict"] == "approve":
        # The same change it was before the rebase: its findings were triaged then.
        return ["merge"], f"the review of {review['carried_from'][:12]} carries over the rebase unchanged"
    return ["triage"], (f"the review of the polish commit is {review['verdict']} with {len(review['findings'])} "
                        "finding(s): triage them")


def merge_routes(task_dir, uid, unit):
    """(statuses a unit at merge may move to, why). Commits made after the PR opened (PR review fixes) were
    never gated, so they go back through polish: build, hygiene and a delta review, then merge again."""
    review = unit_doc(task_dir, uid, "review")
    head = head_of(unit)
    if not head:
        # No worktree to compare against: leaving merge still runs review-coverage, which fails closed.
        return ["merged"], "the unit has no worktree HEAD to compare with the review"
    if same_sha(review["commit"], head):
        # A PR thread triage marked fix (ISS-14 U2): the implementer fixes it only in polish, so polish opens
        # before the fix commit exists. Merged stays open: the PR can be merged by someone regardless.
        try:
            triage = unit_doc(task_dir, uid, "triage")
        except Refused:
            triage = None
        reviewed = {f["id"] for f in review["findings"]}
        pr_fixes = [i["finding"] for i in (triage or {}).get("items", [])
                    if i["disposition"] == "fix" and i["finding"] not in reviewed
                    and same_sha(triage["review_commit"], head)]
        if pr_fixes:
            return ["polish", "merged"], f"triage marks {len(pr_fixes)} PR finding(s) fix at the reviewed HEAD"
        # The push was refused at the reviewed HEAD (the repo's pre-push hook; ISS-1 U3): the fix is a polish.
        refusal = read_json_if(os.path.join(task_dir, "units", uid, "push-refusal.json")) or {}
        if not unit.get("pr") and same_sha(refusal.get("commit") or "", head) and (refusal.get("output") or "").strip():
            return ["polish", "merged"], "the push was refused at the reviewed HEAD (units/<U>/push-refusal.json)"
        return ["merged"], "the review covers HEAD"
    return ["polish"], (f"HEAD {head[:12]} is past the reviewed commit {str(review['commit'])[:12]}: commits made "
                        "after the PR opened go through polish (build, hygiene, a delta review) before merging")


def merge_verdict_waiver(task_dir, state, uid):
    """None when the unit may leave merge on its review's verdict; the waiver that lets it otherwise; or Refused."""
    review = unit_doc(task_dir, uid, "review")
    if review["verdict"] != "changes_requested":
        return None
    waiver = next((w for w in state["waivers"] if w["gate"] == REVIEW_VERDICT and w["unit"] == uid), None)
    if waiver:
        return waiver
    raise Refused(
        f"unit {uid}: merge -> merged refused: the review of HEAD ({str(review['commit'])[:12]}, "
        f"units/{uid}/review.json) requests changes with {len(review['findings'])} finding(s); if the PR has "
        f"already merged, add a follow-up unit (`transition.py add-unit`) for its findings, after which the "
        f"operator may waive (`transition.py waive --gate {REVIEW_VERDICT} --unit {uid}`, human only)")


def brief_matches_plan(task_dir, state, uid):
    """Refused unless the unit's brief was written from the plan version state.json records (none recorded: no check)."""
    version = state["plan"]["version"]
    if version is None:
        return
    rel = f"units/{uid}/brief.json"
    try:
        with open(os.path.join(task_dir, "units", uid, "brief.json")) as fh:
            brief = json.load(fh)
    except FileNotFoundError:
        raise Refused(f"unit {uid}: no {rel}; write it from plan v{version} before the unit starts")
    except ValueError as e:
        raise Refused(f"unit {uid}: {rel} is not JSON ({e})")
    errors, _ = validate("brief", brief)
    if errors:
        raise Refused(f"unit {uid}: {rel} is invalid ({errors[0]})")
    if brief.get("plan_version") != version:
        raise Refused(f"unit {uid}: {rel} was written from plan v{brief.get('plan_version')}, and the plan is now "
                      f"v{version}: regenerate the brief from the current plan (plan_version {version}) before the "
                      "unit leaves planned")


def stale_gates(unit, *steps):
    """The gates of `steps` whose recorded result is for a commit other than the unit's HEAD."""
    head = head_of(unit)
    names = dict.fromkeys(g for s in steps for g in gate_names("steps", s))
    return [g for g in names if g in unit["gates"] and unit["gates"][g]["commit"] != head]


def advance_unit(task_dir, state, uid, to):
    unit = unit_of(state, uid)
    cur = unit["status"]
    if state["stage"] != "units" and to not in NO_GATE:
        raise Refused(f"task stage is {state['stage']}; units move only in stage units")
    if cur in TERMINAL:
        raise Refused(f"unit {uid} is {cur}")
    if to in NO_GATE:
        if to == "parked":
            if cur == "parked":
                raise Refused(f"unit {uid} is already parked")
            unit["parked_from"] = cur
        return cur, {}, [], []
    if cur == "parked":
        if to != unit["parked_from"]:
            raise Refused(f"a parked unit resumes only to {unit['parked_from']}")
        unit["parked_from"] = None
        return cur, {}, [], []
    if to not in UNIT_NEXT.get(cur, []):
        raise Refused(f"unit {uid}: {cur} -> {to} not allowed; allowed: {UNIT_NEXT.get(cur, [])}")
    if cur == "planned":
        # A stacked unit (operator-approved, recorded with set-unit --field stacked_on) may start once its
        # parent's PR is open; every other dependency must be reconciled.
        parent = unit.get("stacked_on")
        blocked = [d for d in unit["depends_on"] if unit_of(state, d)["status"] != "reconciled"
                   and not (d == parent and unit_of(state, d)["status"] in ("merge", "merged"))]
        if parent and parent not in unit["depends_on"]:
            raise Refused(f"unit {uid} is stacked on {parent}, which is not in its depends_on")
        if blocked:
            raise Refused(f"unit {uid} depends on unreconciled {blocked}"
                          + (f" (stacked on {parent}, which may be at merge)" if parent else ""))
        brief_matches_plan(task_dir, state, uid)
        unit.pop("rebrief_needed", None)
    if cur in ("triage", "polish"):
        allowed, why = (triage_routes if cur == "triage" else polish_routes)(task_dir, uid)
        if to not in allowed:
            raise Refused(f"unit {uid}: {cur} -> {to} refused: {why}; allowed: {allowed}")
    if cur == "merge":
        allowed, why = merge_routes(task_dir, uid, unit)
        if to not in allowed:
            raise Refused(f"unit {uid}: {cur} -> {to} refused: {why}; allowed: {allowed}")
        if to == "polish":
            return cur, {}, [], []  # nothing to gate yet: leaving polish gates the new commits
    if to == "rework" and unit["rework_rounds"] >= rework_limit(state, uid):
        raise Refused(f"unit {uid} used its {rework_limit(state, uid)} rework rounds; escalate to the human "
                      "(on their yes: transition.py allow-rework)")
    waiver = merge_verdict_waiver(task_dir, state, uid) if cur == "merge" else None
    step_gates = gate_names("steps", cur)
    if cur == "triage" and to in ("merge", "polish") and "acceptance-reconcile" in gate_names("steps", "review"):
        # Leaving review lets a flagged unmet criterion through to rework; nothing unmet goes toward merge.
        step_gates = list(step_gates) + ["acceptance-reconcile"]
    if cur == "hygiene":
        # The test engineer may commit (ISS-15 U1): the build gates passed at the commit before it.
        step_gates = list(step_gates) + [g for g in stale_gates(unit, "build") if g not in step_gates]
    records, failures, skipped = run_gates(step_gates, task_dir, state, unit)
    if waiver:
        records[REVIEW_VERDICT] = {"result": "waived", "commit": head_of(unit), "at": now(),
                                   "detail": f"waived by {waiver['by']}: {waiver['reason']}"}
    unit["gates"].update(records)
    commit = head_of(unit)
    if commit:
        unit["head"] = commit
    if not failures and cur in ("review", "polish", "merge"):
        patch, why = reviewed_patch(task_dir, uid)
        if patch:
            unit["reviewed_patch"] = patch
        else:
            failures.append(f"reviewed_patch: {why}")
    if not failures and to == "rework":
        unit["rework_rounds"] += 1
    return cur, records, failures, skipped


def cmd_rebased(a):
    """Record a finished rebase of a unit at merge: the new base, and merge -> polish, whose exit gates and full
    review then judge the rebased commits. Everything is read from git; nothing is taken from the caller."""
    def git(*argv):
        p = subprocess.run(["git", "-C", wt, *argv], capture_output=True, text=True)
        return p.returncode, p.stdout.strip()
    with Locked(a.task_dir):
        state = load(a.task_dir)
        unit = unit_of(state, a.unit)
        wt, old = unit.get("worktree"), unit.get("base")
        if unit["status"] != "merge":
            raise Refused(f"unit {a.unit} is {unit['status']}: a unit is rebased at merge")
        if not wt or not old or not head_of(unit):
            raise Refused(f"unit {a.unit} has no worktree or no base")
        for name in ("rebase-merge", "rebase-apply"):
            if os.path.exists(os.path.join(wt, git("rev-parse", "--git-path", name)[1])):
                raise Refused(f"unit {a.unit}: a rebase is still in progress in {wt}")
        if git("status", "--porcelain")[1]:
            raise Refused(f"unit {a.unit}: the worktree has uncommitted changes")
        parent = unit.get("stacked_on") and unit_of(state, unit["stacked_on"])
        if parent and parent["status"] not in TERMINAL + ("merged",):
            target = f"origin/{parent['branch']}"
        else:
            with open(os.path.join(PLUGIN, "config", "params.json")) as fh:
                target = "origin/" + json.load(fh)["repo"]["default_branch"]
        code, base = git("merge-base", "HEAD", target)
        if code:
            raise Refused(f"unit {a.unit}: no merge base with {target}")
        if base == old:
            raise Refused(f"unit {a.unit}: HEAD still forks from {target} at its recorded base {old[:12]}: not rebased")
        if not parent and git("merge-base", "--is-ancestor", old, base)[0]:
            raise Refused(f"unit {a.unit}: the new base {base[:12]} does not contain the recorded base {old[:12]}")
        if git("rev-list", "--merges", f"{base}..HEAD")[1]:
            raise Refused(f"unit {a.unit}: the branch holds a merge commit: rebase it, do not merge main in")
        if git("rev-list", "--count", f"{base}..HEAD")[1] == "0":
            raise Refused(f"unit {a.unit}: no commit left over {target}")
        unit.update(base=base, head=head_of(unit), status="polish")
        state["history"].append({"at": now(), "unit": a.unit, "from": "merge", "to": "polish", "gates": {}})
        save(a.task_dir, state)
    print(f"OK {a.unit} merge -> polish: rebased {old[:12]} -> {base[:12]}; next a full review")


def cmd_init(a):
    os.makedirs(a.task_dir, exist_ok=True)
    if os.path.exists(state_path(a.task_dir)):
        raise Refused("state.json already exists")
    state = {
        "schema_version": 1, "task_id": a.task_id, "repo_root": os.path.abspath(a.repo_root),
        "source": a.source or [], "track": a.track, "track_floor": a.track, "stage": "intake",
        "status": "active", "records_relied_on": [], "units": [], "stage_gates": {},
        "plan": {"path": None, "slug": None, "version": None, "sha256": None},
        "scope_widenings": [], "open_questions": 0, "approvals": [], "waivers": [], "turns_used": 0,
        "history": [{"at": now(), "unit": None, "from": "none", "to": "intake", "gates": {}}],
    }
    with Locked(a.task_dir):
        save(a.task_dir, state)
    print(f"OK {a.task_id} intake track={a.track}")


def cmd_add_unit(a):
    with Locked(a.task_dir):
        state = load(a.task_dir)
        if state["stage"] not in ("intake", "plan", "investigate", "units"):
            raise Refused(f"units are added during planning, not in stage {state['stage']}")
        if any(u["id"] == a.id for u in state["units"]):
            raise Refused(f"unit {a.id} exists")
        for d in a.depends_on or []:
            unit_of(state, d)
        state["units"].append({
            "id": a.id, "title": a.title, "status": "planned", "depends_on": a.depends_on or [],
            "parked_from": None, "branch": None, "worktree": None, "pr": None, "base": None, "head": None,
            "reviewed_patch": None, "merge_commit": None, "churn": 0, "rework_rounds": 0, "gates": {}})
        save(a.task_dir, state)
    print(f"OK unit {a.id} planned")


def cmd_set_unit(a):
    if a.field not in SETTABLE:
        raise Refused(f"field must be one of {SETTABLE}")
    value = a.value
    if a.field == "churn":
        if not a.value.isdigit():
            raise Refused(f"churn is a count of lines, not {a.value!r}")
        value = int(a.value)
    with Locked(a.task_dir):
        state = load(a.task_dir)
        unit_of(state, a.unit)[a.field] = value
        save(a.task_dir, state)
    print(f"OK unit {a.unit} {a.field}={a.value}")


def cmd_set_plan(a):
    if bool(a.path) == bool(a.slug):
        raise Refused("give exactly one of --path or --slug")
    if a.path:
        import hashlib
        with open(a.path, encoding="utf-8") as fh:
            plan = {"path": os.path.abspath(a.path), "slug": None, "version": None,
                    "sha256": hashlib.sha256(fh.read().encode()).hexdigest()}
    else:
        import closedloop
        _, version, sha = closedloop.Client().content(a.slug)
        plan = {"path": None, "slug": a.slug, "version": version, "sha256": sha}
    with Locked(a.task_dir):
        state = load(a.task_dir)
        if state["stage"] not in ("intake", "requirements", "plan", "investigate"):
            raise Refused(f"the plan is set during planning, not in stage {state['stage']}")
        state["plan"] = plan
        save(a.task_dir, state)
    print(f"OK plan {plan['slug'] or plan['path']} sha256={plan['sha256'][:12]}")


def cmd_plan_revised(a):
    """Record a re-plan made in stage units: the plan gates must pass on the new version, then every planned
    unit must be re-briefed from it before it starts."""
    import hashlib
    with Locked(a.task_dir):
        state = load(a.task_dir)
        if state["stage"] != "units":
            raise Refused(f"plan-revised records a re-plan in stage units; in stage {state['stage']} use set-plan")
        old = dict(state["plan"])
        if a.version <= (old["version"] or 0):
            raise Refused(f"version {a.version} is not newer than the recorded v{old['version']}")
        plan = dict(old, version=a.version, sha256=a.sha256)
        if not (old["path"] or old["slug"]):
            raise Refused("no plan recorded; run set-plan")
        if old["slug"]:
            if a.path:
                raise Refused(f"the plan is {old['slug']} in ClosedLoop; --path does not apply")
            import closedloop
            _, version, sha = closedloop.Client().content(old["slug"])
            if (version, sha) != (a.version, a.sha256):
                raise Refused(f"{old['slug']} is v{version} sha256 {sha[:12]} in ClosedLoop, not v{a.version} "
                              f"{a.sha256[:12]}")
        else:
            plan["path"] = os.path.abspath(a.path) if a.path else old["path"]
            with open(plan["path"], encoding="utf-8") as fh:
                sha = hashlib.sha256(fh.read().encode()).hexdigest()
            if sha != a.sha256:
                raise Refused(f"{plan['path']} has sha256 {sha[:12]}, not {a.sha256[:12]}")
        # Gates read state.json from disk, so the new version is written before they run and undone on a failure.
        state["plan"] = plan
        save(a.task_dir, state)
        try:
            records, failures, skipped = run_gates(gate_names("stages", "plan"), a.task_dir, state, None)
        except BaseException:
            state["plan"] = old
            save(a.task_dir, state)
            raise
        state["stage_gates"].update(records)
        rebrief = [] if failures else [u["id"] for u in state["units"] if u["status"] == "planned"]
        if failures:
            state["plan"] = old
        for u in state["units"]:
            if u["id"] in rebrief:
                u["rebrief_needed"] = True
        state["history"].append({"at": now(), "unit": None, "from": f"plan v{old['version']}",
                                 "to": f"plan v{old['version'] if failures else a.version}",
                                 "gates": {k: v["result"] for k, v in records.items()}})
        save(a.task_dir, state)
    for name in skipped:
        print(f"NOT ENFORCED {name}")
    for name, r in records.items():
        print(f"GATE {name} {r['result']} {r['detail']}")
    if failures:
        print(f"REFUSED plan v{old['version']} -> v{a.version}")
        for f in failures:
            print(f"  {f}")
        return 1
    print(f"OK plan v{a.version} sha256={a.sha256[:12]}; rebrief before starting: {', '.join(rebrief) or 'none'}")
    return 0


def cmd_approve_record(a):
    import closedloop
    doc = closedloop.Client().call("get-document", documentId=a.slug)
    if doc.get("status") != "APPROVED":
        raise Refused(f"{a.slug} is {doc.get('status')} in ClosedLoop, not APPROVED")
    approver = (doc.get("approver") or {}).get("email") or doc.get("approverId") or "closedloop"
    with Locked(a.task_dir):
        state = load(a.task_dir)
        what = f"{a.slug}@v{doc['latestVersion']}"
        if not any(ap["what"].startswith(a.slug + "@") for ap in state["approvals"]):
            state["approvals"].append({"what": what, "by": approver, "at": now()})
        if a.slug not in state["records_relied_on"]:
            state["records_relied_on"].append(a.slug)
        save(a.task_dir, state)
    print(f"OK {what} approved by {approver}")


# ClosedLoop issue lifecycle, moved by the loop itself as the task moves (operator, 2026-12-17: the operator is not
# asked each time an artifact should be updated in ClosedLoop; the plugin does it). Approvals stay
# human: nothing here sets APPROVED. Forward only: a status a person set further along, or BLOCKED or CANCELED,
# is left alone.
ISSUE_ORDER = ("TRIAGE", "BACKLOG", "TODO", "IN_PROGRESS", "IN_REVIEW", "DONE")
UNIT_IN_REVIEW = ("merge", "merged", "reconciled", "parked", "abandoned", "superseded")


def issue_status_for(state):
    """The ClosedLoop status the task's issues should have now, or None to leave them."""
    if state["status"] != "active":
        return None
    if any(x.upper().startswith("PRD-") for x in state.get("source", [])):
        return None  # a PRD's requirements task only writes issues; each issue's own task moves its status
    if state["stage"] == "closed":
        return "DONE"
    if state["stage"] == "intake":
        return None
    live = [u for u in state.get("units", []) if u["status"] not in ("abandoned", "superseded")]
    if live and all(u["status"] in UNIT_IN_REVIEW for u in live) and \
            any(u["status"] == "merge" for u in live):
        return "IN_REVIEW"  # every remaining unit has its PR open: nothing left to build
    return "IN_PROGRESS"


def sync_issue_status(state):
    """Move each source issue forward to issue_status_for(state). Best effort: the transition has committed, and a
    ClosedLoop failure is printed, never raised."""
    want = issue_status_for(state)
    if not want or os.environ.get("DELIVERY_CLOSEDLOOP_SYNC", "1") == "0":
        return
    slugs = [x for x in state.get("source", []) if re.match(r"(ISS|FEA)-\d+$", x)]
    if not slugs:
        return
    try:
        import closedloop
        cl = closedloop.Client(write=True)
        for slug in slugs:
            cur = cl.call("get-document", documentId=slug).get("status")
            if cur not in ISSUE_ORDER or ISSUE_ORDER.index(cur) >= ISSUE_ORDER.index(want):
                continue
            cl.call("update-document", documentId=slug, status=want, expectedStatus=cur)
            print(f"CLOSEDLOOP {slug} {cur} -> {want}")
    except Exception as e:  # noqa: BLE001 - never fail a committed transition on the tracker
        print(f"CLOSEDLOOP WARN status not synced ({want}): {e}")


def cmd_sync_status(a):
    """Bring the task's ClosedLoop issues up to where the task is (every advance does this itself)."""
    sync_issue_status(load(a.task_dir))
    return 0


def cmd_advance(a):
    with Locked(a.task_dir):
        state = load(a.task_dir)
        if a.unit:
            cur, records, failures, skipped = advance_unit(a.task_dir, state, a.unit, a.to)
        else:
            cur, records, failures, skipped = advance_stage(a.task_dir, state, a.to)
        for name in skipped:
            print(f"NOT ENFORCED {name}")
        for name, r in records.items():
            print(f"GATE {name} {r['result']} {r['detail']}")
        if not failures:
            if a.unit:
                unit_of(state, a.unit)["status"] = a.to
            else:
                state["stage"] = a.to
        state["history"].append({"at": now(), "unit": a.unit, "from": cur,
                                 "to": a.to if not failures else cur,
                                 "gates": {k: v["result"] for k, v in records.items()}})
        save(a.task_dir, state)
    if failures:
        print(f"REFUSED {a.unit or 'task'} {cur} -> {a.to}")
        for f in failures:
            print(f"  {f}")
        return 1
    print(f"OK {a.unit or 'task'} {cur} -> {a.to}")
    sync_issue_status(state)
    return 0


def cmd_recheck(a):
    """Rerun, at HEAD, the gates of a unit at merge that were recorded at an earlier commit. Moves nothing."""
    with Locked(a.task_dir):
        state = load(a.task_dir)
        unit = unit_of(state, a.unit)
        if unit["status"] != "merge":
            raise Refused(f"unit {a.unit} is at {unit['status']}: recheck is for a unit at merge")
        if not same_sha(unit_doc(a.task_dir, a.unit, "review")["commit"], head_of(unit)):
            raise Refused(f"unit {a.unit}: HEAD is not the reviewed commit; new commits go through polish")
        names = stale_gates(unit, "build", "hygiene", "review")
        records, failures, _ = run_gates(names, a.task_dir, state, unit)
        unit["gates"].update(records)
        state["history"].append({"at": now(), "unit": a.unit, "from": "merge", "to": "merge",
                                 "gates": {k: v["result"] for k, v in records.items()}})
        save(a.task_dir, state)
    for name, r in records.items():
        print(f"GATE {name} {r['result']} {r['detail']}")
    print(f"{'REFUSED' if failures else 'OK'} {a.unit} recheck: {len(records)} gate(s) rerun at HEAD")
    return 1 if failures else 0


def rework_limit(state, uid):
    """REWORK_LIMIT, plus one round for each the human granted the unit (`allow-rework`, kept as a waiver)."""
    return REWORK_LIMIT + sum(1 for w in state["waivers"] if w["gate"] == REWORK_GRANT and w["unit"] == uid)


def cmd_allow_rework(a):
    """The human's answer to a rework-limit escalation: one more round for a unit that used its rounds and whose
    triage routes only to rework. The orchestrator records it on the human's word; a role session may not."""
    role = os.environ.get("DELIVERY_ROLE")
    if role:
        raise Refused(f"allow-rework records the human's answer; a {role} session may not run it")
    with Locked(a.task_dir):
        state = load(a.task_dir)
        unit = unit_of(state, a.unit)
        limit = rework_limit(state, a.unit)
        if unit["status"] != "triage" or unit["rework_rounds"] < limit:
            raise Refused(f"unit {a.unit} is {unit['status']} with {unit['rework_rounds']} of {limit} rework rounds: "
                          "only a unit at triage that used its rounds needs one granted")
        routes, why = triage_routes(a.task_dir, a.unit)
        if "rework" not in routes:
            raise Refused(f"unit {a.unit}'s triage does not route to rework: {why}")
        state["waivers"].append({"gate": REWORK_GRANT, "unit": a.unit, "by": a.by, "reason": a.reason, "at": now()})
        save(a.task_dir, state)
    print(f"OK unit {a.unit} may take rework round {limit + 1} (granted by {a.by})")


def cmd_waive(a):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise Refused("a waiver is human-only: run it from a terminal")
    typed = input(f"Type the gate name to waive {a.gate} for {a.unit or 'the task'}: ").strip()
    if typed != a.gate:
        raise Refused("gate name did not match")
    with Locked(a.task_dir):
        state = load(a.task_dir)
        if a.unit:
            unit_of(state, a.unit)
        state["waivers"].append({"gate": a.gate, "unit": a.unit, "by": os.environ.get("USER", "human"),
                                 "reason": a.reason, "at": now()})
        save(a.task_dir, state)
    print(f"OK waived {a.gate}")


def cmd_show(a):
    state = load(a.task_dir)
    print(f"{state['task_id']} track={state['track']} stage={state['stage']} status={state['status']}")
    for u in state["units"]:
        rebrief = " REBRIEF" if u.get("rebrief_needed") else ""
        print(f"  {u['id']} {u['status']}{rebrief} rework={u['rework_rounds']} pr={u['pr']} {u['title']}")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("init")
    s.add_argument("task_dir")
    s.add_argument("--task-id", required=True)
    s.add_argument("--track", required=True, choices=TRACKS)
    s.add_argument("--repo-root", required=True)
    s.add_argument("--source", nargs="*")
    s = sub.add_parser("add-unit")
    s.add_argument("task_dir")
    s.add_argument("--id", required=True)
    s.add_argument("--title", required=True)
    s.add_argument("--depends-on", nargs="*")
    s = sub.add_parser("set-unit")
    s.add_argument("task_dir")
    s.add_argument("--unit", required=True)
    s.add_argument("--field", required=True)
    s.add_argument("--value", required=True)
    s = sub.add_parser("set-plan")
    s.add_argument("task_dir")
    s.add_argument("--path")
    s.add_argument("--slug")
    s = sub.add_parser("sync-status")
    s.add_argument("task_dir")
    s = sub.add_parser("plan-revised")
    s.add_argument("task_dir")
    s.add_argument("--version", required=True, type=int)
    s.add_argument("--sha256", required=True)
    s.add_argument("--path")
    s = sub.add_parser("approve-record")
    s.add_argument("task_dir")
    s.add_argument("--slug", required=True)
    s = sub.add_parser("advance")
    s.add_argument("task_dir")
    s.add_argument("--unit")
    s.add_argument("--to", required=True, choices=sorted(set(UNIT_STATUSES) | set(STAGE_NEXT)))
    s = sub.add_parser("rebased")
    s.add_argument("task_dir")
    s.add_argument("--unit", required=True)
    s = sub.add_parser("recheck")
    s.add_argument("task_dir")
    s.add_argument("--unit", required=True)
    s = sub.add_parser("waive")
    s.add_argument("task_dir")
    s.add_argument("--gate", required=True)
    s.add_argument("--unit")
    s.add_argument("--reason", required=True)
    s = sub.add_parser("allow-rework")
    s.add_argument("task_dir")
    s.add_argument("--unit", required=True)
    s.add_argument("--by", required=True, help="the human who said yes")
    s.add_argument("--reason", required=True, help="what they were told and answered")
    s = sub.add_parser("show")
    s.add_argument("task_dir")
    a = p.parse_args(argv)
    try:
        return {"init": cmd_init, "add-unit": cmd_add_unit, "set-unit": cmd_set_unit, "set-plan": cmd_set_plan,
                "plan-revised": cmd_plan_revised, "sync-status": cmd_sync_status, "approve-record": cmd_approve_record, "advance": cmd_advance,
                "rebased": cmd_rebased, "recheck": cmd_recheck, "allow-rework": cmd_allow_rework,
                "waive": cmd_waive, "show": cmd_show}[a.cmd](a) or 0
    except Refused as e:
        print(f"REFUSED {e}")
        return 1
    except FileNotFoundError as e:
        print(f"REFUSED {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
