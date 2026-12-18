#!/usr/bin/env python3
"""Step 4.0 probe: can unit worktrees each have their own codebase-memory-mcp index, concurrently?

Usage: worktree-index-probe.py [--repo PATH] [--keep]

Makes two detached worktrees of origin/main under ~/.cache/delivery/probe-wt (outside the main checkout),
commits a probe-only file in B (local, never pushed), and checks concurrent indexing, isolation, querying
while indexing, freshness after a commit, re-index cost and cleanup. Bars: evals/step-4-delivery.md §4.0.
Removes everything it made unless --keep.
"""
import argparse
import json
import os
import shlex
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

PINNED = "0.12.1"
CBM = shlex.split(os.environ.get("CBM", f"npx -y codebase-memory-mcp@{PINNED}"))
HOME = os.path.expanduser("~/.cache/delivery/probe-wt")
CACHE = os.path.join(HOME, "cbm")
ENV = dict(os.environ, CBM_CACHE_DIR=CACHE)
PROBE_FILE = "packages/api/src/probe-worktree-index.ts"


def cbm(tool, args, fmt_json=True):
    t = time.monotonic()
    p = subprocess.run(CBM + ["cli", "--quiet", tool], input=json.dumps(args), env=ENV,
                       capture_output=True, text=True, timeout=1800)
    secs = round(time.monotonic() - t, 1)
    if p.returncode != 0:
        return {"error": p.stderr.strip()[-500:] or p.stdout.strip()[-500:]}, secs
    try:
        return json.loads(p.stdout), secs
    except ValueError:
        return p.stdout, secs


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit_symbol(wt, name):
    path = os.path.join(wt, PROBE_FILE)
    with open(path, "a") as fh:
        fh.write(f"export function {name}(): number {{\n  return {len(name)};\n}}\n")
    git("add", PROBE_FILE, cwd=wt)
    git("-c", "user.name=probe", "-c", "user.email=probe@localhost", "commit", "-q", "-m", f"probe {name}", cwd=wt)


def found(project, name):
    r, secs = cbm("search_graph", {"project": project, "name_pattern": f"^{name}$", "format": "json", "limit": 5})
    return (name in json.dumps(r)), r, secs


def status(project):
    r, _ = cbm("index_status", {"project": project})
    text = r if isinstance(r, str) else json.dumps(r)
    root = next((l.split("root_path: ", 1)[1].strip() for l in text.splitlines() if "root_path: " in l), None)
    return root, text


def du(path):
    return subprocess.run(["du", "-sk", path], capture_output=True, text=True).stdout.split()[0] if os.path.exists(path) else "0"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=os.path.expanduser("~/Dev/product-repo"))
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    if os.path.exists(HOME):
        raise SystemExit(f"{HOME} exists: remove it first (a previous probe did not clean up)")
    os.makedirs(CACHE)
    base = git("rev-parse", "origin/main", cwd=a.repo)
    wts = {k: os.path.join(HOME, f"wt-{k}") for k in "ab"}
    res = {"base": base}
    try:
        for wt in wts.values():
            git("worktree", "add", "--detach", "-q", wt, base, cwd=a.repo)
        commit_symbol(wts["b"], "probeOnlyInB")

        # 1. concurrent index
        with ThreadPoolExecutor(2) as pool:
            out = dict(zip("ab", pool.map(lambda k: cbm("index_repository", {"repo_path": wts[k]}), "ab")))
        proj = {k: (out[k][0].get("project") if isinstance(out[k][0], dict) else None) for k in "ab"}
        res["index"] = {k: {"secs": out[k][1], "project": proj[k],
                            "error": out[k][0].get("error") if isinstance(out[k][0], dict) else None} for k in "ab"}
        roots = {k: status(proj[k])[0] if proj[k] else None for k in "ab"}
        res["concurrent_index"] = all(roots[k] == wts[k] for k in "ab")
        res["roots"] = roots
        res["disk_kb_after_index"] = du(CACHE)

        # 2. isolation
        in_b = found(proj["b"], "probeOnlyInB")[0]
        in_a = found(proj["a"], "probeOnlyInB")[0]
        res["isolation"] = in_b and not in_a
        res["isolation_detail"] = {"in_b": in_b, "in_a": in_a}

        # 3. query B while A re-indexes (A changed so the re-index has work)
        commit_symbol(wts["a"], "probeOnlyInA")
        with ThreadPoolExecutor(2) as pool:
            reidx = pool.submit(cbm, "index_repository", {"repo_path": wts["a"]})
            time.sleep(5)
            q = pool.submit(found, proj["b"], "probeOnlyInB").result()
            r_a = reidx.result()
        res["query_while_indexing"] = {"answered": q[0], "query_secs": q[2], "reindex_a_secs": r_a[1],
                                       "reindex_error": r_a[0].get("error") if isinstance(r_a[0], dict) else None}

        # 4. freshness and re-index cost on B
        commit_symbol(wts["b"], "probeSecondCommitInB")
        before = found(proj["b"], "probeSecondCommitInB")[0]
        r_b, secs = cbm("index_repository", {"repo_path": wts["b"]})
        after = found(proj["b"], "probeSecondCommitInB")[0]
        res["freshness"] = {"stale_before_reindex": not before, "visible_after": after, "reindex_b_secs": secs,
                            "full_index_secs": res["index"]["b"]["secs"]}

        # 5. cleanup
        for k in "ab":
            res.setdefault("delete", {})[k] = str(cbm("delete_project", {"project": proj[k]})[0])[:200]
        res["disk_kb_after_delete"] = du(CACHE)
    finally:
        if not a.keep:
            for wt in wts.values():
                subprocess.run(["git", "worktree", "remove", "--force", wt], cwd=a.repo, capture_output=True)
            shutil.rmtree(HOME, ignore_errors=True)
            res["cleaned"] = not os.path.exists(HOME) and not any(
                w in git("worktree", "list", cwd=a.repo) for w in wts.values())
        print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
