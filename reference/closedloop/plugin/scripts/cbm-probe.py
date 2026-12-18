#!/usr/bin/env python3
"""Go/no-go probe for codebase-memory-mcp on a TypeScript repository.

Samples exported functions from non-test source files and checks two things
against the graph:
  coverage  - search_graph finds the symbol in its own file
  callers   - trace_path inbound (depth 1, no tests) finds every non-test file
              that imports the symbol by name and calls it

Usage: cbm-probe.py <repo_root> <project> [--sample N] [--seed S]
Needs CBM_CACHE_DIR set to the index location and CBM (env CBM, default
`npx -y codebase-memory-mcp@<pinned>`) on PATH.
"""
import json
import os
import random
import re
import shlex
import subprocess
import sys

PINNED = "0.12.1"
CBM = shlex.split(os.environ.get("CBM", f"npx -y codebase-memory-mcp@{PINNED}"))
TEST = re.compile(r"(test|spec)(-helpers?)?\.[cm]?[tj]sx?$|__tests__/|/test/|/e2e/")
EXPORT_FN = re.compile(r"^export (?:async )?function ([A-Za-z_$][\w$]*)", re.M)


def cbm(tool, args):
    out = subprocess.run(CBM + ["cli", "--quiet", "--json", tool], input=json.dumps(args),
                         capture_output=True, text=True, timeout=300)
    if out.returncode != 0:
        raise RuntimeError(f"{tool} failed: {out.stderr.strip()[:300]}")
    env = json.loads(out.stdout)
    text = "".join(c.get("text", "") for c in env.get("result", env).get("content", []))
    try:
        return json.loads(text)
    except ValueError:
        return text


def caller_qns(trace):
    """Qualified names of every caller row in a trace_path json result."""
    groups = ((trace or {}).get("callers") or {}).get("groups") or [] if isinstance(trace, dict) else []
    for g in groups:
        prefix = g.get("qn_prefix") or ""
        for row in g.get("rows") or []:
            yield f"{prefix}.{row[0]}" if prefix else row[0]


def caller_matches(path, trace):
    """True when a caller row lies in path: its qn is the file's module or inside it."""
    stem = re.sub(r"\.[cm]?[tj]sx?$", "", path)
    stem = re.sub(r"/index$", "", stem)  # index.ts modules are named after their directory
    module = "." + stem.replace("/", ".")
    return any(qn.endswith(module) or (module + ".") in qn + "." for qn in caller_qns(trace))


def qualified_name(result, name):
    """The qualified name of name's definition in a search_graph json result."""
    for g in (result or {}).get("groups") or [] if isinstance(result, dict) else []:
        for row in g.get("rows") or []:
            if row[0] == name:
                return f"{g['qn_prefix']}.{name}" if g.get("qn_prefix") else name
    return name


def git(repo, *a):
    return subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True).stdout


def main():
    repo, project = sys.argv[1], sys.argv[2]
    n = int(sys.argv[sys.argv.index("--sample") + 1]) if "--sample" in sys.argv else 40
    seed = int(sys.argv[sys.argv.index("--seed") + 1]) if "--seed" in sys.argv else 7
    files = [f for f in git(repo, "ls-files", "*.ts", "*.tsx").split() if not TEST.search(f)]
    rng = random.Random(seed)
    rng.shuffle(files)
    picks = []
    for f in files:
        try:
            src = open(os.path.join(repo, f), encoding="utf-8").read()
        except OSError:
            continue
        names = EXPORT_FN.findall(src)
        if names:
            picks.append((f, rng.choice(names)))
        if len(picks) >= n:
            break

    found = 0
    caller_rows = []
    for f, name in picks:
        r = cbm("search_graph", {"project": project, "name_pattern": f"^{re.escape(name)}$",
                                 "file_pattern": f, "format": "json", "limit": 5})
        hit = name in json.dumps(r)
        found += hit
        if not hit:
            print(f"MISS  {f} :: {name}")
            continue
        # Importers by text: non-test files that import the name and call it.
        grep = git(repo, "grep", "-l", "-E", rf"(^|[^A-Za-z0-9_$]){re.escape(name)}\(", "--", "*.ts", "*.tsx")
        users = {u for u in grep.split() if u != f and not TEST.search(u)
                 and re.search(rf"import[^;]*\b{name}\b", open(os.path.join(repo, u), encoding="utf-8").read())}
        t = cbm("trace_path", {"project": project, "function_name": qualified_name(r, name), "direction": "inbound",
                               "depth": 1, "format": "json", "limit": 500})
        seen = {u for u in users if caller_matches(u, t)}
        caller_rows.append((f, name, len(users), len(seen)))
        if users - seen:
            print(f"CALLERS {f} :: {name} graph {len(seen)}/{len(users)} missing {sorted(users - seen)[:3]}")

    total_users = sum(r[2] for r in caller_rows)
    total_seen = sum(r[3] for r in caller_rows)
    print(json.dumps({
        "sampled": len(picks), "symbols_found": found,
        "symbol_coverage": round(found / len(picks), 3) if picks else None,
        "caller_files_text": total_users, "caller_files_graph": total_seen,
        "caller_recall": round(total_seen / total_users, 3) if total_users else None,
    }))


if __name__ == "__main__":
    main()
