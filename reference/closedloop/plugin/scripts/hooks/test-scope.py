#!/usr/bin/env python3
"""PreToolUse guard: the test engineer writes test code, and removes only test code and comments this change added.

Revision 5.1 narrows the test engineer's removal scope. In a test-engineer session (`DELIVERY_ROLE=test-engineer`,
with `DELIVERY_WORKTREE` and `DELIVERY_BASE` set by unit-run.py), a file tool aimed at a file in the unit's worktree
is refused when the edit would:

- add a line to a file that is not a test file (`.test.`/`.spec.`), or remove anything but comment lines from one;
- remove a line the file had at the unit's base: the line is not one this change added.

Everything else, and every other session, passes silently. scripts/gates/removal-scope checks the same rules over
the session's commits, which also covers edits made through the shell.
"""
import json
import os
import subprocess
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # python3 -I drops scripts/
from testcode import COMMENT, is_test_file  # noqa: E402  the removal-scope gate's own reading

FILE_TOOLS = ("Write", "Edit", "MultiEdit")


def block(reason):
    print(f"test-scope: {reason}", file=sys.stderr)
    sys.exit(2)


def after(tool, args, text):
    """The file's text once the tool has run, or None when the edit would not apply."""
    if tool == "Write":
        return args.get("content") or ""
    edits = args.get("edits") if tool == "MultiEdit" else [args]
    for e in edits or []:
        old, new = e.get("old_string") or "", e.get("new_string") or ""
        if not old and not text:
            text = new  # an empty old_string on a missing or empty file creates it with new_string
            continue
        if not old or old not in text:
            return None
        text = text.replace(old, new) if e.get("replace_all") else text.replace(old, new, 1)
    return text


def at_base(wt, base, rel):
    p = subprocess.run(["git", "-C", wt, "show", f"{base}:{rel}"], capture_output=True)
    return Counter(p.stdout.decode("utf-8", "replace").split("\n")) if p.returncode == 0 else Counter()


def main():
    if os.environ.get("DELIVERY_ROLE") != "test-engineer":
        sys.exit(0)
    wt, base = os.environ.get("DELIVERY_WORKTREE"), os.environ.get("DELIVERY_BASE")
    try:
        event = json.load(sys.stdin)
    except ValueError:
        block("unreadable hook input")
    tool, args = event.get("tool_name", ""), event.get("tool_input") or {}
    if tool not in FILE_TOOLS or not wt or not base:
        sys.exit(0)
    if not args.get("file_path"):
        sys.exit(0)  # the tool refuses an edit that names no file
    path = os.path.realpath(args["file_path"])
    root = os.path.realpath(wt)
    if not path.startswith(root + os.sep):
        sys.exit(0)
    rel = os.path.relpath(path, root)
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except FileNotFoundError:
        text = ""
    new = after(tool, args, text)
    if new is None:
        sys.exit(0)  # the tool itself will refuse an edit that does not apply
    now, then = Counter(text.split("\n")), Counter(new.split("\n"))
    removed = {ln: n for ln, n in (now - then).items() if ln.strip()}
    added = {ln: n for ln, n in (then - now).items() if ln.strip()}
    if not is_test_file(rel):
        if added:
            block(f"{rel} is not a test file: the test engineer writes only test code")
        code = [ln for ln in removed if not COMMENT.match(ln)]
        if code:
            block(f"{rel}: the test engineer removes only comments from production code, not {code[0].strip()[:80]!r}")
    if removed:
        base_lines = at_base(wt, base, rel)
        old = [ln for ln, n in removed.items() if n > now[ln] - base_lines[ln]]
        if old:
            block(f"{rel}: {old[0].strip()[:80]!r} was there before this change; the test engineer removes only "
                  "test code and comments the change added")
    sys.exit(0)


if __name__ == "__main__":
    main()
