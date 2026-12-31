"""The repo's own line for whole-branch test runs (params `repo.pr.test_proof.host_queue`), joined on behalf of a branch
whose proof command is too old to join it.

The repo's command takes a place in a directory every checkout of this user shares (product-repo's
scripts/lint/host-reservation.ts, since its #2). Sessions outside this plugin know only that line, so a proof of an
older branch ran beside theirs and lost tests to timeouts (ISS-16 U1, December 28, 2026: 6 test files at load 70).

The files and their fields are the repo's: a queue ticket, then a reservation, each naming its owner by pid and start
time, both changed only under the `.mutex` directory. A record that cannot be read is left alone and counts for nothing.
"""
import contextlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import uuid

import support

POLL = 5
SAY_EVERY = 600
LANE = "test:proof"
TICKET, RESERVATION = ".proof-queue.json", ".reservation.json"


def config():
    proof = (support.plugin_params()["repo"].get("pr") or {}).get("test_proof") or {}
    return proof.get("host_queue")


def directory(cfg):
    return os.environ.get(cfg["dir_env"]) or os.path.join(tempfile.gettempdir(), cfg["dir"])


def started(pid):
    """When the process started, in the repo's own form; None once it has exited or is a zombie."""
    out = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)], capture_output=True, text=True,
                         env=dict(os.environ, LC_ALL="C", TZ="UTC")).stdout.split()
    return " ".join(out[1:]) if len(out) > 1 and not out[0].startswith("Z") else None


def _exists(kill, pid):
    try:
        kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def live(rec):
    """Whether the record's owner still runs, or the process group it left behind does."""
    now = started(rec["pid"]) if _exists(os.kill, rec["pid"]) else None
    if now:
        return rec.get("processStart") in (None, now)
    group = rec.get("processGroup")
    return bool(group) and _exists(os.killpg, group)


def records(where, suffix):
    """[(file name, record)] of the live records, in line order."""
    out = []
    try:
        names = sorted(n for n in os.listdir(where) if n.endswith(suffix))
    except FileNotFoundError:
        return out
    for name in names:
        try:
            with open(os.path.join(where, name)) as fh:
                rec = json.load(fh)
            if live(rec):
                out.append((name, rec))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return out


def proof_running():
    """What holds the computer for a whole-branch run in the repo's line, or None."""
    cfg = config()
    held = [r for _, r in records(directory(cfg), RESERVATION) if r.get("lane") == LANE] if cfg else []
    return f"{LANE} in {held[0].get('checkout')} (pid {held[0]['pid']})" if held else None


@contextlib.contextmanager
def mutex(where, me):
    """The repo's lock: a directory renamed into place with its owner's file already in it."""
    lock, token = os.path.join(where, ".mutex"), f"{me['pid']}-{uuid.uuid4()}"
    staged, owner = f"{lock}.new-{token}", f"owner-{token}.json"
    os.mkdir(staged)
    try:
        with open(os.path.join(staged, owner), "w") as fh:
            json.dump({k: me[k] for k in ("pid", "processStart", "host")}, fh)
        while True:
            try:
                os.rename(staged, lock)
                break
            except OSError:
                for name in _abandoned(lock):
                    with contextlib.suppress(OSError):
                        os.remove(os.path.join(lock, name))
                with contextlib.suppress(OSError):
                    os.rmdir(lock)  # only when empty
                time.sleep(0.05)
    except BaseException:
        shutil.rmtree(staged, ignore_errors=True)
        raise
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            os.remove(os.path.join(lock, owner))
            os.rmdir(lock)


def _abandoned(lock):
    """The owner files in the lock whose owner is gone."""
    try:
        there = {n for n in os.listdir(lock) if n.startswith("owner-")}
    except OSError:
        return []
    alive = {n for n, _ in records(lock, ".json")}
    return there - alive


def write(path, rec):
    with open(path + ".new", "w") as fh:
        json.dump(rec, fh)
    os.rename(path + ".new", path)


@contextlib.contextmanager
def held(checkout):
    """Holds the computer in the repo's line, waiting its turn; nothing to do when the command in `checkout` takes its
    own place there, or params name no such line."""
    cfg = config()
    if not cfg or os.path.isfile(os.path.join(checkout, cfg["taken_by"])):
        yield
        return
    where = directory(cfg)
    os.makedirs(where, exist_ok=True)
    pid = os.getpid()
    me = {"pid": pid, "processStart": started(pid), "host": socket.gethostname(), "lane": LANE,
          "checkout": os.path.abspath(checkout), "cpus": os.cpu_count(),
          "memoryBytes": os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"),
          "reservedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    with mutex(where, me):
        line = records(where, TICKET)
        ticket = f"{int(line[-1][0].split('-')[0]) + 1 if line else 1:016d}-{uuid.uuid4()}{TICKET}"
        write(os.path.join(where, ticket), me)
    mine = [os.path.join(where, ticket)]
    try:
        said = None
        while True:
            with mutex(where, me):
                line = [n for n, _ in records(where, TICKET)]
                busy = [f"{r.get('lane')} in {r.get('checkout')} (pid {r['pid']})" for _, r in records(where, RESERVATION)]
                if line[:1] == [ticket] and not busy:
                    mine.append(os.path.join(where, f"{pid}-{uuid.uuid4()}{RESERVATION}"))
                    write(mine[1], me)
                    os.remove(mine[0])
                    break
            if said is None or time.time() - said >= SAY_EVERY:
                print(f"WAITING in the repo's line for test runs, {line.index(ticket)} ahead; running: "
                      f"{'; '.join(busy) or 'none'}", flush=True)
                said = time.time()
            time.sleep(POLL)
        yield
    finally:
        for path in mine:
            with contextlib.suppress(FileNotFoundError):
                os.remove(path)
