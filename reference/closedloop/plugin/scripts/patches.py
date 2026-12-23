"""What a unit's change is, byte for byte, and what it depends on.

`patch_hash` is the verbatim identity of a reviewed patch (Revision 5.1: the Review gate records a verbatim hash of
the patch, never a patch id, which ignores whitespace and line numbers). `change_id`/`same_change` say whether a
rebased branch adds and removes the same lines; `only_rebased` also accepts git's own merge of the reviewed change
into the new base. Either carries a review over a rebase; `automatic_merge` is what a rebase that needed more than git
is compared with. `dependencies` and `drift` say whether changes on the base touched what a unit depends on.

CLI: `patches.py hash --worktree WT --base SHA [--commit SHA]` prints the patch hash the reviewer records.
"""
import argparse
import hashlib
import os
import posixpath
import re
import subprocess
import sys

HASH_PREFIX = "sha256:"
# The verbatim patch: every byte git prints for base...commit, with full blob ids and binary content, so two
# patches hash alike only when their text, context and line numbers are identical.
VERBATIM = ("diff", "--no-color", "--no-ext-diff", "--no-renames", "--full-index", "--binary")


def is_hash(value):
    """True for a Revision 5.1 patch hash; False for a legacy patch id (40 hex digits) or anything else."""
    return isinstance(value, str) and value.startswith(HASH_PREFIX) and len(value) == len(HASH_PREFIX) + 64


def verbatim(wt, rev_range):
    p = subprocess.run(["git", "-C", wt, *VERBATIM, rev_range], capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(f"git diff {rev_range}: {p.stderr.decode(errors='replace').strip()[:300]}")
    return p.stdout


def hash_bytes(diff):
    return HASH_PREFIX + hashlib.sha256(diff).hexdigest()


def patch_hash(wt, base, commit):
    """The verbatim hash of `git diff base...commit`. An empty diff raises: there is nothing to review."""
    diff = verbatim(wt, f"{base}...{commit}")
    if not diff.strip():
        raise RuntimeError(f"empty diff {base[:12]}...{commit[:12]}: nothing to review")
    return hash_bytes(diff)


def change_id(wt, base, commit):
    """A patch id of `base...commit` with no context lines: line numbers and the lines around each hunk do not
    count, so a rebase onto a moved main keeps it while any change to what the branch adds or removes does not."""
    diff = subprocess.run(["git", "-C", wt, "diff", "-U0", "--no-color", "--no-ext-diff", f"{base}...{commit}"],
                          capture_output=True, check=True).stdout
    # --verbatim keeps whitespace: a rebase that only reindents what the branch adds is a different change.
    out = subprocess.run(["git", "-C", wt, "patch-id", "--verbatim"], input=diff, capture_output=True,
                         check=True).stdout.split()
    return out[0].decode() if out else ""


def same_change(wt, old_base, old_commit, new_base, new_commit):
    try:
        a, b = change_id(wt, old_base, old_commit), change_id(wt, new_base, new_commit)
    except subprocess.CalledProcessError:
        return False
    return bool(a) and a == b


def automatic_merge(wt, old_base, old_commit, new_base):
    """(tree, clean): git's own merge of the change old_base..old_commit into new_base, with conflict markers where it
    could not decide. `git diff <tree> HEAD` is then what a rebased branch holds beyond that: conflict resolutions,
    repairs and later commits."""
    p = subprocess.run(["git", "-C", wt, "merge-tree", "--write-tree", f"--merge-base={old_base}", new_base,
                        old_commit], capture_output=True, text=True)
    tree = p.stdout.split("\n", 1)[0].strip()
    if p.returncode not in (0, 1) or not tree:
        raise RuntimeError(f"git merge-tree of {old_commit[:12]} onto {new_base[:12]}: {p.stderr.strip()[:300]}")
    return tree, p.returncode == 0


def only_rebased(wt, old_base, old_commit, new_base, new_commit):
    """True when new_commit is the change old_base..old_commit moved to new_base and nothing else: the same lines, or
    exactly what git's own merge makes of it (main already held some of them)."""
    if same_change(wt, old_base, old_commit, new_base, new_commit):
        return True
    try:
        tree, clean = automatic_merge(wt, old_base, old_commit, new_base)
    except RuntimeError:
        return False
    head = subprocess.run(["git", "-C", wt, "rev-parse", f"{new_commit}^{{tree}}"], capture_output=True, text=True)
    return clean and head.returncode == 0 and head.stdout.strip() == tree


def change_lines(diff):
    """{path: the added and removed lines, verbatim and in order} of a diff: hunk positions, context and index
    lines dropped, whitespace kept. Two diffs with equal change_lines make the same edit to the same files."""
    files, cur = {}, None
    for line in diff.decode("utf-8", "replace").split("\n"):
        m = re.match(r"diff --git a/(.*) b/(.*)$", line)
        if m:
            cur = m.group(2)
            files[cur] = []
        elif cur is None or line.startswith(("index ", "@@", "--- ", "+++ ")):
            continue
        elif line.startswith(("+", "-")) or line.startswith(("new file", "deleted file", "old mode", "new mode",
                                                              "Binary files", "GIT binary patch")):
            files[cur].append(line)
    return files


# Import specifiers that name a file relative to the importer. Bare package names and aliases do not resolve
# here; the brief's read_first and the review's depends_on carry those.
RELATIVE_IMPORT = re.compile(r"""(?:\bfrom\s+|\bimport\s*\(?\s*|\brequire\(\s*|\bexport\s+[^'"]*?\bfrom\s+)['"](\.{1,2}/[^'"]+)['"]""")
RESOLVE = ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", "/index.ts", "/index.tsx",
           "/index.js", "/index.mjs")
CODE = re.compile(r"\.(?:[cm]?[jt]sx?)$")


def files_at(wt, commit):
    p = subprocess.run(["git", "-C", wt, "ls-tree", "-r", "--name-only", commit], capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"git ls-tree {commit[:12]}: {p.stderr.strip()[:300]}")
    return set(p.stdout.splitlines())


def show(wt, commit, path):
    p = subprocess.run(["git", "-C", wt, "show", f"{commit}:{path}"], capture_output=True)
    return p.stdout.decode("utf-8", "replace") if p.returncode == 0 else ""


def changed_files(wt, a, b, three_dot=True):
    rng = f"{a}...{b}" if three_dot else f"{a}..{b}"
    p = subprocess.run(["git", "-C", wt, "diff", "--name-only", "--no-renames", rng], capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"git diff --name-only {rng}: {p.stderr.strip()[:300]}")
    return set(p.stdout.splitlines())


def dependencies(wt, base, commit, extra=()):
    """The repo-relative files a unit depends on: the files its change touches, the files those import by a
    relative specifier (resolved at `commit`), and `extra` (the brief's read_first, the review's depends_on)."""
    touched = changed_files(wt, base, commit)
    tree = files_at(wt, commit)
    deps = set(touched) | {e for e in extra if e}
    for path in sorted(touched):
        if not CODE.search(path) or path not in tree:
            continue
        here = posixpath.dirname(path)
        for spec in RELATIVE_IMPORT.findall(show(wt, commit, path)):
            stem = posixpath.normpath(posixpath.join(here, spec))
            for suffix in RESOLVE:
                if stem + suffix in tree:
                    deps.add(stem + suffix)
                    break
    return deps


def drift(wt, reviewed_base, target, deps):
    """The dependency files changed on `target` since `reviewed_base` (sorted). Empty when the base did not move
    or moved only elsewhere."""
    if reviewed_base == target:
        return []
    return sorted(changed_files(wt, reviewed_base, target, three_dot=False) & set(deps))


def glob_re(glob):
    """fnmatch-style glob where `*` and `?` stay inside one path segment and `**` crosses directories
    (the same reading as scope-check)."""
    out, i = "", 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif glob.startswith("**", i):
            out, i = out + ".*", i + 2
        elif glob[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif glob[i] == "?":
            out, i = out + "[^/]", i + 1
        else:  # `[` and `]` are literal: Next.js route segments ([orgSlug]) are paths, not character classes
            out, i = out + re.escape(glob[i]), i + 1
    return re.compile(out + r"\Z")


def churn(wt, base, generated=()):
    """(counted, excluded) lines of churn of `base...HEAD`: insertions plus deletions per file (git diff --numstat),
    deleted files not counted, nor files matching a `generated` glob (generated code, lockfiles). Binary files
    count zero."""
    p = subprocess.run(["git", "-C", wt, "diff", "--numstat", "--no-renames", "--diff-filter=d", f"{base}...HEAD"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"git diff --numstat {base[:12]}...HEAD: {p.stderr.strip()[:300]}")
    pats = [glob_re(g) for g in generated]
    counted = excluded = 0
    for line in p.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        n = sum(int(x) for x in parts[:2] if x.isdigit())
        if any(r.match(parts[2]) for r in pats):
            excluded += n
        else:
            counted += n
    return counted, excluded


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    h = sub.add_parser("hash", help="print the verbatim patch hash of base...commit")
    h.add_argument("--worktree", default=".")
    h.add_argument("--base", required=True)
    h.add_argument("--commit", default="HEAD")
    a = p.parse_args()
    wt = os.path.abspath(a.worktree)
    commit = subprocess.run(["git", "-C", wt, "rev-parse", a.commit], capture_output=True, text=True,
                            check=True).stdout.strip()
    try:
        print(patch_hash(wt, a.base, commit))
    except RuntimeError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
