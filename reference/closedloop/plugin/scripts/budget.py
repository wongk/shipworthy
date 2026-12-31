#!/usr/bin/env python3
"""budget-check: before every delegation, compare what the work has used with its budgets, and park it at a limit.

Usage:
  budget-check.py --task-dir DIR [--unit U] --role R [--park] [--json]

DIR is a task dir (state.json) or a workstream dir (workstream.json). Measured from the role runs already recorded
(runlog.py): cumulative cost, turns and elapsed time of the unit, the task and its workstream, and how many times
this role already ran on this unit (task-level planning counts as unit `-`). The limits are params.json `limits`.

`limits.enforce` lists the measures that stop work (cost, turns, elapsed, delegations); the others only warn. Exit 0:
within every limit, or over one that only warns (printed as `OVER (report-only)`). Exit 4: over an enforced one. With
--park the work is parked for the digest first: a unit over its own limit through `transition.py advance --unit U --to
parked`; a task over its limit by refusing every launch, its units left where they are. Either way an escalation
naming the scope that is over goes to the task's inbox (subject `<U>:budget` or `task:budget`), unless one is already
open, so the next digest asks the human whether to grant more or stop.

A grant is the human's yes to the digest question, recorded by the orchestrator (`transition.py waive --gate budget
[--unit U] --by <who> --reason R`): each budget waiver on a scope adds one more
allotment, so the effective limit is the limit times (1 + waivers on that scope). A workstream has no waivers yet, so its
limits only warn: nothing could lift them.

The runners call this before every role session (unit-run.py role, plan-run.py and arch-run.py launches).
"""
import argparse
import datetime
import glob
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import runlog  # noqa: E402
from support import params  # noqa: E402

PLUGIN = os.path.dirname(HERE)
EXIT_PARK = 4


def now():
    override = os.environ.get("DELIVERY_NOW")  # tests pin the clock
    if override:
        return runlog.parse_time(override)
    return datetime.datetime.now(datetime.timezone.utc)


def first_at(rec, uid=None, all_events=False):
    """When the work started: the first history event (of the unit, when given)."""
    for h in rec.get("history") or []:
        if all_events or uid is None or h.get("unit") == uid:
            t = runlog.parse_time(h.get("at"))
            if t:
                return t
    return runlog.parse_time(rec.get("created_at"))


def totals(rs):
    return {"cost": round(sum(r["cost"] for r in rs), 2), "turns": sum(r["turns"] for r in rs)}


def workstream_of(task_dir, rec):
    """The workstream dir a task belongs to: a sibling workstream.json whose `tasks` names it, or whose PRD is one
    of the task's sources. None when no workstream records the task."""
    if os.path.exists(os.path.join(task_dir, "workstream.json")):
        return task_dir
    sources = set(rec.get("source") or [])
    for ws_path in glob.glob(os.path.join(os.path.dirname(os.path.abspath(task_dir)), "*", "workstream.json")):
        ws = runlog.read_json(ws_path) or {}
        if rec.get("task_id") in (ws.get("tasks") or []) or ws.get("prd") in sources or \
                rec.get("workstream") == ws.get("prd"):
            return os.path.dirname(ws_path)
    return None


def workstream_dirs(ws_dir):
    """The workstream dir and every task dir it owns (same rule as workstream_of)."""
    ws = runlog.read_json(os.path.join(ws_dir, "workstream.json")) or {}
    out = [ws_dir]
    for st_path in glob.glob(os.path.join(os.path.dirname(os.path.abspath(ws_dir)), "*", "state.json")):
        st = runlog.read_json(st_path) or {}
        if st.get("task_id") in (ws.get("tasks") or []) or ws.get("prd") in (st.get("source") or []) or \
                st.get("workstream") == ws.get("prd"):
            out.append(os.path.dirname(st_path))
    return out


def grants(rec, uid):
    """Budget waivers on this scope (the unit's, or the task's when uid is None)."""
    return sum(1 for w in rec.get("waivers") or [] if w.get("gate") == "budget" and w.get("unit") == uid)


def scaled(limit, units):
    """A task limit is {base, per_unit}: base plus per_unit for each unit in the plan; a number is flat."""
    if isinstance(limit, dict):
        return limit.get("base", 0) + limit.get("per_unit", 0) * max(1, units)
    return limit


def check(task_dir, uid, role, at=None):
    """{'over': [...], 'lines': [...], 'parks': {'unit'|'task': [...]}}: every limit with what has been used against
    it, those over, and of these the enforced ones by the scope a grant must name."""
    lim = params().get("limits") or {}
    rec = runlog.record(task_dir)
    if rec is None:
        raise SystemExit(f"{task_dir}: no state.json or workstream.json")
    at = at or now()
    rs = [r for r in runlog.runs(task_dir) if not r["short_circuit"]]
    lines, over, parks = [], [], {}
    enforced = lim.get("enforce") or []

    def measure(level, scope, name, used, limit, unit_of_measure, grant):
        if limit is None:
            return
        eff = limit * (1 + grant)
        shown = (f"${used:.2f} of ${eff:.2f}" if unit_of_measure == "usd" else
                 f"{used:.1f}h of {eff:g}h" if unit_of_measure == "h" else f"{used} of {eff:g}")
        line = f"{scope} {name}: {shown}" + (f" ({grant} grant(s))" if grant else "")
        if used > eff:
            over.append(line)
            stops = level and name.split()[0] in enforced
            if stops:
                parks.setdefault(level, []).append(line)
            line = ("OVER " if stops else "OVER (report-only) ") + line
        lines.append(line)

    is_ws = os.path.exists(os.path.join(task_dir, "workstream.json"))
    if uid:
        u_rs = [r for r in rs if r["unit"] == uid]
        g = grants(rec, uid)
        ul = lim.get("unit") or {}
        t = totals(u_rs)
        start = first_at(rec, uid)
        measure("unit", f"unit {uid}", "cost", t["cost"], ul.get("cost_usd"), "usd", g)
        measure("unit", f"unit {uid}", "turns", t["turns"], ul.get("turns"), "n", g)
        if start:
            measure("unit", f"unit {uid}", "elapsed", (at - start).total_seconds() / 3600, ul.get("elapsed_hours"), "h", g)
    if not is_ws:
        tl = lim.get("task") or {}
        n_units = len(rec.get("units") or [])
        g = grants(rec, None)
        t = totals(rs)
        start = first_at(rec, all_events=True)
        measure("task", "task", "cost", t["cost"], scaled(tl.get("cost_usd"), n_units), "usd", g)
        measure("task", "task", "turns", t["turns"], scaled(tl.get("turns"), n_units), "n", g)
        if start:
            measure("task", "task", "elapsed", (at - start).total_seconds() / 3600,
                    scaled(tl.get("elapsed_hours"), n_units), "h", g)
    ws_dir = workstream_of(task_dir, rec)
    if ws_dir:
        wl = lim.get("workstream") or {}
        ws_runs = [r for d in workstream_dirs(ws_dir) for r in runlog.runs(d) if not r["short_circuit"]]
        t = totals(ws_runs)
        ws = runlog.record(ws_dir) or {}
        start = first_at(ws, all_events=True)
        name = f"workstream {ws.get('prd') or os.path.basename(ws_dir)}"
        measure(None, name, "cost", t["cost"], wl.get("cost_usd"), "usd", 0)
        measure(None, name, "turns", t["turns"], wl.get("turns"), "n", 0)
        if start:
            measure(None, name, "elapsed", (at - start).total_seconds() / 3600, wl.get("elapsed_hours"), "h", 0)
    cap = lim.get("delegation_cap")
    if cap and role:
        caps = cap if isinstance(cap, dict) else {"default": cap}
        limit = caps.get(role, caps.get("default"))
        done = sum(1 for r in rs if r["unit"] == uid and r["role"] == role)
        measure(None if is_ws else "unit" if uid else "task", f"{role} on {uid or 'the task'}", "delegations (this one included)", done + 1, limit, "n",
                grants(rec, uid) if not is_ws else 0)
    return {"over": over, "lines": lines, "parks": parks}


def park(task_dir, uid, role, over):
    """Park the work for the digest: a unit through transition.py, and an escalation in the task's inbox."""
    if not os.path.exists(os.path.join(task_dir, "state.json")):
        return  # a workstream has no inbox yet: the refused launch and its message are the record
    subject = f"{uid}:budget" if uid else "task:budget"
    if uid:
        st = runlog.record(task_dir)
        unit = next((u for u in st.get("units") or [] if u["id"] == uid), None)
        if unit and unit["status"] != "parked":
            out = subprocess.run([sys.executable, os.path.join(HERE, "transition.py"), "advance", task_dir,
                                  "--unit", uid, "--to", "parked"], capture_output=True, text=True)
            print(f"budget: {(out.stdout.strip() or out.stderr.strip()).splitlines()[-1:]}")
    if glob.glob(os.path.join(task_dir, "inbox", f"*{subject.replace(':', '-')}*.json")):
        return
    scope = f"unit {uid}" if uid else "the task"
    out = subprocess.run([sys.executable, os.path.join(HERE, "question-digest.py"), "add", "--task-dir", task_dir,
                    "--subject", subject,
                    "--question", f"{scope} reached its budget before a {role} run. Grant more, or stop it?",
                    *[x for line in over for x in ("--fact", line)],
                    "--option", f"Grant one more allotment -- the budget waiver lets {scope} use as much again; "
                                f"(on yes, the orchestrator records `transition.py waive --gate budget{' --unit ' + uid if uid else ''}`)",
                    "--option", f"Stop {scope} -- what it finished stays; the rest is abandoned or re-planned",
                    "--recommend", "Read what the runs so far produced before granting more",
                    "--title", f"Grant {scope} more budget, or stop it?", "--blocks", scope,
                    "--default", f"{scope} stays parked"], capture_output=True, text=True)
    print(f"budget: inbox {subject}: {(out.stdout.strip() or out.stderr.strip())[-300:]}")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--task-dir", required=True)
    p.add_argument("--unit")
    p.add_argument("--role")
    p.add_argument("--park", action="store_true", help="when enforcement stops the work, park it for the digest")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    res = check(a.task_dir, a.unit, a.role)
    if a.json:
        print(json.dumps(res, indent=2))
    else:
        for line in res["lines"]:
            print(f"budget: {line}")
    if res["parks"]:
        for level, over in res["parks"].items() if a.park else ():
            park(a.task_dir, a.unit if level == "unit" else None, a.role, over)
        print(f"budget: PARKED: {sum(map(len, res['parks'].values()))} limit(s) reached; the human decides in the digest")
        return EXIT_PARK
    return 0


def gate_launch(task_dir, uid, role):
    """For the runners: run the check before a delegation; exit the runner when the work is parked."""
    code = main(["--task-dir", task_dir, "--role", role, "--park"] + (["--unit", uid] if uid else []))
    if code == EXIT_PARK:
        sys.exit(f"{role}: not launched: {'unit ' + uid + ' or its task' if uid else 'the task'} is over budget and parked "
                 "(budget-check, above); the digest asks the human")


if __name__ == "__main__":
    sys.exit(main())
