#!/usr/bin/env python3
"""Stop hook: what a session needs from the operator is recorded, and is the last thing on the screen.

The list is needs_you.py's, for the tasks this session owns (running.py owned_tasks), never another session's.
- The final message asks the operator for something while nothing is recorded as open: the turn may not end until it
  is recorded (question-digest.py add). A question asked only in chat was kept alive by repeating it, and scrolled
  away (December 28 to 30, 2026: 597 messages from five sessions, 134 of them saying nothing had changed).
- Items are open and the message does not list them: the hook shows the list itself; the turn ends. Not for a quiet
  message (QUIET words or fewer) when the list is as it was last shown.

The detector reads phrasing, so it misses some questions; the list shows whatever is recorded either way. Never acts
in a role session (DELIVERY_ROLE), blocks twice in a row (stop_hook_active), or fails a turn on its own error.
"""
import hashlib
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

SHOWN = os.path.expanduser("~/.cache/delivery/needs-you")
QUIET = 12
ASKS = re.compile(
    r"\?[*_\s]*$"
    r"|\bwaiting (?:on|for) you\b|\bneed(?:s|ed)? (?:from you|your|you to|(?:one |a )(?:small |quick )?decision)\b"
    r"|\bdo you (?:approve|want|accept|agree)\b"
    r"|\bplease (?:add|set|approve|confirm|choose|reply|queue|merge)\b", re.I | re.M)
# "Nothing needs you right now", "I don't need a decision from you".
DENIES = re.compile(r"[^.\n]*\b(?:nothing|no|not|don't|doesn't|isn't|aren't)\b[^.\n]*\b(?:need(?:s|ed)?|waiting)\b[^.\n]*", re.I)


def asks(message):
    return bool(ASKS.search(DENIES.sub("", message)))


def lists(message, items):
    flat = " ".join(message.split())
    return all(" ".join(i["title"].split()) in flat for i in items)


def shown(session, text):
    """Record `text` as the list the operator last saw; whether it was already."""
    path = os.path.join(SHOWN, f"{session}.txt")
    key = hashlib.sha256(text.encode()).hexdigest()
    try:
        with open(path) as fh:
            same = fh.read() == key
    except OSError:
        same = False
    if not same:
        os.makedirs(SHOWN, exist_ok=True)
        with open(path, "w") as fh:
            fh.write(key)
    return same


def main():
    if os.environ.get("DELIVERY_ROLE"):
        return 0
    try:
        hook = json.load(sys.stdin)
    except ValueError:
        return 0
    if not hook.get("transcript_path"):
        return 0
    import needs_you
    dirs = needs_you.owned_dirs(hook["transcript_path"])
    if not dirs:
        return 0
    message = hook.get("last_assistant_message") or ""
    items = needs_you.of_tasks(dirs)
    if not items:
        if asks(message) and not hook.get("stop_hook_active"):
            print(json.dumps({"decision": "block", "reason": (
                "Your message asks the operator for something, and nothing is recorded as open for your tasks, so it "
                "will scroll away. Record each thing you need: "
                f"`python3 {os.path.join(HERE, 'question-digest.py')} add --task-dir <task dir> --subject <U or task>:<slug> "
                "--title '<one plain sentence>' --blocks '<what waits on it, or nothing>' --question ... --fact ... "
                "--option 'LABEL -- COST' --option ... --recommend ... --default ...` (something only they can do, "
                "with no choice in it: `--kind action`, no options). Then end with only the list "
                "`needs_you.py --task-dir ...` prints; do not send the message again. If it asks for nothing, reply "
                "`Nothing needs you.`")}))
        return 0
    text = needs_you.block(items)
    session = os.path.splitext(os.path.basename(hook["transcript_path"]))[0]
    listed = lists(message, items)
    if shown(session, text) and len(message.split()) <= QUIET:
        return 0
    if not listed:
        print(json.dumps({"systemMessage": text}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001 - a broken hook must never trap a session
        print(f"needs-you-stop hook error: {e}", file=sys.stderr)
        sys.exit(0)
