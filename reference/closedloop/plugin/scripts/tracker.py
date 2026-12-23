"""The ClosedLoop issue lifecycle, moved by the loop itself as the task moves (operator, 2026-12-17: the operator is
not asked each time an artifact should be updated in ClosedLoop; the plugin does it). Approvals stay human: nothing
here sets APPROVED. Forward only: a status a person set further along, or BLOCKED or CANCELED, is left alone.

transition.py calls sync_issue_status once a move is recorded (and when it finishes one a stopped session left in
flight); $DELIVERY_CLOSEDLOOP_SYNC=0 turns it off.
"""
import os
import re

ISSUE_ORDER = ("TRIAGE", "BACKLOG", "TODO", "IN_PROGRESS", "IN_REVIEW", "DONE")
UNIT_IN_REVIEW = ("merge", "merged", "reconciled", "parked", "abandoned", "superseded")
ISSUE_SLUG = re.compile(r"(ISS|FEA)-\d+$")


def source_issues(state):
    """The task's source issues (ISS-*, legacy FEA-*): the ones whose status the loop moves."""
    return [x for x in state.get("source", []) if ISSUE_SLUG.match(x)]


def behind(cur, want):
    """True when ClosedLoop's status `cur` is earlier in the issue lifecycle than `want`. A status off the forward
    path (BLOCKED, CANCELED) is never behind: a person set it."""
    return cur in ISSUE_ORDER and want in ISSUE_ORDER and ISSUE_ORDER.index(cur) < ISSUE_ORDER.index(want)


def issue_status_for(state):
    """The ClosedLoop status the task's issues should have now, or None to leave them."""
    if state["status"] != "active":
        return None
    if any(x.upper().startswith("PRD-") for x in state.get("source", [])):
        return None  # a PRD's requirements task only writes issues; each issue's own task moves its status
    if state["stage"] == "closed":
        return "DONE"
    if state["stage"] == "intake":
        return None
    live = [u for u in state.get("units", []) if u["status"] not in ("abandoned", "superseded")]
    if live and all(u["status"] in UNIT_IN_REVIEW for u in live) and \
            any(u["status"] == "merge" for u in live):
        return "IN_REVIEW"  # every remaining unit has its PR open: nothing left to build
    return "IN_PROGRESS"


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
