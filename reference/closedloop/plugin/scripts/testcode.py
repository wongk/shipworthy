"""Test code in a commit span: which files are tests, which lines are assertions or comments, and what each file
gained and lost. The removal-scope gate judges every recorded test-engineer span with it; unit-run.py resets a
session whose span is out of scope, and restores the tests-first assertions a later commit cut."""
import os
import re
import subprocess
from collections import Counter

# Two readings of "test", kept here and nowhere else. A test file is what the test engineer writes and the removal
# rules judge (agents/test-engineer.md): a `.test.`/`.spec.` file. Test code is wider: a test file, anything under a
# test directory (__tests__, test, tests, e2e, spec) and a Python test_*.py. A change touching only test code is
# test-only (triggers), and a skip/only marker or a dropped assertion in test code weakens a test (tamper-check).
TEST_FILE = re.compile(r"\.(?:test|spec)\.")
TEST_CODE = re.compile(r"(^|/)(__tests__|tests?|e2e|spec)/|(^|/)test_[^/]+\.py$")
COMMENT = re.compile(r"^\s*(//|/\*|\*|\*/|#)")
ASSERTION = re.compile(r"\bexpect\(|\bassert\b|\.toBe|\.toEqual|\.toMatch|\.toThrow|\.toHaveBeenCalled|\bshould\b")


def is_test_file(path):
    """A file the test engineer writes: `.test.`/`.spec.` in its name."""
    return bool(path) and bool(TEST_FILE.search(os.path.basename(path)))


def is_test_code(path):
    """Test code: a test file, or a file under a test directory, or a Python test_*.py."""
    return bool(path) and (is_test_file(path) or bool(TEST_CODE.search(path)))


class GitError(RuntimeError):
    pass


def is_commit(wt, sha):
    return subprocess.run(["git", "-C", wt, "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True).returncode == 0


def file_diffs(wt, a, b):
    """{path: (added lines, removed lines)} of a..b, no context."""
    argv = ["-c", "core.quotePath=false", "diff", "-U0", "--no-color", "--no-ext-diff", "--no-renames", f"{a}..{b}"]
    p = subprocess.run(["git", "-C", wt, *argv], capture_output=True, text=True)
    if p.returncode != 0:
        raise GitError(f"git {' '.join(argv[:3])}: {p.stderr.strip()[:300]}")
    files, cur, in_hunk = {}, None, False
    for line in p.stdout.split("\n"):
        m = re.match(r"diff --git a/(.*) b/(.*)$", line)
        if m:
            cur, in_hunk = m.group(2), False
            files[cur] = ([], [])
        elif cur is None:
            continue
        elif line.startswith("@@"):
            in_hunk = True
        elif not in_hunk:
            continue  # the file header; inside a hunk, a removed `-- x` reads `--- x` and is a line
        elif line.startswith("+"):
            files[cur][0].append(line[1:])
        elif line.startswith("-"):
            files[cur][1].append(line[1:])
    return files


def names_since(wt, commit, path, head="HEAD"):
    """`path` at `commit`, then each name later commits renamed it to, oldest first; the last is its name at `head`
    unless it was deleted (then the last name it had)."""
    names = [path]
    git = lambda *argv: subprocess.run(["git", "-C", wt, "-c", "core.quotePath=false", *argv], capture_output=True,
                                       text=True).stdout
    while subprocess.run(["git", "-C", wt, "cat-file", "-e", f"{head}:{names[-1]}"], capture_output=True).returncode:
        gone = git("log", "-1", "--no-renames", "--diff-filter=D", "--format=%H", f"{commit}..{head}", "--",
                   f":(literal){names[-1]}").strip()
        parts = git("show", "-M", "--diff-filter=R", "--name-status", "-z", "--format=", gone).split("\0") if gone else []
        new = next((parts[i + 2] for i in range(0, len(parts) - 2, 3) if parts[i + 1] == names[-1]), None)
        if not new or new in names:
            break
        names.append(new)
    return names


def tests_first_names(wt, commit, path, edits, head="HEAD"):
    """The names a tests-first file has had since `commit`, or None when verdict.json test_edits (`edits`, paths)
    lists it under any of them. A rename needs no entry while the file stays a test file; one to a name no test run
    collects does, so without it the names stop at the last that was a test file."""
    names = names_since(wt, commit, path, head)
    if set(names) & edits:
        return None
    while len(names) > 1 and not is_test_file(names[-1]):
        names.pop()
    return names


def lines_at(wt, commit, path):
    p = subprocess.run(["git", "-C", wt, "show", f"{commit}:{path}"], capture_output=True)
    return Counter(p.stdout.decode("utf-8", "replace").split("\n")) if p.returncode == 0 else Counter()


def span_problems(wt, base, run):
    problems = []
    label = f"test engineer ({run.get('mode') or 'hygiene'}) {run['from'][:12]}..{run['to'][:12]}"
    for path, (added, removed) in file_diffs(wt, run["from"], run["to"]).items():
        if not is_test_file(path):
            if added:
                problems.append(f"{label}: changed production file {path}: the test engineer writes only test code")
            code = [ln for ln in removed if ln.strip() and not COMMENT.match(ln)]
            if code:
                problems.append(f"{label}: removed {len(code)} non-comment line(s) from {path}, e.g. {code[0].strip()[:80]!r}")
        at_base, at_start = lines_at(wt, base, path), lines_at(wt, run["from"], path)
        gone = Counter(ln for ln in removed if ln.strip())
        old = [ln for ln, n in gone.items() if n > at_start[ln] - at_base[ln]]
        if old:
            problems.append(f"{label}: removed {len(old)} line(s) {path} had before this change, e.g. "
                            f"{old[0].strip()[:80]!r}: only lines this change added may go")
    return problems
