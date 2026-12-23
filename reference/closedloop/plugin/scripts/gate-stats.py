#!/usr/bin/env python3
"""How each gate behaves across the delivery root's tasks: what it checked, refused and was waived on, enforced and in
shadow (gates.json `shadow`, logged to <task>/shadow-gates.jsonl). A gate is worth its cost while it refuses work
that was then fixed: a fail at one commit followed by a pass at a later one. One that stops refusing anything on
a new model is a candidate to move to shadow, and one that stays clean in shadow there, to retire.

    gate-stats.py --root <repo>/.closedloop-ai/delivery [--json]
"""
import argparse
import collections
import glob
import json
import os


def result_of(r):
    return r.get("result") if isinstance(r, dict) else r


def stats(root):
    rows = collections.defaultdict(lambda: collections.Counter())
    for path in sorted(glob.glob(os.path.join(root, "*", "state.json"))):
        try:
            with open(path) as fh:
                st = json.load(fh)
        except (OSError, ValueError):
            continue
        seen = collections.defaultdict(list)  # (unit, gate) -> results in order
        for h in st.get("history") or []:
            for g, r in (h.get("gates") or {}).items():
                res = result_of(r)
                rows[g]["runs"] += 1
                rows[g][res or "?"] += 1
                seen[(h.get("unit"), g)].append(res)
        # units[].gates is not counted: every write of it is followed by a history entry carrying the same results.
        for w in st.get("waivers") or []:
            rows[w["gate"]]["waivers"] += 1
        for (unit, g), results in seen.items():
            if "fail" in results and "pass" in results[results.index("fail"):]:
                rows[g]["caught"] += 1
        log = os.path.join(os.path.dirname(path), "shadow-gates.jsonl")
        if os.path.exists(log):
            with open(log) as fh:
                for line in fh:
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    rows[e["gate"]]["shadow_runs"] += 1
                    if e.get("result") == "fail":
                        rows[e["gate"]]["shadow_fails"] += 1
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", required=True)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    rows = stats(a.root)
    if a.json:
        print(json.dumps({g: dict(c) for g, c in sorted(rows.items())}, indent=2))
        return
    cols = ("runs", "fail", "caught", "waivers", "uncomputable", "shadow_runs", "shadow_fails")
    print("gate".ljust(22) + "".join(c.rjust(14) for c in cols))
    for g, c in sorted(rows.items(), key=lambda kv: (-kv[1]["fail"], kv[0])):
        print(g.ljust(22) + "".join(str(c.get(k, 0)).rjust(14) for k in cols))


if __name__ == "__main__":
    main()
