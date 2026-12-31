#!/usr/bin/env python3
"""The only writer of a task's state.json.

An agent asks for an advance; this script runs the exit gates of the current
stage or step and moves the task or unit only when every enforced gate passes.
A gate that is missing, crashes or exits other than 0/1 is uncomputable, which
fails the transition. Results are bound to the unit's HEAD commit.

Unit lifecycle:
  planned -> build -> hygiene -> review -> triage -> merge -> merged -> reconciled
  triage -> rework -> review           a fix item of medium or higher severity, or changes_requested with
                                       any fix; counts against budgets.rework_rounds
  triage -> polish -> merge            the review approves and every fix item is low: the implementer
                                       applies them in one commit, which build, hygiene and a delta review
                                       (of the interdiff only) must pass; does not count against the rework rounds
  polish -> triage                     the delta review of the polish commit has findings
  triage -> polish -> merge            again, when that delta review approves and its fix items are all low; at
                                       most routing.POLISH_LIMIT polishes per review cycle, then rework
  merge -> polish                      HEAD moved past the reviewed commit (fixes for PR review threads):
                                       they are gated as a polish, then the unit returns to merge
  merge -> polish (rebased)            `rebased`, not `advance`: the branch was rebased onto its moved base; the
                                       new base is recorded, and the rebased commits get a full review
  triage -> merge                      the review approves and triage marks nothing fix
  merge -> merged                      refused while review.json requests changes, unless the human waives
                                       review-verdict (after adding a follow-up unit for its findings)
Where a triaged review may go is decided from review.json and triage.json (routing.py).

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
  transition.py human-merged <task_dir> --unit U --reason R   (the human merged the PR before the loop's merge
                         route reached it; facts from gh and git, merge-verify waived at that head)
  transition.py waive    <task_dir> --gate G [--unit U] --by WHO --reason R   (the human's answer; never a role)
  transition.py amend-requirement <task_dir> --issue ISS-n --old TEXT --new TEXT [--old ... --new ...] --by WHO --ruling R
                         (the human ruled on a requirement after the requirements step: changes those words in the
                         ticket and publishes it; the plan and its reviews stand; never a role)
  transition.py set-track <task_dir> --track T          (raise only: a track-floor failure, or judgment)
  transition.py show     <task_dir>
  transition.py lease    <record_dir> --holder H [--seconds N]   take or renew the time-limited lease on a task
                                                     (state.json) or workstream (workstream.json) record
  transition.py release  <record_dir> --holder H      give the lease back
  transition.py recover  <task_dir>                   finish an intent a stopped session left in in_flight
  transition.py migrate  [<record_dir> ...] [--root DIR] [--dry-run]
                                                     backfill version 1, lease and in_flight null on open task and
                                                     workstream records written before those fields existed

Concurrency (records.py, spec State model): every write bumps the record's `version`; a command given
--expect-version N is refused when the record has moved past N. While a live lease is held, only its holder
(--holder, or $DELIVERY_LEASE_HOLDER) may write; `waive` is the human's and ignores leases. An advance records its
intent in `in_flight` together with the move, updates the tracker, then clears it; the next write that finds an
intent left behind finishes it first. `advance --event ID` is applied once: the same ID again is answered, not
applied. Gates run only from the plugin: a DELIVERY_GATES_DIR or DELIVERY_GATES_CONFIG inside the task's repository
or a unit worktree is refused, so a change cannot be judged by its own copy of a gate.
"""
import argparse
import contextlib
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import amend  # noqa: E402
import branch_facts as facts  # noqa: E402
import clearance  # noqa: E402
import records as rc  # noqa: E402
import reconcile  # noqa: E402
import routing  # noqa: E402
import run_slot  # noqa: E402
import support  # noqa: E402
import tree_hold  # noqa: E402
from support import read_json_or_none as read_json_if, same_sha  # noqa: E402
import stacking  # noqa: E402
from schemas import TRACKS, UNIT_STATUSES, UNIT_TERMINAL, validate  # noqa: E402
import unit_records  # noqa: E402
import veto_screens  # noqa: E402
# The ClosedLoop issue sync is tracker.py's; re-exported for callers that reach it here.
from tracker import (ISSUE_ORDER, UNIT_IN_REVIEW, issue_status_for, sync_issue, sync_issue_status,  # noqa: E402,F401
                     sync_issue_text)

PLUGIN = os.path.dirname(HERE)
GATES_DIR = os.environ.get("DELIVERY_GATES_DIR", os.path.join(HERE, "gates"))
GATES_CONFIG = support.gates_path()
GATE_TIMEOUT = 600
MEASURE_TIMEOUT = 300  # every unmeasured merged unit, one GitHub read each
# Defaults for params.json budgets.rework_rounds and budgets.max_units_in_review when it does not set them.
REWORK_LIMIT = 2
MAX_UNITS_IN_REVIEW = 3
IN_REVIEW = ("build", "hygiene", "review", "triage", "rework", "polish", "merge")
REWORK_GRANT = "rework-limit"  # the waiver kind `allow-rework` records: one more round, on the human's yes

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
    "build": ["hygiene", "review"],  # review: only when the hygiene trigger is absent (no test or comment change)
    "hygiene": ["review"],
    "review": ["triage"],
    "triage": ["rework", "polish", "merge"],
    "rework": ["review"],
    "polish": ["merge", "triage"],
    "merge": ["merged", "polish"],
    "merged": ["reconciled"],
}
TERMINAL = UNIT_TERMINAL
NO_GATE = ("parked", "abandoned", "superseded")
# title: the PR title's description; the orchestrator shortens a plan heading that does not fit repo.pr.title_max
# (ISS-5 U1: the release engineer shortened it twice into its opposite, "Stop unversioned ... storage").
SETTABLE = ("branch", "worktree", "pr", "base", "merge_commit", "churn", "stacked_on", "title")
# What a role session may set: the release engineer records the PR it opened and the churn its preflight measured.
# The rest are the orchestrator's and unit-run.py's: a role resetting `base` to HEAD would empty every gate's diff.
ROLE_SETTABLE = ("pr", "churn")
# Not a gate script: the waiver name for leaving merge under a review that requests changes.
REVIEW_VERDICT = "review-verdict"
CRITIC_CLEAR = "critic-clear"  # the plan gate whose waiver is bound to the critic's findings


class Refused(Exception):
    pass


def budget(key, default):
    """params.json budgets.<key> ($DELIVERY_PARAMS, else config/params.json), or default when it is not set."""
    value = (support.params().get("budgets") or {}).get(key)
    return default if value is None else value


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def state_path(task_dir):
    return os.path.join(task_dir, "state.json")


class Locked(support.FileLock):
    """Exclusive lock on the task dir for the read-modify-write of state.json."""

    def __init__(self, task_dir):
        super().__init__(os.path.join(task_dir, "state.lock"))


def load(task_dir):
    with open(state_path(task_dir)) as fh:
        state = json.load(fh)
    errors, _ = validate("state", state)
    if errors:
        raise Refused("state.json is invalid; it was not written by this script:\n  " + "\n  ".join(errors))
    return state


def save(task_dir, state, bump=True):
    if bump:
        rc.bump(state)
    errors, drift = validate("state", state)
    if errors or drift:
        raise Refused("refusing to write an invalid state:\n  " + "\n  ".join(errors + drift))
    fd, tmp = tempfile.mkstemp(dir=task_dir, prefix=".state.", suffix=".json")
    with os.fdopen(fd, "w") as fh:
        json.dump(state, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, state_path(task_dir))


def open_for_write(a, decision=False, lease=True):
    """The task record, for a write: migrated, not leased to another holder, computed from its current version when
    the caller names it (always, for a decision, once params state.require_expected_version is set), and with any
    intent a stopped session left behind finished first."""
    state = load(a.task_dir)
    who = rc.holder(getattr(a, "holder", None))
    try:
        rc.require_migrated(state, a.task_dir, "state.json")
        if lease:
            rc.check_lease(state, who)
        expected = getattr(a, "expect_version", None)
        if decision and expected is None and rc.require_expected_version():
            raise rc.Conflict("--expect-version is required (params state.require_expected_version): read the "
                              "record with `transition.py show` and pass the version it prints")
        rc.check_version(state, expected)
    except rc.Conflict as e:
        raise Refused(str(e))
    if state.get("in_flight"):
        recover_in_flight(a.task_dir, state)
    rc.renew(state, who)
    return state


def recover_in_flight(task_dir, state):
    """Finish the intent a stopped session left in in_flight (under the lock). An advance writes its move and its
    intent together, so finishing it is only its tracker update, which is idempotent: forward only, from the
    status the tracker holds now."""
    inf = state["in_flight"]
    if inf["transition"] != "advance":
        raise Refused(f"in_flight {inf['transition']} ({inf['event']}, since {inf['started_at']}) was left behind and "
                      "transition.py cannot finish it: ask the human")
    sync_issue(task_dir, state)
    rc.clear(state, inf["event"])
    save(task_dir, state)
    print(f"RECOVERED {inf['event']}: the {inf['transition']} was recorded; its tracker update is finished")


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


def settle_worktree(unit):
    """Refused unless the unit's worktree is on its branch with no gate running in it; one a stopped gate left at the
    base is put back first. The gates' records name the worktree's HEAD, so it must be the unit's."""
    wt = unit.get("worktree")
    try:
        said = tree_hold.settle(wt)
    except tree_hold.Busy:
        raise Refused(f"unit {unit['id']}: a gate still runs in {wt}: wait for it, or stop it")
    except tree_hold.Stranded as e:
        raise Refused(f"unit {unit['id']}: {e}")
    if said:
        print(said)
    off = tree_hold.on_branch(wt, unit.get("branch"))
    if off:
        raise Refused(f"unit {unit['id']}: {off}")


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


def conditional():
    """{gate: trigger} of the conditional gates, or {} while gates.json conditional.on is false."""
    with open(GATES_CONFIG) as fh:
        cond = json.load(fh).get("conditional") or {}
    return {k: v for k, v in cond.items() if not k.startswith("_") and k != "on"} if cond.get("on") else {}


def critic_findings(task_dir):
    """(sha256 of critic/findings.json, the plan sha256 it reviewed); (None, None) when there is none to read."""
    try:
        with open(os.path.join(task_dir, "critic", "findings.json"), "rb") as fh:
            raw = fh.read()
        return hashlib.sha256(raw).hexdigest(), json.loads(raw).get("plan_sha256")
    except (OSError, ValueError, AttributeError):
        return None, None


def critic_waiver_holds(w, task_dir, state):
    """A critic-clear waiver answers the findings the human was asked about: another critic run is judged again, and
    so is a re-plan the critic has not read (iss-17: a waiver of the first plan's F-1 cleared every later version).
    While planning, an edit after that review keeps it. `standing`: the human's answer covered later plans too. One
    recorded before waivers were bound names no findings and holds only while planning."""
    if w.get("standing"):
        return True
    planning = state["stage"] != "units"
    if not w.get("critic_findings"):
        return planning
    findings, reviewed = critic_findings(task_dir)
    return w["critic_findings"] == findings and (planning or reviewed == state["plan"]["sha256"])


def run_gate(name, task_dir, state, unit):
    """Return (result, detail) for one gate."""
    bound = {"holds": lambda w: critic_waiver_holds(w, task_dir, state)} if name == CRITIC_CLEAR else {}
    w = clearance.waiver_for(state, name, unit["id"] if unit else None, head_of(unit), **bound)
    if w:
        return "waived", f"waived by {w['by']}: {w['reason']}"
    result, detail = judge_gate(name, task_dir, state, unit)
    lapsed = result == "fail" and bound and clearance.waiver_for(state, name, None, None)
    if lapsed:
        detail += (f" (the waiver of {lapsed['at']} by {lapsed['by']} answered an earlier critic review: "
                   f"{lapsed['reason'][:300]}. If that answer covered later plans, record it again with --standing; "
                   "otherwise fix the finding or ask again)")
    return result, detail


DETAIL_CHARS = 1500


def problem_lines(lines):
    """A failing gate's problems on one line. When they do not fit, the least indented lines come first (each
    problem, then its reason, then the output quoted under it) and long lines are cut, so no problem hides another."""
    text = " | ".join(lines)
    if len(text) <= DETAIL_CHARS:
        return text
    lines = sorted(lines, key=lambda line: min(len(line) - len(line.lstrip()), 4))
    return " | ".join(line if len(line) <= 300 else line[:300] + "..." for line in lines)[:DETAIL_CHARS]


def save_gate_output(name, task_dir, unit, out):
    """Keep everything a gate that did not pass printed; the path, or None when it cannot be written."""
    where = os.path.join(task_dir, "units", unit["id"], "runs") if unit else os.path.join(task_dir, "runs")
    path = os.path.join(where, f"gate-{name}-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}.log")
    try:
        os.makedirs(where, exist_ok=True)
        with open(path, "w") as fh:
            fh.write(out.stdout + (f"\n--- stderr\n{out.stderr}" if out.stderr.strip() else ""))
    except OSError:
        return None
    return path


def judge_gate(name, task_dir, state, unit):
    """run_gate for a gate no waiver settles."""
    b = builtin(name, task_dir, state, unit)
    if b:
        return b
    trigger = conditional().get(name)
    if trigger and unit:
        # A conditional gate runs only when its stage's trigger fires; the skip is recorded with its reason.
        import triggers
        try:
            on, why = triggers.fired(trigger, task_dir, unit["id"])
        except triggers.Uncomputable as e:
            return "uncomputable", f"trigger {trigger}: {e}"
        if not on:
            return "skipped", f"trigger {trigger} absent: {'; '.join(why)[:400]}"
    exe = next((p for p in (os.path.join(GATES_DIR, name + ext) for ext in ("", ".py", ".sh"))
                if os.path.isfile(p) and os.access(p, os.X_OK)), None)
    if not exe:
        return "uncomputable", f"no gate script {name} in {GATES_DIR}"
    with open(GATES_CONFIG) as fh:
        timeout = json.load(fh).get("timeouts", {}).get(name, GATE_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        return "uncomputable", f"gates.json timeouts.{name} is not a positive number of seconds"
    cmd = [exe, "--task-dir", task_dir] + (["--unit", unit["id"]] if unit else [])
    # Its tests wait out a proof before the gate's own time limit starts, and before it holds the worktree.
    turn = run_slot.beside_no_proof(f"{name} gate {os.path.basename(task_dir)} {unit['id']}") \
        if name in COMMIT_ONLY and unit else contextlib.nullcontext()
    try:
        with turn:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=support.test_env("gate"))
    except subprocess.TimeoutExpired:
        return "uncomputable", f"timed out after {timeout}s"
    except OSError as e:
        return "uncomputable", str(e)
    lines = out.stdout.strip().splitlines() or out.stderr.strip().splitlines() or [""]
    tail = lines[-1][:500]
    if out.returncode == 1 and len(lines) > 1 and re.fullmatch(r"\d+ problem\(s\)", lines[-1]):
        # A failing gate's last line is only its count: the record and the REFUSED line carry the problems.
        tail = f"{lines[-1]}: {problem_lines(lines[:-1])}"
    if out.returncode != 0:
        log = save_gate_output(name, task_dir, unit, out)
        tail += f" (whole output: {log})" if log else ""
    return {0: "pass", 1: "fail"}.get(out.returncode, "uncomputable"), tail


# Gates whose answer depends only on the unit's commit (the tree), not on files the roles write beside it.
COMMIT_ONLY = {"quality"}
SETTLED = {}  # {(gate, unit, commit): (result, detail)} of the gates this command ran outside the lock


class RunUnlocked(Exception):
    """A commit-only gate is due and has not run: main() runs it without the task's lock, then the command again."""

    def __init__(self, name, state, unit, commit):
        super().__init__(name)
        self.name, self.state, self.unit, self.commit = name, state, unit, commit


def without_lock(cmd, a):
    """cmd(a), with the gates in COMMIT_ONLY run while no lock is held: their tests take many minutes, and every other
    unit of the task would wait on them to record anything. The command starts over afterwards, so all it checks is read
    again; a version it was given moves on with the record as long as its own unit did not change."""
    SETTLED.clear()
    while True:
        try:
            return cmd(a)
        except RunUnlocked as due:
            uid, before = due.unit["id"], json.dumps(unit_of(load(a.task_dir), due.unit["id"]))
            SETTLED[(due.name, uid, due.commit)] = run_gate(due.name, a.task_dir, due.state, due.unit)
            state = load(a.task_dir)
            if a.expect_version is not None and json.dumps(unit_of(state, uid)) == before:
                a.expect_version = state["version"]


def passed_here(name, unit, commit):
    """The unit's record of a commit-only gate that passed at this very commit, or None: its answer cannot have changed
    (ISS-5 U3 re-ran the whole quality gate, 8 minutes, on a retried move whose only failure was another gate)."""
    last = ((unit or {}).get("gates") or {}).get(name) or {}
    ok = name in COMMIT_ONLY and commit and last.get("result") == "pass" and same_sha(last.get("commit") or "", commit)
    return last if ok else None


def trusted_gates(state):
    """Refused when the gates or their config would come from the change under test: the task's repository or a
    unit worktree (a gate script a unit edits never judges that unit)."""
    roots = [u["worktree"] for u in state.get("units", []) if u.get("worktree")]
    repo = state.get("repo_root")
    if repo and os.path.isdir(os.path.join(repo, ".git")):
        roots.append(repo)
    roots.append(os.path.expanduser("~/.cache/delivery/worktrees"))
    for what, path in (("DELIVERY_GATES_DIR", GATES_DIR), ("DELIVERY_GATES_CONFIG", GATES_CONFIG)):
        real = os.path.realpath(path)
        for root in roots:
            r = os.path.realpath(root)
            if real == r or real.startswith(r + os.sep):
                raise Refused(f"{what} {path} is inside {root}: gates run only from the plugin, never from the "
                              "change under test")


def run_gates(names, task_dir, state, unit):
    """Run each enforced gate; return ({name: gate_record}, failures, not_enforced)."""
    trusted_gates(state)
    with open(GATES_CONFIG) as fh:
        cfg = json.load(fh)
    enabled, shadow = cfg["enabled"], cfg.get("shadow") or []
    commit = head_of(unit)
    records, failures, skipped = {}, [], []
    for name in names:
        if unit and name in COMMIT_ONLY and name in enabled and name not in shadow \
                and not passed_here(name, unit, commit) and (name, unit["id"], commit) not in SETTLED:
            raise RunUnlocked(name, state, unit, commit)
    for name in names:
        if name in shadow:
            # Shadow: run and log, never block or record on the unit (gates.json _shadow).
            result, detail = run_gate(name, task_dir, state, unit)
            with open(os.path.join(task_dir, "shadow-gates.jsonl"), "a") as fh:
                fh.write(json.dumps({"at": now(), "unit": (unit or {}).get("id"), "gate": name, "commit": commit,
                                     "result": result, "detail": str(detail)[:400]}) + "\n")
            continue
        if name not in enabled:
            skipped.append(name)
            continue
        last = passed_here(name, unit, commit)
        if last:
            records[name] = dict(last, detail=f"reused: passed at this commit {last.get('at')}: {last.get('detail')}"
                                 if not str(last.get("detail", "")).startswith("reused") else last["detail"])
            continue
        result, detail = SETTLED.get((name, (unit or {}).get("id"), commit)) or run_gate(name, task_dir, state, unit)
        records[name] = {"result": result, "commit": commit, "at": now(), "detail": detail}
        if result not in ("pass", "waived", "skipped"):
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
    try:
        asked, item = veto_screens.outline_asked(task_dir, state)
    except veto_screens.Rejected as e:
        raise Refused(f"plan -> units: cannot tell whether the outline was asked: {e}")
    if not asked:
        root = os.path.dirname(os.path.abspath(task_dir))
        raise Refused(f"plan -> units: the plan outline has not reached the operator ({item}); run "
                      f"`scripts/question-digest.py --root {root} --wake-id <wake> --task-dir {task_dir}` and ask its digest (the outline "
                      "is for veto: asking is enough, no answer is awaited), then advance")


def reviewed_patch(task_dir, uid):
    """(patch, None) from the unit's review.json, or (None, why) when it cannot be read. The patch is its verbatim
    `patch_hash` (`sha256:...`); a legacy review's `patch_id` is recorded as it is, and merge-verify compares each
    kind only with its own kind."""
    path = os.path.join(task_dir, "units", uid, "review.json")
    try:
        with open(path) as fh:
            doc = json.load(fh)
        patch = doc.get("patch_hash") or doc.get("patch_id")
    except FileNotFoundError:
        return None, f"no {path}: the review that passed is not recorded"
    except (ValueError, AttributeError) as e:
        return None, f"{path} is unreadable: {e}"
    if not isinstance(patch, str) or not patch.strip():
        return None, f"{path} has no patch_hash"
    return patch, None


def unit_doc(task_dir, uid, kind):
    """A unit's review.json, triage.json or responses.json, valid against its schema, or Refused: a unit is not
    routed blind."""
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


def responses_of(task_dir, uid, review):
    """The unit's responses.json, which must answer `review`; None when there is none."""
    if not os.path.exists(os.path.join(task_dir, "units", uid, "responses.json")):
        return None
    responses = unit_doc(task_dir, uid, "responses")
    if not same_sha(responses["review_commit"], review["commit"]):
        raise Refused(f"units/{uid}/responses.json answers review {responses['review_commit'][:12]}, not the current "
                      f"{review['commit'][:12]}: the implementer answers the current review first")
    return responses


def triage_routes(task_dir, uid):
    """(statuses a triaged unit may move to, why): routing.triage_routes over its records."""
    review = unit_doc(task_dir, uid, "review")
    triage = unit_doc(task_dir, uid, "triage")
    accepted = routing.accepted_findings(review, responses_of(task_dir, uid, review))
    return routing.triage_routes(review, triage, accepted, lambda: polishes(task_dir, uid))


def polish_routes(task_dir, uid):
    """(statuses a polished unit may move to, why): routing.polish_routes over its records."""
    review = unit_doc(task_dir, uid, "review")
    triage = unit_doc(task_dir, uid, "triage")
    return routing.polish_routes(review, triage, read_json_if(
        os.path.join(task_dir, "units", uid, "evidence-refresh.json")) or {})


def merge_routes(task_dir, uid, unit):
    """(statuses a unit at merge may move to, why): routing.merge_routes over its records and HEAD."""
    review = unit_doc(task_dir, uid, "review")
    head = head_of(unit)
    try:
        triage = unit_doc(task_dir, uid, "triage")
    except Refused:
        triage = None
    d = os.path.join(task_dir, "units", uid)
    return routing.merge_routes(review, head, triage, unit.get("pr"),
                                read_json_if(os.path.join(d, "push-refusal.json")) or {},
                                read_json_if(os.path.join(d, "local-failure.json")) or {},
                                read_json_if(os.path.join(d, "evidence-refresh.json")) or {})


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
        f"operator may waive it: ask in the digest, and on their yes record `transition.py waive --gate {REVIEW_VERDICT} "
        f"--unit {uid} --by <who> --reason <what they approved>`")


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
                      "unit goes on")


def hygiene_skip(task_dir, uid, unit):
    """build -> review skips hygiene only when its trigger is absent; the reason, or Refused."""
    if not conditional():
        raise Refused(f"unit {uid}: build -> review skips hygiene, and conditional stages are off "
                      "(gates.json conditional.on); go through hygiene")
    import triggers
    try:
        on, why = triggers.fired("hygiene", task_dir, uid)
    except triggers.Uncomputable as e:
        raise Refused(f"unit {uid}: build -> review skips hygiene only when its trigger is absent, and it "
                      f"cannot be computed ({e}); go through hygiene")
    if on:
        raise Refused(f"unit {uid}: build -> review refused: the hygiene trigger fired ({'; '.join(why)[:300]}); "
                      "go through hygiene")
    return f"hygiene skipped: trigger absent: {'; '.join(why)[:400]}"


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
        cap = budget("max_units_in_review", MAX_UNITS_IN_REVIEW)
        in_review = [u["id"] for u in state["units"] if u["status"] in IN_REVIEW]
        if len(in_review) >= cap:
            raise Refused(f"unit {uid} may not start: {len(in_review)} unit(s) are between build and merge "
                          f"({', '.join(in_review)}), the most budgets.max_units_in_review allows ({cap}); "
                          "start it when one of them merges")
        brief_matches_plan(task_dir, state, uid)
        unit.pop("rebrief_needed", None)
    elif unit.get("rebrief_needed"):  # a unit in work, re-planned after a gate returned it
        brief_matches_plan(task_dir, state, uid)
        unit.pop("rebrief_needed")
    settle_worktree(unit)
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
    skip_note = hygiene_skip(task_dir, uid, unit) if (cur, to) == ("build", "review") else None
    waiver = merge_verdict_waiver(task_dir, state, uid) if cur == "merge" else None
    step_gates = gate_names("steps", cur)
    if cur == "triage" and to in ("merge", "polish") and "acceptance-reconcile" in gate_names("steps", "review"):
        # Leaving review lets a flagged unmet criterion through to rework; nothing unmet goes toward merge.
        step_gates = list(step_gates) + ["acceptance-reconcile"]
    if cur == "hygiene":
        # The test engineer may commit (ISS-12 U1): the build gates passed at the commit before it.
        step_gates = list(step_gates) + [g for g in stale_gates(unit, "build") if g not in step_gates]
    cond = conditional() if skip_note else {}
    if skip_note:
        # A hygiene gate that does not hang on the trigger (removal-scope) still runs, here: the push and PR guards
        # need every enabled hygiene gate recorded at HEAD, and skipping hygiene skips the test engineer, not it.
        step_gates = list(step_gates) + [g for g in gate_names("steps", "hygiene")
                                         if cond.get(g) != "hygiene" and g not in step_gates]
    records, failures, skipped = run_gates(step_gates, task_dir, state, unit)
    if skip_note:
        # The hygiene gates that hang on the trigger are recorded skipped at this commit, so the pre-push checks
        # (every enabled hygiene gate recorded at HEAD) read why they did not run; tamper-check ran at build.
        for g in ["step:hygiene"] + [g for g in gate_names("steps", "hygiene") if cond.get(g) == "hygiene"]:
            records[g] = {"result": "skipped", "commit": head_of(unit), "at": now(), "detail": skip_note}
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
    if not failures and cur == "merged" and not unit.get("merge_commit") and unit.get("pr"):
        # merge-verify passed: the PR merged onto main. Record its merge commit, which the re-plan reads (ISS-6
        # U6: plan-run.py refused for want of merge_commit), from GitHub's own answer, not the gate's prose.
        repo = unit.get("worktree") if os.path.isdir(unit.get("worktree") or "") else state.get("repo_root")
        view, _ = facts.pr_merge_view(unit["pr"], repo) if repo else (None, None)
        mc = ((view or {}).get("mergeCommit") or {}).get("oid")
        if mc:
            p = subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "-q", mc + "^{commit}"],
                               capture_output=True, text=True)
            if p.returncode == 0:
                unit["merge_commit"] = p.stdout.strip()
    return cur, records, failures, skipped


def cmd_rebased(a):
    """Record a finished rebase of a unit at merge or polish: the new base, and the unit at polish, whose exit gates
    and review then judge the rebased commits. At polish because its gates may need a newer base than it has (ISS-19
    U2: cut before `pnpm tests-for`, it could neither leave polish nor be rebased). Everything is read from git (branch_facts); nothing is taken from the
    caller."""
    with Locked(a.task_dir):
        state = open_for_write(a, decision=True)
        unit = unit_of(state, a.unit)
        wt, old = unit.get("worktree"), unit.get("base")
        cur = unit["status"]
        if cur not in ("merge", "polish"):
            raise Refused(f"unit {a.unit} is {cur}: a unit is rebased at merge or polish")
        if not wt or not old or not head_of(unit):
            raise Refused(f"unit {a.unit} has no worktree or no base")
        if facts.rebase_in_progress(wt):
            raise Refused(f"unit {a.unit}: a rebase is still in progress in {wt}")
        if facts.uncommitted(wt):
            raise Refused(f"unit {a.unit}: the worktree has uncommitted changes")
        parent = unit.get("stacked_on") and unit_of(state, unit["stacked_on"])
        target = "origin/" + stacking.rebase_target(parent, support.plugin_params()["repo"]["default_branch"])
        code, base = facts.fork_point(wt, target)
        if code:
            raise Refused(f"unit {a.unit}: no merge base with {target}")
        if base == old:
            raise Refused(f"unit {a.unit}: HEAD still forks from {target} at its recorded base {old[:12]}: not rebased")
        if not parent and not facts.contains(wt, old, base):
            raise Refused(f"unit {a.unit}: the new base {base[:12]} does not contain the recorded base {old[:12]}")
        if facts.merge_commits(wt, base):
            raise Refused(f"unit {a.unit}: the branch holds a merge commit: rebase it, do not merge main in")
        if facts.commit_count(wt, base) == "0":
            raise Refused(f"unit {a.unit}: no commit left over {target}")
        unit.update(base=base, head=head_of(unit), status="polish")
        state["history"].append({"at": now(), "unit": a.unit, "from": cur, "to": "polish", "gates": {}})
        save(a.task_dir, state)
    print(f"OK {a.unit} {cur} -> polish: rebased {old[:12]} -> {base[:12]}; next the build gates, then the "
          "reviewer (only what the rebase changed)")


def cmd_init(a):
    os.makedirs(a.task_dir, exist_ok=True)
    if os.path.exists(state_path(a.task_dir)):
        raise Refused("state.json already exists")
    state = {
        "schema_version": 1, "version": 0, "lease": None, "in_flight": None, "events": [],
        "task_id": a.task_id, "repo_root": os.path.abspath(a.repo_root),
        "source": a.source or [], "track": a.track, "track_floor": a.track, "stage": "intake",
        "status": "active", "records_relied_on": [], "units": [], "stage_gates": {},
        "plan": {"path": None, "slug": None, "version": None, "sha256": None},
        "scope_widenings": [], "open_questions": 0, "approvals": [], "waivers": [], "turns_used": 0,
        "history": [{"at": now(), "unit": None, "from": "none", "to": "intake", "gates": {}}],
    }
    with Locked(a.task_dir):
        save(a.task_dir, state)
    print(f"OK {a.task_id} intake track={a.track}")


def split_from(state, uid, source, depends_on):
    """The record that `uid` is cut out of `source`: the commit its built work stands at, read from its worktree and
    kept by a ref of its own, so neither the source's next commits nor a rebase loses it."""
    src = unit_of(state, source)
    if not unit_records.returned_to_planner(src):
        raise Refused(f"unit {source} is {src['status']}, and no gate returned it to the planner: --split-from cuts only "
                      "a unit in work that scope-check or size-budget sent back")
    if source not in depends_on:
        raise Refused(f"{uid} takes over work of {source}: it must depend on it (--depends-on {source})")
    settle_worktree(src)
    wt, commit = src.get("worktree"), head_of(src)
    if not commit or not src.get("base"):
        raise Refused(f"unit {source} has no worktree or base: nothing was built to split")
    dirty = subprocess.run(["git", "-C", wt, "status", "--porcelain"], capture_output=True, text=True)
    if dirty.returncode or dirty.stdout.strip():
        raise Refused(f"unit {source} has uncommitted changes in {wt}: a split hands over a commit")
    earlier = next((u["split_from"] for u in state["units"] if (u.get("split_from") or {}).get("unit") == source), None)
    if earlier and earlier["commit"] != commit:
        # The source has already given a part up: its HEAD no longer holds the whole of what was built.
        print(f"NOTE {source} was split before at {earlier['commit'][:12]}; {uid} is cut from {commit[:12]}")
    ref = f"refs/delivery/{state['task_id'].lower()}/{uid.lower()}-split-from"
    kept = subprocess.run(["git", "-C", wt, "update-ref", ref, commit], capture_output=True, text=True)
    if kept.returncode:
        raise Refused(f"cannot keep {commit[:12]} as {ref}: {kept.stderr.strip()[:200]}")
    return {"unit": source, "commit": commit, "base": src["base"]}


def cmd_add_unit(a):
    with Locked(a.task_dir):
        state = open_for_write(a)
        if state["stage"] not in ("intake", "plan", "investigate", "units"):
            raise Refused(f"units are added during planning, not in stage {state['stage']}")
        if any(u["id"] == a.id for u in state["units"]):
            raise Refused(f"unit {a.id} exists")
        for d in a.depends_on or []:
            unit_of(state, d)
        unit = {
            "id": a.id, "title": a.title, "status": "planned", "depends_on": a.depends_on or [],
            "parked_from": None, "branch": None, "worktree": None, "pr": None, "base": None, "head": None,
            "reviewed_patch": None, "merge_commit": None, "churn": 0, "rework_rounds": 0, "gates": {}}
        if a.split_from:
            unit["split_from"] = split_from(state, a.id, a.split_from, unit["depends_on"])
        state["units"].append(unit)
        save(a.task_dir, state)
    print(f"OK unit {a.id} planned")


def cmd_set_unit(a):
    if a.field not in SETTABLE:
        raise Refused(f"field must be one of {SETTABLE}")
    role = os.environ.get("DELIVERY_ROLE")
    if role and a.field not in ROLE_SETTABLE:
        raise Refused(f"a {role} session may set only {ROLE_SETTABLE}; {a.field} is the orchestrator's")
    value = a.value
    if a.field == "churn":
        if not a.value.isdigit():
            raise Refused(f"churn is a count of lines, not {a.value!r}")
        value = int(a.value)
    with Locked(a.task_dir):
        state = open_for_write(a)
        unit_of(state, a.unit)[a.field] = value
        save(a.task_dir, state)
    print(f"OK unit {a.unit} {a.field}={a.value}")


def cmd_set_plan(a):
    if bool(a.path) == bool(a.slug):
        raise Refused("give exactly one of --path or --slug")
    if a.path:
        with open(a.path, encoding="utf-8") as fh:
            plan = {"path": os.path.abspath(a.path), "slug": None, "version": None,
                    "sha256": hashlib.sha256(fh.read().encode()).hexdigest()}
    else:
        import closedloop
        _, version, sha = closedloop.Client().content(a.slug)
        plan = {"path": None, "slug": a.slug, "version": version, "sha256": sha}
    with Locked(a.task_dir):
        state = open_for_write(a)
        if state["stage"] not in ("intake", "requirements", "plan", "investigate"):
            raise Refused(f"the plan is set during planning, not in stage {state['stage']}")
        state["plan"] = plan
        save(a.task_dir, state)
    print(f"OK plan {plan['slug'] or plan['path']} sha256={plan['sha256'][:12]}")


def cmd_plan_revised(a):
    """Record a re-plan made in stage units: the plan gates must pass on the new version, then every planned
    unit must be re-briefed from it before it starts."""
    with Locked(a.task_dir):
        state = open_for_write(a, decision=True)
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
            text, version, sha = closedloop.Client().content(old["slug"])
            if (version, sha) != (a.version, a.sha256):
                raise Refused(f"{old['slug']} is v{version} sha256 {sha[:12]} in ClosedLoop, not v{a.version} "
                              f"{a.sha256[:12]}")
        else:
            plan["path"] = os.path.abspath(a.path) if a.path else old["path"]
            with open(plan["path"], encoding="utf-8") as fh:
                text = fh.read()
            sha = hashlib.sha256(text.encode()).hexdigest()
            if sha != a.sha256:
                raise Refused(f"{plan['path']} has sha256 {sha[:12]}, not {a.sha256[:12]}")
        # A planned unit's dependencies follow the new plan's `Depends on` (ISS-10: v2 moved U3 behind a new U6,
        # and the record kept U3 behind U2 only). A dependency on a unit the record lacks is refused: add-unit first.
        import plan as plan_md
        known = {u["id"] for u in state["units"]}
        deps = {}
        for pu in plan_md.units(text):
            unknown = sorted(set(pu["depends_on"]) - known - {pu["id"]})
            if unknown:
                raise Refused(f"plan v{a.version}: {pu['id']} depends on {', '.join(unknown)}, which the record does "
                              "not have: add-unit it first")
            deps[pu["id"]] = [d for d in pu["depends_on"] if d != pu["id"]]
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
        rebrief = [] if failures else [u["id"] for u in state["units"]
                                       if u["status"] == "planned" or unit_records.returned_to_planner(u)]
        if failures:
            state["plan"] = old
        moved = []
        for u in state["units"]:
            if u["id"] in rebrief:
                u["rebrief_needed"] = True
                if u["status"] == "planned" and u["id"] in deps and deps[u["id"]] != (u.get("depends_on") or []):
                    moved.append(f"{u['id']} depends on {', '.join(deps[u['id']]) or 'nothing'} (was "
                                 f"{', '.join(u.get('depends_on') or []) or 'nothing'})")
                    u["depends_on"] = deps[u["id"]]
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
    for m in moved:
        print(f"DEPENDS {m}")
    print(f"OK plan v{a.version} sha256={a.sha256[:12]}; rebrief before starting: {', '.join(rebrief) or 'none'}")
    return 0


def cmd_approve_record(a):
    import closedloop
    doc = closedloop.Client().call("get-document", documentId=a.slug)
    if doc.get("status") != "APPROVED":
        raise Refused(f"{a.slug} is {doc.get('status')} in ClosedLoop, not APPROVED")
    approver = (doc.get("approver") or {}).get("email") or doc.get("approverId") or "closedloop"
    with Locked(a.task_dir):
        state = open_for_write(a)
        what = f"{a.slug}@v{doc['latestVersion']}"
        if not any(ap["what"].startswith(a.slug + "@") for ap in state["approvals"]):
            state["approvals"].append({"what": what, "by": approver, "at": now()})
        if a.slug not in state["records_relied_on"]:
            state["records_relied_on"].append(a.slug)
        save(a.task_dir, state)
    print(f"OK {what} approved by {approver}")


def cmd_sync_status(a):
    """Bring the task's ClosedLoop issues, status and text, up to where the task is (every advance does this itself)."""
    sync_issue(a.task_dir, load(a.task_dir))
    return 0


def cmd_advance(a):
    with Locked(a.task_dir):
        state = open_for_write(a, decision=True)
        if rc.seen(state, a.event):
            print(f"OK already processed {a.event}: nothing applied twice")
            return 0
        if a.unit:
            cur, records, failures, skipped = advance_unit(a.task_dir, state, a.unit, a.to)
        else:
            cur, records, failures, skipped = advance_stage(a.task_dir, state, a.to)
        for name in skipped:
            print(f"NOT ENFORCED {name}")
        for name, r in records.items():
            print(f"GATE {name} {r['result']} {r['detail']}")
        event = a.event or f"{state['task_id']}:{a.unit or 'task'}:{cur}->{a.to}:v{state['version']}"
        if not failures:
            if a.unit:
                unit_of(state, a.unit)["status"] = a.to
            else:
                state["stage"] = a.to
            # The move and the intent to update the tracker are one write; the intent is cleared once it is done.
            rc.begin(state, event, "advance", unit=a.unit, frm=cur, to=a.to)
            if a.event:
                rc.mark(state, a.event)
        state["history"].append({"at": now(), "unit": a.unit, "from": cur,
                                 "to": a.to if not failures else cur,
                                 "gates": {k: v["result"] for k, v in records.items()}})
        save(a.task_dir, state)
    if failures:
        print(f"REFUSED {a.unit or 'task'} {cur} -> {a.to}")
        for f in failures:
            print(f"  {f}")
        return 1
    print(f"OK {a.unit or 'task'} {cur} -> {a.to} (version {state['version']})")
    finish_advance(a.task_dir, event)
    if a.unit and a.to == "reconciled":
        measure_units(a.task_dir)
    if not a.unit and a.to == "closed":
        report_prds(a.task_dir, state)
    return 0


def report_prds(task_dir, state):
    """How much of the closed task's PRD is left (reconcile.py). A record that cannot be read is printed, and the
    advance stands."""
    try:
        for line in reconcile.progress(task_dir, state):
            print(line)
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"PRD PROGRESS UNKNOWN {type(e).__name__}: {e}")


def finish_advance(task_dir, event):
    """The advance is recorded with its intent: update the tracker, then clear the intent. A session stopped between
    the two leaves the intent for the next write to finish (recover_in_flight)."""
    sync_issue(task_dir, load(task_dir))
    with Locked(task_dir):
        state = load(task_dir)
        if (state.get("in_flight") or {}).get("event") == event:
            rc.clear(state, event)
            save(task_dir, state)


def measure_units(task_dir):
    """Keep what the merged units took and caught (measure.py), while their records and commits still exist. It is
    bookkeeping: whatever goes wrong is printed and the advance stands; the next collect tries the unit again."""
    if os.environ.get("DELIVERY_CLOSEDLOOP_SYNC", "1") == "0":
        return  # a test or a dry run: nothing outside the record is read or written
    cmd = [sys.executable, os.path.join(HERE, "measure.py"), "collect", "--root",
           os.path.dirname(os.path.abspath(task_dir))]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=MEASURE_TIMEOUT)
        print(p.stdout.strip() if p.returncode == 0 else f"NOT MEASURED {p.stderr.strip()[-300:]}")
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"NOT MEASURED {e}")


def cmd_recheck(a):
    """Run, at HEAD, the gates of a unit at merge that were recorded at an earlier commit, and any other that keeps it
    from being clear there: one that did not pass, or was enabled when the unit was past its step (ISS-38 U1).
    Moves nothing."""
    with Locked(a.task_dir):
        state = open_for_write(a)
        unit = unit_of(state, a.unit)
        if unit["status"] != "merge":
            raise Refused(f"unit {a.unit} is at {unit['status']}: recheck is for a unit at merge")
        settle_worktree(unit)
        if not same_sha(unit_doc(a.task_dir, a.unit, "review")["commit"], head_of(unit)):
            raise Refused(f"unit {a.unit}: HEAD is not the reviewed commit; new commits go through polish")
        names = stale_gates(unit, "build", "hygiene", "review")
        names += [g for g in clearance.owed(unit, head_of(unit)) if g not in names]
        records, failures, _ = run_gates(names, a.task_dir, state, unit)
        unit["gates"].update(records)
        state["history"].append({"at": now(), "unit": a.unit, "from": "merge", "to": "merge",
                                 "gates": {k: v["result"] for k, v in records.items()}})
        save(a.task_dir, state)
    for name, r in records.items():
        print(f"GATE {name} {r['result']} {r['detail']}")
    print(f"{'REFUSED' if failures else 'OK'} {a.unit} recheck: {len(records)} gate(s) run at HEAD")
    return 1 if failures else 0


def rework_limit(state, uid):
    """budgets.rework_rounds, plus one round for each the human granted the unit (`allow-rework`, kept as a waiver)."""
    granted = sum(1 for w in state["waivers"] if w["gate"] == REWORK_GRANT and w["unit"] == uid)
    return budget("rework_rounds", REWORK_LIMIT) + granted


def cmd_allow_rework(a):
    """The human's answer to a rework-limit escalation: one more round for a unit that used its rounds and whose
    triage routes only to rework. The orchestrator records it on the human's word; a role session may not."""
    role = os.environ.get("DELIVERY_ROLE")
    if role:
        raise Refused(f"allow-rework records the human's answer; a {role} session may not run it")
    with Locked(a.task_dir):
        state = open_for_write(a)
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


HUMAN_MERGE_FROM = ("review", "triage", "rework", "polish", "merge")


def cmd_human_merged(a):
    """Record that the human merged a unit's PR before the loop's merge route reached it (ISS-10 U3: merged from
    polish, with a 2-line test-only fix the operator chose not to have re-reviewed). The merge is the human's act
    and the authority; every fact comes from GitHub and git, not the caller: the PR is MERGED, its merge commit is
    on origin/<default branch>, and its head is the unit worktree's HEAD. History records the files that changed
    after the last review, and merge-verify is waived at that head only, by whoever GitHub says merged it, so
    merged -> reconciled does not refuse the unreviewed interdiff. A review that covers the merged head records its
    patch as reviewed_patch instead, which merge-verify then checks. A role session may not run it."""
    role = os.environ.get("DELIVERY_ROLE")
    if role:
        raise Refused(f"human-merged records the human's merge; a {role} session may not run it")
    with Locked(a.task_dir):
        state = open_for_write(a, decision=True)
        unit = unit_of(state, a.unit)
        cur = unit["status"]
        if cur not in HUMAN_MERGE_FROM:
            raise Refused(f"unit {a.unit} is {cur}: human-merged records a PR merged while the unit was at one of "
                          f"{', '.join(HUMAN_MERGE_FROM)}")
        if cur == "merge":
            allowed, why = merge_routes(a.task_dir, a.unit, unit)
            if "merged" in allowed:
                raise Refused(f"unit {a.unit} may advance --to merged ({why}): use that")
        if not unit.get("pr"):
            raise Refused(f"unit {a.unit} has no PR recorded")
        wt = unit.get("worktree")
        if not wt or not os.path.isdir(wt):
            raise Refused(f"unit {a.unit} has no worktree on disk to compare with the merged head")
        view, err = facts.pr_merge_view(unit["pr"], wt)
        if not view:
            raise Refused(f"gh pr view {unit['pr']}: {err}")
        if view.get("state") != "MERGED":
            raise Refused(f"PR {unit['pr']} is {view.get('state')}, not MERGED")
        mc, pr_head = (view.get("mergeCommit") or {}).get("oid"), view.get("headRefOid") or ""
        by = (view.get("mergedBy") or {}).get("login") or "the human"
        head = head_of(unit) or ""
        if not same_sha(pr_head, head):
            raise Refused(f"PR {unit['pr']} merged at head {pr_head[:12]}, the worktree is at {head[:12]}: the record "
                          "would describe another commit")
        branch = support.plugin_params()["repo"]["default_branch"]
        on, err = facts.on_remote_branch(wt, mc, branch)
        if not on:
            raise Refused(f"merge commit {str(mc)[:12]} is not on origin/{branch}: {err}")
        reviewed = (read_json_if(os.path.join(a.task_dir, "units", a.unit, "review.json")) or {}).get("commit")
        unreviewed = []
        if reviewed and not same_sha(reviewed, head):
            changed = facts.changed_files(wt, reviewed, head)
            unreviewed = changed if changed is not None else ["(the interdiff could not be read)"]
        note = f"merged by {by} at {cur}; " + (
            "no review was recorded" if not reviewed else
            f"unreviewed after {str(reviewed)[:12]}: {', '.join(unreviewed)}" if unreviewed else
            "the review covers the merged head")
        # merge-verify compares the merge with reviewed_patch: a covering review's patch, else the waiver answers it.
        patch, why = reviewed_patch(a.task_dir, a.unit) if reviewed and not unreviewed else (None, None)
        if why:
            note += f", but its patch cannot be read ({why})"
        unit.update(status="merged", merge_commit=mc, head=head)
        if patch:
            unit["reviewed_patch"] = patch
        else:
            state["waivers"].append({"gate": "merge-verify", "unit": a.unit, "by": f"{by} (merged the PR)",
                                     "reason": f"{note}. {a.reason}", "at": now(), "commit": head})
        event = f"{state['task_id']}:{a.unit}:{cur}->merged:human:v{state['version']}"
        rc.begin(state, event, "advance", unit=a.unit, frm=cur, to="merged")
        state["history"].append({"at": now(), "unit": a.unit, "from": cur, "to": "merged", "gates": {},
                                 "human_merge": {"by": by, "merge_commit": mc, "unreviewed": unreviewed,
                                                 "reason": a.reason}})
        save(a.task_dir, state)
    print(f"OK {a.unit} {cur} -> merged ({note})")
    finish_advance(a.task_dir, event)
    return 0


def cmd_waive(a):
    """The human's waiver, recorded by the orchestrator on their answer to its question (`--by` who said yes,
    `--reason` what they were asked and answered), like allow-rework. A role session may not record one. It needed a
    terminal before, and the operator had to run commands by hand for a one-line approval."""
    role = os.environ.get("DELIVERY_ROLE")
    if role:
        raise Refused(f"a waiver records the human's answer; a {role} session may not run it")
    with Locked(a.task_dir):
        state = open_for_write(a, lease=False)
        if a.unit:
            unit_of(state, a.unit)
        waiver = {"gate": a.gate, "unit": a.unit, "by": a.by, "reason": a.reason, "at": now()}
        if a.gate.startswith("machinery:"):
            # Every reader compares one exact path for one unit: a pattern was accepted and covered nothing
            # (ISS-39). Brackets are legal in a file name, so only * and ? mark a pattern.
            path = a.gate.split(":", 1)[1]
            if not path or path.endswith("/") or "*" in path or "?" in path:
                raise Refused(f"{a.gate} names no single file, so it would cover nothing: record one waiver for each "
                              "file the human was asked about (machinery:<path from the repository root>)")
            if not a.unit:
                raise Refused(f"{a.gate} covers one unit's change: name the unit")
        if a.gate.startswith("rebuttal:"):
            # Finding ids restart every round: the human's side settles the finding of the review they were asked
            # about, the unit's review.json now, and no later round's finding of the same id.
            if not a.unit:
                raise Refused(f"{a.gate} settles one unit's finding: name the unit")
            waiver["review_commit"] = unit_doc(a.task_dir, a.unit, "review")["commit"]
        if a.standing and a.gate != CRITIC_CLEAR:
            raise Refused(f"--standing is for {CRITIC_CLEAR}: any other waiver already has its own scope")
        if a.standing:
            waiver["standing"] = True
        elif a.gate == CRITIC_CLEAR:
            waiver["critic_findings"], _ = critic_findings(a.task_dir)
            if not waiver["critic_findings"]:
                raise Refused("no critic/findings.json to waive: run the critic first (--standing only when the "
                              "human's answer covers later plans)")
        state["waivers"].append(waiver)
        save(a.task_dir, state)
    print(f"OK waived {a.gate}")


def cmd_amend_requirement(a):
    """Write the human's ruling into the ticket's requirements (amend.py). No critic, planner or plan gate runs."""
    role = os.environ.get("DELIVERY_ROLE")
    if role:
        raise Refused(f"amend-requirement records the human's ruling; a {role} session may not run it")
    if len(a.old) != len(a.new):
        raise Refused("each --old needs its --new")
    with Locked(a.task_dir):
        state = open_for_write(a)
        try:
            path = amend.amend(a.task_dir, state, a.issue, [{"old": o, "new": n} for o, n in zip(a.old, a.new)],
                               a.by, a.ruling, now())
        except amend.Refused as e:
            raise Refused(str(e))
        sync_issue_text(a.task_dir, state)
        live = amend.published(a.task_dir, a.issue, path)
    print(f"OK {a.issue} amended; " + ("published to ClosedLoop" if live else
          "NOT PUBLISHED to ClosedLoop: `transition.py sync-status` tries again, as does the next advance"))
    print("The plan and its reviews stand: run no critic or planner for this. Each unit's next role is told.")


def contestable():
    with open(GATES_CONFIG) as fh:
        return json.load(fh).get("contestable") or []


def widened_files(task_dir, unit):
    """The recorded scope widenings the unit's change uses at HEAD, sorted."""
    path = os.path.join(task_dir, "units", unit["id"], "verdict.json")
    try:
        with open(path) as fh:
            rows = {w["path"] for w in json.load(fh)["scope_widenings"] if w["reason"].strip()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise Refused(f"units/{unit['id']}/verdict.json: cannot read the widenings the grant covers: {e!r}")
    out = subprocess.run(["git", "-C", unit["worktree"], "diff", "--name-only", "--no-renames", "-z",
                          f"{unit.get('base')}...HEAD"], capture_output=True, text=True)
    if out.returncode != 0:
        raise Refused(f"unit {unit['id']}: cannot list its changed files: {out.stderr.strip()[:300]}")
    return sorted(rows & set(out.stdout.split("\0")))


def cmd_grant_contest(a):
    """Record triage's grant of a role's gate contest as a waiver bound to the unit's HEAD: the orchestrator runs it
    after unit-run.py role --role triage --mode contest; a role session may not. A scope-check grant also names the
    widened files, and the gate itself honors it for those at later commits."""
    role = os.environ.get("DELIVERY_ROLE")
    if role:
        raise Refused(f"grant-contest records triage's ruling for the orchestrator; a {role} session may not run it")
    if a.gate not in contestable():
        raise Refused(f"{a.gate} is not contestable (gates.json contestable): only the human waives it")
    with Locked(a.task_dir):
        state = open_for_write(a)
        unit = unit_of(state, a.unit)
        head = head_of(unit)
        if not head:
            raise Refused(f"unit {a.unit} has no worktree HEAD to bind the grant to")
        d = os.path.join(a.task_dir, "units", a.unit)
        docs = {}
        for kind, name in (("gate_contests", "gate-contests.json"), ("gate_rulings", "gate-rulings.json")):
            try:
                with open(os.path.join(d, name)) as fh:
                    docs[kind] = json.load(fh)
            except (OSError, ValueError) as e:
                raise Refused(f"units/{a.unit}/{name}: {e}")
            errors, _ = validate(kind, docs[kind])
            if errors:
                raise Refused(f"units/{a.unit}/{name} is invalid: {errors[0]}")
        at = lambda doc: [i for i in doc["items"] if i["gate"] == a.gate and head.startswith(i["commit"])]
        if not at(docs["gate_contests"]):
            raise Refused(f"no contest of {a.gate} at HEAD {head[:12]} in units/{a.unit}/gate-contests.json")
        ruling = at(docs["gate_rulings"])
        if not ruling or ruling[-1]["ruling"] != "grant":
            raise Refused(f"triage did not grant the contest of {a.gate} at HEAD {head[:12]}"
                          + (f": it upheld the gate ({ruling[-1]['reason'][:200]})" if ruling else ""))
        waiver = {"gate": a.gate, "unit": a.unit, "by": "triage (contest)", "reason": ruling[-1]["reason"],
                  "at": now(), "commit": head}
        after = "a new commit runs it again"
        if a.gate == "scope-check":
            waiver["paths"] = widened_files(a.task_dir, unit)
            after += f", with these {len(waiver['paths'])} widened file(s) still granted"
        state["waivers"].append(waiver)
        save(a.task_dir, state)
    print(f"OK {a.gate} waived for {a.unit} at {head[:12]} by triage's grant; {after}")


def cmd_set_track(a):
    """Raise the task's track (the orchestrator, on judgment or a track-floor failure). Lowering is refused: going
    below the floor is the human's waiver of track-floor. Units already merged are not reopened."""
    order = ("fix", "change", "capability")
    with Locked(a.task_dir):
        state = open_for_write(a)
        cur = state["track"]
        if cur == "operate" or a.track == "operate":
            raise Refused("operate is not raised into or out of: its fixes re-enter as their own tasks")
        if order.index(a.track) <= order.index(cur):
            raise Refused(f"track {cur} -> {a.track} is not a raise; going below the floor needs the human's "
                          "waiver of track-floor")
        state["track"] = a.track
        state["history"].append({"at": now(), "unit": None, "from": f"track:{cur}", "to": f"track:{a.track}",
                                 "gates": {}})
        save(a.task_dir, state)
    print(f"OK track {cur} -> {a.track}: go on under it (references/orchestrator.md, Track floor); no stage or "
          "merged unit is reopened")
    return 0


def cmd_show(a):
    state = load(a.task_dir)
    print(f"{state['task_id']} track={state['track']} stage={state['stage']} status={state['status']}")
    if rc.migrated(state):
        lease, inf = state["lease"], state["in_flight"]
        print(f"  version={state['version']} lease={lease['holder'] + ' until ' + lease['expires_at'] if lease else '-'} "
              f"in_flight={inf['transition'] + ' ' + inf['event'] if inf else '-'}")
    else:
        print(f"  version=- (not migrated: {rc.migrate_hint(a.task_dir)})")
    for u in state["units"]:
        rebrief = " REBRIEF" if u.get("rebrief_needed") else ""
        print(f"  {u['id']} {u['status']}{rebrief} rework={u['rework_rounds']} pr={u['pr']} {u['title']}")


def record_kind(d):
    if os.path.exists(state_path(d)):
        return "task"
    if os.path.exists(rc.ws_path(d)):
        return "workstream"
    raise Refused(f"{d} holds neither state.json nor workstream.json")


def with_record(d, fn):
    """Apply fn(record) to a task or workstream record under its lock, then write it; returns fn's result."""
    if record_kind(d) == "task":
        with Locked(d):
            state = load(d)
            try:
                rc.require_migrated(state, d, "state.json")
                out = fn(state)
            except rc.Conflict as e:
                raise Refused(str(e))
            save(d, state)
            return out, state["version"]
    with rc.ws_lock(d):
        ws = rc.ws_load(d)
        try:
            rc.require_migrated(ws, d, "workstream.json")
            out = fn(ws)
            rc.ws_save(d, ws)
        except rc.Conflict as e:
            raise Refused(str(e))
        return out, ws["version"]


def cmd_lease(a):
    lease, version = with_record(a.record_dir, lambda r: rc.take_lease(r, rc.holder(a.holder), a.seconds))
    print(f"OK lease {lease['holder']} until {lease['expires_at']} (version {version})")


def cmd_release(a):
    _, version = with_record(a.record_dir, lambda r: rc.release_lease(r, rc.holder(a.holder)))
    print(f"OK lease released (version {version})")


def cmd_recover(a):
    if record_kind(a.task_dir) == "workstream":
        raise Refused(f"{a.task_dir} is a workstream: `arch-run.py recover --dir {a.task_dir}` finishes its intents")
    with Locked(a.task_dir):
        open_for_write(a)  # finishes and records an intent left behind, printing RECOVERED
    print("OK nothing left in flight")


def migrate_one(d, dry):
    """One line on what migrating the record in d does (or would do)."""
    kind = record_kind(d)
    import contextlib
    lock = contextlib.nullcontext() if dry else Locked(d) if kind == "task" else rc.ws_lock(d)
    with lock:
        if kind == "task":
            with open(state_path(d)) as fh:
                rec = json.load(fh)
        else:
            rec = rc.ws_load(d)
        if rc.migrated(rec):
            return f"ok       {d} ({kind}, version {rec['version']})"
        if kind == "task" and rec.get("stage") == "closed":
            return f"left     {d} (task, closed: closed work is left as it is)"
        rc.backfill(rec)
        if kind == "task":
            rec.setdefault("events", [])
            errors, drift = validate("state", rec)
            if errors or drift:
                return f"INVALID  {d} (task): " + "; ".join((errors + drift)[:3])
        if dry:
            return f"would    {d} ({kind}: version 1, lease null, in_flight null)"
        if kind == "task":
            save(d, rec, bump=False)
        else:
            rc.ws_save(d, rec, bump_version=False)
        return f"migrated {d} ({kind}: version 1, lease null, in_flight null)"


def cmd_migrate(a):
    if os.environ.get("DELIVERY_ROLE"):
        raise Refused("a role session may not migrate records")
    dirs = a.record_dirs
    if not dirs:
        root = a.root or support.tasks_root()
        dirs = sorted(os.path.join(root, n) for n in os.listdir(root)
                      if os.path.exists(state_path(os.path.join(root, n)))
                      or os.path.exists(rc.ws_path(os.path.join(root, n))))
    bad = 0
    for d in dirs:
        line = migrate_one(d, a.dry_run)
        bad += line.startswith("INVALID")
        print(line)
    print(f"{'DRY RUN: nothing written; ' if a.dry_run else ''}{len(dirs)} record(s)")
    return 1 if bad else 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("init")
    s.add_argument("task_dir")
    s.add_argument("--task-id", required=True)
    s.add_argument("--track", required=True, choices=TRACKS)
    s.add_argument("--repo-root", required=True)
    s.add_argument("--source", nargs="*")
    s = sub.add_parser("set-track")
    s.add_argument("task_dir")
    s.add_argument("--track", required=True, choices=TRACKS)
    s = sub.add_parser("add-unit")
    s.add_argument("task_dir")
    s.add_argument("--id", required=True)
    s.add_argument("--title", required=True)
    s.add_argument("--depends-on", nargs="*")
    s.add_argument("--split-from", help="the unit in work, returned to the planner, whose built work this one takes over")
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
    s.add_argument("--by", required=True, help="the human who said yes")
    s.add_argument("--reason", required=True, help="what they were asked and answered")
    s.add_argument("--standing", action="store_true",
                   help="critic-clear: the human's answer covered later plans too, not only these findings")
    s = sub.add_parser("amend-requirement")
    s.add_argument("task_dir")
    s.add_argument("--issue", required=True)
    s.add_argument("--old", action="append", required=True, help="words of the issue the ruling changes, exactly")
    s.add_argument("--new", action="append", required=True, help="what they become")
    s.add_argument("--by", required=True, help="the human who ruled")
    s.add_argument("--ruling", required=True, help="the ruling, in their words")
    s = sub.add_parser("grant-contest")
    s.add_argument("task_dir")
    s.add_argument("--unit", required=True)
    s.add_argument("--gate", required=True)
    s = sub.add_parser("allow-rework")
    s.add_argument("task_dir")
    s.add_argument("--unit", required=True)
    s.add_argument("--by", required=True, help="the human who said yes")
    s.add_argument("--reason", required=True, help="what they were told and answered")
    s = sub.add_parser("human-merged")
    s.add_argument("task_dir")
    s.add_argument("--unit", required=True)
    s.add_argument("--reason", required=True, help="what the operator said, or why the loop's route did not reach merge")
    s = sub.add_parser("show")
    s.add_argument("task_dir")
    for name in ("add-unit", "set-unit", "set-plan", "plan-revised", "approve-record", "advance", "rebased",
                 "recheck", "waive", "amend-requirement", "allow-rework", "grant-contest", "human-merged", "set-track"):
        s = sub.choices[name]
        s.add_argument("--expect-version", type=int, help="the record version this request was computed from")
        s.add_argument("--holder", help="the lease holder making the request (default $DELIVERY_LEASE_HOLDER)")
    sub.choices["advance"].add_argument("--event", help="the event id this advance answers; applied once")
    s = sub.add_parser("lease")
    s.add_argument("record_dir")
    s.add_argument("--holder")
    s.add_argument("--seconds", type=int)
    s = sub.add_parser("release")
    s.add_argument("record_dir")
    s.add_argument("--holder")
    s = sub.add_parser("recover")
    s.add_argument("task_dir")
    s.add_argument("--holder")
    s = sub.add_parser("migrate")
    s.add_argument("record_dirs", nargs="*")
    s.add_argument("--root")
    s.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    try:
        return {"init": cmd_init, "add-unit": cmd_add_unit, "set-unit": cmd_set_unit, "set-plan": cmd_set_plan,
                "plan-revised": cmd_plan_revised, "sync-status": cmd_sync_status, "approve-record": cmd_approve_record,
                "advance": lambda a: without_lock(cmd_advance, a),
                "rebased": cmd_rebased, "recheck": lambda a: without_lock(cmd_recheck, a), "allow-rework": cmd_allow_rework,
                "waive": cmd_waive, "amend-requirement": cmd_amend_requirement,
                "grant-contest": cmd_grant_contest, "human-merged": cmd_human_merged, "set-track": cmd_set_track, "show": cmd_show, "lease": cmd_lease, "release": cmd_release,
                "recover": cmd_recover, "migrate": cmd_migrate}[a.cmd](a) or 0
    except Refused as e:
        print(f"REFUSED {e}")
        return 1
    except FileNotFoundError as e:
        print(f"REFUSED {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
