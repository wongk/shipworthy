#!/usr/bin/env python3
"""Render the operator's one-screen readiness outline from a requirements output.

Usage: readiness-outline.py --task-dir DIR [--all]

Questions first, then the assumptions users would notice, grouped by issue, each as its user impact
and basis. Assumptions users would not notice are counted, not listed, unless --all.
"""
import argparse
import json
import os


def render(r, show_low=False):
    titles = {i["key"]: i["title"] for i in r["issues"]}
    open_q = [q for q in r["questions"] if q.get("answer") is None]
    high = [a for a in r["assumptions"] if a["impact"] == "high"]
    low = [a for a in r["assumptions"] if a["impact"] == "low"]
    srcs = ", ".join(f"{s['slug']} v{s['version']}" for s in r["sources"] if not s["slug"].startswith("NEW-"))
    out = [f"# Readiness: {len(r['issues'])} issues from {srcs}",
           "", f"{len(open_q)} questions, {len(high)} assumptions to check.", ""]
    if open_q:
        out += ["## Questions", ""]
        for n, q in enumerate(open_q, 1):
            out += [f"{n}. **{q['issue']}: {q['text']}**",
                    f"   - Users: {q['why']}",
                    *[f"   - Option: {o}" for o in q["options"]],
                    f"   - Recommended: {q['recommendation']}",
                    f"   - If unanswered: {q['default']}"]
        out.append("")
    shown = high + (low if show_low else [])
    if shown:
        out += ["## Assumptions to check (veto any by id)", ""]
        for key in [i["key"] for i in r["issues"]]:
            mine = [a for a in shown if a["issue"] == key]
            if mine:
                out.append(f"**{key}: {titles[key]}**")
                out += [f"- {a['id']}: {a['user_impact']} _({a['basis']})_" for a in mine]
                out.append("")
    if low and not show_low:
        out.append(f"Not listed: {len(low)} assumptions that users would not notice or that keep today's behaviour "
                   "(`--all` shows them).")
    return "\n".join(out).rstrip() + "\n"


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--task-dir", required=True)
    p.add_argument("--all", action="store_true")
    a = p.parse_args()
    with open(os.path.join(a.task_dir, "requirements", "readiness.json")) as fh:
        print(render(json.load(fh), a.all), end="")


if __name__ == "__main__":
    main()
