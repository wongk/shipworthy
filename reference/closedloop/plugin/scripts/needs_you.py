#!/usr/bin/env python3
"""What one session still needs from the operator: every open item of its own tasks, one line each.

  needs_you.py --task-dir DIR ...     the list to end a message with (empty when nothing is open)
  needs_you.py --transcript PATH      the same for the tasks that session owns (running.py owned_tasks)

The list is built from the records, so nothing on it depends on a session remembering to repeat it, and an item
leaves when its record does: an inbox item when it is answered, a requirement question when readiness.json has its
answer, a decision record when it leaves IN_REVIEW, undelivered PRD requirements when they are ruled on, and a PR
when it is queued, merged or loses its label. Veto screens (scope, outline) and samples are not on it: nothing
waits on them.

It is one session's list and is never merged with another's: the operator answers where the work is. Read by the
Stop hook (hooks/needs-you-stop.py) and the status line (running.py --line).
"""
import argparse
import importlib.util
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import push_guard  # noqa: E402
import running  # noqa: E402
import transition  # noqa: E402

_spec = importlib.util.spec_from_file_location("question_digest", os.path.join(HERE, "question-digest.py"))
qd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(qd)

TITLE_CHARS = 160
NOTHING = re.compile(r"^(?:nothing|none|no)\b", re.I)


def short(text):
    """The first sentence of a question, for an item recorded without a title."""
    text = " ".join(text.split())
    first = re.split(r"(?<=[.?!])\s", text, maxsplit=1)[0]
    return first if len(first) <= TITLE_CHARS else first[:TITLE_CHARS - 1].rstrip() + "…"


def prs(task, task_dir, st):
    """PRs labeled ready that nobody has queued: only the operator queues."""
    out = []
    for u in st["units"]:
        udir = os.path.join(task_dir, "units", u["id"])
        path = os.path.join(udir, "watch.json")
        if u["status"] in ("merged", *transition.TERMINAL) or u.get("merge_commit") or not os.path.isfile(path):
            continue
        watch = qd.read_json(path, "watch")
        last = os.path.join(udir, "watch-last.json")
        if os.path.isfile(last) and qd.read_json(last, "watch").get("verdict") == "closed":
            continue
        if watch.get("labeled") and not watch.get("in_queue") and watch.get("pr"):
            number = watch["pr"].rstrip("/").rsplit("/", 1)[-1]
            waiting = [x["id"] for x in st["units"] if x.get("stacked_on") == u["id"] or u["id"] in (x.get("depends_on") or [])]
            out.append({"task": task, "title": f"Review and queue [#{number}]({watch['pr']}) ({u['title']}).",
                        "blocks": ", ".join(waiting), "default": ""})
    return out


def entry(task, it, blocks=None):
    return {"task": task, "title": it.get("title") or short(it["question"]), "blocks": it.get("blocks") or blocks or "",
            "default": it["default"]}


def of_task(task_dir):
    """The open items of one task or PRD dir. A source that cannot be read is left out: question-digest.py refuses on
    it and says why; this list must not fail a turn."""
    found = []

    def source(read):
        try:
            found.extend(read())
        except Exception:  # noqa: BLE001
            pass

    if os.path.isfile(os.path.join(task_dir, "workstream.json")):
        try:
            ws = qd.read_json(os.path.join(task_dir, "workstream.json"), "workstream")
            if qd.reconcile.closed(ws):
                return []
        except Exception:  # noqa: BLE001
            return []
        source(lambda: [entry(ws["prd"], i) for i in qd.inbox(task_dir)[0]])
        source(lambda: [entry(ws["prd"], i, f"closing {ws['prd']}") for i in qd.undelivered_items(task_dir, ws)])
        return found
    try:
        st = qd.read_json(os.path.join(task_dir, "state.json"), "task state")
        if st["status"] == "abandoned" or st["stage"] == "closed":
            return []
        task = st["task_id"]
    except Exception:  # noqa: BLE001
        return []
    source(lambda: [entry(task, i) for i in qd.inbox(task_dir)[0]])
    source(lambda: [entry(task, i, "the plan") for i in qd.requirement_items(task, task_dir)])
    source(lambda: [entry(task, i, "the plan") for i in qd.record_items(task, task_dir, st)])
    source(lambda: prs(task, task_dir, st))
    return found


def rank(it):
    """What blocks work first, then what does not say, then what blocks nothing."""
    return 1 if not it["blocks"] else 2 if NOTHING.match(it["blocks"]) else 0


def of_tasks(task_dirs):
    return sorted((i for d in task_dirs for i in of_task(d)), key=rank)


def owned_dirs(transcript_path):
    root = push_guard.tasks_root()
    return [os.path.join(root, t) for t in sorted(running.owned_tasks(transcript_path))]


def line(it):
    blocks = it["blocks"].rstrip(".")
    said = "Blocks nothing yet." if NOTHING.match(blocks) else f"Blocks {blocks}." if blocks else ""
    default = it["default"].strip()
    if default:
        default = f"If you don't answer: {short(default)}"
    return " ".join(x for x in (f"- **{it['task']}:** {it['title']}", said, default) if x)


def block(items):
    return f"**Needs you ({len(items)}):**\n" + "\n".join(line(i) for i in items) if items else ""


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--task-dir", action="append", default=[])
    p.add_argument("--transcript")
    a = p.parse_args(argv)
    if bool(a.task_dir) == bool(a.transcript):
        p.error("name the session's tasks with --task-dir (repeat it), or its --transcript")
    out = block(of_tasks(a.task_dir or owned_dirs(a.transcript)))
    print(out or "nothing needs the operator")
    return 0


if __name__ == "__main__":
    sys.exit(main())
