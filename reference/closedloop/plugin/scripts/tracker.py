"""The ClosedLoop issue lifecycle, moved by the loop itself as the task moves (operator, 2026-12-17: the operator is
not asked each time an artifact should be updated in ClosedLoop; the plugin does it). Approvals stay human: nothing
here sets APPROVED. Forward only: a status a person set further along, or BLOCKED or CANCELED, is left alone.

An issue's text moves the same way: the requirements step rewrites the issue locally, and once the task has left that
step sync_issue_text appends the rewritten text to the issue as a new version, unless a person changed it meanwhile.
A ruling the operator makes later changes the local text (amend.py) and is published the same way.

transition.py calls sync_issue (both) once a move is recorded (and when it finishes one a stopped session left in
flight); $DELIVERY_CLOSEDLOOP_SYNC=0 turns it off.
"""
import hashlib
import os

import support

ISSUE_ORDER = ("TRIAGE", "BACKLOG", "TODO", "IN_PROGRESS", "IN_REVIEW", "DONE")
UNIT_IN_REVIEW = ("merge", "merged", "reconciled", "parked", "abandoned", "superseded")


def source_issues(state):
    """The task's source issues (ISS-*, legacy FEA-*): the ones whose status the loop moves."""
    return [x for x in state.get("source", []) if support.ISSUE_SLUG.match(x)]


def behind(cur, want):
    """True when ClosedLoop's status `cur` is earlier in the issue lifecycle than `want`. A status off the forward
    path (BLOCKED, CANCELED) is never behind: a person set it."""
    return cur in ISSUE_ORDER and want in ISSUE_ORDER and ISSUE_ORDER.index(cur) < ISSUE_ORDER.index(want)


def issue_status_for(state):
    """The ClosedLoop status the task's issues should have now, or None to leave them."""
    if state["status"] != "active":
        return None
    if support.document_of(state):
        return None  # a document's requirements task only writes issues; each issue's own task moves its status
    if state["stage"] == "closed":
        return "DONE"
    if state["stage"] == "intake":
        return None
    live = [u for u in state.get("units", []) if u["status"] not in ("abandoned", "superseded")]
    if live and all(u["status"] in UNIT_IN_REVIEW for u in live) and \
            any(u["status"] == "merge" for u in live):
        return "IN_REVIEW"  # every remaining unit has its PR open: nothing left to build
    return "IN_PROGRESS"


def issue_body(text):
    """Issue text without its '# title' line: ClosedLoop holds the title separately."""
    lines = text.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines and lines[0].startswith("# "):
        lines.pop(0)
    return "\n".join(lines).strip() + "\n"


def issue_texts(task_dir, state, cl):
    """[(slug, what, version, body)] for each source issue the requirements step rewrote and whose text is not recorded
    as published: what is `same` (ClosedLoop already shows it), `append`, or `conflict` (the issue moved past the
    version that step read). `cl()` gives a client; it is called only when there is something to look up."""
    if state["status"] != "active" or state["stage"] in ("intake", "requirements") or support.document_of(state):
        return []  # a document's requirements task publishes through publish-issues.py
    req = os.path.join(task_dir, "requirements")
    r = support.read_json(os.path.join(req, "readiness.json"))
    if r is None:
        return []
    done = (support.read_json(os.path.join(req, "published.json")) or {}).get("issues", {})
    read = {s["slug"]: s["version"] for s in r["sources"]}
    amended = {x["issue"] for x in (support.read_json(os.path.join(req, "rulings.json")) or {}).get("rulings", [])}
    out = []
    for i in r["issues"]:
        slug = i["key"]
        if (i["action"] != "update" and slug not in amended) or slug not in source_issues(state):
            continue
        with open(os.path.join(req, i["file"]), encoding="utf-8") as fh:
            body = issue_body(fh.read())
        was = done.get(slug, {})
        if was.get("sha256") == hashlib.sha256(body.encode()).hexdigest():
            continue
        text, version, _ = cl().content(slug)
        what = "same" if issue_body(text) == body else \
            "append" if version in (read.get(slug), was.get("version")) else "conflict"
        out.append((slug, what, version, body))
    return out


def sync_issue_text(task_dir, state):
    """Append each rewritten issue text to its ClosedLoop issue. Best effort, like the status. A session stopped after
    the write finds the text already there next time, and only records it."""
    if os.environ.get("DELIVERY_CLOSEDLOOP_SYNC", "1") == "0":
        return
    clients = []

    def client():
        if not clients:
            import closedloop
            clients.append(closedloop.Client(write=True))
        return clients[0]

    try:
        for slug, what, version, body in issue_texts(task_dir, state, client):
            if what == "conflict":
                print(f"CLOSEDLOOP WARN {slug} is at v{version}, changed since the requirements step read it: the "
                      "rewritten text was not published")
                continue
            if what == "append":
                client().call("create-document-version", documentId=slug, content=body)
                version += 1
                print(f"CLOSEDLOOP {slug} v{version}: the rewritten requirements are published")
            path = os.path.join(task_dir, "requirements", "published.json")
            pub = support.read_json(path) or {"issues": {}, "links": []}
            pub["issues"][slug] = {"slug": slug, "version": version, "sha256": hashlib.sha256(body.encode()).hexdigest()}
            support.write_json(path, pub)
    except Exception as e:  # noqa: BLE001 - never fail a committed transition on the tracker
        print(f"CLOSEDLOOP WARN issue text not published: {e}")


def sync_issue(task_dir, state):
    sync_issue_status(state)
    sync_issue_text(task_dir, state)


def sync_issue_status(state):
    """Move each source issue forward to issue_status_for(state). Best effort: the transition has committed, and a
    ClosedLoop failure is printed, never raised."""
    want = issue_status_for(state)
    if not want or os.environ.get("DELIVERY_CLOSEDLOOP_SYNC", "1") == "0":
        return
    slugs = source_issues(state)
    if not slugs:
        return
    try:
        import closedloop
        cl = closedloop.Client(write=True)
        for slug in slugs:
            cur = cl.call("get-document", documentId=slug).get("status")
            if not behind(cur, want):
                continue
            cl.call("update-document", documentId=slug, status=want, expectedStatus=cur)
            print(f"CLOSEDLOOP {slug} {cur} -> {want}")
    except Exception as e:  # noqa: BLE001 - never fail a committed transition on the tracker
        print(f"CLOSEDLOOP WARN status not synced ({want}): {e}")
