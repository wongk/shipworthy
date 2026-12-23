#!/usr/bin/env python3
"""Pick the unit tests a change can break, and remember which commit last passed them.

    related-tests.py select [--base REF] [--since-verified] [--also FILE] [--json]
    related-tests.py mark            record HEAD as verified for this branch (clean tree only)
    related-tests.py check           exit 0 only when HEAD is the branch's verified commit

Run from inside the repo or worktree. `select` reads the working tree, so uncommitted edits
count. It runs nothing: it prints the test files per package with a command that runs them.

A test is selected when it
  1. is itself changed;
  2. imports a changed file -- relative, a same-package alias (`@/x`), or `@scope/pkg/sub/path`;
  3. imports a test helper that imports a changed file;
  4. reads the source tree from disk (fs reads, a compiler program) and names, as a string
     literal, a directory of 3+ segments that holds a changed file, or builds a root below the repo
     root from its own location out of string literals only (`join(import.meta.dirname, "..")`,
     `path.resolve(__dirname, "../src")`, `new URL("..", import.meta.url)`) that holds one -- or
     imports a helper that does. That is the guard-test class: it never imports what it checks.

`--also FILE` adds test paths found elsewhere (one per line: the closedloop-graph server's deeper
importers, see references/graph-tests.md). Only unit tests present in this tree are kept, and a
list adding more than ALSO_CAP files is not added at all, and said so.

E2E specs are listed apart and never in the unit commands: a changed spec, or a spec that
imports a changed e2e helper or fixture. Running them is the caller's decision.

`--since-verified` narrows the change to what landed after the branch's last `mark`. When that
range contains a merge commit, it falls back to the branch's whole diff against its base:
main's own changes are not this branch's to test, but their meeting with this branch is.
"""

import argparse
import fnmatch
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
from pathlib import Path

# lc-debt: all-or-nothing cap on --also; a hub file's transitive importers are dropped whole.
# Upgrade path: rank the extra tests by import depth and keep the nearest ALSO_CAP.
ALSO_CAP = 400
CODE_RE = re.compile(r"\.(?:[cm]?[jt]sx?)$")
TEST_RE = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$")
E2E_SEG_RE = re.compile(r"(?:^|/)[\w.-]*e2e[\w.-]*/")
HELPER_RE = re.compile(r"(?:^|/)(?:__tests__|__mocks__|tests?|fixtures?|e2e)/|(?:^|/|\.)test[-_]|harness|fixture")
IMPORT_RE = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*|\b(?:vi|jest)\.(?:mock|doMock|importActual)\s*\(\s*)["']([^"'\n]+)["']"""
)
FS_READ_RE = re.compile(r"readdirSync|readFileSync|readdir\(|readFile\(|globSync|fast-glob|tinyglobby|\bglob\(|createProgram|ts-morph")
PATH_LITERAL_RE = re.compile(r"""["'`](?:\./)?([\w@.-]+(?:/[\w@.*{},-]+)+)/?["'`]""")
# A root built from the file's own location with string-literal segments only. The anchor is the
# file's directory: `import.meta.dirname`, Bun's `import.meta.dir`, `__dirname`, or
# `dirname(fileURLToPath(import.meta.url))`; `new URL(<lit>, import.meta.url)` resolves against it too.
_LIT = r""""[^"\n]*"|'[^'\n]*'|`[^`$\n]*`"""
_ANCHOR = (r"(?:import\.meta\.dirname|import\.meta\.dir\b|\b__dirname\b"
           r"|(?:[\w$]+\.)?dirname\(\s*(?:[\w$]+\.)?fileURLToPath\(\s*import\.meta\.url\s*\)\s*\))")
RUNTIME_ROOT_RE = re.compile(
    rf"\b(?:[\w$]+\.)*(?:join|resolve)\(\s*{_ANCHOR}\s*((?:,\s*(?:{_LIT})\s*)*),?\s*\)"
    rf"|\bnew\s+URL\(\s*({_LIT})\s*,\s*import\.meta\.url\s*\)"
)
LIT_RE = re.compile(_LIT)
ENV_ASSIGN_RE = re.compile(r"^(?:[A-Z_][A-Z0-9_]*=\S+\s+)+")
STATE_FILE = "related-tests-verified.json"


def git(*args, check=True):
    out = subprocess.run(["git", *args], capture_output=True, text=True)
    if check and out.returncode != 0:
        sys.exit(f"git {' '.join(args)}: {out.stderr.strip()}")
    return out.stdout.strip()


def stem(path):
    return re.sub(r"(?:/index)?\.(?:[cm]?[jt]sx?)$", "", path)


def default_base():
    ref = git("symbolic-ref", "-q", "refs/remotes/origin/HEAD", check=False)
    return ref.replace("refs/remotes/", "") if ref else "origin/main"


# ---- verified-commit record: one entry per branch, in the shared git dir -------------------

def state_path():
    return Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")) / STATE_FILE


def load_state():
    try:
        return json.loads(state_path().read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def branch():
    name = git("rev-parse", "--abbrev-ref", "HEAD")
    if name == "HEAD":
        sys.exit("detached HEAD: check out the branch first")
    return name


def dirty():
    return bool(git("status", "--porcelain"))


def cmd_mark():
    if dirty():
        sys.exit("uncommitted changes: commit first, then mark the commit the tests ran on")
    state = load_state()
    alive = set(git("for-each-ref", "--format=%(refname:short)", "refs/heads").split())
    state = {b: sha for b, sha in state.items() if b in alive}  # entries die with their branch
    state[branch()] = git("rev-parse", "HEAD")
    state_path().write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    print(f"verified {branch()} at {state[branch()][:10]}")


def cmd_check():
    sha = load_state().get(branch())
    head = git("rev-parse", "HEAD")
    if dirty():
        print("NOT VERIFIED: uncommitted changes")
        return 1
    if sha == head:
        print(f"VERIFIED: {head[:10]}")
        return 0
    if not sha:
        print("NOT VERIFIED: this branch has never been marked")
        return 1
    since = git("log", "--oneline", f"{sha}..HEAD", check=False) or "(verified commit is not an ancestor)"
    print(f"NOT VERIFIED: last verified {sha[:10]}; since then:\n{since}")
    return 1


# ---- selection --------------------------------------------------------------------------------

def changed_files(base, since_verified):
    merge_base = git("merge-base", base, "HEAD")
    start, why = merge_base, f"branch diff against {base}"
    if since_verified:
        sha = load_state().get(branch())
        if not sha:
            why = f"never marked, so the branch diff against {base}"
        elif git("rev-list", "--merges", f"{sha}..HEAD", check=False):
            why = f"a merge since {sha[:10]}, so the branch diff against {base}"
        else:
            start, why = sha, f"changes since verified {sha[:10]}"
    # A rename counts as both paths: a test still importing the old one is what it breaks.
    tracked = git("diff", "--name-only", "--no-renames", start).split()
    untracked = git("ls-files", "--others", "--exclude-standard").split()
    return sorted(set(tracked) | set(untracked)), why


def read(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


class Packages:
    """Nearest package.json for a path, and the package that owns a scoped name."""

    def __init__(self, files):
        self.dirs = {posixpath.dirname(f) for f in files if posixpath.basename(f) == "package.json"}
        self.by_name = {}
        for d in self.dirs:
            try:
                name = json.loads(read(posixpath.join(d, "package.json")) or "{}").get("name")
            except json.JSONDecodeError:
                name = None
            if name:
                self.by_name[name] = d

    def of(self, path):
        d = posixpath.dirname(path)
        while d and d not in self.dirs:
            d = posixpath.dirname(d)
        return d if d in self.dirs else ""


def resolves_to(spec, importer, changed_stems, pkgs):
    """The changed file stem this import specifier lands on, if any."""
    if spec.startswith("."):
        target = stem(posixpath.normpath(posixpath.join(posixpath.dirname(importer), spec)))
        return target if target in changed_stems else None
    # lc-debt: alias resolution is suffix matching, not tsconfig `paths`; a bare package import
    # (`@repo/lib`) reaches only a changed package entry, never a file re-exported through it.
    # Upgrade path: resolve through each package's tsconfig paths and `exports` map.
    m = re.match(r"^(@[\w.-]+/[\w.-]+|[\w.-]+)(?:/(.*))?$", spec)
    if spec.startswith(("@/", "~/", "#/")):
        root, rest = pkgs.of(importer), spec[2:]
    elif m and m.group(1) in pkgs.by_name:
        root, rest = pkgs.by_name[m.group(1)], m.group(2) or ""
    else:
        return None
    for candidate in (posixpath.join(root, rest), posixpath.join(root, "src", rest)):
        target = stem(candidate.rstrip("/")) if rest else None
        if target in changed_stems:
            return target
    if not rest:
        for entry in ("index", "src/index"):
            if posixpath.join(root, entry) in changed_stems:
                return posixpath.join(root, entry)
    return None


def scanned_dirs(text):
    """Directories of 3+ segments a source-reading file names as string literals."""
    # lc-debt: a guard whose root is computed (a variable, a template with `${}`, a chain such as
    # `join(API_ROOT, "..")`, process.cwd()), or that names a 1-2 segment root as a bare literal,
    # is missed; runtime_roots() resolves only roots built from the file's own location out of
    # string literals. Upgrade path: record each guard's read roots by running it once under an fs trace.
    out = set()
    for lit in PATH_LITERAL_RE.findall(text):
        lit = re.split(r"[*{]", lit)[0].rstrip("/")
        if lit.count("/") >= 2:
            out.add(lit)
    return out


def runtime_roots(text, path):
    """Repo-relative paths a file builds from its own directory with string literals only
    (`join(import.meta.dirname, "..")` in apps/api/__tests__/x.test.ts is apps/api). A path that
    leaves the repo, or holds an absolute segment, is dropped; so is the repo root itself."""
    # lc-debt: a root at the repo root is nearly always a base for named files
    # (`readFileSync(join(REPO_ROOT, ".github/workflows/ci.yml"))`), and counting it as a scan
    # selected 283 extra tests for a one-line apps/api change in product-repo (2026-12-15), so a
    # guard that really walks the whole repo from its own path is missed. Upgrade path: follow the
    # root into the walking call (readdirSync/glob argument) and count it only there.
    here = posixpath.dirname(path)
    out = set()
    for m in RUNTIME_ROOT_RE.finditer(text):
        segs = [s[1:-1] for s in LIT_RE.findall(m.group(1) or m.group(2) or "")]
        if any(s.startswith("/") for s in segs):
            continue
        target = posixpath.normpath(posixpath.join(here, *segs)) if segs else (here or ".")
        if target == "." or target == ".." or target.startswith("../"):
            continue
        out.add(target)
    return out


def select(changed, files, pkgs):
    changed_set = set(changed)
    changed_stems = {stem(p) for p in changed if CODE_RE.search(p)}
    code = [f for f in files if CODE_RE.search(f)]
    tests = [f for f in code if TEST_RE.search(f)]
    helpers = [f for f in code if not TEST_RE.search(f) and HELPER_RE.search(f)]
    texts = {f: read(f) for f in tests + helpers}
    imports = {f: IMPORT_RE.findall(t) for f, t in texts.items()}

    def hits_changed(f):
        for spec in imports[f]:
            if resolves_to(spec, f, changed_stems, pkgs):
                return spec
        return None

    def scans_change(f):
        if not FS_READ_RE.search(texts[f]):
            return None
        for d in scanned_dirs(texts[f]):
            if d in changed_set or any(p.startswith(d + "/") for p in changed):
                return d
        for d in sorted(runtime_roots(texts[f], f)):
            if d in changed_set or any(p.startswith(d + "/") for p in changed):
                return f"{d} (built from its own path)"
        return None

    reason_by_helper = {}
    for h in helpers:
        why = hits_changed(h) and f"helper imports {hits_changed(h)}"
        why = why or (scans_change(h) and f"helper scans {scans_change(h)}")
        if why:
            reason_by_helper[stem(h)] = f"{h} ({why})"

    unit, e2e = {}, {}
    for t in tests:
        is_e2e = bool(E2E_SEG_RE.search(t)) and t.endswith(tuple(f".spec{e}" for e in (".ts", ".tsx", ".js", ".mjs")))
        why = None
        if t in changed_set:
            why = "changed"
        elif is_e2e:
            for spec in imports[t]:
                target = resolves_to(spec, t, changed_stems, pkgs)
                if target and E2E_SEG_RE.search(target + "/"):
                    why = f"imports changed e2e helper {spec}"
                    break
            if why:
                e2e[t] = why
            continue
        else:
            d = posixpath.dirname(t)
            why = hits_changed(t) and f"imports {hits_changed(t)}"
            why = why or (scans_change(t) and f"scans {scans_change(t)}")
            if not why:
                for spec in imports[t]:
                    if spec.startswith("."):
                        target = stem(posixpath.normpath(posixpath.join(d, spec)))
                        if target in reason_by_helper:
                            why = f"via {reason_by_helper[target]}"
                            break
        if why and Path(t).exists():
            (e2e if is_e2e else unit)[t] = why
    return unit, e2e


# ---- commands per package -----------------------------------------------------------------

def runner_for(pkg_dir, test_files):
    """Group a package's tests by vitest config; return [(config|None, env, files)]."""
    manifest = json.loads(read(posixpath.join(pkg_dir, "package.json")) or "{}")
    scripts = manifest.get("scripts", {})
    blob = json.dumps(scripts) + json.dumps(manifest.get("devDependencies", {}))
    if "vitest" not in blob:
        return None
    base = Path(pkg_dir or ".")
    includes = {}

    def configs_near(test):
        """The vitest configs in the nearest directory, from the test up to its package root."""
        d = Path(posixpath.dirname(test))
        while True:
            found = sorted(p for p in d.glob("vitest*.config.*") if p.suffix in (".ts", ".mts", ".js", ".mjs"))
            if found or d == base or str(d) in ("", "."):
                return [str(p.relative_to(base)) for p in found]
            d = d.parent

    def include_of(c):
        if c not in includes:
            m = re.search(r"\binclude\s*:\s*\[([^\]]*)\]", read(base / c))
            pats = re.findall(r"[\"']([^\"']+)[\"']", m.group(1)) if m else []
            root = posixpath.dirname(c)
            includes[c] = [posixpath.join(root, p) if root else p for p in pats]
        return includes[c]

    listed = {}

    def vitest_lists(c, rel):
        """Whether `vitest list --config c` includes rel: the authority for brace globs and computed
        `include` lists, which the static read above cannot evaluate (about 0.5 s per config)."""
        if c not in listed:
            p = subprocess.run(["pnpm", "-C", pkg_dir or ".", "exec", "vitest", "list", "--config", c, "--filesOnly"],
                               capture_output=True, text=True)
            # A config with `projects` prints each file as `[<project>] <path>` (apps/desktop's renderer config).
            listed[c] = ({posixpath.normpath(re.sub(r"^\[[^\]]*\]\s+", "", x.strip()))
                          for x in p.stdout.splitlines() if x.strip()} if p.returncode == 0 else None)
        root = posixpath.dirname(c)
        return any(x == rel or posixpath.normpath(posixpath.join(root, x)) == rel for x in listed[c] or ())

    groups = {}
    for t in test_files:
        rel = posixpath.relpath(t, pkg_dir or ".")
        configs = configs_near(t)
        hit = next((c for c in configs if any(fnmatch.fnmatch(rel, p.replace("**/", "*")) for p in include_of(c))), None)
        if hit is None:
            hit = next((c for c in configs if vitest_lists(c, rel)), None)
        if hit is None:
            # A config vitest itself listed without the test does not run it: no guessing past that answer.
            fallback = [c for c in configs if not include_of(c) and listed.get(c) is None]
            # No config at all is the package default, except at the repo root, whose `test`
            # script is usually an orchestrator (turbo, a workspace runner), not a test runner.
            hit = fallback[0] if len(fallback) == 1 else ("?" if configs or not pkg_dir else None)
        groups.setdefault(hit, []).append(rel)
    out = []
    for cfg, rels in sorted(groups.items(), key=lambda kv: str(kv[0])):
        script = next((s for s in scripts.values() if "vitest" in s and (cfg is None or cfg in s)), "")
        env = ENV_ASSIGN_RE.match(script.split("&&")[-1].strip() if "&&" in script else script)
        out.append((cfg, env.group(0).strip() if env else "", sorted(rels)))
    return out


def commands(unit, pkgs):
    by_pkg = {}
    for t in unit:
        by_pkg.setdefault(pkgs.of(t), []).append(t)
    pnpm = Path("pnpm-lock.yaml").exists()
    plan, unplaced = [], []
    for pkg_dir, tests in sorted(by_pkg.items()):
        groups = runner_for(pkg_dir, tests)
        if not groups:
            unplaced += tests
            continue
        for cfg, env, rels in groups:
            if cfg == "?":
                unplaced += [posixpath.join(pkg_dir, r) for r in rels]
                continue
            where = pkg_dir or "."
            exe = f"pnpm -C {where} exec vitest run" if pnpm else f"(cd {where} && npx vitest run"
            flag = f" --config {shlex.quote(cfg)}" if cfg else ""
            close = "" if pnpm else ")"
            # Quoted: Next.js route paths carry ( ) [ ] that a shell would otherwise parse.
            files = " ".join(shlex.quote(r) for r in rels)
            plan.append({"package": where, "config": cfg, "files": rels,
                         "command": f"{env + ' ' if env else ''}{exe}{flag} {files}{close}"})
    return plan, unplaced


def also_tests(listed, files, unit):
    """The listed paths worth adding: unit tests in this tree that are not selected yet."""
    tree = set(files)
    out = []
    for t in dict.fromkeys(p.strip().removeprefix("./") for p in listed):
        is_e2e = bool(E2E_SEG_RE.search(t)) and ".spec." in posixpath.basename(t)
        if t in tree and TEST_RE.search(t) and not is_e2e and t not in unit and Path(t).exists():
            out.append(t)
    return out


def cmd_select(args):
    listed = Path(args.also).read_text().splitlines() if args.also else []
    os.chdir(git("rev-parse", "--show-toplevel"))
    changed, why = changed_files(args.base or default_base(), args.since_verified)
    files = git("ls-files", "--cached", "--others", "--exclude-standard").split()
    pkgs = Packages(files)
    unit, e2e = select(changed, files, pkgs)
    extra = also_tests(listed, files, unit)
    over = len(extra) > ALSO_CAP
    if not over:
        unit.update({t: "listed by --also (reaches the change through an import chain)" for t in extra})
    plan, unplaced = commands(unit, pkgs)
    if args.json:
        print(json.dumps({"scope": why, "changed": len(changed), "unit": unit, "commands": plan,
                          "unplaced": unplaced, "e2e_specs": e2e,
                          "also": {"listed": len(listed), "added": 0 if over else len(extra),
                                   "not_added": len(extra) if over else 0}}, indent=2))
        return 0
    print(f"# {len(changed)} changed files ({why}) -> {len(unit)} unit test files, {len(e2e)} e2e specs")
    if over:
        print(f"# graph selection NOT added: {len(extra)} extra test files is over the cap of {ALSO_CAP}; "
              "record it as a check that was not run")
    elif args.also:
        print(f"# --also: {len(extra)} of {len(listed)} listed files added "
              "(the rest are selected already, e2e, or not unit tests in this tree)")
    for p in plan:
        print(f"\n## {p['package']}{' --config ' + p['config'] if p['config'] else ''} ({len(p['files'])})\n{p['command']}")
    if unplaced:
        print("\n## unplaced: no vitest config could be chosen; run these with their own lane's command")
        print("\n".join(unplaced))
    if e2e:
        print("\n## e2e specs this change reaches (not in the commands above)")
        print("\n".join(f"{s}  -- {w}" for s, w in sorted(e2e.items())))
    if args.why:
        print("\n## why each unit test was picked")
        print("\n".join(f"{t}  -- {w}" for t, w in sorted(unit.items())))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("select")
    s.add_argument("--base", help="base ref (default: origin/HEAD)")
    s.add_argument("--since-verified", action="store_true")
    s.add_argument("--also", metavar="FILE", help="extra test paths to add, one per line")
    s.add_argument("--json", action="store_true")
    s.add_argument("--why", action="store_true", help="print the reason each test was picked")
    sub.add_parser("mark")
    sub.add_parser("check")
    args = ap.parse_args()
    if args.cmd == "select":
        return cmd_select(args)
    if args.cmd == "mark":
        return cmd_mark()
    return cmd_check()


if __name__ == "__main__":
    sys.exit(main())
