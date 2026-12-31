"""A unit's review cycle records under <task>/units/<unit>/, and their archives.

The current records are review.json, triage.json, responses.json and rebuttals.json. When a new round starts, or a
run would overwrite one, the old record is kept beside it:
  <kind>-r<n>.json                 round n's record
  <kind>-r<n>-<commit>.json        an earlier record of round n, kept beside a rerun of the same review
  <kind>-r<n>-<commit>-<ns>.json   the same, when that name is taken too
unit-run.py is the only writer (archive_round, preserve, next_round); every other script reads through the
enumerations and keyed readers here.

Two read contracts, as the callers had them: the writers and distinct_rounds exit naming a record that is not JSON
(unit-run.py, plan-run.py); load and the keyed readers raise Refused (release.py, the pr guard, the shepherd).
"""
import glob
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import read_json_or_exit as read_json, same_sha, write_json  # noqa: E402

ARCHIVED = ("review", "triage", "responses", "rebuttals")


class Refused(Exception):
    pass


TO_PLANNER = "return to the planner"  # how a gate's detail says the unit's plan, not its code, is what fails


def replannable(unit):
    """Whether the unit is in work and without a PR: a gate may still return it to the planner."""
    return unit["status"] in ("build", "hygiene", "review", "triage", "rework") and not unit.get("pr")


def returned_to_planner(unit):
    """{gate: detail} of the recorded failures that return the unit to the planner: scope-check (its scope is wrong)
    and size-budget (it is over the hard cap: cut it; ISS-39 U1). Empty when none does, or the unit is past it."""
    if not replannable(unit):
        return {}
    gates = {g: (unit.get("gates") or {}).get(g) or {} for g in ("scope-check", "size-budget")}
    return {g: r["detail"] for g, r in gates.items()
            if r.get("result") == "fail" and TO_PLANNER in (r.get("detail") or "")}


def unit_dir(task_dir, uid):
    d = os.path.join(task_dir, "units", uid)
    os.makedirs(d, exist_ok=True)
    return d


def current(d, kind):
    return os.path.join(d, f"{kind}.json")


def archive_name(kind, n):
    return f"{kind}-r{n}.json"


def archived(uid, kind, n):
    """Round n's archive of kind, relative to the task dir, as a role's message names it."""
    return f"units/{uid}/{archive_name(kind, n)}"


def every(d, kind):
    """<kind>.json and every archive of it, unordered."""
    return glob.glob(os.path.join(d, f"{kind}*.json"))


def archives(d, kind):
    """Every archive of kind, by name."""
    return sorted(glob.glob(os.path.join(d, f"{kind}-r*.json")))


def newest_first(d, kind):
    """<kind>.json, then its archives: the newest round first, and within a round the newest archive first (a
    commit-named or timestamped archive was kept after the plain one)."""
    def key(p):
        m = re.match(rf"{kind}-r(\d+)", os.path.basename(p))
        return (-int(m.group(1)) if m else 0, -os.path.getmtime(p))
    return [current(d, kind)] + sorted(glob.glob(os.path.join(d, f"{kind}-r*.json")), key=key)


def plain_rounds(d, kind):
    """The rounds with a plain <kind>-r<n>.json archive, ascending."""
    pat = re.compile(rf"{kind}-r(\d+)\.json$")
    return sorted(int(m.group(1)) for m in (pat.search(p) for p in glob.glob(os.path.join(d, f"{kind}-r*.json")))
                  if m)


def distinct_rounds(d, kind):
    """Every round of kind: the archives by name, then the current one, each distinct record once."""
    docs = [read_json(p) for p in archives(d, kind)]
    docs.append(read_json(current(d, kind)))
    out = []
    for doc in docs:
        if doc and doc not in out:
            out.append(doc)
    return out


# Keyed readers

def load(path, what):
    try:
        with open(path) as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise Refused(f"no {what}: {path}")
    except ValueError as e:
        raise Refused(f"{what} is not JSON ({path}): {e}")


LATE = re.compile(r"\s*late:\s*", re.I)


def ruled(it):
    """A triage item with its reason as the public reads it, in a PR body or a reply: without the `late:` older rulings
    open with, which the item's `late` flag already says (PR #19 published it)."""
    return dict(it, reason=LATE.sub("", it["reason"], count=1)) if LATE.match(it.get("reason") or "") else it


def triage_rulings(d):
    """{finding id: [triage item, ...]}, the newest triage first. For the PR shepherd and pr-guard, whose findings are
    PR threads with ids unique across rounds; the PR body uses triage_by_review."""
    items = {}
    for path in newest_first(d, "triage"):
        if os.path.exists(path):
            for it in load(path, os.path.basename(path)).get("items") or []:
                items.setdefault(it["finding"], []).append(ruled(it))
    return items


def triage_items(d):
    """{finding id: its newest triage item}."""
    return {finding: rulings[0] for finding, rulings in triage_rulings(d).items()}


def triage_by_review(d):
    """{(review commit, finding id): triage item}, the newest triage first. Review finding ids restart each round
    (every round has an F-1), so an id names a finding only together with the review it came from: keyed by id
    alone, a later round's F-1 hid an earlier round's."""
    items = {}
    for path in newest_first(d, "triage"):
        if os.path.exists(path):
            doc = load(path, os.path.basename(path))
            for it in doc.get("items") or []:
                items.setdefault((doc.get("review_commit"), it["finding"]), dict(ruled(it), round=doc.get("round")))
    return items


def accepted_by_review(d):
    """{(review commit, finding id): the implementer's accept} over responses.json and its archives, the newest
    first. Under the accept/contest contract an accepted finding goes to fix with no triage item: triage rules only
    on contests."""
    items = {}
    for path in newest_first(d, "responses"):
        if os.path.exists(path):
            doc = load(path, os.path.basename(path))
            for it in doc.get("items") or []:
                items.setdefault((doc.get("review_commit"), it["finding"]), dict(it, round=doc.get("round")))
    return {k: it for k, it in items.items() if it.get("response") == "accept"}


def rests_on_delta(d, review):
    """The archived delta review an acceptance re-check rests on; None for any other review, and for a re-check of a
    commit whose full (or carried) review is archived."""
    if not review or review.get("mode") != "acceptance" or review.get("carried_from"):
        return None
    docs = [doc for doc in (read_json(p) for p in newest_first(d, "review")[1:])
            if doc and same_sha(doc.get("commit") or "-", review["commit"])]
    if any(doc.get("mode") == "full" or doc.get("carried_from") for doc in docs):
        return None
    return next((doc for doc in docs if doc.get("mode") == "delta"), None)


def full_round(d, commit, default):
    """The round whose plain archive is the full review of `commit`; `default` when none is."""
    for n in reversed(plain_rounds(d, "review")):
        doc = read_json(os.path.join(d, archive_name("review", n))) or {}
        if doc.get("mode") == "full" and same_sha(doc.get("commit") or "-", commit):
            return n
    return default


def review_findings(d):
    """{(review commit, finding id): finding} over review.json and every archived round (the newest wins for the
    same review, as when a round is archived unchanged). Keyed by review as well as id: see triage_by_review."""
    out = {}
    for path in [current(d, "review")] + archives(d, "review")[::-1]:
        if os.path.exists(path):
            doc = load(path, os.path.basename(path))
            for f in doc.get("findings") or []:
                out.setdefault((doc.get("commit"), f["id"]), f)
    return out


# The writer (unit-run.py)

def archive_round(task_dir, uid, n):
    """Keep review.json and its triage as review-r<n>.json / triage-r<n>.json. A triage.json already of a later
    round (PR findings triaged at merge, after this archive) is not round n's and stays where it is. A delta after a
    delta reuses its round: the last one is the round's record, and the one before it is kept under its commit."""
    d = unit_dir(task_dir, uid)
    now, before = (read_json(p) or {} for p in (current(d, "review"), os.path.join(d, archive_name("review", n))))
    rewritten = now.get("mode") == before.get("mode") == "delta"
    for kind in ARCHIVED:
        src, dst = current(d, kind), os.path.join(d, archive_name(kind, n))
        doc, kept = read_json(src), read_json(dst)
        if doc is None or (kind != "review" and doc.get("round", n) > n):
            continue
        if kept is not None and kept != doc:
            if not rewritten and (kind == "review" or
                                  not same_sha(kept.get("review_commit"), doc.get("review_commit"))):
                sys.exit(f"units/{uid}/{kind}-r{n}.json exists and differs from {kind}.json: rounds collide")
            # A rerun of the same review's triage (or response) to apply a ruling (ISS-6 U5): the rerun is the
            # round's record, and the earlier one is kept beside it under its commit or a timestamp.
            commit = str(kept.get("review_commit") or kept.get("commit"))[:12]
            for name in (f"{kind}-r{n}-{commit}.json", f"{kind}-r{n}-{commit}-{time.time_ns()}.json"):
                if read_json(os.path.join(d, name)) in (None, kept):
                    write_json(os.path.join(d, name), kept)
                    break
        write_json(dst, doc)


def preserve(task_dir, uid, kind):
    """Keep the current <kind>.json before a run overwrites it (ISS-13 U2: a PR thread's fix disposition was
    overwritten by the next round's triage, and the shepherd could not answer the thread). It goes to
    <kind>-r<round>.json, or <kind>-r<round>-<commit>.json when that round's archive holds something else, or
    <kind>-r<round>-<commit>-<ns>.json when both do; triage_items reads every archive."""
    d = unit_dir(task_dir, uid)
    doc = read_json(current(d, kind))
    if doc is None:
        return
    n, commit = doc.get("round", 1), str(doc.get("review_commit") or doc.get("commit") or "")[:12]
    if any(read_json(p) == doc for p in glob.glob(os.path.join(d, f"{kind}-r{n}*.json"))):
        return
    for name in (archive_name(kind, n), f"{kind}-r{n}-{commit}.json"):
        if read_json(os.path.join(d, name)) is None:
            write_json(os.path.join(d, name), doc)
            return
    # A PR triage at merge stays the round and commit it followed, so a second one, or one rerun to apply a ruling,
    # takes a timestamped name (ISS-6 U2: preserve exited and the ruling could not be applied).
    write_json(os.path.join(d, f"{kind}-r{n}-{commit}-{time.time_ns()}.json"), doc)


def reject(task_dir, uid, kind):
    """Set <kind>.json aside under a name no reader of kind matches; returns the name."""
    d = unit_dir(task_dir, uid)
    name = f"rejected-{kind}-{time.time_ns()}.json"
    os.replace(current(d, kind), os.path.join(d, name))
    return name


def next_round(task_dir, uid):
    """The round of a new full review: 1 + the highest round review.json or any review archive holds, after keeping
    review.json (ISS-13 U2: the full review after a rebase ran as round 1 again, overwrote the last delta
    review, and its archive collided with round 1's)."""
    d = unit_dir(task_dir, uid)
    preserve(task_dir, uid, "review")
    rounds = [(read_json(p) or {}).get("round", 0) for p in glob.glob(os.path.join(d, "review-r*.json"))]
    return max(rounds, default=0) + 1
