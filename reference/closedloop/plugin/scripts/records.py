"""Concurrency for the delivery records (spec: State model): version, lease, in-flight intent and processed events.

Every task record (state.json) and workstream record (workstream.json) carries:
  version     bumped on every write; a transition computed from an older version is rejected (Conflict)
  lease       {"holder", "taken_at", "expires_at"} or null: a wake-up takes it before it acts; while it is live,
              no other holder may write the record
  in_flight   {"event", "transition", "started_at", "detail"} or null: written before an external action and
              cleared after it; a wake-up that finds one left behind finishes or reverses it before anything else
`lease` and `in_flight` are null at rest. A record written before these fields existed is refused by every
mutating command until `transition.py migrate` backfills it (version 1, lease and in_flight null).

The holder of a lease is --holder, else $DELIVERY_LEASE_HOLDER, else nobody: a write with no holder is allowed only
while no live lease is held.
"""
import datetime
import json
import os

import support
from support import FileLock

DEFAULT_LEASE_SECONDS = 1800
EVENTS_KEPT = 200
FIELDS = ("version", "lease", "in_flight")


class Conflict(Exception):
    pass


def state_params():
    try:
        return support.plugin_params().get("state") or {}
    except (OSError, ValueError):
        return {}


def lease_seconds():
    v = state_params().get("lease_seconds", DEFAULT_LEASE_SECONDS)
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else DEFAULT_LEASE_SECONDS


def require_expected_version():
    return state_params().get("require_expected_version") is True


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def parse(ts):
    return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))


def holder(arg=None):
    return arg or os.environ.get("DELIVERY_LEASE_HOLDER") or None


def migrated(rec):
    return all(k in rec for k in FIELDS)


def migrate_hint(record_dir):
    return (f"run `python3 scripts/transition.py migrate {record_dir} --dry-run`, then without --dry-run "
            "(it backfills version 1, lease and in_flight null)")


def require_migrated(rec, record_dir, name):
    if not migrated(rec):
        missing = ", ".join(k for k in FIELDS if k not in rec)
        raise Conflict(f"{name} predates the concurrency fields ({missing} missing): {migrate_hint(record_dir)}")


def backfill(rec):
    """Add the missing concurrency fields; True when anything changed."""
    changed = False
    for k, v in (("version", 1), ("lease", None), ("in_flight", None)):
        if k not in rec:
            rec[k] = v
            changed = True
    return changed


def bump(rec):
    if "version" in rec:
        rec["version"] += 1


def check_version(rec, expected):
    if expected is not None and expected != rec.get("version"):
        raise Conflict(f"stale: computed from version {expected}, but the record is at version {rec.get('version')}; "
                       "read it again (`transition.py show`) and decide from the current version")


def live_lease(rec, at=None):
    lease = rec.get("lease")
    if not lease:
        return None
    return lease if parse(lease["expires_at"]) > (at or utcnow()) else None


def check_lease(rec, who):
    lease = live_lease(rec)
    if lease and lease["holder"] != who:
        raise Conflict(f"leased by {lease['holder']} until {lease['expires_at']}"
                       + (f" (you are {who})" if who else " (this command names no holder: --holder or "
                          "$DELIVERY_LEASE_HOLDER)") + "; wait for the lease to be released or to expire")


def take_lease(rec, who, seconds=None):
    if not who:
        raise Conflict("a lease needs a holder: --holder or $DELIVERY_LEASE_HOLDER")
    check_lease(rec, who)
    t = utcnow()
    rec["lease"] = {"holder": who, "taken_at": iso(t),
                    "expires_at": iso(t + datetime.timedelta(seconds=seconds or lease_seconds()))}
    return rec["lease"]


def renew(rec, who):
    """Extend a live lease the writer holds; leave any other lease alone."""
    lease = live_lease(rec)
    if lease and who and lease["holder"] == who:
        lease["expires_at"] = iso(utcnow() + datetime.timedelta(seconds=lease_seconds()))


def release_lease(rec, who):
    lease = rec.get("lease")
    if lease and live_lease(rec) and lease["holder"] != who:
        raise Conflict(f"the lease is {lease['holder']}'s, not {who}'s")
    rec["lease"] = None


def begin(rec, event, transition, **detail):
    if rec.get("in_flight"):
        raise Conflict(f"an intent is already in flight: {rec['in_flight']['transition']} "
                       f"({rec['in_flight']['event']}); recover it first")
    rec["in_flight"] = {"event": event, "transition": transition, "started_at": iso(utcnow()),
                        "detail": {k: (None if v is None else str(v)) for k, v in detail.items()}}


def clear(rec, event=None):
    if rec.get("in_flight") and (event is None or rec["in_flight"]["event"] == event):
        rec["in_flight"] = None


def seen(rec, event):
    return bool(event) and event in (rec.get("events") or [])


def mark(rec, event):
    events = rec.setdefault("events", [])
    if event not in events:
        events.append(event)
    del events[:-EVENTS_KEPT]


# The workstream record: workstream.json in a workstream dir, written by arch-run.py and by transition.py's lease,
# release and migrate, always under workstream.lock.

def ws_path(d):
    return os.path.join(d, "workstream.json")


def ws_lock(d):
    return FileLock(os.path.join(d, "workstream.lock"))


def ws_load(d):
    with open(ws_path(d)) as fh:
        return json.load(fh)


def ws_save(d, ws, bump_version=True):
    from schemas import validate
    if bump_version:
        bump(ws)
    if migrated(ws):
        errors, _ = validate("concurrency", {k: ws[k] for k in FIELDS})
        if errors:
            raise Conflict("refusing to write an invalid workstream record: " + "; ".join(errors))
    tmp = ws_path(d) + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(ws, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, ws_path(d))
