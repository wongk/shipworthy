#!/usr/bin/env python3
"""PreToolUse guard: the system's own enforcement machinery is the human's to change (spec: Deterministic components,
"Enforcement machinery is off limits"), at every autonomy level.

Blocks, in any session where the plugin is enabled:
1. A file tool (Write, Edit, MultiEdit, NotebookEdit) writing inside the plugin: its gate scripts, schemas,
   transition script, agent and reference (skill) definitions, skeletons, hooks, config and eval set.
2. A shell command whose write targets (a redirection, tee, sed -i, mv, cp, ln, rm, truncate, touch, chmod,
   install, patch, or git -C <plugin> with a command that changes files) lie inside the plugin. Running the plugin's
   scripts, or reading them, is allowed.
3. A file tool writing a `machinery_paths` path (params: CI and hook configuration, team agent and skill
   definitions, the repository's own lint gates) in the product repository or a delivery worktree. A shell write to
   those is not parsed here; the `machinery-check` gate refuses any such committed change without the human's
   approval. Once the human approved a path for a unit (the orchestrator records it: `transition.py waive --gate
   machinery:<path> --unit U --by <who> --reason <what>`), that unit's worktree may write it.

The human changes the system from a session started with DELIVERY_SYSTEM_CHANGE=1 in its environment (the hook
reads Claude Code's own environment, which no command an agent runs can set), or with the plugin disabled.
Silent (exit 0) for everything else.
"""
import json
import os
import re
import shlex
import sys

PLUGIN = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(PLUGIN, "scripts"))
from patches import glob_re  # noqa: E402  the gates' reading of a machinery_paths glob
import push_guard as pp  # noqa: E402  shell words the pre-push and pr guards read the same way
import support  # noqa: E402
FILE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
SHELL_TOOLS = ("Bash", "mcp__lc__bash")
WORKTREES = os.path.expanduser("~/.cache/delivery/worktrees")
ALL_ARGS = ("tee", "rm", "truncate", "touch", "chmod", "chown", "unlink", "rmdir", "mkdir")
LAST_ARG = ("cp", "ln", "install", "rsync")
GIT_WRITES = ("apply", "checkout", "reset", "restore", "commit", "am", "merge", "rebase", "pull", "stash", "clean",
              "rm", "mv", "switch", "cherry-pick", "revert")


def block(reason):
    print(reason, file=sys.stderr)
    sys.exit(2)


def inside(path, root):
    p, r = os.path.realpath(path), os.path.realpath(root)
    return p == r or p.startswith(r + os.sep)


def params():
    try:
        return support.plugin_params()
    except (OSError, ValueError):
        return {}


def repo_relative(path):
    """path relative to the product repository or the delivery worktree holding it, or None."""
    prm = params()
    roots = []
    root = (prm.get("repo") or {}).get("root")
    if root:
        roots.append(os.path.expanduser(root))
    real = os.path.realpath(path)
    wt = os.path.realpath(WORKTREES)
    if real.startswith(wt + os.sep):
        roots.append(os.path.join(wt, real[len(wt) + 1:].split(os.sep)[0]))
    for r in roots:
        if inside(real, r):
            return os.path.relpath(real, os.path.realpath(r))
    return None


def machinery(rel):
    return any(glob_re(g).match(rel) for g in params().get("machinery_paths") or [])


def why_file(path):
    if not path:
        return None
    path = os.path.abspath(os.path.expanduser(path))
    if inside(path, PLUGIN):
        return (f"{path} is the delivery system's own machinery (gate scripts, schemas, agent and skill "
                "definitions, hooks, config, evals)")
    rel = repo_relative(path)
    if rel and machinery(rel) and not approved(path, rel):
        return (f"{rel} is enforcement machinery of the repository (params machinery_paths): the operator approves a "
                "change to it, asked in the digest")
    return None


def approved(path, rel):
    """True when `path` is in a delivery unit's worktree and the human approved `rel` for that unit (a
    `machinery:<rel>` waiver in its task's state)."""
    import glob
    env = os.environ.get("DELIVERY_TASKS_ROOT")
    if env:
        root = os.path.expanduser(env)
    else:
        repo = params().get("repo") or {}
        if not repo.get("root") or not repo.get("work_dir"):
            return False
        root = os.path.join(os.path.expanduser(repo["root"]), os.path.dirname(repo["work_dir"]))
    real = os.path.realpath(path)
    for sp in glob.glob(os.path.join(root, "*", "state.json")):
        try:
            with open(sp) as fh:
                st = json.load(fh)
        except (OSError, ValueError):
            continue
        for u in st.get("units") or []:
            wt = u.get("worktree")
            if wt and inside(real, os.path.realpath(wt)) and any(
                    w.get("gate") == f"machinery:{rel}" and w.get("unit") == u.get("id") for w in st.get("waivers") or []):
                return True
    return False


HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2\s*(?=\n|$)", re.S)
WRITE_WORDS = re.compile(r">|\btee\b|\bsed\s+-i|\bmv\b|\bcp\b|\brm\b|\btruncate\b|\bln\b|\bgit\b|\bpatch\b|"
                         r"\binstall\b|\bchmod\b|\btouch\b|\bperl\s+-p?i")


def strip_heredocs(cmd):
    """The command with each here-document body removed: its text is input, not commands."""
    return HEREDOC.sub(lambda m: m.group(0).split("\n", 1)[0] + "\n", cmd)


class Unknown(Exception):
    """A write target names a shell variable the command does not set."""


VAR = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")


def expand(p, env):
    """`p` with $NAME and ${NAME} from the command's own assignments, else the environment (ISS-10:
    `T=<task dir>; cat >> $T/answers.md` was read as a path under the plugin root)."""
    def one(m):
        name = m.group(1)
        if name in env:
            return env[name]
        if name in os.environ:
            return os.environ[name]
        raise Unknown(name)
    return os.path.expanduser(VAR.sub(one, p))


def at(cwd, p, env=None):
    return os.path.join(cwd, expand(p, env or {}))


def edited_in_place(prog, words):
    """The files `sed` or `perl` edits in place, given the words after its name; [] without an in-place option. The
    script is not a file: it is an option's value, or the first word that is no option. BSD sed's separate empty
    suffix (`-i ''`) made the script look like a file under the working directory (ISS-18)."""
    files, script, in_place, i = [], False, False, 0
    while i < len(words):
        t = words[i]
        i += 1
        if t == "--":
            files += words[i:]
            break
        if t.startswith("--"):
            in_place |= t.split("=")[0] == "--in-place"
            if t.split("=")[0] in ("--expression", "--file"):
                script = True
                i += "=" not in t
            continue
        if not t.startswith("-") or t == "-":
            files.append(t)
            continue
        for k, ch in enumerate(t[1:], 1):
            if ch == "i":  # the rest of the word is the backup suffix
                in_place = True
                if prog == "sed" and k == len(t) - 1 and words[i:i + 1] == [""]:
                    i += 1
                break
            if ch in ("ef" if prog == "sed" else "eE"):
                script = True
                i += k == len(t) - 1
                break
            if prog == "perl" and ch in "IMm":  # the rest names a directory or module
                break
    if not in_place:
        return []
    return files if script else files[1:]


def write_targets(cmd, cwd, depth=0):
    """Paths a shell command writes, as far as its words show (also inside `bash -c`/`sh -c`/`eval`, after shell
    keywords and wrapper options, past git's global options); None when it cannot be parsed."""
    cmd = strip_heredocs(cmd)
    lex = shlex.shlex(cmd.replace("\\\n", " ").replace("\n", " ; "), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        tokens = list(lex)
    except ValueError:
        return None
    out, seg, here, env = [], [], [cwd], {}

    def flush(seg):
        where = here[0]
        while seg:
            m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", seg[0])
            if m:
                env[m.group(1)] = expand(m.group(2), env)
                seg = seg[1:]
                continue
            if seg[0] in pp.KEYWORDS:
                seg = seg[1:]
                continue
            wrapper = os.path.basename(seg[0])
            if wrapper not in pp.WRAPPERS:
                break
            seg = seg[1:]
            while seg and seg[0].startswith("-") and seg[0] != "-":
                t = seg[0]
                if wrapper == "env" and t in ("-C", "--chdir") and len(seg) > 1:
                    where, seg = at(where, seg[1], env), seg[2:]
                elif wrapper == "env" and t.startswith("--chdir="):
                    where, seg = at(where, t.split("=", 1)[1], env), seg[1:]
                elif t in pp.WRAPPER_VALUE_OPTS.get(wrapper, ()):
                    seg = seg[2:]
                else:
                    seg = seg[1:]
        if not seg:
            return
        prog0 = os.path.basename(seg[0])
        shell_c = (next((i for i, t in enumerate(seg[1:], 1) if pp.SHELL_C.match(t)), None)
                   if prog0 in pp.SHELLS else None)
        if shell_c is not None or prog0 == "eval":
            body = (seg[shell_c + 1] if shell_c + 1 < len(seg) else "") if shell_c is not None else " ".join(seg[1:])
            nested = write_targets(body, where, depth + 1) if depth < pp.MAX_DEPTH and body else (None if body else [])
            if nested is None:
                raise Unknown("a nested shell command")
            out.extend(nested)
            return
        prog, args = os.path.basename(seg[0]), [a for a in seg[1:] if not a.startswith("-")]
        cwd = where
        if prog in ("cd", "pushd"):
            here[0] = at(cwd, args[0], env) if args else os.path.expanduser("~")
        elif prog in ALL_ARGS:
            out.extend(at(cwd, a, env) for a in args)
        elif prog in LAST_ARG and args:
            out.append(at(cwd, args[-1], env))
        elif prog == "mv":
            out.extend(at(cwd, a, env) for a in args)
        elif prog in ("sed", "perl"):
            out.extend(at(cwd, a, env) for a in edited_in_place(prog, seg[1:]))
        elif prog == "patch":
            out.append(cwd)
        elif prog == "git":
            d, i = cwd, 1
            while i < len(seg):  # git's global options: -C, --work-tree[=], -c k=v, --no-pager, -P, ...
                t = seg[i]
                if t in ("-C", "--work-tree") and i + 1 < len(seg):
                    d, i = at(d, seg[i + 1], env), i + 2
                elif t.startswith("--work-tree="):
                    d, i = at(d, t.split("=", 1)[1], env), i + 1
                elif t in pp.GIT_OPTS_WITH_VALUE:
                    i += 2
                elif t.startswith("-"):
                    i += 1
                else:
                    break
            if i < len(seg) and seg[i] in GIT_WRITES:
                out.append(d)

    i = 0
    try:
        while i < len(tokens):
            t = tokens[i]
            if t in (">", ">>", ">|", "&>", "&>>") and i + 1 < len(tokens):
                out.append(at(here[0], tokens[i + 1], env))
                i += 2
                continue
            if t and all(ch in "();<>|&" for ch in t):
                flush(seg)
                seg = []
            else:
                seg.append(t)
            i += 1
        flush(seg)
    except Unknown:
        return None  # a target the command's words cannot place: unparsable
    return out


def main():
    try:
        event = json.load(sys.stdin)
    except ValueError:
        block("guard-machinery: unreadable hook input")
    if os.environ.get("DELIVERY_SYSTEM_CHANGE") == "1":
        sys.exit(0)
    tool = event.get("tool_name", "")
    args = event.get("tool_input") or {}
    cwd = event.get("cwd") or os.getcwd()
    rule = ("A change to the system's machinery is the human's to make, at every autonomy level: put it in the "
            "question digest as a system change")
    if tool in FILE_TOOLS:
        why = why_file(args.get("file_path") or args.get("notebook_path") or "")
        if why:
            block(f"guard-machinery: {why}. {rule}.")
    elif tool in SHELL_TOOLS:
        cmds = args.get("command") or ""
        cmds = list(cmds) if isinstance(cmds, list) else [cmds]
        for cmd in cmds:
            if not isinstance(cmd, str) or not cmd.strip():
                continue
            real, given = os.path.realpath(PLUGIN), PLUGIN
            mentions = any(x in cmd for x in (real, given, given.replace(os.path.expanduser("~"), "~")))
            if not mentions and not inside(cwd, PLUGIN):
                continue
            targets = write_targets(cmd, cwd)
            if targets is None:
                # Unparsable: refuse only a command that names the plugin and could write; one that merely runs
                # from the plugin root (the orchestrator does) is let through.
                if mentions and WRITE_WORDS.search(cmd):
                    block(f"guard-machinery: cannot parse this command, and it names the delivery plugin. {rule}.")
                continue
            hits = [t for t in targets if inside(t, PLUGIN)]
            if hits:
                block(f"guard-machinery: this command writes inside the delivery plugin ({hits[0]}). {rule}.")
    sys.exit(0)


if __name__ == "__main__":
    main()
