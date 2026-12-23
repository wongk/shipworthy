#!/usr/bin/env python3
"""Turns, tokens, elapsed time and cost per unit and per stage, from the role runs a task or workstream recorded.

Usage: usage-report.py DIR [DIR ...] [--by unit|stage|role|unit-stage] [--json]

DIR is a task dir (state.json) or a workstream dir (workstream.json). Each role run's session result gives its
cost, turns, tokens and agent time (duration_ms); the state history gives wall time, the delay each stage adds
(time from entering a stage or step to leaving it, summed over every entry). Run after each unit, and over a whole
task at close. `--by unit-stage` (the default) prints one row per unit and stage, then a total per stage and per
unit; the JSON output carries all four rollups.

Runs are counted from the run records, not from the raw transcripts: the session result already sums its
transcript, and the runners keep every result beside its meta.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runlog  # noqa: E402

FIELDS = ("runs", "turns", "tokens", "cost", "agent_secs", "wall_secs")


def empty():
    return {k: 0 for k in FIELDS}


def add(acc, r):
    acc["runs"] += 1
    acc["turns"] += r["turns"]
    acc["tokens"] += r["tokens"]
    acc["cost"] = round(acc["cost"] + r["cost"], 4)
    acc["agent_secs"] = round(acc["agent_secs"] + r["secs"], 1)


# The unit step (state history) each run stage spends its wall time in.
STEP_STAGE = {"build": "build", "hygiene": "hygiene", "review": "review", "triage": "triage", "rework": "rework",
              "polish": "polish", "merge": "merge", "requirements": "requirements", "plan": "plan",
              "intake": "intake", "units": "units", "investigate": "investigate", "close": "close"}


def report(dirs):
    """{'unit_stage': {...}, 'stage': {...}, 'unit': {...}, 'role': {...}, 'total': {...}} over every dir."""
    by = {"unit_stage": {}, "stage": {}, "unit": {}, "role": {}}
    total = empty()
    for d in dirs:
        task = os.path.basename(os.path.abspath(d))
        for r in runlog.runs(d):
            unit = f"{task}/{r['unit'] or '-'}"
            for key, k in (("unit_stage", f"{unit} {r['stage']}"), ("stage", r["stage"]), ("unit", unit),
                           ("role", r["role"])):
                add(by[key].setdefault(k, empty()), r)
            add(total, r)
        for (uid, step), secs in runlog.wall_seconds(d).items():
            stage = STEP_STAGE.get(step)
            if not stage:
                continue
            unit = f"{task}/{uid or '-'}"
            by["stage"].setdefault(stage, empty())["wall_secs"] += round(secs)
            by["unit_stage"].setdefault(f"{unit} {stage}", empty())["wall_secs"] += round(secs)
            by["unit"].setdefault(unit, empty())["wall_secs"] += round(secs)
            total["wall_secs"] += round(secs)
    return dict(by, total=total)


def hours(secs):
    return f"{secs / 3600:.1f}h" if secs else "-"


def table(rows, title):
    print(f"{title:<34}{'runs':>6}{'turns':>7}{'Mtok':>8}{'cost':>10}{'agent':>8}{'wall':>8}")
    for k, v in rows:
        if not v["runs"] and not v["wall_secs"]:
            continue
        print(f"{k:<34}{v['runs']:>6}{v['turns']:>7}{v['tokens'] / 1e6:>8.1f}{'$' + format(v['cost'], '.2f'):>10}"
              f"{hours(v['agent_secs']):>8}{hours(v['wall_secs']):>8}")


def order(stage):
    return runlog.STAGE_ORDER.index(stage) if stage in runlog.STAGE_ORDER else len(runlog.STAGE_ORDER)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("dirs", nargs="+")
    p.add_argument("--by", choices=("unit", "stage", "role", "unit-stage"), default="unit-stage")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    for d in a.dirs:
        if runlog.record(d) is None:
            sys.exit(f"{d}: no state.json or workstream.json")
    rep = report(a.dirs)
    if a.json:
        print(json.dumps(rep, indent=2, sort_keys=True))
        return
    if a.by in ("unit-stage", "unit"):
        if a.by == "unit-stage":
            table(sorted(rep["unit_stage"].items(), key=lambda kv: (kv[0].split()[0], order(kv[0].split()[1]))),
                  "unit stage")
            print()
        table(sorted(rep["unit"].items()), "unit")
        print()
    if a.by in ("unit-stage", "stage"):
        table(sorted(rep["stage"].items(), key=lambda kv: order(kv[0])), "stage")
        print()
    if a.by == "role":
        table(sorted(rep["role"].items()), "role")
        print()
    table([("total", rep["total"])], "")


if __name__ == "__main__":
    main()
