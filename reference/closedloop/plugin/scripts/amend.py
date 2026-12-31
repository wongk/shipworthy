"""A ruling the operator makes after the requirements step, written into the ticket's requirements.

`transition.py amend-requirement` replaces the exact words the ruling changes in the task's issue file, records the
ruling in requirements/rulings.json, and publishes the text to ClosedLoop (tracker.sync_issue_text). Nothing else runs:
no requirements critic, planner or plan critic. Their gates judge readiness.json and the plan's text, neither of which
changes here. Every later unit role is given the rulings (`requirement_rulings` in its task message), and the PR body
lists them. ISS-30: the operator set a 500 ms limit after planning, the ticket kept the old one, and reviewers of the
PR read the ticket.
"""
import hashlib
import os

import issue
import tracker
from support import document_of, read_json, write_json


class Refused(Exception):
    pass


def path_of(task_dir):
    return os.path.join(task_dir, "requirements", "rulings.json")


def rulings(task_dir):
    """[{issue, edits: [{old, new}], by, ruling, at, sha256}], oldest first; sha256 is the issue file's once amended."""
    return (read_json(path_of(task_dir)) or {}).get("rulings", [])


def edited(text, edits):
    for e in edits:
        n = text.count(e["old"]) if e["old"] else 0
        if n != 1:
            raise Refused(f"--old must occur exactly once in the issue, and {e['old'][:80]!r} occurs {n} times: copy the "
                          "words from the issue file, with enough around them to be unique")
        text = text.replace(e["old"], e["new"])
    return text


def amend(task_dir, state, slug, edits, by, ruling, at):
    """Apply the ruling to the local issue text; returns the file's path. Running it again after a stop finishes it
    and applies nothing twice."""
    if state["status"] != "active" or state["stage"] in ("intake", "requirements", "closed"):
        raise Refused(f"the task is {state['status']}, in stage {state['stage']}: this amends requirements already "
                      "settled, in an open task. During requirements, use plan-run.py requirements --answers")
    if document_of(state) or slug not in tracker.source_issues(state):
        raise Refused(f"{slug} is not an issue this task delivers: amend it in the issue's own task")
    req = os.path.join(task_dir, "requirements")
    entry = next((i for i in (read_json(os.path.join(req, "readiness.json")) or {}).get("issues", [])
                  if i["key"] == slug), None)
    if entry is None:
        raise Refused(f"requirements/readiness.json lists no {slug}: the task has no requirements text to amend")
    path = os.path.join(req, entry["file"])
    with open(path, encoding="utf-8") as fh:
        before = fh.read()
    done = rulings(task_dir)
    same = [r for r in done if (r["issue"], r["edits"], r["ruling"]) == (slug, edits, ruling)]
    if same and same[-1]["sha256"] == hashlib.sha256(before.encode()).hexdigest():
        return path
    after = edited(before, edits)
    old, was = issue.check_issue(slug, before, entry)
    new, problems = issue.check_issue(slug, after, entry)
    if (old["reqs"], list(old["acs"])) != (new["reqs"], list(new["acs"])):
        raise Refused("an amendment keeps every requirement's and criterion's number: plans, briefs and verdicts cite "
                      "them. Put the ruling in the item it changes")
    problems = [p for p in problems if p not in was]
    if problems:
        raise Refused("the amended issue is malformed: " + "; ".join(problems))
    row = {"issue": slug, "edits": edits, "by": by, "ruling": ruling, "at": at,
           "sha256": hashlib.sha256(after.encode()).hexdigest()}
    if row["sha256"] not in [r["sha256"] for r in same]:  # recorded first: a stop before the text is written resumes
        write_json(path_of(task_dir), {"rulings": done + [row]})
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(after)
    os.replace(tmp, path)
    return path


def published(task_dir, slug, path):
    with open(path, encoding="utf-8") as fh:
        sha = hashlib.sha256(tracker.issue_body(fh.read()).encode()).hexdigest()
    pub = read_json(os.path.join(task_dir, "requirements", "published.json")) or {}
    return pub.get("issues", {}).get(slug, {}).get("sha256") == sha
