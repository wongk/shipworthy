#!/usr/bin/env python3
"""Stop hook: a session does not end its turn while its delivery jobs run unwatched.

The session's tasks are the ones it owns (running.py owned_tasks: it launched a role or moved state on them, and no
other session has since). If one of their jobs (scripts/jobs.py) is running or ended unreported, and no
`jobs.py await` covering that task is running, the turn may not end: the reason says what to run. Finished work
sat unnoticed for up to an hour when a session ended its turn with no live wait (ISS-5, ISS-8).

Never blocks a role session (DELIVERY_ROLE), a second time in a row (stop_hook_active), or on its own error.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)


def main():
    if os.environ.get("DELIVERY_ROLE"):
        return 0
    try:
        hook = json.load(sys.stdin)
    except ValueError:
        return 0
    if hook.get("stop_hook_active") or not hook.get("transcript_path"):
        return 0
    import jobs
    import running
    owned = running.owned_tasks(hook["transcript_path"])
    if not owned:
        return 0
    pending = []
    for j in jobs.records():
        if j.get("task") not in owned:
            continue
        st, _ = jobs.state(j)
        if st == "running" or not j.get("reported"):
            pending.append((j, st))
    if not pending:
        return 0
    watched = jobs.awaits()
    every = any(not w["task_dirs"] for w in watched)
    covered = {t for w in watched for t in w["task_dirs"]}
    unwatched = [(j, st) for j, st in pending
                 if st != "running" or not (every or os.path.abspath(j["task_dir"]) in covered)]
    if not unwatched:
        return 0
    dirs = sorted({j["task_dir"] for j, _ in pending})
    cmd = f"python3 {os.path.join(HERE, 'jobs.py')} await " + " ".join(f"--task-dir {d}" for d in dirs)
    what = "; ".join(f"{j['task']}{' ' + j['unit'] if j.get('unit') else ''} {j['label']} "
                     f"({'running' if st == 'running' else 'ended, not yet read'})" for j, st in unwatched)
    print(json.dumps({"decision": "block", "reason": (
        f"Delivery jobs of your tasks are not being watched: {what}. Before ending the turn, run `{cmd}` in the "
        "background so its end notifies you (Bash run_in_background). It returns at once for a job that already ended. Run it again each time it "
        "returns while a job is still running.")}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001 - a broken hook must never trap a session
        print(f"jobs-stop hook error: {e}", file=sys.stderr)
        sys.exit(0)
