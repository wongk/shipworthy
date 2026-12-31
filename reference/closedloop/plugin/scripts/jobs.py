#!/usr/bin/env python3
"""Detached delivery work that cannot go unnoticed: every long run is a registered job, and one wait returns the
moment any of them ends.

  jobs.py launch --task-dir DIR [--unit U] --label L -- COMMAND...   start COMMAND detached; print its id and log
  jobs.py await  [--task-dir DIR ...] [--ceiling 14400]               block until a job ends (exit 0) or the ceiling
                                                                      passes with all still running (exit 3)
  jobs.py status [--task-dir DIR ...]                                 every job: running, done (exit n) or died

A role chain, a gate run, an e2e proof or a PR watch runs for minutes to hours, and nothing wakes the session when
a detached process ends. Waiters written by hand ran out (a 30-minute tool idle limit, a 25-minute loop) or were
never attached, and finished work sat unnoticed for up to an hour, again and again (ISS-5, ISS-8). So:

- `launch` is the only way to start long work. The job is recorded in ~/.cache/delivery/jobs/<id>.json; its
  output goes to <task>/jobs/<id>.log, ending with a `JOB-END <exit>` line.
- `await` is the one wait. It returns as soon as a job ends that it has not reported yet (with that job's exit and
  log tail), or at --ceiling (default 4 hours) saying what is still running. A background Bash call has no 30-minute
  idle limit (a silent one ran 45 minutes, December 30, 2026), and one that is killed still wakes the session; the
  1500 s this once used woke every waiting session each 25 minutes to say that nothing had changed. Run it in the
  background, attached so its end notifies you, and run it again every time it returns while a job is live.
- The plugin's Stop hook (scripts/hooks/jobs-stop.py) refuses to end a turn while this session's tasks have a live
  or unreported job and no `await` is running for them.
"""
import argparse
import glob
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from repo_queue import started  # noqa: E402

JOBS = os.environ.get("DELIVERY_JOBS_DIR", os.path.expanduser("~/.cache/delivery/jobs"))
END = re.compile(r"^JOB-END (-?\d+)\s*$", re.M)
CEILING = 4 * 3600
POLL = 10
KEEP = 7 * 86400  # a reported job's record is removed after a week


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def alive(pid, since=None):
    """Whether the process runs. since: when it started, which tells it from a later one given the same pid."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return not since or started(pid) in (None, since)  # None: ps did not say


def records():
    out = []
    for path in sorted(glob.glob(os.path.join(JOBS, "j-*.json"))):
        try:
            with open(path) as fh:
                out.append(json.load(fh))
        except (OSError, ValueError):
            continue
    return out


def save(job):
    os.makedirs(JOBS, exist_ok=True)
    path = os.path.join(JOBS, f"{job['id']}.json")
    tmp = f"{path}.{os.getpid()}"
    with open(tmp, "w") as fh:
        json.dump(job, fh, indent=2)
    os.replace(tmp, path)


def state(job):
    """('running', None) | ('done', exit) | ('died', None): done once the log ends in JOB-END. A job already
    reported stays ended: its pid may be another process by now (ISS-19: one that died on December 28 was listed as
    running the next day)."""
    if job.get("reported") and job.get("ended"):
        return job["ended"], job.get("exit")
    try:
        with open(job["log"], "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 4096))
            m = END.search(fh.read().decode("utf-8", "replace"))
    except OSError:
        m = None
    if m:
        return "done", int(m.group(1))
    return ("running", None) if alive(job["pid"], job.get("process_start")) else ("died", None)


def tail(path, n=8):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = [ln.rstrip() for ln in fh if ln.strip()]
    except OSError:
        return []
    return [ln[:400] for ln in lines if not END.match(ln)][-n:]


def mine(jobs, task_dirs):
    if not task_dirs:
        return jobs
    want = {os.path.abspath(t) for t in task_dirs}
    return [j for j in jobs if os.path.abspath(j["task_dir"]) in want]


def cmd_launch(a):
    if not a.command:
        sys.exit("launch needs a command after --")
    task = os.path.abspath(a.task_dir)
    jid = f"j-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{os.getpid()}"
    logs = os.path.join(task, "jobs")
    os.makedirs(logs, exist_ok=True)
    log = os.path.join(logs, f"{jid}-{re.sub(r'[^A-Za-z0-9._-]', '-', a.label)}.log")
    cmd = a.command[1:] if a.command[0] == "--" else a.command
    script = " ".join(shlex.quote(c) for c in cmd) if len(cmd) > 1 else cmd[0]
    with open(log, "w") as fh:
        # A subshell: an `exit` or `set -e` in the command ends it, not the line that records how it ended. The marker
        # starts its own line even when the command's last output had no newline (tail() skips the blank line).
        p = subprocess.Popen(["bash", "-c", f"(\n{script}\n)\nprintf '\\nJOB-END %d\\n' \"$?\""], stdout=fh,
                             stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, start_new_session=True, cwd=a.cwd or os.getcwd())
    job = {"id": jid, "task_dir": task, "task": os.path.basename(task), "unit": a.unit, "label": a.label,
           "command": script, "log": log, "pid": p.pid, "process_start": started(p.pid), "started_at": now(), "reported": False}
    save(job)
    print(f"launched {jid} {job['task']}{' ' + a.unit if a.unit else ''} {a.label}: log {log}")
    print("Now wait on it: jobs.py await (in the background, attached), and again each time it returns.")


def heartbeat(task_dirs, until):
    os.makedirs(JOBS, exist_ok=True)
    path = os.path.join(JOBS, f"await-{os.getpid()}.json")
    with open(path, "w") as fh:
        json.dump({"pid": os.getpid(), "task_dirs": [os.path.abspath(t) for t in task_dirs], "until": until}, fh)
    return path


def awaits():
    """The live awaits: [{pid, task_dirs ([] = every task)}]."""
    out = []
    for path in glob.glob(os.path.join(JOBS, "await-*.json")):
        try:
            with open(path) as fh:
                w = json.load(fh)
        except (OSError, ValueError):
            continue
        if alive(w.get("pid", -1)) and w.get("until", 0) > time.time():
            out.append(w)
        else:
            try:
                os.remove(path)
            except OSError:
                pass
    return out


def report(job, st, code):
    head = f"{st.upper()} {job['id']} {job['task']}{' ' + job['unit'] if job.get('unit') else ''} {job['label']}"
    head += f" (exit {code})" if st == "done" else " (the process is gone and its log has no JOB-END)"
    print(head)
    print(f"  log {job['log']}")
    for ln in tail(job["log"]):
        print("  | " + ln)


def cmd_await(a):
    until = time.time() + a.ceiling
    beat = heartbeat(a.task_dir or [], until)
    stop = {"now": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(now=True))
    try:
        while True:
            jobs = mine(records(), a.task_dir)
            ended = [(j, *state(j)) for j in jobs if not j.get("reported")]
            ended = [(j, st, code) for j, st, code in ended if st != "running"]
            if ended:
                for j, st, code in ended:
                    report(j, st, code)
                    j.update(reported=True, ended=st, exit=code, reported_at=now())
                    save(j)
                live = [j for j in mine(records(), a.task_dir) if state(j)[0] == "running"]
                print(f"{len(live)} job(s) still running" + (": " + ", ".join(f"{j['task']} {j['label']}" for j in live)
                                                           if live else "") +
                      (". Act on the above, then await again." if live else ". Act on the above."))
                return 0
            live = [j for j in jobs if state(j)[0] == "running"]
            if not live:
                print("no job running and none unreported")
                return 0
            if time.time() >= until or stop["now"]:
                print(f"CEILING: {len(live)} job(s) still running after {a.ceiling}s: " +
                      ", ".join(f"{j['task']}{' ' + j['unit'] if j.get('unit') else ''} {j['label']}" for j in live) +
                      ". Await again now.")
                return 3
            time.sleep(POLL)
    finally:
        try:
            os.remove(beat)
        except OSError:
            pass
        prune()


def prune():
    cutoff = time.time() - KEEP
    for j in records():
        if j.get("reported") and os.path.getmtime(os.path.join(JOBS, f"{j['id']}.json")) < cutoff:
            os.remove(os.path.join(JOBS, f"{j['id']}.json"))


def cmd_status(a):
    jobs = mine(records(), a.task_dir)
    for j in jobs:
        st, code = state(j)
        if st == "running" or not j.get("reported"):
            print(f"{st}{'' if code is None else f' (exit {code})'}{'' if j.get('reported') else ' UNREPORTED'} "
                  f"{j['id']} {j['task']}{' ' + j['unit'] if j.get('unit') else ''} {j['label']}  {j['log']}")
    if not jobs:
        print("no jobs")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    la = sub.add_parser("launch")
    la.add_argument("--task-dir", required=True)
    la.add_argument("--unit")
    la.add_argument("--label", required=True)
    la.add_argument("--cwd")
    la.add_argument("command", nargs=argparse.REMAINDER)
    aw = sub.add_parser("await")
    aw.add_argument("--task-dir", action="append")
    aw.add_argument("--ceiling", type=int, default=CEILING)
    stp = sub.add_parser("status")
    stp.add_argument("--task-dir", action="append")
    a = ap.parse_args(argv)
    return {"launch": cmd_launch, "await": cmd_await, "status": cmd_status}[a.cmd](a) or 0


if __name__ == "__main__":
    sys.exit(main())
