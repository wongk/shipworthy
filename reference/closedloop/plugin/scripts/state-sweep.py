#!/usr/bin/env python3
"""Compare the delivery records with the git host and the tracker; report missed events, expired leases, intents
left behind and stuck work (spec: State model, "A scheduled sweep"). Read-only: it writes nothing anywhere.

Usage: state-sweep.py [--root DIR] [--local] [--json]
  --root   the folder holding task and workstream dirs (default: the tasks root, $DELIVERY_TASKS_ROOT or
           <repo.root>/<parent of repo.work_dir> from config/params.json)
  --local  read only the records: no GitHub or ClosedLoop calls

What it reports, one line per finding (kind, record, what):
  not_migrated   a record without version, lease and in_flight (transition.py migrate)
  lease_expired  a lease past its expiry that nobody released: the session holding it stopped
  in_flight      an intent older than params state.in_flight_stale_minutes: a session stopped mid-transition
  stuck          an active task with no transition for params state.stuck_after_hours
  missed_event   GitHub and the record disagree: a PR merged or closed that the unit does not show, a unit recorded
                 merged whose PR is open, or a PR head past the head the unit recorded at merge
  tracker        a source issue's ClosedLoop status behind where the task is, or DONE/CANCELED under an active task;
                 or its text not the one the requirements step wrote

Exit 0 with nothing to report, 1 with findings, 2 when a check could not run (each such check is reported as
`unchecked`). Scheduling is not bound (params state.sweep_schedule): run it on demand, or from a scheduler once one
is chosen; it is safe to run at any time.
"""
import argparse
import datetime
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import records as rc  # noqa: E402
import support  # noqa: E402
from schemas import UNIT_TERMINAL  # noqa: E402
import tracker  # noqa: E402

TERMINAL = UNIT_TERMINAL
BEFORE_MERGED = ("planned", "build", "hygiene", "review", "triage", "rework", "polish", "merge", "parked")


def transition():
    import transition as t
    return t


def read(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def age_hours(ts, at):
    return (at - rc.parse(ts)).total_seconds() / 3600


def local_findings(d, rec, kind, at, prm):
    out = []
    if not rc.migrated(rec):
        return [("not_migrated", d, f"{kind} record has no version, lease or in_flight: {rc.migrate_hint(d)}")]
    lease = rec.get("lease")
    if lease and rc.parse(lease["expires_at"]) <= at:
        out.append(("lease_expired", d, f"lease held by {lease['holder']} expired at {lease['expires_at']}"))
    inf = rec.get("in_flight")
    if inf and age_hours(inf["started_at"], at) * 60 >= prm.get("in_flight_stale_minutes", 15):
        out.append(("in_flight", d, f"{inf['transition']} {inf['event']} left in flight since {inf['started_at']}: "
                    + ("`transition.py recover`" if kind == "task" else "`arch-run.py recover`")))
    if kind == "task" and rec.get("status") == "active" and rec.get("stage") != "closed":
        last = (rec.get("history") or [{}])[-1].get("at")
        if last and age_hours(last, at) >= prm.get("stuck_after_hours", 24):
            units = [f"{u['id']}:{u['status']}" for u in rec.get("units", []) if u["status"] not in TERMINAL]
            out.append(("stuck", d, f"no transition for {age_hours(last, at):.0f}h, stage {rec['stage']}"
                        + (f", open units {' '.join(units)}" if units else "")))
    return out


def pr_findings(d, st, gh_json):
    out = []
    for u in st.get("units", []):
        if not u.get("pr") or u["status"] in ("abandoned", "superseded"):
            continue
        try:
            pr = gh_json(["pr", "view", u["pr"], "--json", "state,headRefOid,mergedAt"])
        except Exception as e:  # noqa: BLE001 - reported as unchecked, never as "nothing there"
            out.append(("unchecked", d, f"{u['id']}: GitHub could not say what {u['pr']} is: {e}"))
            continue
        state, head = str(pr.get("state", "")).upper(), pr.get("headRefOid") or ""
        if state == "MERGED" and u["status"] in BEFORE_MERGED:
            out.append(("missed_event", d, f"{u['id']}: {u['pr']} merged at {pr.get('mergedAt')}, and the unit is at "
                        f"{u['status']}"))
        elif state == "CLOSED" and u["status"] not in TERMINAL:
            out.append(("missed_event", d, f"{u['id']}: {u['pr']} was closed unmerged, and the unit is at {u['status']}"))
        elif state == "OPEN" and u["status"] in ("merged", "reconciled"):
            out.append(("missed_event", d, f"{u['id']}: recorded {u['status']}, but {u['pr']} is still open"))
        elif state == "OPEN" and u["status"] == "merge" and u.get("head") and head and not head.startswith(u["head"]):
            out.append(("missed_event", d, f"{u['id']}: {u['pr']} head {head[:12]} is past the recorded head "
                        f"{u['head'][:12]}: commits pushed since were not seen"))
    return out


def tracker_findings(d, st, cl):
    out = []
    if st.get("status") != "active":
        return out
    want = tracker.issue_status_for(st)
    for slug in tracker.source_issues(st):
        try:
            cur = cl.call("get-document", documentId=slug).get("status")
        except Exception as e:  # noqa: BLE001
            out.append(("unchecked", d, f"{slug}: ClosedLoop could not say its status: {e}"))
            continue
        if cur in ("DONE", "CANCELED") and st.get("stage") != "closed":
            out.append(("tracker", d, f"{slug} is {cur} in ClosedLoop, and the task is still active at {st['stage']}"))
        elif want and tracker.behind(cur, want):
            out.append(("tracker", d, f"{slug} is {cur} in ClosedLoop; the task is where {want} belongs "
                        "(`transition.py sync-status`)"))
    try:
        texts = tracker.issue_texts(d, st, lambda: cl)
    except Exception as e:  # noqa: BLE001
        return out + [("unchecked", d, f"the issue text could not be compared with ClosedLoop: {e}")]
    for slug, what, version, _ in texts:
        if what == "append":
            out.append(("tracker", d, f"{slug} v{version} in ClosedLoop is not the text being built "
                        "(`transition.py sync-status` publishes it)"))
        elif what == "conflict":
            out.append(("tracker", d, f"{slug} is at v{version} in ClosedLoop, changed since the requirements step read "
                        "it: the text being built is not published"))
    return out


def sweep(root, gh_json=None, cl=None, at=None):
    at = at or rc.utcnow()
    prm = rc.state_params()
    out = []
    for name in sorted(os.listdir(root)):
        d = os.path.join(root, name)
        st, ws = read(os.path.join(d, "state.json")), read(os.path.join(d, "workstream.json"))
        if st is not None:
            if st.get("stage") == "closed":
                continue  # closed work is left as it is (transition.py migrate leaves it too)
            out += local_findings(d, st, "task", at, prm)
            if gh_json:
                out += pr_findings(d, st, gh_json)
            if cl is not None:
                out += tracker_findings(d, st, cl)
        elif ws is not None:
            out += local_findings(d, ws, "workstream", at, prm)
    return out


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--root")
    p.add_argument("--local", action="store_true")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    root = a.root or support.tasks_root()
    gh_json = cl = None
    if not a.local:
        import github
        gh_json = github.gh_json
        try:
            import closedloop
            cl = closedloop.Client()
        except Exception as e:  # noqa: BLE001
            print(f"unchecked {root}: no ClosedLoop client ({e}); tracker checks skipped")
    found = sweep(root, gh_json, cl)
    if a.json:
        print(json.dumps([{"kind": k, "record": r, "what": w} for k, r, w in found], indent=2))
    else:
        for k, r, w in found:
            print(f"{k:13} {os.path.basename(r)}: {w}")
        print(f"{len(found)} finding(s) under {root} at {rc.iso(rc.utcnow())}")
    if any(k == "unchecked" for k, _, _ in found) or (not a.local and cl is None):
        return 2
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
