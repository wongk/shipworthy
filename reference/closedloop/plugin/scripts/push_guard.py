"""The pre-push guard (hooks/pre-push-guard.py): no push from a unit worktree before the unit is cleared to merge.
Its shell parsing and unit lookup are the pr guard's too.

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

import clearance
import support

CLEARED = ("merge", "merged", "reconciled")
WRAPPERS = ("env", "command", "time", "nohup", "exec", "sudo", "builtin")
# Options of a wrapper that take a value (`sudo -u me git push`): the value is not the command.
WRAPPER_VALUE_OPTS = {"sudo": ("-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U", "-T"),
                      "env": ("-u", "--unset", "-S", "--split-string"), "time": ("-o", "-f")}
# Shell words that come before a simple command: `for b in x; do git push; done`, `! git push`, `{ git push; }`.
KEYWORDS = ("do", "then", "else", "elif", "if", "while", "until", "{", "}", "!")
SHELL_C = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")  # -c, and a cluster carrying it: -lc, -ec, -xc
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


MAX_DEPTH = 3  # nested `bash -c` / `eval` bodies walked; a deeper one is treated as unparsable


def simple_commands(cmd, cwd, depth=0):
    """(argv, dir) for each simple command cmd runs: shell keywords, assignments and wrappers (with their options)
    stripped, `cd`/`pushd` followed, `env -C` applied, and the body of `bash -c`/`sh -c` (any option cluster
    carrying `c`: `-lc`, `-ec`) and `eval` walked. (None, dir) when cmd, or a body inside it, cannot be parsed,
    or nests deeper than MAX_DEPTH: the caller decides what an unreadable command may do. The pre-push guard,
    the pr guard and the machinery guard read commands through this one walker."""
    segs = segments(cmd)
    if segs is None:
        yield None, cwd
        return
    for seg in segs:
        here = cwd  # `env -C dir` moves this command only
        while seg:
            if ASSIGNMENT.match(seg[0]) or seg[0] in KEYWORDS:
                seg = seg[1:]
                continue
            wrapper = os.path.basename(seg[0])
            if wrapper not in WRAPPERS:
                break
            seg = seg[1:]
            while seg and seg[0].startswith("-") and seg[0] != "-":
                t = seg[0]
                if wrapper == "env" and t in ("-C", "--chdir") and len(seg) > 1:
                    here, seg = resolve(here, seg[1]), seg[2:]
                elif wrapper == "env" and t.startswith("--chdir="):
                    here, seg = resolve(here, t.split("=", 1)[1]), seg[1:]
                elif t in WRAPPER_VALUE_OPTS.get(wrapper, ()):
                    seg = seg[2:]
                else:
                    seg = seg[1:]
        if not seg:
            continue
        prog = os.path.basename(seg[0])
        shell_c = next((i for i, t in enumerate(seg[1:], 1) if SHELL_C.match(t)), None) if prog in SHELLS else None
        if prog in ("cd", "pushd"):
            if len(seg) == 1:
                cwd = os.path.expanduser("~")
            elif seg[1] != "-":
                cwd = resolve(cwd, seg[1])
        elif shell_c is not None or prog == "eval":
            body = (seg[shell_c + 1] if shell_c + 1 < len(seg) else "") if shell_c is not None else " ".join(seg[1:])
            if depth >= MAX_DEPTH:
                yield None, here
            elif body:
                yield from simple_commands(body, here, depth + 1)
        else:
            yield seg, here


def git_subcommand(seg, here):
    """(the directory git works in, the index of its subcommand in seg) for a `git ...` argv: global options
    (`-C`, `--work-tree`, `-c k=v`, `--no-pager`, `-P`, ...) skipped. The index is len(seg) when there is none."""
    d, i = here, 1
    while i < len(seg):
        t = seg[i]
        if t in ("-C", "--work-tree") and i + 1 < len(seg):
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
    return d, i


def push_dirs(cmd, cwd):
    """Directories each `git push` / `gh stack push` in cmd runs from."""
    dirs = []
    for seg, here in simple_commands(cmd, cwd):
        if seg is None:
            # Unbalanced quoting: the shell would refuse it too; assume the worst for anything push-shaped.
            if re.search(r"\bgit\b.*\bpush\b|\bgh\b.*\bstack\b.*\b(push|submit|sync|link)\b", cmd):
                dirs.append(here)
            continue
        prog = os.path.basename(seg[0])
        if prog == "git":
            d, i = git_subcommand(seg, here)
            if i < len(seg) and seg[i] == "push":
                dirs.append(d)
        elif prog == "gh":
            words = [t for t in seg[1:] if not t.startswith("-")]
            if words[:1] == ["stack"] and words[1:2] and words[1] in STACK_PUSHES:
                dirs.append(here)
    return dirs


def tasks_root():
    env = os.environ.get("DELIVERY_TASKS_ROOT")
    if env:
        return os.path.expanduser(env)
    repo = support.plugin_params()["repo"]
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


def missing(task_id, unit, gates, enabled_at=None):
    """What stops this unit's worktree from pushing; empty when it may push."""
    name = f"{task_id}/{unit['id']}"
    if unit.get("status") not in CLEARED:
        return [f"{name} is at {unit.get('status')}; a unit pushes only at merge or later"]
    p = subprocess.run(["git", "-C", unit["worktree"], "rev-parse", "HEAD"], capture_output=True, text=True)
    if p.returncode != 0:
        return [f"{name}: cannot read HEAD of {unit['worktree']}: {p.stderr.strip()[:200]}"]
    head = p.stdout.strip()
    return [f"{name}: {line}" for line in clearance.problems(unit, head, gates, enabled_at)[0]]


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
        gates = clearance.step_gates() if units else []
    except (OSError, ValueError, KeyError) as e:
        block(f"pre-push-guard: cannot read the delivery config ({type(e).__name__}: {e})")
    problems = [p for task_id, u in units for p in missing(task_id, u, gates)]
    if problems:
        block("pre-push-guard: push refused from a delivery unit worktree:\n  " + "\n  ".join(problems) +
              "\nPushing is the orchestrator's act, after the unit's build, hygiene and review gates pass at "
              "HEAD and the human approves the merge step (transition.py advance --to merge).")
    sys.exit(0)

