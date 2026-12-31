"""One whole-branch test run at a time on this computer, first come, first served, across every task and session.

Each run takes every core it may (params `local_tests.cores`), so several at once time each other's tests out: at a load
of 25 to 60, ISS-14 U13's proof lost 8 of 16,531 tests to timeouts after 51 minutes, and a proof needs zero.

A quality gate's test run takes minutes and may run beside other gates, but not beside a proof (4 cores and 6 fill this
10-core computer). It waits for the proof that is running, never for the whole line: the next proof lets the gates that
came before its turn go first, and gates that come later wait for it. Of the proofs outside this plugin a gate waits for
the first it meets only. So neither holds the other up for longer than one turn.

A waiter holds a lock on its own file, so one that dies loses its place by itself, and the line never sticks. Runs
outside this plugin wait in the repo's own line (repo_queue.py).
"""
import contextlib
import fcntl
import os
import sys
import time

import repo_queue

DIR = os.environ.get("DELIVERY_TEST_SLOT_DIR") or os.path.expanduser("~/.cache/delivery/test-slot")
HELD = "DELIVERY_TEST_SLOT"  # set for what runs inside the slot, so a nested taker does not wait for itself
POLL = 5
SAY_EVERY = 600
WAITS, TURN, GATE = ".ticket", ".turn", ".gate"  # a proof in line, the proof whose turn it is, a gate's run


def ahead(mine, kind=WAITS):
    """What the files of `kind` before `mine` say whose holders live, oldest first; a dead one's is removed."""
    out = []
    for name in sorted(n for n in os.listdir(DIR) if n.endswith(kind) and n < mine):
        path = os.path.join(DIR, name)
        try:
            with open(path) as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    out.append(fh.read().strip() or name)
                    continue
                os.remove(path)
        except FileNotFoundError:
            continue
    return out


@contextlib.contextmanager
def place(label, kind):
    """This process's locked file of `kind`; gives its name. Names sort in the order the files appeared: the time is
    taken and the file made under one lock."""
    os.makedirs(DIR, exist_ok=True)
    with open(os.path.join(DIR, ".lock"), "a") as order:
        fcntl.flock(order, fcntl.LOCK_EX)
        name = f"{time.time_ns():020d}-{os.getpid()}{kind}"
        path = os.path.join(DIR, name)
        fh = open(path + ".new", "w")
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.write(f"{label} (pid {os.getpid()})")
        fh.flush()
        os.rename(path + ".new", path)  # seen by others only once it is locked
    try:
        yield name
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)
        fh.close()


def wait(blockers, what, out):
    """Returns once `blockers()` is empty, saying at times what it waits for."""
    said = None
    while True:
        line = blockers()
        if not line:
            return
        if said is None or time.time() - said >= SAY_EVERY:
            print(f"WAITING for {len(line)} {what} on this computer: {'; '.join(line)}", file=out, flush=True)
            said = time.time()
        time.sleep(POLL)


@contextlib.contextmanager
def slot(label):
    """Holds the computer's one slot for a whole-branch test run; waits for it, saying what is ahead."""
    if os.environ.get(HELD):
        yield
        return
    with place(label, WAITS) as mine:
        wait(lambda: ahead(mine), "test run(s) ahead", sys.stdout)
        with place(label, TURN) as turn:
            wait(lambda: ahead(turn, GATE), "quality gate(s) to finish their tests", sys.stdout)
            os.environ[HELD] = "1"
            try:
                yield
            finally:
                os.environ.pop(HELD, None)


@contextlib.contextmanager
def beside_no_proof(label):
    """For a quality gate's tests: waits out a whole-branch run whose turn it is, here or in the repo's own line."""
    if os.environ.get(HELD):
        yield
        return
    met = []

    def outside():
        now = repo_queue.proof_running()
        if now and not met:
            met.append(now)
        return [now] if now and now == met[0] else []

    with place(label, GATE) as mine:
        wait(lambda: ahead(mine, TURN) or outside(), "whole-branch test run(s)", sys.stderr)
        yield
