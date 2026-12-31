"""The repo's own tests, for the gate that runs them.

The tests are the repo's own picks (`pnpm tests-for`), run by its own runner against its own Docker database
(scripts/tests_since.mjs). This plugin picks none itself: on 98 past CI failures its own picker had found 53% of the
failing tests and the repo's 80%.

The gate runs only the picks closest to the change: the changed tests, the guards, and what imports a changed file
directly (ISS-14 U13: 203 test files of the 2,280 the repo picks). The rest runs once, in the PR's test proof, when
nothing else is left on the PR (watch.py `proof_due`). A unit's first run, and one after its base moved, covers the
whole branch; after that the commits since the last judged run, and the files that failed there. That run is
units/<U>/tested.json; the output of each is units/<U>/runs/gate-tests-<ts>.log.

A test file that fails there is rerun alone, by the command that ran it, with a JSON report. One that passes is flaky (a
timeout under load): reported, not a problem. In a file the unit changed that holds only when its batch, run once more,
shows its time limit to be all it fails on: a new test that fails an assertion now and then is the unit's. One that
times out alone too, in a file the unit did not change, is run once more with a longer limit: a pass is reported as
slow, and any failure left is judged at the base with that same limit (the worktree is checked out there and back). A
failure the base shares is pre-existing: reported, not a problem. A failure the base does not share, a file the base
lacks, a file that did not run, or a failure that cannot be rerun stays a problem.

The reruns use the unit's database, never the runner's (gone by then), so when params has repo.unit_database and the
failing command read one, `prisma migrate status` reporting pending migrations (or no answer) is uncomputable. So are a
branch cut before `pnpm tests-for`, and a run that stopped before its tests (Docker is down).
"""
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _common as c  # noqa: E402
import pr_proof  # noqa: E402
import sessions  # noqa: E402
from support import read_json_or_none, write_json  # noqa: E402

TIMEOUT = 900
TAIL = 20
TESTS_TIMEOUT = 3600
TIMED_OUT = re.compile(r"Test timed out in (\d+)\s*ms")
SLOW_LIMIT_MS = 30000
TEST_FILE = re.compile(r"\.test\.[cm]?[jt]sx?$")
ASSIGN = re.compile(r"[A-Za-z_]\w*=")
UNPROVEN = re.compile(r"^- (failed|not run) (\S+)(?: \((.*)\))?$", re.M)
PENDING = re.compile(r"have not yet been applied", re.I)

SINCE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests_since.mjs")
CANNOT_PICK = 4  # tests_since.mjs: nothing ran


def tail(text):
    return "\n".join("    " + line for line in text.rstrip().splitlines()[-TAIL:])


def execute(cmd, wt, shell=False, env=None, timeout=None, log=None):
    """(exit code or None on timeout, combined output); a timeout kills the command's whole process group. `log`: a file
    the output goes to as it is printed."""
    with open(log, "w+b") if log else tempfile.TemporaryFile() as fh:
        try:
            p = subprocess.Popen(cmd, cwd=wt, shell=shell, env=env, stdout=fh, stderr=subprocess.STDOUT,
                                 start_new_session=True)
        except FileNotFoundError as e:
            raise c.Uncomputable(f"cannot run {cmd if shell else cmd[0]}: {e}")
        try:
            code = p.wait(timeout=timeout or TIMEOUT)
        except subprocess.TimeoutExpired:
            code = None
        except BaseException:  # the gate is being stopped: its command must not run on in a worktree about to move
            os.killpg(p.pid, signal.SIGKILL)
            raise
        if code is None:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
        fh.seek(0)
        return code, fh.read().decode("utf-8", "replace")


def rerunnable(output, path, wt):
    """(argv before the test files, the test files relative to the worktree, whether it was given a database) of the
    command that ran the test file `path`, as the proof's output prints it; None when no line does. The command loses
    its report options, and the address of its own database, which is gone: a rerun reads the unit's env files."""
    root = os.path.realpath(wt)
    for line in output.splitlines():
        if not line.startswith("$ ") or path not in line or "report" not in line:
            continue
        try:
            argv = shlex.split(line[2:])
        except ValueError:
            continue
        files = [t for t in argv if t.startswith("/") and TEST_FILE.search(t)]
        rel = [os.path.relpath(os.path.realpath(t), root) for t in files]
        if path not in rel:
            continue
        head = [t for t in argv if t not in files and not t.startswith(("--reporter", "--outputFile", "--test-reporter"))]
        n = next((i for i, t in enumerate(head) if not ASSIGN.match(t)), 0)
        env = [t for t in head[:n] if not t.startswith("DATABASE_URL=")]
        return (["env", *env] if env else []) + head[n:], rel, len(env) < n
    return None


def failures(head, files, wt):
    """{(file relative to the worktree, test name): (its error, the time limit in ms when that is all it failed on)} when
    `head files` runs again. A file that fails with no failing test (a suite error, or node's own runner, which writes no
    JSON) counts as (file, ''). None when there is no report."""
    root = os.path.realpath(wt)
    if "--test" in head:
        out = {}
        for f in files:
            code, said = execute([*head, os.path.join(root, f)], wt)
            if code != 0:
                out[(f, "")] = (tail(said), None)
        return out
    fd, report = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    try:
        execute([*head, *(os.path.join(root, f) for f in files), "--reporter=json", f"--outputFile={report}"], wt)
        with open(report) as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    finally:
        os.remove(report)
    out = {}
    for res in data.get("testResults") or []:
        rel = os.path.relpath(os.path.realpath(os.path.join(wt, res.get("name") or "")), root)
        bad = [t for t in res.get("assertionResults") or [] if t.get("status") == "failed"]
        for t in bad:
            said = t.get("failureMessages") or []
            hits = [TIMED_OUT.search(m) for m in said]
            limit = max(int(h.group(1)) for h in hits) if hits and all(hits) else None
            out[(rel, t.get("fullName") or "")] = ("\n".join(said), limit)
        if res.get("status") == "failed" and not bad:
            out[(rel, "")] = (res.get("message") or "", None)
    return out


def at_base(wt, base, fn):
    """fn() with the worktree checked out at base, then back on the branch (or commit) it was on."""
    try:
        return c.tree_hold.visit(wt, base, fn)
    except c.tree_hold.Stranded as e:
        raise c.Uncomputable(str(e))


class NotExcused(Exception):
    """Why failed test files stay a problem, and the failures seen on their reruns (as failures() gives them)."""

    def __init__(self, why, seen=None):
        super().__init__(why)
        self.seen = seen or {}


def named(found):
    return "; ".join(f"{f} > {t}" if t else f for f, t in found)


def excused(head, batch, bad, wt, base):
    """(pre-existing, flaky, slow) failures of the test files `bad`, which failed among `batch`, when those are all their
    failures; else raises NotExcused. The base is judged on the failing files alone, so HEAD is too: a test that only
    times out beside the whole set is not a regression (ISS-12 U1: 25 s of a 30 s limit, at the base as well)."""
    def alone(found):
        return sorted({f for f, _ in found})

    def touched(f):
        return c.run_git(wt, "diff", "--quiet", f"{base}...HEAD", "--", f, ok=(0, 1)).returncode != 0

    now = failures(head, bad, wt)
    if now is None:
        raise NotExcused("the rerun of the failing files alone wrote no report")
    flaky = [(f, "") for f in bad if f not in alone(now)]
    own = [f for f, _ in flaky if touched(f)]
    if own:
        # ISS-33 U2: a test file the unit changed took 1.9 s alone and ran over 5 s beside the whole set at load 35.
        crowd = {t: r for t, r in (failures(head, batch, wt) or {}).items() if t[0] in own}
        if set(own) - set(alone(crowd)) or any(limit is None for _, limit in crowd.values()):
            raise NotExcused("passed on a rerun, but in a file this unit changed, and not shown to be only its time "
                             f"limit: {', '.join(own)}", {**now, **crowd})
    late, slow = {t: r[1] for t, r in now.items() if r[1] and not touched(t[0])}, []
    if late:
        # ISS-33: component tests that take 5 to 8 s here even alone, at the base too, against a 5 s limit. The base
        # passed them by luck and the unit was blamed. CI still holds them to their own limit.
        head = [*head, f"--testTimeout={max(SLOW_LIMIT_MS, 2 * max(late.values()))}"]
        again = failures(head, alone(late), wt)
        if again is None:
            raise NotExcused("the rerun with a longer time limit wrote no report", now)
        slow = sorted(set(late) - set(again))
        now = {**{t: r for t, r in now.items() if t not in late}, **again}
    if not now:
        return [], flaky, slow
    left = not_at_base(head, now, wt, base)
    if left:
        raise NotExcused(f"fails alone too, and {left}", now)
    return sorted(now), flaky, slow


def not_at_base(head, now, wt, base):
    """Why the failures `now` are not the base's, or None when the base fails every one of them too."""
    paths = sorted({f for f, _ in now})
    new = [p for p in paths if c.run_git(wt, "cat-file", "-e", f"{base}:{p}", ok=(0, 1, 128)).returncode != 0]
    if new:
        return "the base has no such file: " + ", ".join(new)
    then = at_base(wt, base, lambda: failures(head, paths, wt))
    if then is None:
        return "the run at the base wrote no report"
    mine = sorted(set(now) - set(then))
    return f"the base passes it: {named(mine)}" if mine else None


def run_tests(a, wt, since, again):
    """(test files run, those not proven as [(file, outcome, reason)], the output, its log) for the commits after
    `since` and the files `again`. Uncomputable when the run did not get to its tests, or to their end."""
    log = pr_proof.new_log(a.task_dir, a.unit, "gate-tests")
    code, out = execute(["node", "--import", "tsx/esm", SINCE, since, *again], wt,
                        env=sessions.scrubbed_env(keep=sessions.GH_TOKENS), timeout=TESTS_TIMEOUT, log=log)
    out = re.sub(r"\x1b\[[0-9;]*m", "", out)
    if code is None:
        raise c.Uncomputable(f"the tests did not end within {TESTS_TIMEOUT}s (output: {log})\n{tail(out)}")
    if code == CANNOT_PICK:
        raise c.Uncomputable("the repo could not pick this branch's tests, so none ran. When the branch predates `pnpm "
                             f"tests-for`, `unit-run.py rebase --task-dir {a.task_dir} --unit {a.unit}` brings it onto "
                             f"today's main; then rerun. Output: {log}\n{tail(out)}")
    ran = re.search(r"^Tests since [0-9a-f]{40}: (\d+) files", out, re.M)
    left = UNPROVEN.findall(out[out.rfind("\nNot proven:"):]) if "\nNot proven:" in out else []
    if not ran or (code != 0 and not left):
        raise c.Uncomputable(f"the test run stopped with exit {code} and named no failing test (output: {log})\n{tail(out)}")
    return int(ran.group(1)), [(path, outcome, reason) for outcome, path, reason in left], out, log


def judged(a, wt, base, unproven, out, log):
    """(problems, pre-existing, flaky, slow, the files that stay a problem) of the test files a run could not prove."""
    problems, known, flaky, slow, left, batches = [], [], [], [], [], {}
    for path, outcome, reason in unproven:
        cmd = rerunnable(out, path, wt) if outcome == "failed" and not reason else None
        if cmd:
            batches.setdefault(json.dumps(cmd), []).append(path)
        else:
            left.append(path)
            problems.append(f"tests: {path}: {outcome}{f' ({reason})' if reason else ''}\n  output: {log}")
    if any(json.loads(b)[2] for b in batches):
        schema_current(a, wt)
    for key, bad in batches.items():
        head, batch, _ = json.loads(key)
        try:
            found = excused(head, batch, bad, wt, base)
        except NotExcused as e:
            # The reason first: whoever cuts this short must still see why, and which tests.
            left += bad
            seen = [f"  failed: {named([t])}\n{tail(said)}" for t, (said, _) in sorted(e.seen.items())]
            problems.append("\n".join([f"tests: failed: {', '.join(bad)}", f"  NOT EXCUSED: {e}", *seen,
                                       f"  output: {log}; again: {shlex.join(head)} <file>"]))
        else:
            known, flaky, slow = known + found[0], flaky + found[1], slow + found[2]
    return problems, known, flaky, slow, left


def schema_current(a, wt):
    """Uncomputable unless the unit database has every migration of the branch, so integration tests never run
    against a stale schema. Silent when params has no repo.unit_database."""
    db = c.params()["repo"].get("unit_database")
    if not db:
        return
    prisma_dir = os.path.join(wt, db["prisma_dir"])
    fix = f"run `unit-run.py database --task-dir {a.task_dir} --unit {a.unit}`"
    if not os.path.isdir(prisma_dir):
        raise c.Uncomputable(f"no {db['prisma_dir']} in the worktree: cannot check the unit database's migrations")
    code, out = execute(["pnpm", "exec", "prisma", "migrate", "status"], prisma_dir, False)
    if code == 0:
        return
    if PENDING.search(out):
        raise c.Uncomputable(f"the unit database has pending migrations; {fix}, then rerun:\n{tail(out)}")
    raise c.Uncomputable(f"prisma migrate status: {'timed out' if code is None else f'exit {code}'}; "
                         f"cannot tell whether the unit database is at the branch's migrations ({fix}):\n{tail(out)}")


def record(a):
    return os.path.join(pr_proof.unit_dir(a.task_dir, a.unit), "tested.json")


def last_judged(a, wt, base, head):
    """The record of the unit's last judged run, or None when the next must cover the whole branch: none yet, the base
    moved, or its commit is no longer on the branch."""
    rec = read_json_or_none(record(a)) or {}
    if rec.get("base") != base or not rec.get("commit"):
        return None
    on_branch = c.run_git(wt, "merge-base", "--is-ancestor", rec["commit"], head, ok=(0, 1, 128)).returncode == 0
    return rec if on_branch else None


def latest(a, wt, base):
    """(problems, what the gate's note says of the tests, the excused failures by kind) at HEAD, which it records."""
    head = c.run_git(wt, "rev-parse", "HEAD").stdout.strip()
    rec = last_judged(a, wt, base, head)
    if rec and rec["commit"] == head and not rec["left"]:
        return [], f"tests already passed at {head[:12]}", {}
    since = rec["commit"] if rec else c.run_git(wt, "rev-parse", f"{base}^{{commit}}").stdout.strip()
    ran, unproven, out, log = run_tests(a, wt, since, rec["left"] if rec else [])
    problems, known, flaky, slow, left = judged(a, wt, base, unproven, out, log)
    write_json(record(a), {"commit": head, "base": base, "left": left})
    notes = {f"pre-existing at base {base[:12]}": known, "flaky (passed on a rerun)": flaky,
             "slow (only over its time limit; passed with a longer one)": slow}
    return problems, f"{ran} test file(s) for the change since {since[:12]}", notes


def excuses(notes):
    """The gate's note on failures that are not the unit's."""
    return "".join(f"; {len(found)} failure(s) {what}: " + named(found) for what, found in notes.items() if found)
