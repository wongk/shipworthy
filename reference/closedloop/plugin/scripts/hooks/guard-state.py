#!/usr/bin/env python3
"""PreToolUse guard: only transition.py writes delivery state.

Blocks file tools that target .closedloop-ai/delivery/<task>/state.json (or its
lock), or a workstream's workstream.json (or its lock), and shell commands that
write those files in any segment that is not itself a transition.py, arch-run.py or prd-close.py run (a chain that runs
transition.py and then writes state.json is still a write). Blocks role sessions (DELIVERY_ROLE set)
from running `transition.py waive|amend-requirement` and `prd-close.py drop`: a waiver is the human's answer, which the orchestrator records. Silent (exit 0) for everything else, so it costs nothing in
sessions that never touch delivery state.
"""
import json
import os
import re
import sys

STATE = re.compile(r"\.closedloop-ai/delivery/[^/\s'\"]+/(state\.json|state\.lock|\.state\.[^/\s]*|"
                   r"workstream\.json|workstream\.lock|workstream\.json\.tmp)")
FILE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")


def block(reason):
    print(reason, file=sys.stderr)
    sys.exit(2)


SHELL_TOOLS = ("Bash", "mcp__lc__bash")
WRITES = re.compile(r"(>|\btee\b|\bsed\s+-i|\bmv\b|\bcp\b|\brm\b|\btruncate\b|\bln\b|\bpython|\bnode\b|\bperl\b|"
                    r"\bjq\b.*>|\bdd\b|\binstall\b|\brsync\b)")
SEPARATORS = re.compile(r"&&|\|\||[;|&\n]|\$\(|`")
OWNER = re.compile(r"^\s*(?:\w+=\S*\s+)*(?:env\s+)?(?:python3?\s+(?:-\w+\s+)*)?\S*(?:transition|arch-run|prd-close)\.py\b")
ROLE_DENIED = re.compile(r"transition\.py\b[^|;&]*\b(?:waive|amend-requirement)\b|prd-close\.py\b[^|;&]*\b(?:drop|abandon)\b")
REDIRECT_TO_STATE = re.compile(r"(?:>|\btee\b(?:\s+-\w+)*)\s*['\"]?[^\s'\"]*" + STATE.pattern)


def writes_state(cmd):
    """True when a segment of cmd writes a state file: any write-shaped segment naming one, unless the segment is a
    transition.py, arch-run.py or prd-close.py run, which writes state itself (and is refused only if its output is redirected
    onto a state file)."""
    for seg in SEPARATORS.split(cmd):
        if not STATE.search(seg):
            continue
        if OWNER.search(seg):
            if REDIRECT_TO_STATE.search(seg):
                return True
        elif WRITES.search(seg):
            return True
    return False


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
            if os.environ.get("DELIVERY_ROLE") and ROLE_DENIED.search(cmd):
                block("guard-state: a waiver or a changed requirement is the human's answer, which the orchestrator records. "
                      "Name it and the reason in your final message.")
            if writes_state(cmd):
                block("guard-state: state.json is written only by transition.py.")
    sys.exit(0)


if __name__ == "__main__":
    main()
