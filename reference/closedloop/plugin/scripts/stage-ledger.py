#!/usr/bin/env python3
"""The stage ledger: per stage, the findings it raised and their outcomes, beside what the stage cost and took.

Usage: stage-ledger.py DIR [DIR ...] [--json] [--findings]

DIR is a task dir (state.json) or a workstream dir (workstream.json); several are summed, so one call over every
closed task is the ledger to judge a stage on. Per stage:

  runs, cost, agent time   from the role runs (usage-report.py reads the same records)
  wall time                the delay the stage adds, from the state history
  findings                 finding records raised by the stage (runlog.findings), by outcome: fixed, declined,
                           false positive, duplicate, open, unrecorded
  fixed by severity        the severity of what only this stage found and got fixed (unique actionable defects)
  false-positive rate      false positives over findings with a recorded or derived decision
  $ per fixed              cost over fixed findings

Redundancy (defects a later stage would have caught) is not observable from one run; it needs holdout
comparisons (params `holdout`, scripts/triggers.py). Outcomes marked derived came from what the next revision
did, not from a recorded decision: see runlog.py. `--findings` prints every finding record.
"""
import argparse
import collections
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runlog  # noqa: E402

DECIDED = ("fixed", "declined", "false_positive")


def ledger(dirs):
    stages = collections.OrderedDict()

    def row(stage):
        return stages.setdefault(stage, {"runs": 0, "cost": 0.0, "agent_secs": 0.0, "wall_secs": 0.0,
                                         "findings": 0, "outcomes": {o: 0 for o in runlog.OUTCOMES},
                                         "fixed_by_severity": {}, "derived": 0})
    records = []
    for d in dirs:
        task = os.path.basename(os.path.abspath(d))
        for r in runlog.runs(d):
            s = row(r["stage"])
            s["runs"] += 1
            s["cost"] = round(s["cost"] + r["cost"], 4)
            s["agent_secs"] = round(s["agent_secs"] + r["secs"], 1)
        for (_, step), secs in runlog.wall_seconds(d).items():
            if step in runlog.STAGE_ORDER:
                row(step)["wall_secs"] += round(secs)
        for f in runlog.findings(d):
            f = dict(f, task=task)
            records.append(f)
            s = row(f["stage"])
            s["findings"] += 1
            s["outcomes"][f["outcome"]] += 1
            if f["basis"] == "derived":
                s["derived"] += 1
            if f["outcome"] == "fixed":
                sev = f.get("severity") or "unknown"
                s["fixed_by_severity"][sev] = s["fixed_by_severity"].get(sev, 0) + 1
    for s in stages.values():
        decided = sum(s["outcomes"][o] for o in DECIDED)
        s["false_positive_rate"] = round(s["outcomes"]["false_positive"] / decided, 3) if decided else None
        s["cost_per_fixed"] = round(s["cost"] / s["outcomes"]["fixed"], 2) if s["outcomes"]["fixed"] and s["cost"] else None
    order = {k: i for i, k in enumerate(runlog.STAGE_ORDER)}
    ordered = dict(sorted(stages.items(), key=lambda kv: order.get(kv[0], len(order))))
    return ordered, records


def hours(secs):
    return f"{secs / 3600:.1f}h" if secs else "-"


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("dirs", nargs="+")
    p.add_argument("--json", action="store_true")
    p.add_argument("--findings", action="store_true", help="also print every finding record")
    a = p.parse_args(argv)
    for d in a.dirs:
        if runlog.record(d) is None:
            sys.exit(f"{d}: no state.json or workstream.json")
    stages, records = ledger(a.dirs)
    if a.json:
        print(json.dumps({"stages": stages, "findings": records if a.findings else len(records)}, indent=2))
        return
    print(f"{'stage':<22}{'runs':>5}{'cost':>10}{'agent':>7}{'wall':>7}{'found':>6}{'fixed':>6}{'decl':>5}"
          f"{'f.pos':>6}{'dup':>4}{'open':>5}{'unrec':>6}{'fp%':>5}{'$/fixed':>9}  fixed by severity")
    for name, s in stages.items():
        o = s["outcomes"]
        fp = "-" if s["false_positive_rate"] is None else f"{100 * s['false_positive_rate']:.0f}"
        cpf = "-" if s["cost_per_fixed"] is None else f"${s['cost_per_fixed']:.2f}"
        sev = ", ".join(f"{k} {v}" for k, v in sorted(s["fixed_by_severity"].items())) or "-"
        print(f"{name:<22}{s['runs']:>5}{'$' + format(s['cost'], '.2f'):>10}{hours(s['agent_secs']):>7}"
              f"{hours(s['wall_secs']):>7}{s['findings']:>6}{o['fixed']:>6}{o['declined']:>5}{o['false_positive']:>6}"
              f"{o['duplicate']:>4}{o['open']:>5}{o['unrecorded']:>6}{fp:>5}{cpf:>9}  {sev}")
    derived = sum(s["derived"] for s in stages.values())
    print(f"\n{len(records)} finding record(s); {derived} outcome(s) derived rather than recorded. "
          "Redundancy needs holdout comparisons (not observable from these runs).")
    if a.findings:
        for f in records:
            print(f"{f['task']} {f['id']:<36} {f['stage']:<22} {str(f['severity']):<11} {f['outcome']:<15} "
                  f"{f['basis']}")


if __name__ == "__main__":
    main()
