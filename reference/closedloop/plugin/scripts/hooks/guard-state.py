#!/usr/bin/env python3
"""PreToolUse guard: only transition.py writes delivery state.

Blocks file tools that target .closedloop-ai/delivery/<task>/state.json (or its
lock), and shell commands that mention that file without going through
transition.py. Blocks agents from running `transition.py waive`, which is
human-only. Silent (exit 0) for everything else, so it costs nothing in
sessions that never touch delivery state.
"""
import json
import re
import sys

STATE = re.compile(r"\.closedloop-ai/delivery/[^/\s'\"]+/(state\.json|state\.lock|\.state\.[^/\s]*)")
FILE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")


def block(reason):
    print(reason, file=sys.stderr)
    sys.exit(2)


SHELL_TOOLS = ("Bash", "mcp__lc__bash")


def main():
    try:
        event = json.load(sys.stdin)
    except ValueError:
        block("guard-state: unreadable hook input")
    tool = event.get("tool_name", "")
    args = event.get("tool_input") or {}
    if tool in FILE_TOOLS:
        path = args.get("file_path") or args.get("notebook_path") or ""
        if STATE.search(path):
            block("guard-state: state.json is written only by transition.py. "
                  "Request the change with `transition.py advance|add-unit|set-unit`.")
    elif tool in SHELL_TOOLS:
        # Bash sends one command string; the LemonCrow shell sends a string or an array, or REPL input.
        cmds = args.get("command") or ""
        cmds = list(cmds) if isinstance(cmds, list) else [cmds]
        cmds.append(args.get("input") or "")
        for cmd in cmds:
            if not isinstance(cmd, str):
                continue
            if re.search(r"transition\.py\b[^|;&]*\bwaive\b", cmd):
                block("guard-state: waivers are human-only. Put the gate and the reason in the question digest.")
            if STATE.search(cmd) and not re.search(r"transition\.py\b", cmd):
                if re.search(r"(>|\btee\b|\bsed\s+-i|\bmv\b|\bcp\b|\brm\b|\btruncate\b|\bln\b|\bpython|\bnode\b|\bperl\b|\bjq\b.*>)", cmd):
                    block("guard-state: state.json is written only by transition.py.")
    sys.exit(0)


if __name__ == "__main__":
    main()
