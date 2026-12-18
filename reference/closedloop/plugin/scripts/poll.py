#!/usr/bin/env python3
"""One pass over every unit at `merge` with a PR: print what is new on GitHub since the last pass.

Usage:
  poll.py --task-dir DIR [--unit U]

For each unit it reads, in one GraphQL query: review threads with their comments, PR-level reviews and
comments, the head commit's check runs and status contexts, `mergeable` and `mergeStateStatus`, merge-queue
membership (`isInMergeQueue`, `mergeQueueEntry`, and the timeline's AddedToMergeQueue/RemovedFromMergeQueue
events) and the merged state with its merge commit. It prints one JSON line per new event:

  {"unit", "kind", "id", ...}   kind: thread review comment ci_failure ci_recovered conflict queue_ejected merged

A ci_failure carries `metadata: true` when the check is one of params repo.pr.metadata_checks (it judges the PR's
title and body, not its code): the shepherd routes it to the release engineer, never to triage.

Exit 0 with events, 10 with none, 3 when GitHub cannot be read for any unit, 2 on bad usage. A failed read
prints no event and moves no cursor: it is never "no events". Every read is all or nothing across the units
polled, so a unit's events are never printed and then lost to another unit's failure.

The cursor is units/<U>/poll-cursor.json, keyed by stable ids: per thread its last comment id, review ids,
PR comment ids, check run (or status context) ids with their conclusion, the check names reported failing,
merge-queue removal ids and entry, the head reported conflicting, and the merge commit. An event already
reported is not reported again; a comment added to a reported thread is a new event. Comments the PR
shepherd posted (units/<U>/shepherd.json `replies[].reply_id`: thread replies, and the PR comment answering a
review or PR comment) are not events. Only the id tells: the loop posts as the operator's GitHub account. Events are printed before the
cursor is written, so a crash between the two re-reports rather than loses.

Each pass also refreshes units/<U>/pr-threads.json (threads and reviews; the shepherd's `findings` are kept).
The gh binary is $DELIVERY_GH, default `gh`. scripts/watch.py reads the PR through fetch/judge/commit here, so
the events it acts on are these, under the same cursor.
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import github  # noqa: E402
import release  # noqa: E402

EXIT_EVENTS, EXIT_NONE, EXIT_UNREADABLE, EXIT_USAGE = 0, 10, 3, 2
FAILED = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR"}
PASSED = {"SUCCESS", "NEUTRAL", "SKIPPED"}
STATUS_PENDING = {"PENDING", "EXPECTED"}
REMOVED = "RemovedFromMergeQueueEvent"

QUERY = """query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      url state merged mergedAt mergeCommit { oid } isDraft createdAt labels(first: %(page)d) { nodes { name } }
      mergeable mergeStateStatus isInMergeQueue mergeQueueEntry { id state position }
      headRefOid baseRefName
      commits(last: 1) { nodes { commit { oid statusCheckRollup { contexts(first: %(page)d) {
        pageInfo { hasNextPage }
        nodes {
          __typename
          ... on CheckRun { databaseId name status conclusion detailsUrl isRequired(pullRequestNumber: $number)
                            checkSuite { workflowRun { databaseId workflow { name } } } }
          ... on StatusContext { id context state targetUrl isRequired(pullRequestNumber: $number) }
        } } } } } }
      %(threads)s
      comments(first: %(page)d) {
        pageInfo { hasNextPage }
        nodes { databaseId author { login } body url }
      }
      timelineItems(first: %(page)d, itemTypes: [ADDED_TO_MERGE_QUEUE_EVENT, REMOVED_FROM_MERGE_QUEUE_EVENT]) {
        pageInfo { hasNextPage }
        nodes {
          __typename
          ... on AddedToMergeQueueEvent { id createdAt }
          ... on RemovedFromMergeQueueEvent { id createdAt reason }
        }
      }
    }
  }
}""" % {"page": github.PAGE, "threads": github.THREAD_FIELDS}


class Unreadable(github.GhError):
    """The read succeeded but is not whole (a connection past one page): retrying will not help."""


def unit_dir(task_dir, uid):
    return os.path.join(task_dir, "units", uid)


def fetch(unit):
    """The unit's pullRequest node, whole; GhError for anything less."""
    owner, repo, number = github.pr_ref(unit["pr"], unit.get("worktree") or None)
    data = github.graphql(QUERY, unit.get("worktree") or None, owner=owner, repo=repo, number=number)
    pull = (data.get("repository") or {}).get("pullRequest")
    if not pull:
        raise github.GhError(f"no pull request {owner}/{repo}#{number} visible")
    try:
        cut = github.truncated(pull)
        commit = pull["commits"]["nodes"][0]["commit"]
        contexts = (commit.get("statusCheckRollup") or {}).get("contexts") or {"pageInfo": {}, "nodes": []}
        for what, conn in (("checks", contexts), ("PR comments", pull["comments"]),
                           ("merge-queue events", pull["timelineItems"])):
            if conn["pageInfo"].get("hasNextPage"):
                cut.append(what)
    except (KeyError, TypeError, IndexError) as e:
        raise github.GhError(f"unexpected pullRequest shape ({type(e).__name__}: {e})")
    if cut:
        # lc-debt: one page of github.PAGE per connection; paginate with cursors if a PR ever outgrows it.
        raise Unreadable(f"more than {github.PAGE} {cut[0]}: refusing to judge a partial list")
    pull["_contexts"] = contexts["nodes"]
    return pull


def checks(pull):
    """Each check on the head commit: key (stable id), name (`<workflow> / <job>`), context (the bare name branch
    rules use), result, done, failed, passed, and its order."""
    out = []
    for n in pull["_contexts"]:
        if n.get("__typename") == "CheckRun":
            run = ((n.get("checkSuite") or {}).get("workflowRun") or {})
            wf = (run.get("workflow") or {}).get("name")
            done = n["status"] == "COMPLETED"
            out.append({"key": f"check:{n['databaseId']}", "id": str(n["databaseId"]),
                        "name": f"{wf} / {n['name']}" if wf else n["name"], "context": n["name"],
                        "result": n["conclusion"] if done else n["status"],
                        "done": done, "run_id": run.get("databaseId"), "url": n.get("detailsUrl"),
                        "required": bool(n.get("isRequired")), "order": n["databaseId"] or 0})
        elif n.get("__typename") == "StatusContext":
            done = n["state"] not in STATUS_PENDING
            out.append({"key": f"status:{n['id']}", "id": n["id"], "name": n["context"], "context": n["context"],
                        "result": n["state"],
                        "done": done, "run_id": None, "url": n.get("targetUrl"),
                        "required": bool(n.get("isRequired")), "order": 0})
    for c in out:
        c["failed"] = c["done"] and c["result"] in FAILED
        c["passed"] = c["done"] and c["result"] in PASSED
    return out


def own_replies(task_dir, uid):
    """Comment ids the PR shepherd posted. Unreadable means none: its replies then come back as events, which
    re-reports rather than misses."""
    try:
        doc = github.read_json(os.path.join(unit_dir(task_dir, uid), "shepherd.json"))
        return {int(r["reply_id"]) for r in (doc or {}).get("replies") or [] if r.get("reply_id") is not None}
    except (TypeError, ValueError, AttributeError):
        return set()


def new_cursor():
    return {"pr": None, "threads": {}, "reviews": [], "comments": [], "checks": {}, "failing": {},
            "removals": [], "queue_entry": None, "ejection_unmatched": False, "conflict": None,
            "merge_commit": None, "polled_at": None}


def diff(uid, pull, cursor, mine, is_metadata=lambda name: False):
    """(events, next cursor) of one PR snapshot against the unit's cursor. Pure: no I/O."""
    first = cursor is None
    cur = dict(new_cursor(), **(cursor or {}))
    cur = json.loads(json.dumps(cur))
    head = pull["headRefOid"]
    events = []

    def emit(kind, id_, **fields):
        events.append(dict({"unit": uid, "kind": kind, "id": id_}, **fields))

    for t in pull["reviewThreads"]["nodes"]:
        comments = [c for c in t["comments"]["nodes"] if c.get("databaseId") is not None]
        if not comments:
            continue
        ids = [c["databaseId"] for c in comments]
        seen = cur["threads"].get(t["id"])
        if seen is None:
            new = comments
        elif seen in ids:
            new = comments[ids.index(seen) + 1:]
        else:
            new = [c for c in comments if c["databaseId"] > seen]
        new = [c for c in new if c["databaseId"] not in mine]
        if new:
            emit("thread", f"{t['id']}:{new[-1]['databaseId']}", thread=t["id"], comment=ids[0], path=t["path"],
                 line=t["line"], isResolved=t["isResolved"],
                 new_comments=[{"databaseId": c["databaseId"], "author": (c.get("author") or {}).get("login"),
                                "body": c["body"]} for c in new])
        cur["threads"][t["id"]] = ids[-1]

    reviews = set(cur["reviews"])
    for r in pull["reviews"]["nodes"]:
        rid = r.get("databaseId")
        if rid is None or rid in reviews:
            continue
        reviews.add(rid)
        # An empty COMMENTED review is the wrapper of thread comments, reported with their thread.
        if (r.get("body") or "").strip() or r.get("state") == "CHANGES_REQUESTED":
            emit("review", str(rid), databaseId=rid, author=(r.get("author") or {}).get("login"), state=r["state"],
                 body=r.get("body") or "")
    cur["reviews"] = sorted(reviews)

    comments = set(cur["comments"])
    for c in pull["comments"]["nodes"]:
        cid = c.get("databaseId")
        if cid is None or cid in comments:
            continue
        comments.add(cid)
        if cid not in mine:
            emit("comment", str(cid), databaseId=cid, author=(c.get("author") or {}).get("login"), body=c["body"],
                 url=c.get("url"))
    cur["comments"] = sorted(comments)

    latest = {}
    for ch in checks(pull):
        if ch["failed"] and cur["checks"].get(ch["key"]) != ch["result"]:
            emit("ci_failure", ch["id"], name=ch["name"], conclusion=ch["result"], run_id=ch["run_id"],
                 required=ch["required"], url=ch["url"], head=head, metadata=is_metadata(ch["name"]))
            cur["failing"][ch["name"]] = ch["key"]
        if ch["done"]:
            cur["checks"][ch["key"]] = ch["result"]
        if ch["name"] not in latest or ch["order"] >= latest[ch["name"]]["order"]:
            latest[ch["name"]] = ch
    for name, ch in sorted(latest.items()):
        if name in cur["failing"] and ch["passed"]:
            emit("ci_recovered", ch["id"], name=name, conclusion=ch["result"], head=head)
            del cur["failing"][name]

    if pull["mergeable"] == "CONFLICTING" or pull["mergeStateStatus"] == "DIRTY":
        if cur["conflict"] != head:
            emit("conflict", head, base=pull["baseRefName"], mergeable=pull["mergeable"],
                 mergeStateStatus=pull["mergeStateStatus"])
            cur["conflict"] = head
    elif pull["mergeable"] == "MERGEABLE":
        cur["conflict"] = None  # UNKNOWN is GitHub still computing: neither clean nor conflicting

    queue = [e for e in pull["timelineItems"]["nodes"] if e.get("id")]
    removals = [e for e in queue if e["__typename"] == REMOVED]
    entry = (pull.get("mergeQueueEntry") or {}).get("id") if pull.get("isInMergeQueue") else None
    seen_removals = set(cur["removals"])
    fresh = [e for e in removals if e["id"] not in seen_removals]
    if first:
        # On the first pass only a removal that is still the PR's last queue event is an open ejection.
        last = queue[-1] if queue else None
        fresh = [last] if last and last["__typename"] == REMOVED and not entry else []
    if pull["state"] == "MERGED" or entry:
        fresh = []
        cur["ejection_unmatched"] = False
    if fresh and cur["ejection_unmatched"]:
        fresh = fresh[1:]  # the first already went out as the entry's disappearance
        cur["ejection_unmatched"] = False
    for e in fresh:
        emit("queue_ejected", e["id"], reason=e.get("reason"), at=e.get("createdAt"), head=head)
    if not fresh and cur["queue_entry"] and not entry and pull["state"] == "OPEN" and not cur["ejection_unmatched"]:
        # The entry is gone but the timeline does not show the removal yet: membership says ejected.
        emit("queue_ejected", f"entry:{cur['queue_entry']}", reason=None, at=None, head=head)
        cur["ejection_unmatched"] = True
    cur["removals"] = sorted(seen_removals | {e["id"] for e in removals})
    cur["queue_entry"] = entry

    oid = (pull.get("mergeCommit") or {}).get("oid")
    if pull["state"] == "MERGED" and oid and oid != cur["merge_commit"]:
        emit("merged", oid, merge_commit=oid, merged_at=pull.get("mergedAt"))
        cur["merge_commit"] = oid

    cur["pr"] = pull["url"]
    cur["polled_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return events, cur


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--task-dir", required=True)
    ap.add_argument("--unit")
    a = ap.parse_args(argv)
    try:
        with open(os.path.join(a.task_dir, "state.json")) as fh:
            units = json.load(fh)["units"]
    except (OSError, ValueError, KeyError) as e:
        print(f"poll: cannot read {a.task_dir}/state.json: {e}", file=sys.stderr)
        return EXIT_USAGE
    polled = [u for u in units if u.get("status") == "merge" and u.get("pr")]
    if a.unit:
        if not any(u["id"] == a.unit for u in units):
            print(f"poll: no unit {a.unit}", file=sys.stderr)
            return EXIT_USAGE
        polled = [u for u in polled if u["id"] == a.unit]
        if not polled:
            print(f"poll: unit {a.unit} is not at merge with a PR", file=sys.stderr)
            return EXIT_USAGE

    pulls, errors = {}, []
    for u in polled:
        try:
            pulls[u["id"]] = fetch(u)
        except github.GhError as e:
            errors.append(f"poll: unit {u['id']} ({u['pr']}): {e}")
    if errors:
        print("\n".join(errors + ["poll: GitHub could not be read; no events reported, no cursor moved"]),
              file=sys.stderr)
        return EXIT_UNREADABLE

    results = []
    for u in polled:
        try:
            results.append(judge(a.task_dir, u, pulls[u["id"]]))
        except (ValueError, KeyError, TypeError, github.GhError) as e:
            print(f"poll: unit {u['id']}: cannot judge the read ({type(e).__name__}: {e}); no events reported, "
                  "no cursor moved", file=sys.stderr)
            return EXIT_UNREADABLE

    count = 0
    for r in results:
        for e in r["events"]:
            print(json.dumps(e, sort_keys=True))
            count += 1
    sys.stdout.flush()
    for r in results:
        commit(r)
    return EXIT_EVENTS if count else EXIT_NONE


def judge(task_dir, unit, pull):
    """One unit's read against its cursor, written nowhere: {events, cursor, threads, first, ...}. `commit` it
    only after the events are safe (printed, or saved by the caller), so a crash re-reports rather than loses."""
    d = unit_dir(task_dir, unit["id"])
    cursor_path = os.path.join(d, "poll-cursor.json")
    cursor = github.read_json(cursor_path)
    events, cur = diff(unit["id"], pull, cursor, own_replies(task_dir, unit["id"]), release.is_metadata_check)
    threads = github.threads_doc(pull, github.read_json(os.path.join(d, "pr-threads.json")))
    return {"dir": d, "cursor_path": cursor_path, "events": events, "cursor": cur, "threads": threads,
            "first": cursor is None}


def commit(result):
    """Move the unit's cursor past `judge`'s events and refresh its pr-threads.json."""
    os.makedirs(result["dir"], exist_ok=True)
    github.write_json(result["cursor_path"], result["cursor"])
    github.write_json(os.path.join(result["dir"], "pr-threads.json"), result["threads"])


if __name__ == "__main__":
    sys.exit(main())
