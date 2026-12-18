#!/usr/bin/env python3
"""Turns and models per gen-1 campaign role, from subagent transcripts.

Usage: role-turns.py [<projects_dir>]
Default: ~/.claude/projects/-Users-me-Dev-product-repo

A role is recognised from the subagent's first prompt. A turn is one assistant
message that calls a tool. Prints count, p50, p95 and max turns per role, and
the models seen, to set maxTurns and pin model IDs.
"""
import glob
import json
import os
import sys
from collections import Counter, defaultdict

ROLES = [  # first match wins; patterns are matched against the first prompt
    ("build", ("/build --chunk", "build --chunk", "chunk manifest")),
    ("prune-tests", ("/prune-tests", "prune-tests")),
    ("prune-comments", ("/prune-comments", "prune-comments")),
    ("rereview", ("rereview.json",)),
    ("review", ("/code-review:deep", "code-review:deep", "review.json")),
    ("resolve", ("/resolve", "resolve.json")),
    ("digest", ("digests/", "digest")),
]


def first_prompt(lines):
    for rec in lines:
        if rec.get("type") == "user":
            c = rec.get("message", {}).get("content")
            if isinstance(c, list):
                c = " ".join(x.get("text", "") for x in c if isinstance(x, dict))
            return c or ""
    return ""


def quantile(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else None


def main():
    root = sys.argv[1] if len(sys.argv) > 1 else os.path.expanduser(
        "~/.claude/projects/-Users-me-Dev-product-repo")
    turns = defaultdict(list)
    models = defaultdict(Counter)
    for path in glob.glob(f"{root}/*/subagents/*.jsonl"):
        lines = []
        with open(path, errors="replace") as fh:
            for ln in fh:
                try:
                    lines.append(json.loads(ln))
                except ValueError:
                    pass
        prompt = first_prompt(lines)
        role = next((r for r, pats in ROLES if any(p in prompt for p in pats)), None)
        if not role:
            continue
        n = 0
        for rec in lines:
            msg = rec.get("message") or {}
            if rec.get("type") == "assistant":
                if msg.get("model"):
                    models[role][msg["model"]] += 1
                if any(isinstance(b, dict) and b.get("type") == "tool_use" for b in msg.get("content") or []):
                    n += 1
        turns[role].append(n)
    print(f"{'role':16}{'n':>6}{'p50':>6}{'p95':>6}{'max':>6}  models")
    for role, _ in ROLES:
        xs = turns.get(role) or []
        if xs:
            top = ", ".join(f"{m} {c}" for m, c in models[role].most_common(3))
            print(f"{role:16}{len(xs):>6}{quantile(xs, .5):>6}{quantile(xs, .95):>6}{max(xs):>6}  {top}")


if __name__ == "__main__":
    main()
