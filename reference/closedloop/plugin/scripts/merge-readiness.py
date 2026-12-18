#!/usr/bin/env python3
"""Merge per-issue review outputs into one requirements output for the set pass.

Usage: merge-readiness.py --out DIR PART_DIR@KEY [PART_DIR@KEY ...]

Each PART_DIR is a per-issue review's out_dir (readiness.json plus issues/<key>.md) whose ids carry
the issue's prefix (G-<p>-n, Q-<p>-n). The merge is mechanical: each part contributes only the issue
it focused on, and its gaps, questions and coverage rows; sources are unioned. A key two parts both
claim, or an id two parts both use, is refused rather than overwritten.
"""
import argparse
import json
import os
import shutil
import sys


def merge(parts, out):
    merged = None
    seen_keys, seen_ids, sources = set(), set(), {}
    os.makedirs(os.path.join(out, "issues"), exist_ok=True)
    for arg in parts:
        part, _, focus = arg.rpartition("@")
        with open(os.path.join(part, "readiness.json")) as fh:
            r = json.load(fh)
        issues = [i for i in r["issues"] if i["key"] == focus]
        if not issues:
            sys.exit(f"{part}: no issue matches its focus {focus!r}")
        if merged is None:
            merged = {k: r[k] for k in ("task_id", "mode", "base_commit")}
            merged.update(sources=[], summary="", issues=[], coverage=[], gaps=[], assumptions=[], questions=[])
        for s in r["sources"]:
            sources.setdefault(s["slug"], s)
        for i in issues:
            if i["key"] in seen_keys:
                sys.exit(f"{part}: {i['key']} is already claimed by another part")
            seen_keys.add(i["key"])
            shutil.copy(os.path.join(part, i["file"]), os.path.join(out, i["file"]))
            merged["issues"].append(i)
        for kind in ("gaps", "questions"):
            for x in r[kind]:
                if x["id"] in seen_ids:
                    sys.exit(f"{part}: id {x['id']} is already used by another part")
                seen_ids.add(x["id"])
                merged[kind].append(x)
        merged["assumptions"] += [x for x in r["assumptions"] if x["issue"] == focus]
        merged["coverage"] += r["coverage"]
        merged["summary"] += (" " if merged["summary"] else "") + f"{', '.join(i['key'] for i in issues)}: {r['summary']}"
    merged["sources"] = list(sources.values())
    with open(os.path.join(out, "readiness.json"), "w") as fh:
        json.dump(merged, fh, indent=2)
    return merged


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", required=True)
    p.add_argument("parts", nargs="+")
    a = p.parse_args()
    m = merge(a.parts, a.out)
    print(f"merged {len(m['issues'])} issues, {len(m['gaps'])} gaps, {len(m['questions'])} questions into {a.out}")


if __name__ == "__main__":
    main()
