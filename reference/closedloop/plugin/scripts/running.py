#!/usr/bin/env python3
"""What the delivery loop is running right now: each role session, gate check and unit setup step, with how long
it has run and how long since its transcript last moved.

The roles are headless `claude -p --agent delivery:<role>` processes, not subagents, so no Claude Code view lists
them; this reads the process table instead.

  running.py           a table: task, unit, what (role sessions, gates, setup steps, PR watches, e2e runs),
                       running for, idle for, last tool call
  running.py --line    one status-line segment (empty when nothing runs); with --transcript it starts with how many
                       items that session needs from the operator (needs_you.py)
  --transcript PATH    only tasks this session owns: its own tool calls launched a role on the task or moved its
                       state, and no other session has since (claims in ~/.cache/delivery/claims/)
"""
import argparse
import glob
import json
import mmap
import os
import re
import subprocess
import sys
import time

PROJECTS = os.path.expanduser("~/.claude/projects")
IDLE_WARN, IDLE_ALARM = 300, 900  # a role silent this long is worth a look; this long, probably stuck
# The orchestrator runs these from the plugin root too, as `python3 scripts/transition.py ...`; the task dir
# argument (.closedloop-ai/delivery/...) is what marks a run as the loop's.
SCRIPT = re.compile(r"(?:^|[\s/])scripts/(unit-run|plan-run|arch-run|prd-close|transition)\.py\s+(\S+)(.*/delivery/.*)")


def etime_secs(s):
    """ps etime, [[dd-]hh:]mm:ss, in seconds."""
    days, _, rest = s.strip().rpartition("-")
    secs = 0
    for part in rest.split(":"):
        secs = secs * 60 + int(part)
    return secs + int(days or 0) * 86400


def flag(args, name):
    m = re.search(rf"{name}[ =](\S+)", args)
    return m.group(1) if m else None


def field(args, name):
    """A value from the JSON brief a role is launched with (it is the session's last argument)."""
    m = re.search(rf'"{name}": ("([^"]*)"|\d+)', args)
    return (m.group(2) if m.group(2) is not None else m.group(1)) if m else None


def parse(ps_text):
    """Rows from `ps -Ao pid=,ppid=,etime=,args= -ww`: role sessions, and script steps no role session runs under."""
    procs = []
    for line in ps_text.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and parts[0].isdigit():
            procs.append((int(parts[0]), int(parts[1]), etime_secs(parts[2]), parts[3]))
    rows, parents = [], set()
    for pid, ppid, secs, args in procs:
        m = re.search(r"--agent delivery:(\S+)", args)
        if not m or " -p " not in f" {args} ":
            continue
        parents.add(ppid)
        task_dir = field(args, "task_dir") or flag(args, "--add-dir") or ""
        rows.append({"pid": pid, "secs": secs, "task": os.path.basename(task_dir.rstrip("/")), "task_dir": task_dir,
                     "cwd": field(args, "worktree"), "unit": field(args, "unit") or "plan", "what": m.group(1), "mode": field(args, "mode"),
                     "round": field(args, "round"), "session": True})
    for pid, ppid, secs, args in procs:
        m = SCRIPT.search(args)
        # macOS framework Python runs as .../Python.app/Contents/MacOS/Python
        if not m or pid in parents or "python" not in args.split(None, 1)[0].lower():
            continue
        script, sub, rest = m.groups()
        if script == "transition" and sub != "advance":
            continue
        task_dir = flag(rest, "--task-dir") or flag(rest, "--dir") or \
            (rest.split()[0] if script == "transition" and rest.split() else "")
        if script == "transition":
            gate = next((g.group(1) for cpid, cppid, _, cargs in procs if cppid == pid
                         for g in [re.search(r"/scripts/gates/([\w-]+)", cargs)] if g), None)
            what = f"gates→{flag(rest, '--to')}" + (f" ({gate})" if gate else "")
        elif sub == "role":
            what = f"{flag(rest, '--role')} (starting)"
        else:
            what = sub
        rows.append({"pid": pid, "secs": secs, "task": os.path.basename(task_dir.rstrip("/")), "task_dir": task_dir,
                     "cwd": None, "unit": flag(rest, "--unit") or ("plan" if script in ("plan-run", "arch-run", "prd-close") else "task"), "what": what,
                     "mode": None, "round": None, "session": False})
    # Background work a session waits on with no role running (ISS-6: a session watching two PRs showed no
    # delivery line): a PR watch (watch-loop.sh <task_dir> <unit>) and an e2e run or proof (e2e-proof.py).
    for pid, ppid, secs, args in procs:
        argv = args.split()
        if len(argv) >= 4 and argv[0].endswith("bash") and argv[1].endswith("scripts/watch-loop.sh"):
            task_dir, unit, what = argv[2], argv[3], "watch PR"
        elif len(argv) >= 2 and "python" in argv[0].lower() and argv[1].endswith("e2e-proof.py") \
                and flag(args, "--task-dir"):
            task_dir, unit = flag(args, "--task-dir"), flag(args, "--unit") or "task"
            what = "e2e run" if "--record-run" in args else "e2e proof"
        else:
            continue
        rows.append({"pid": pid, "secs": secs, "task": os.path.basename(task_dir.rstrip("/")), "task_dir": task_dir,
                     "cwd": None, "unit": unit, "what": what, "mode": None, "round": None, "session": False})
    return rows


def cwds(pids):
    """pid -> working directory, in one lsof call."""
    if not pids:
        return {}
    out = subprocess.run(["lsof", "-a", "-d", "cwd", "-Fpn", "-p", ",".join(map(str, pids))],
                         capture_output=True, text=True).stdout
    found, pid = {}, None
    for line in out.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            found[pid] = line[1:]
    return found


def transcript(cwd, started):
    """The session transcript a process started in `cwd` at `started` writes, and its last write (subagents too)."""
    folder = os.path.join(PROJECTS, re.sub(r"[^A-Za-z0-9]", "-", cwd))
    best = None
    for path in glob.glob(os.path.join(folder, "*.jsonl")):
        mtime = os.path.getmtime(path)
        if mtime >= started - 5 and (best is None or mtime > best[1]):
            best = (path, mtime)
    if not best:
        return None, None
    path, last = best
    for sub in glob.glob(os.path.join(path[:-len(".jsonl")], "subagents", "*.jsonl")):
        last = max(last, os.path.getmtime(sub))
    return path, last


def last_tool(path):
    """The session's latest tool call, short."""
    with open(path, "rb") as fh:
        fh.seek(max(0, os.path.getsize(path) - 200_000))
        lines = fh.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("type") != "assistant":
            continue
        for part in reversed(entry.get("message", {}).get("content") or []):
            if isinstance(part, dict) and part.get("type") == "tool_use":
                inp = part.get("input") or {}
                detail = (inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("description")
                          or inp.get("query") or "")
                return f"{part.get('name')}: {' '.join(str(detail).split())}"[:100]
    return ""


def span(secs):
    secs = int(secs)
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    return f"{secs // 3600}h{secs % 3600 // 60:02d}m"


CLAIMS = os.path.expanduser("~/.cache/delivery/claims")
CLAIM_TTL = 3 * 86400
# A session acts on a task when one of its own tool calls launches a role on it or moves its state. Tool results do
# not count: they quote other tasks' paths (this script's table, ps, logs), which made every session's status line
# show every session's work.
# The task is the launcher's own --task-dir/--dir argument, or transition.py's task_dir: a path merely mentioned in
# the same call (an ls, a cat, a --help) is not acting on it.
ACTS = re.compile(rb"(?:unit-run|plan-run|arch-run|prd-close|jobs|e2e-proof|question-digest)\.py\s+[a-z-]+\b[^;&|\n]*?--(?:task-)?dir[ =]([^\s;&|]+)"
                  rb"|transition\.py\s+(?:advance|plan-revised|set-plan|set-unit|add-unit|init|rebased)\s+([^\s;&|]+)"
                  rb"|watch-loop\.sh\s+([^\s;&|]+)")
ASSIGN = re.compile(rb"(?<![\w$])([A-Za-z_]\w*)=([^\s;&|]+)")
VAR = re.compile(rb"\$\{?([A-Za-z_]\w*)\}?")
TASK_PATH = re.compile(rb"\.closedloop-ai/delivery/([A-Za-z0-9._-]+)")


def acted_on(line):
    """Task dir names a transcript line's launcher and transition calls act on, with shell variables expanded."""
    env = {}
    for m in ASSIGN.finditer(line):
        env[m.group(1)] = m.group(2).strip(b'\\"\'')
    out = set()
    for m in ACTS.finditer(line):
        arg = (m.group(1) or m.group(2) or m.group(3)).strip(b'\\"\'')
        for _ in range(3):
            arg = VAR.sub(lambda v: env.get(v.group(1), b""), arg)
        t = TASK_PATH.search(arg)
        if t:
            out.add(t.group(1).decode())
    return out
STAMP = re.compile(rb'"timestamp":\s*"([^"]+)"')
ASSISTANT = re.compile(rb'"type":\s*"assistant"')
TOOL_USE = re.compile(rb'"type":\s*"tool_use"')


def acted(transcript_path, claim):
    """Update claim {offset, tasks: {task: last time}} with the transcript's new assistant lines that act on a task."""
    with open(transcript_path, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as text:
        start = claim.get("offset", 0) if claim.get("offset", 0) <= len(text) else 0
        last = text.rfind(b"\n", start)
        end = last + 1 if last != -1 else start  # whole lines only; a line still being written waits
        pos = start
        while pos < end:
            nl = text.find(b"\n", pos, end)
            line = text[pos:nl if nl != -1 else end]
            pos = (nl if nl != -1 else end) + 1
            if not ACTS.search(line) or not ASSISTANT.search(line) or not TOOL_USE.search(line):
                continue
            ts = STAMP.search(line)
            when = ts.group(1).decode() if ts else ""
            for task in acted_on(line):
                if when >= claim["tasks"].get(task, ""):
                    claim["tasks"][task] = when
        claim["offset"] = end
    return claim


def owned(rows, transcript_path):
    """The rows of tasks this session owns (owned_tasks)."""
    keep = owned_tasks(transcript_path)
    return [r for r in rows if r["task"] in keep]


def owned_tasks(transcript_path):
    """Names of the tasks this session owns: it acted on the task (a role launch or a state move in its own tool
    calls), and no other session acted on it since. Each session records what it acted on in CLAIMS/<session>.json;
    the latest claim on a task wins, so a task handed to a new session leaves the old one's status line."""
    session = os.path.splitext(os.path.basename(transcript_path))[0]
    os.makedirs(CLAIMS, exist_ok=True)
    mine_path = os.path.join(CLAIMS, f"{session}.json")
    try:
        with open(mine_path) as fh:
            mine = json.load(fh)
    except (OSError, ValueError):
        mine = {"offset": 0, "tasks": {}}
    try:
        mine = acted(transcript_path, mine)
    except (OSError, ValueError):  # no transcript yet, or an empty one
        return set()
    tmp = f"{mine_path}.{os.getpid()}"
    with open(tmp, "w") as fh:
        json.dump(mine, fh)
    os.replace(tmp, mine_path)
    latest = {}
    now = time.time()
    for path in glob.glob(os.path.join(CLAIMS, "*.json")):
        if path == mine_path or now - os.path.getmtime(path) > CLAIM_TTL:
            continue
        try:
            with open(path) as fh:
                for task, when in json.load(fh).get("tasks", {}).items():
                    latest[task] = max(latest.get(task, ""), when)
        except (OSError, ValueError):
            continue
    return {t for t, when in mine["tasks"].items() if when >= latest.get(t, "")}


def collect(tools=False, transcript_path=None):
    ps = subprocess.run(["ps", "-Ao", "pid=,ppid=,etime=,args=", "-ww"], capture_output=True, text=True).stdout
    rows = parse(ps)
    if transcript_path:
        rows = owned(rows, transcript_path)
    now = time.time()
    where = cwds([r["pid"] for r in rows if r["session"] and not r["cwd"]])  # lsof is the slow part
    for r in rows:
        r["idle"], r["tool"] = None, ""
        cwd = r["cwd"] or where.get(r["pid"])
        if r["session"] and cwd:
            path, last = transcript(cwd, now - r["secs"])
            if last:
                r["idle"] = now - last
            if tools and path:
                r["tool"] = last_tool(path)
    return sorted(rows, key=lambda r: (r["task"], r["unit"], -r["secs"]))


def label(r):
    return r["what"] + (f" {r['mode']}" if r["mode"] and r["mode"] != "null" else "") + \
        (f" r{r['round']}" if r["round"] and r["round"] != "1" else "")


def line(rows, needs=0):
    if not rows and not needs:
        return ""
    dim, yellow, red, cyan, reset = "\033[2m", "\033[33m", "\033[31m", "\033[36m", "\033[0m"
    out, task = [f"{yellow}● {needs} need{'s' if needs == 1 else ''} you{reset}"] if needs else [], None
    for r in rows:
        text = (f"{cyan}{r['task']}{reset} " if r["task"] != task else "") + f"{r['unit']} {label(r)} {span(r['secs'])}"
        task = r["task"]
        if r["idle"] is not None and r["idle"] >= IDLE_WARN:
            text += f" {red if r['idle'] >= IDLE_ALARM else yellow}idle {span(r['idle'])}{reset}"
        out.append(text)
    return f"{dim}⚙ delivery{reset} " + f"{dim} · {reset}".join(out)


def table(rows):
    if not rows:
        return "nothing running"
    head = ("TASK", "UNIT", "WHAT", "FOR", "IDLE", "PID", "LAST TOOL CALL")
    body = [(r["task"], r["unit"], label(r), span(r["secs"]), "" if r["idle"] is None else span(r["idle"]),
             str(r["pid"]), r["tool"]) for r in rows]
    widths = [max(len(x[i]) for x in [head] + body) for i in range(len(head) - 1)]
    return "\n".join("  ".join(x[i].ljust(widths[i]) for i in range(len(widths))) + "  " + x[-1]
                     for x in [head] + body)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--line", action="store_true", help="one status-line segment")
    ap.add_argument("--transcript", help="only the work of tasks this session transcript names")
    a = ap.parse_args()
    rows = collect(tools=not a.line, transcript_path=a.transcript)
    needs = 0
    if a.line and a.transcript:
        try:
            import needs_you  # it imports this module
            needs = len(needs_you.of_tasks(needs_you.owned_dirs(a.transcript)))
        except Exception:  # noqa: BLE001 - the line still says what runs
            pass
    out = line(rows, needs) if a.line else table(rows)
    if out:
        print(out)


if __name__ == "__main__":
    sys.exit(main())
