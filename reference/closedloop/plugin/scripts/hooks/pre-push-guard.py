#!/usr/bin/env python3
"""PreToolUse guard: no push from a unit worktree before the unit is cleared to merge.

Refuses a shell command that runs `git push` or a gh-stack command that pushes (`gh stack push`, `submit`,
`sync`, `link`) (also inside `&&`/`||`/`;`/`|`
chains, after `cd <dir>`, with `git -C <dir>`, and inside `bash -c`/`sh -c`/`eval`) from a
directory inside a delivery unit's worktree, unless that unit is at `merge` or later and every
enabled gate of its `build`, `hygiene` and `review` steps last recorded `pass` or `waived` at the
worktree's current HEAD. Pushing is the orchestrator's act, after the human approves the merge step.

Shell tools: Claude Code's `Bash` (`tool_input.command`, a string, run from the event's `cwd`) and
LemonCrow's `mcp__lc__bash` (`tool_input.command`, a string or an array of strings each run in its own
subshell, from `tool_input.cwd` when given; `tool_input.input`, text sent to an interactive session, is
checked as a command from the same directory, the best known one).

Unit worktrees are found in the `state.json` of every task dir under $DELIVERY_TASKS_ROOT (default:
<repo.root>/<parent of repo.work_dir> from config/params.json). Gates come from
$DELIVERY_GATES_CONFIG (default config/gates.json). Silent (exit 0) for everything that is not a
push from a unit worktree.
"""
import glob
import json
import os
import re
import shlex
import subprocess
import sys

PLUGIN = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CLEARED = ("merge", "merged", "reconciled")
STEPS = ("build", "hygiene", "review")
PASSING = ("pass", "waived")
WRAPPERS = ("env", "command", "time", "nohup", "exec", "sudo", "builtin")
SHELLS = ("bash", "sh", "zsh", "dash")
GIT_OPTS_WITH_VALUE = ("-c", "--git-dir", "--namespace", "--exec-path", "--config-env")
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
SHELL_TOOLS = ("Bash", "mcp__lc__bash")
# gh-stack commands that push branches: `link` and `submit` push the branches they name, `sync` pushes the stack.
STACK_PUSHES = ("push", "submit", "sync", "link")
PUSH_WORDS = re.compile(r"\bpush\b|\bgh\b.*\bstack\b")


def block(reason):
    print(reason, file=sys.stderr)
    sys.exit(2)


def segments(cmd):
    """Token lists of the simple commands in cmd, split at shell operators; None if unparsable."""
    lex = shlex.shlex(cmd.replace("\\\n", " ").replace("\n", " ; "), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        tokens = list(lex)
    except ValueError:
        return None
    out, cur = [], []
    for t in tokens:
        if t and all(ch in "();<>|&" for ch in t):
            if cur:
                out.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        out.append(cur)
    return out


def resolve(cwd, path):
    return os.path.normpath(os.path.join(cwd, os.path.expanduser(path)))


def push_dirs(cmd, cwd, depth=0):
    """Directories each `git push` / `gh stack push` in cmd runs from."""
    segs = segments(cmd)
    if segs is None:
        # Unbalanced quoting: the shell would refuse it too; assume the worst for anything push-shaped.
        return [cwd] if re.search(r"\bgit\b.*\bpush\b|\bgh\b.*\bstack\b.*\b(push|submit|sync|link)\b", cmd) else []
    dirs = []
    for seg in segs:
        while seg and (ASSIGNMENT.match(seg[0]) or os.path.basename(seg[0]) in WRAPPERS):
            seg = seg[1:]
        if not seg:
            continue
        prog = os.path.basename(seg[0])
        if prog in ("cd", "pushd"):
            if len(seg) == 1:
                cwd = os.path.expanduser("~")
            elif seg[1] != "-":
                cwd = resolve(cwd, seg[1])
        elif prog in SHELLS and "-c" in seg and depth < 3:
            i = seg.index("-c")
            if i + 1 < len(seg):
                dirs += push_dirs(seg[i + 1], cwd, depth + 1)
        elif prog == "eval" and depth < 3:
            dirs += push_dirs(" ".join(seg[1:]), cwd, depth + 1)
        elif prog == "git":
            d, i = cwd, 1
            while i < len(seg):
                t = seg[i]
                if t == "-C" and i + 1 < len(seg):
                    d = resolve(d, seg[i + 1])
                    i += 2
                elif t == "--work-tree" and i + 1 < len(seg):
                    d = resolve(d, seg[i + 1])
                    i += 2
                elif t.startswith("--work-tree="):
                    d = resolve(d, t.split("=", 1)[1])
                    i += 1
                elif t in GIT_OPTS_WITH_VALUE:
                    i += 2
                elif t.startswith("-"):
                    i += 1
                else:
                    break
            if i < len(seg) and seg[i] == "push":
                dirs.append(d)
        elif prog == "gh":
            words = [t for t in seg[1:] if not t.startswith("-")]
            if words[:1] == ["stack"] and words[1:2] and words[1] in STACK_PUSHES:
                dirs.append(cwd)
    return dirs


def tasks_root():
    env = os.environ.get("DELIVERY_TASKS_ROOT")
    if env:
        return os.path.expanduser(env)
    with open(os.path.join(PLUGIN, "config", "params.json")) as fh:
        repo = json.load(fh)["repo"]
    return os.path.join(os.path.expanduser(repo["root"]), os.path.dirname(repo["work_dir"]))


def owners(dirs):
    """(task_id, unit) for every unit whose worktree contains one of dirs."""
    real = [os.path.realpath(d) for d in dirs]
    found = []
    for path in sorted(glob.glob(os.path.join(tasks_root(), "*", "state.json"))):
        try:
            with open(path) as fh:
                st = json.load(fh)
            units = st["units"]
        except (OSError, ValueError, KeyError, TypeError) as e:
            block(f"pre-push-guard: cannot read {path} ({e}), so cannot tell whether this push is from a "
                  "unit worktree. Fix the task state with transition.py.")
        for u in units:
            if not u.get("worktree"):
                continue
            wt = os.path.realpath(u["worktree"])
            if any(d == wt or d.startswith(wt + os.sep) for d in real):
                found.append((st.get("task_id", os.path.basename(os.path.dirname(path))), u))
    return found


def required_gates():
    path = os.environ.get("DELIVERY_GATES_CONFIG", os.path.join(PLUGIN, "config", "gates.json"))
    with open(path) as fh:
        cfg = json.load(fh)
    names = []
    for step in STEPS:
        for g in cfg["steps"].get(step, []):
            if g in cfg["enabled"] and g not in names:
                names.append(g)
    return names


def missing(task_id, unit, gates):
    """What stops this unit's worktree from pushing; empty when it may push."""
    name = f"{task_id}/{unit['id']}"
    if unit.get("status") not in CLEARED:
        return [f"{name} is at {unit.get('status')}; a unit pushes only at merge or later"]
    p = subprocess.run(["git", "-C", unit["worktree"], "rev-parse", "HEAD"], capture_output=True, text=True)
    if p.returncode != 0:
        return [f"{name}: cannot read HEAD of {unit['worktree']}: {p.stderr.strip()[:200]}"]
    head = p.stdout.strip()
    out = []
    for g in gates:
        rec = (unit.get("gates") or {}).get(g)
        if not rec:
            out.append(f"{name}: gate {g} has no recorded result")
        elif rec.get("result") not in PASSING:
            out.append(f"{name}: gate {g} last recorded {rec.get('result')}")
        elif (rec.get("commit") or "") != head:
            out.append(f"{name}: gate {g} passed at {str(rec.get('commit'))[:12]}, not at HEAD {head[:12]}")
    return out


def commands(tool_input):
    """Every command string the tool call runs: `command` as a string or each element of an array, and `input`."""
    cmd = tool_input.get("command")
    cmds = list(cmd) if isinstance(cmd, list) else [cmd]
    cmds.append(tool_input.get("input"))
    return [c for c in cmds if isinstance(c, str) and c]


def main():
    try:
        event = json.load(sys.stdin)
    except ValueError:
        block("pre-push-guard: unreadable hook input")
    if event.get("tool_name", "Bash") not in SHELL_TOOLS:
        sys.exit(0)
    tool_input = event.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        block("pre-push-guard: unreadable tool_input")
    cmds = [c for c in commands(tool_input) if PUSH_WORDS.search(c)]
    if not cmds:
        sys.exit(0)
    cwd = event.get("cwd") or os.getcwd()
    if isinstance(tool_input.get("cwd"), str) and tool_input["cwd"]:
        cwd = resolve(cwd, tool_input["cwd"])
    dirs = [d for c in cmds for d in push_dirs(c, cwd)]
    if not dirs:
        sys.exit(0)
    try:
        units = owners(dirs)
        gates = required_gates() if units else []
    except (OSError, ValueError, KeyError) as e:
        block(f"pre-push-guard: cannot read the delivery config ({type(e).__name__}: {e})")
    problems = [p for task_id, u in units for p in missing(task_id, u, gates)]
    if problems:
        block("pre-push-guard: push refused from a delivery unit worktree:\n  " + "\n  ".join(problems) +
              "\nPushing is the orchestrator's act, after the unit's build, hygiene and review gates pass at "
              "HEAD and the human approves the merge step (transition.py advance --to merge).")
    sys.exit(0)


if __name__ == "__main__":
    main()
