#!/usr/bin/env python3
"""Baseline metrics over gen-1 campaign state.

Usage: baseline-metrics.py [<campaigns_root>] [--json]
Default root: ~/Dev/product-repo/.closedloop-ai/campaigns

Reads campaign.json and the per-chunk phase files the campaign and build
skills write, and prints the measures the delivery plugin must meet or beat.
"""
import glob
import json
import os
import statistics
import sys
from collections import Counter


def load(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def pct(n, d):
    return round(100 * n / d, 1) if d else None


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = args[0] if args else os.path.expanduser("~/Dev/product-repo/.closedloop-ai/campaigns")

    campaigns = [d for d in (load(f) for f in glob.glob(f"{root}/*/campaign.json")) if d]
    chunks = [c for d in campaigns for c in d.get("chunks", [])]
    churn = sorted((c["churn"].get("insertions") or 0) + (c["churn"].get("deletions") or 0)
                   for c in chunks if isinstance(c.get("churn"), dict) and c["churn"])

    reviews = [d for d in (load(f) for f in glob.glob(f"{root}/*/chunks/*.review.json")) if d]
    approved = sum(1 for r in reviews if r.get("verdict") == "APPROVED")
    rereviewed = sum(1 for c in chunks if c.get("rereviewed"))

    resolves = [d for d in (load(f) for f in glob.glob(f"{root}/*/chunks/*.resolve.json")) if d]
    fixed = sum(len(r.get("fixed") or []) for r in resolves)
    pushed = sum(len(r.get("pushed_back") or []) + len(r.get("declined") or []) for r in resolves)

    outcomes = [d for d in (load(f) for f in glob.glob(f"{root}/*/chunks/*.outcome*.json")) if d]
    status = Counter(o.get("status") for o in outcomes)
    first = [d for d in (load(f) for f in glob.glob(f"{root}/*/chunks/*.outcome.json")) if d]
    invalidating = sum(1 for o in first if any(isinstance(x, dict) and x.get("invalidates")
                                               for x in o.get("deviations") or []))

    m = {
        "campaigns": len(campaigns),
        "chunks": len(chunks),
        "reviews": len(reviews),
        "first_pass_approved_pct": pct(approved, len(reviews)),
        "first_pass_approved": f"{approved}/{len(reviews)}",
        "rereviewed_pct": pct(rereviewed, len(reviews)),
        "rereviewed": f"{rereviewed}/{len(reviews)}",
        "accepted_fixes_per_pr": round(fixed / len(resolves), 1) if resolves else None,
        "pushbacks_declines_per_pr": round(pushed / len(resolves), 1) if resolves else None,
        "partial_or_split_pct": pct(status.get("partial", 0) + status.get("split", 0), len(outcomes)),
        "outcome_status": dict(status),
        "deviation_invalidates_pct": pct(invalidating, len(first)),
        "deviation_invalidates": f"{invalidating}/{len(first)}",
        "median_churn_lines": statistics.median(churn) if churn else None,
    }
    if "--json" in sys.argv:
        print(json.dumps(m, indent=2))
    else:
        for k, v in m.items():
            print(f"{k:28} {v}")


if __name__ == "__main__":
    main()
