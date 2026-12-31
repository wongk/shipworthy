#!/usr/bin/env python3
"""Watch one unit's PR from open to merged: the wait happens in here, the orchestrator acts on each verdict.

Usage:
  watch.py start    --task-dir DIR --unit U [--delay 1320]
  watch.py wait     --task-dir DIR --unit U [--ceiling 480] [--poll 300] [--idle-limit 14400]
  watch.py baseline --task-dir DIR --unit U [--poll 300]
  watch.py label    --task-dir DIR --unit U [--remove]
  watch.py hold     --task-dir DIR --unit U (--until-pr N --reason R | --clear)

Every run prints one JSON object, `verdict` first, and exits 0; exit 2 is bad usage (no such unit, a unit with
no PR, a role session running it). Verdicts:

  start     started | closed | error
  wait      waiting  nothing yet: first look not due, checks running, ready once and confirming, or labeled and
                     waiting for a human to queue it or for the merge queue (`labeled`, `in_queue`). Run it again.
            act      `items` holds something new; `events_file` is units/<U>/events-<ts>.jsonl (poll.py events,
                     the shepherd's `--events`), null when the only item is `unverified`
            ready    ready to queue on two looks in a row at the same head commit, with the worktree at that
                     commit and its tests passed there (the `quality` gate, or a test proof)
            stuck    a required check failed again on a commit whose failure was already acted on
            stalled  not ready, and nothing on the PR changed for --idle-limit seconds (4 hours)
            queued   someone put the PR in the merge queue before it was labeled; said once, the watch goes on
            closed   merged or closed (`state`, `merge_commit`); `unanswered` lists what arrived while it was
                     queued and nobody acted on
            error    gh failed on every attempt in this call, or the PR is too large to read whole
  baseline  baselined: the last act's items are handled; the next look is --poll seconds out
  label     labeled | unlabeled | error
  hold      held | released | error

The repo's test proof can take over an hour and counts for the PR until a rebase, so it runs once, last (28 proofs had
run for 15 PRs, one after every push). While the PR lacks it, its failed metadata check is noise. Once nothing else is left on the PR for
two looks in a row, with the worktree at its head and the head's tests passed as for ready, the verdict is `act` with one
item of kind `proof_due`. When the human chose to leave tests of the head out (pr_proof.py), only their label is left: the
watch then waits for it, and never stalls.

`hold` is for a unit whose test proof waits on purpose: PR N merges first and this one is rebased after it, so a proof
now would be run twice (ISS-18 U3: the loop ended `stuck` on the missing proof, and nobody watched for comments).
While N is open, a failed PR metadata check is noise as long as the proof is what the PR lacks (pr_proof.py), and the
watch never stalls; everything else acts as usual, and a held PR is never ready. A head that moved is no act either when
it is the unit's own change rebased by GitHub, as it does to the PRs above a merged one of its stack (ISS-14 U13);
any other head the worktree does not have still is. When N merges or closes the hold ends itself, as an `act` with one item of kind `proof_hold_over`. It is units/<U>/proof-hold.json,
which outlives the watch's own state.

`start` resets the watch: the first look is --delay after the PR was OPENED (not after now), so an older PR is
looked at at once; it removes a stale `waiting-to-queue` label. `wait` returns within --ceiling seconds (at most
1500: a longer call outlives the host's idle limit and is killed, never returned). State is units/<U>/watch.json,
so a killed `wait` costs the call, not the watch: the next `wait` resumes. The state is removed at closed, stuck
and stalled.

The label does not end the watch: only a merge or a close does (ISS-13 U2: the merge queue ejected a labeled
PR and nobody was watching). After `label`, `wait` takes the label off and returns `act` when the queue ejects the
PR, a conflict, a failed check or a thread appears; it takes it off and goes on waiting for ready when the head
moves or the PR stays not ready for two looks. While the PR is in the queue nothing acts, since a push would
eject it: new items are held, and come out with the ejection or as `unanswered` on the merge.

The events are poll.py's (`poll.fetch`/`judge`/`commit`: one read, the same cursor, pr-threads.json refreshed).
Noise is logged with why to units/<U>/noise.jsonl and acts on nothing: a PR comment or non-blocking review from
a bot (params repo.pr.bot_authors: deploy previews, review-bot summaries, the merge-queue ETA), a review with no
body that requests no change, a recovered check (`ci_recovered`), a thread resolved before the watch first
looked (a first read with no cursor), and an optional check failing again on a commit already acted on. The
first look also acts on what is open whatever the cursor says: every unresolved thread, every failing check on
the head, a conflict. An act's items stay pending until `baseline`, so a `wait` without one re-reports them.

Ready to queue, all on two consecutive looks at one head: open, not a draft, not queued; `mergeable` MERGEABLE
(UNKNOWN is GitHub still computing, not clean); every required check reported and passed (SKIPPED and NEUTRAL
count) -- required means named by the base branch's rules or flagged isRequired by GitHub, and with neither
every check must pass and a PR with no checks is not ready (as the ci-green gate holds it); no unresolved
review thread; nothing new. Then the unit's worktree must be at that head, and its tests must have passed
there: the `quality` gate passed or was waived at it, or a test proof is recorded for it (pr_proof.py). Otherwise the
verdict is `act` with one item of kind `unverified`.

`label` creates `waiting-to-queue` in the repo when missing, adds it, and confirms it stuck; it refuses unless
`wait` reported ready at the PR's current head. `--remove` takes it off. These are the only PR writes this
script makes: it never enqueues, merges, approves or closes. The gh binary is $DELIVERY_GH, default `gh`.
"""
import argparse
import calendar
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import clearance  # noqa: E402
import github  # noqa: E402
import patches  # noqa: E402
import poll  # noqa: E402
import pr_proof  # noqa: E402
import release  # noqa: E402
import support  # noqa: E402

LABEL = "waiting-to-queue"
LABEL_COLOR = "0E8A16"
LABEL_DESC = "Resolved and green: review it, then queue it"
MAX_CEILING = 1500
# The first look, after the PR opened: inside the first `wait` call (MAX_CEILING), with time left for the look's
# reads. At 1800 every first call slept its 25 minutes and returned waiting, and a second call did the look.
FIRST_LOOK = 1320
READY_LOOKS = 2
RETRY = 60
QUEUE_RECHECK = 10  # seconds before an ejection the timeline does not show is believed: it may be the merge itself
TERMINAL = ("closed", "stuck", "stalled")
LOCAL_KINDS = ("unverified", "proof_hold_over", "proof_due")  # items the orchestrator handles: no event for the shepherd
EXIT_USAGE = 2


class Usage(Exception):
    pass


def emit(verdict, **detail):
    print(json.dumps(dict({"verdict": verdict}, **detail)))
    return 0


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def epoch(stamp, fallback):
    try:
        return calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return fallback


def excerpt(body):
    return re.sub(r"\s+", " ", body or "").strip()[:200]


# ---- the unit and its watch state ------------------------------------------------------------------------------

def unit_of(task_dir, uid):
    try:
        with open(os.path.join(task_dir, "state.json")) as fh:
            units = json.load(fh)["units"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Usage(f"cannot read {task_dir}/state.json: {e}")
    for u in units:
        if u.get("id") == uid:
            if not u.get("pr"):
                raise Usage(f"unit {uid} has no PR: nothing to watch")
            return u
    raise Usage(f"no unit {uid}")


def cwd_of(unit):
    wt = unit.get("worktree")
    return wt if wt and os.path.isdir(wt) else None


def state_path(task_dir, uid):
    return os.path.join(poll.unit_dir(task_dir, uid), "watch.json")


def load(task_dir, uid):
    st = github.read_json(state_path(task_dir, uid))
    return st and dict({"labeled": None, "label_doubts": 0, "in_queue": False}, **st)


def save(task_dir, st):
    os.makedirs(poll.unit_dir(task_dir, st["unit"]), exist_ok=True)
    github.write_json(state_path(task_dir, st["unit"]), st)


def drop(task_dir, uid):
    try:
        os.remove(state_path(task_dir, uid))
    except FileNotFoundError:
        pass


def hold_path(task_dir, uid):
    return os.path.join(poll.unit_dir(task_dir, uid), "proof-hold.json")


def end_hold(task_dir, uid):
    try:
        os.remove(hold_path(task_dir, uid))
        return True
    except FileNotFoundError:
        return False


def pr_state(unit, number):
    owner, name, _ = github.pr_ref(unit["pr"], cwd_of(unit))
    return github.gh_json(["pr", "view", str(number), "--repo", f"{owner}/{name}", "--json", "state"],
                          cwd_of(unit)).get("state")


def lacks_proof(task_dir, uid, pull, *lists):
    """Whether a metadata check failed, on the PR now or in the events `lists`, and the proof is what the PR lacks."""
    names = [c["name"] for c in latest_checks(pull) if c["failed"]]
    names += [e.get("name") for es in lists for e in es if e.get("kind") == "ci_failure"]
    return any(release.is_metadata_check(n) for n in names) and bool(pr_proof.owed(task_dir, uid))


def append_noise(task_dir, uid, noise):
    if not noise:
        return
    d = poll.unit_dir(task_dir, uid)
    os.makedirs(d, exist_ok=True)
    at = iso(time.time())
    with open(os.path.join(d, "noise.jsonl"), "a") as fh:
        for e, why in noise:
            fh.write(json.dumps(dict(e, noise=why, logged_at=at), sort_keys=True) + "\n")


def write_events(task_dir, uid, events):
    """units/<U>/events-<ts>.jsonl holding the act's poll events (the shepherd's --events); None when none."""
    if not events:
        return None
    d = poll.unit_dir(task_dir, uid)
    os.makedirs(d, exist_ok=True)
    base = os.path.join(d, "events-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
    path, k = base + ".jsonl", 1
    while os.path.exists(path):
        k += 1
        path = f"{base}-{k}.jsonl"
    with open(path, "w") as fh:
        fh.writelines(json.dumps(e, sort_keys=True) + "\n" for e in events)
    return os.path.abspath(path)


# ---- reading the PR --------------------------------------------------------------------------------------------

def required_names(unit, base):
    """(check names the base branch's rules require, a note on where they came from)."""
    owner, repo, _ = github.pr_ref(unit["pr"], cwd_of(unit))
    try:
        rules = github.gh_json(["api", f"repos/{owner}/{repo}/rules/branches/{quote(base, safe='')}?per_page=100"],
                               cwd_of(unit))
        if not isinstance(rules, list):
            raise github.GhError(f"not a list: {json.dumps(rules)[:120]}")
    except github.GhError as e:
        return [], f"base-branch rules unreadable ({str(e)[:120]}); relying on each check's isRequired"
    names = sorted({c["context"] for r in rules if isinstance(r, dict) and r.get("type") == "required_status_checks"
                    for c in (r.get("parameters") or {}).get("required_status_checks") or [] if c.get("context")})
    return names, f"{len(names)} named by the base branch's rules"


def latest_checks(pull):
    """The latest attempt of each check on the head commit."""
    latest = {}
    for c in poll.checks(pull):
        if c["name"] not in latest or c["order"] >= latest[c["name"]]["order"]:
            latest[c["name"]] = c
    return list(latest.values())


def requirement(pull, names):
    """Is a check required? Named by the base branch's rules or flagged by GitHub; with neither anywhere on the
    head, every check is (ci-green's rule: no required list means every check must pass)."""
    names = set(names)
    every = not names and not any(c["required"] for c in poll.checks(pull))
    return lambda c: every or c["required"] or c["context"] in names or c["name"] in names


def blockers_of(pull, names, but_metadata=False):
    reported = latest_checks(pull)
    checks = [c for c in reported if not (but_metadata and c["failed"] and release.is_metadata_check(c["name"]))]
    req = requirement(pull, names)
    required = [c for c in checks if req(c)]
    out = []
    if pull.get("isDraft"):
        out.append("draft")
    if pull.get("mergeable") != "MERGEABLE":
        out.append(f"mergeable is {pull.get('mergeable')}")
    if not checks:
        out.append("no checks reported on the head commit")
    missing = sorted(set(names) - {c["context"] for c in reported} - {c["name"] for c in reported})
    if missing:
        out.append("required checks not reported yet: " + ", ".join(missing))
    running = sorted(c["name"] for c in required if not c["done"])
    if running:
        out.append("required checks running: " + ", ".join(running))
    red = sorted(f"{c['name']} ({c['result']})" for c in required if c["done"] and not c["passed"])
    if red:
        out.append("required checks not passing: " + ", ".join(red))
    open_threads = sum(1 for t in pull["reviewThreads"]["nodes"] if not t["isResolved"])
    if open_threads:
        out.append(f"{open_threads} unresolved review thread(s)")
    return out


def fingerprint(pull):
    """What, changing, means the PR moved: head, mergeability, draft, checks, threads, posts, queue events."""
    def ids(nodes):
        return sorted(str(n.get("databaseId") or n.get("id") or "") for n in nodes)
    return hashlib.sha1(json.dumps([
        pull["headRefOid"], pull.get("mergeable"), pull.get("isDraft"),
        sorted([c["key"], str(c["result"])] for c in poll.checks(pull)),
        sorted([t["id"], t["isResolved"], ids(t["comments"]["nodes"])] for t in pull["reviewThreads"]["nodes"]),
        ids(pull["reviews"]["nodes"]), ids(pull["comments"]["nodes"]), ids(pull["timelineItems"]["nodes"]),
    ]).encode()).hexdigest()


# ---- judging ---------------------------------------------------------------------------------------------------

def noise_reason(event, bots):
    """Why an event needs nothing from the orchestrator, or None when it does."""
    kind = event.get("kind")
    who = release.login_key(event.get("author"))
    if kind == "ci_recovered":
        return f"check {event.get('name')} passed again"
    if kind == "comment" and who in bots:
        return f"a comment from the bot {who}"
    if kind == "review" and event.get("state") != "CHANGES_REQUESTED":
        if who in bots:
            return f"a {str(event.get('state')).lower()} review from the bot {who}"
        if not (event.get("body") or "").strip():
            return f"a {str(event.get('state')).lower()} review with no body"
    return None


def open_items(uid, pull, mine):
    """At the first look: what is open on the PR whatever the poll cursor says (a cursor moved by an earlier
    watch nobody acted on must not hide it). Shaped as poll.py's events."""
    head, out = pull["headRefOid"], []
    for t in pull["reviewThreads"]["nodes"]:
        comments = [c for c in t["comments"]["nodes"] if c.get("databaseId") is not None]
        if t["isResolved"] or not comments:
            continue
        shown = [c for c in comments if c["databaseId"] not in mine] or comments
        out.append({"unit": uid, "kind": "thread", "id": f"{t['id']}:{comments[-1]['databaseId']}", "thread": t["id"],
                    "comment": comments[0]["databaseId"], "path": t["path"], "line": t["line"], "isResolved": False,
                    "new_comments": [{"databaseId": c["databaseId"], "author": (c.get("author") or {}).get("login"),
                                      "body": c["body"]} for c in shown]})
    for c in latest_checks(pull):
        if c["failed"]:
            out.append({"unit": uid, "kind": "ci_failure", "id": c["id"], "name": c["name"], "conclusion": c["result"],
                        "run_id": c["run_id"], "required": c["required"], "url": c["url"], "head": head,
                        "metadata": release.is_metadata_check(c["name"])})
    if pull.get("mergeable") == "CONFLICTING" or pull.get("mergeStateStatus") == "DIRTY":
        out.append({"unit": uid, "kind": "conflict", "id": head, "base": pull["baseRefName"],
                    "mergeable": pull.get("mergeable"), "mergeStateStatus": pull.get("mergeStateStatus")})
    return out


def merge_items(old, new):
    """Pending items plus a look's: one per (kind, id); one per thread, its new comments joined."""
    out, index = [], {}
    for e in old + new:
        key = ("thread", e.get("thread")) if e.get("kind") == "thread" else (e.get("kind"), e.get("id"))
        if key not in index:
            index[key] = len(out)
            out.append(e)
            continue
        prev = out[index[key]]
        if e.get("kind") == "thread":
            seen = {c.get("databaseId") for c in prev.get("new_comments") or []}
            joined = (prev.get("new_comments") or []) + [c for c in e.get("new_comments") or []
                                                         if c.get("databaseId") not in seen]
            e = dict(e, new_comments=joined)
        out[index[key]] = e
    return out


def sort_events(events, pull, st, first, bots):
    """(items, repeats, noise) of a look's events. A repeat is a required check failing again on a commit whose
    failure was already acted on."""
    req = requirement(pull, st["required_names"])
    by_id = {c["id"]: c for c in poll.checks(pull)}
    latest = {c["name"]: c for c in latest_checks(pull)}
    items, repeats, noise = [], [], []
    for e in events:
        why = noise_reason(e, bots)
        if why is None and first and e.get("kind") == "thread" and e.get("isResolved"):
            why = "a thread resolved before the watch first looked"
        last = latest.get(e.get("name")) if e.get("kind") == "ci_failure" else None
        if why is None and last and last["id"] != str(e.get("id")) and not last["failed"]:
            why = f"a later attempt of {e.get('name')} is {last['result']}"  # the latest attempt is what counts
        if why is None and e.get("kind") == "ci_failure" and f"{e.get('head')}|{e.get('name')}" in st["acted"]:
            c = by_id.get(str(e.get("id")))
            if req(c) if c else e.get("required"):
                repeats.append(e)
                continue
            why = f"optional check {e.get('name')} failed again on {str(e.get('head'))[:12]}, already acted on there"
        if why is None:
            items.append(e)
        else:
            noise.append((e, why))
    return items, repeats, noise


def brief(e, again=False):
    """The orchestrator's view of one item; the whole event is in the events file. Bodies are untrusted."""
    k = e.get("kind")
    out = {"kind": k, "id": e.get("id")}
    if k == "thread":
        new = e.get("new_comments") or []
        out.update(where=f"{e.get('path')}:{e.get('line')}", resolved=e.get("isResolved"), new_comments=len(new),
                   authors=sorted({c.get("author") or "ghost" for c in new}),
                   excerpt=excerpt(new[-1].get("body") if new else ""))
    elif k in ("review", "comment"):
        out.update(author=e.get("author"), state=e.get("state"), excerpt=excerpt(e.get("body")))
    elif k == "ci_failure":
        out.update(name=e.get("name"), conclusion=e.get("conclusion"), required=e.get("required"),
                   metadata=e.get("metadata"), url=e.get("url"), again_on_same_commit=again)
    elif k == "conflict":
        out.update(base=e.get("base"))
    elif k == "queue_ejected":
        out.update(reason=e.get("reason"), at=e.get("at"))
    elif k == "merged":
        out.update(merge_commit=e.get("merge_commit"))
    else:
        out.update({x: y for x, y in e.items() if x not in ("unit", "kind", "id")})
    return out


def ready_gates(task_dir, unit, head=None):
    """Why the unit is not ready by the merge gates the watch runs before a ready verdict (config/gates.json `ready`,
    each only when enabled and not shadow), or None. No open blocking finding (blocking-resolved)
    and no new use of what the unit removes (removed-callers) before the human is told to queue. A gate the human waived
    for the unit (at `head`, when the waiver is bound to a commit) is not run, as transition.py would not run it."""
    cfg = support.gates()
    shadow = cfg.get("shadow") or []
    state = support.read_json_or_none(os.path.join(task_dir, "state.json")) or {}
    for name in cfg.get("ready") or []:
        if name not in cfg.get("enabled", {}) or name in shadow:
            continue
        if clearance.waiver_for(state, name, unit["id"], head):
            continue
        gate = os.path.join(os.environ.get("DELIVERY_GATES_DIR", os.path.join(HERE, "gates")), name)
        try:
            p = subprocess.run([gate, "--task-dir", task_dir, "--unit", unit["id"]], capture_output=True, text=True,
                               timeout=300)
        except subprocess.TimeoutExpired:
            return f"gate {name} timed out"
        if p.returncode != 0:
            said = (p.stdout or p.stderr).strip().splitlines()
            return f"gate {name}: {said[0] if said else f'exit {p.returncode}'}"
    return None


def verify(unit, head, task_dir):
    """None when the unit's worktree is at `head`, its tests passed there and the `ready` gates pass; else why not."""
    wt = cwd_of(unit)
    if not wt:
        return f"no worktree on disk ({unit.get('worktree')}): no local test evidence for {head[:12]}"
    p = subprocess.run(["git", "-C", wt, "rev-parse", "HEAD"], capture_output=True, text=True)
    local = p.stdout.strip()
    if p.returncode != 0 or local != head:
        return f"the worktree is at {local[:12] or '?'}, the PR at {head[:12]}: its tests say nothing of the PR head"
    quality = (unit.get("gates") or {}).get("quality") or {}
    passed = quality.get("result") in ("pass", "waived") and support.same_sha(quality.get("commit") or "", head)
    if not passed and not pr_proof.recorded(task_dir, unit["id"], head):
        return f"no test run at {head[:12]}: the quality gate last passed at {(quality.get('commit') or 'no commit')[:12]}"
    return ready_gates(task_dir, unit, head)


def head_origin(unit, pull):
    """Where the PR's head comes from: `ours` (the worktree is at it), `rebased` (GitHub moved the worktree's change to a
    new base and nothing else), `outdated` (the same, but its base branch was pushed again since), `other`."""
    wt, head = cwd_of(unit), pull["headRefOid"]
    if not wt:
        return "other"

    def git(*argv):
        return subprocess.run(["git", "-C", wt, *argv], capture_output=True, text=True)
    if git("rev-parse", "HEAD").stdout.strip() == head:
        return "ours"
    if not unit.get("base"):
        return "other"
    target = pull["baseRefName"]
    # By commit id: moving origin/<branch> here would hide from a later push that the branch changed.
    if git("fetch", "-q", "origin", head).returncode or git("fetch", "-q", "origin", target).returncode:
        return "other"
    if not patches.moved_base(wt, unit["base"], "HEAD", head):
        return "other"
    return "rebased" if patches.moved_base(wt, unit["base"], "HEAD", head, f"origin/{target}") else "outdated"


def read(task_dir, unit, recheck):
    """(pull, poll result). An ejection seen only as a vanished queue entry is read again first: the entry also
    vanishes when the queue merges the PR, a moment before GitHub reports it merged."""
    pull = poll.fetch(unit)
    r = poll.judge(task_dir, unit, pull)
    if any(e["kind"] == "queue_ejected" and str(e["id"]).startswith("entry:") for e in r["events"]):
        time.sleep(recheck)
        pull = poll.fetch(unit)
        r = poll.judge(task_dir, unit, pull)
    return pull, r


def look(task_dir, unit, st, idle_limit, bots, recheck=QUEUE_RECHECK):
    """Judge one read. Mutates st. (verdict, detail, poll result to commit, noise); 'waiting' = keep looking."""
    pull, r = read(task_dir, unit, recheck)
    now = time.time()
    head = pull["headRefOid"]
    detail = {"unit": unit["id"], "pr": pull["url"], "head": head[:12]}
    st["ready_at"] = None  # only this look's ready verdict licenses the label

    def unlabel():
        """The label claims a readiness this look refutes. Before anything else is recorded: a failed write is
        retried with the whole look."""
        if st["labeled"]:
            detail["label_removed"] = set_label(unit, remove=True)["present"] is False
            st["labeled"], st["label_doubts"] = None, 0

    items, repeats, noise = sort_events(r["events"], pull, st, r["first"], bots)
    if not st["looks"]:
        items = merge_items(open_items(unit["id"], pull, poll.own_replies(task_dir, unit["id"])), items)
    pending = merge_items(st["pending"], items)
    hold = github.read_json(hold_path(task_dir, unit["id"])) if pull["state"] == "OPEN" else None
    if hold:
        state = pr_state(unit, hold["until_pr"])
        if state != "OPEN":
            pending = merge_items(pending, [{"unit": unit["id"], "kind": "proof_hold_over", "id": str(hold["until_pr"]),
                                             "state": state, "reason": hold["reason"]}])
            hold = None
        else:
            detail["proof_held_until"] = hold["until_pr"]
    unproven = pull["state"] == "OPEN" and lacks_proof(task_dir, unit["id"], pull, pending, repeats)
    label_due = unproven and pr_proof.awaits_label(task_dir, unit["id"], head)
    if unproven:
        lack = lambda e: e.get("kind") == "ci_failure" and release.is_metadata_check(e.get("name"))
        why = f"the test proof is held until PR {hold['until_pr']} merges" if hold else "the test proof runs last"
        noise += [(e, why) for e in merge_items(pending, repeats) if lack(e)]
        pending, repeats = ([e for e in es if not lack(e)] for es in (pending, repeats))
    if pull["state"] != "OPEN":
        left = [brief(e) for e in pending if e["kind"] not in ("merged", "queue_ejected") + LOCAL_KINDS]
        return "closed", dict(detail, state=pull["state"], merge_commit=(pull.get("mergeCommit") or {}).get("oid"),
                              **({"unanswered": left} if left else {})), r, noise
    if pull.get("isInMergeQueue"):
        told, st["in_queue"] = st["in_queue"], True
        st.update(pending=merge_items(pending, repeats), changed_at=now, ready_looks=0,
                  blockers=["in the merge queue"])
        return "waiting" if told or st["labeled"] else "queued", detail, r, noise
    st["in_queue"] = False
    blockers = blockers_of(pull, st["required_names"])
    st["blockers"] = detail["blockers"] = blockers
    fp = fingerprint(pull)
    if fp != st["fingerprint"]:
        st["fingerprint"], st["changed_at"] = fp, now

    def act(found):
        # An approval with a note gets read, but it refutes no readiness: the label stays (ISS-5 U4: a second
        # approval overnight took the label off a ready PR). A fix it prompts moves the head, which takes it off.
        if not all(e["kind"] == "review" and e.get("state") == "APPROVED" for e in found):
            unlabel()
        st["pending"] = merge_items(found, repeats)
        st["ready_looks"] = 0
        st["act_at"] = iso(now)
        st["acts"] += 1
        st["acted"] = sorted(set(st["acted"]) | {f"{head}|{c['name']}" for c in poll.checks(pull) if c["failed"]
                                                 and not (unproven and release.is_metadata_check(c["name"]))})
        again = {(e["kind"], e["id"]) for e in repeats}
        return "act", dict(detail, items=[brief(e, (e["kind"], e["id"]) in again) for e in st["pending"]]), r, noise

    if pending:
        return act(pending)
    if repeats:
        unlabel()
        return "stuck", dict(detail, items=[brief(e, True) for e in repeats]), r, noise
    if st["labeled"]:
        # Nothing new. Checks rerunning or GitHub recomputing `mergeable` may pass; a moved head does not.
        st["label_doubts"] = st["label_doubts"] + 1 if blockers else 0
        if st["labeled"] == head and st["label_doubts"] < READY_LOOKS:
            return "waiting", detail, r, noise
        unlabel()
    if not blockers and hold and head_origin(unit, pull) != "other":
        blockers = st["blockers"] = detail["blockers"] = [f"held until PR {hold['until_pr']} merges"]
    if label_due and blockers:
        blockers = st["blockers"] = detail["blockers"] = blockers + [
            f"the human's label {pr_proof.UNTESTED_LABEL}: they chose to leave tests of this commit out"]
    due = unproven and not hold and not label_due and not blockers_of(pull, st["required_names"], but_metadata=True)
    if not blockers or due:
        st["ready_looks"] = st["ready_looks"] + 1 if st["ready_head"] == head else 1
        st["ready_head"] = head
        if st["ready_looks"] < READY_LOOKS:
            return "waiting", detail, r, noise
        why = verify(unit, head, task_dir)
        if why and head_origin(unit, pull) == "rebased":
            why += (". GitHub rebased the branch and changed nothing else: unit-run.py rebase brings the worktree to that "
                    "head, with nothing to push")
        if why:
            return act([{"unit": unit["id"], "kind": "unverified", "id": head, "head": head, "said": why,
                         "worktree": unit.get("worktree")}])
        if due:
            return act([{"unit": unit["id"], "kind": "proof_due", "id": head, "head": head,
                         "said": "nothing else is left on the PR: run its test proof now (pr_proof.py run, as a job)"}])
        st["ready_at"] = head
        return "ready", dict(detail, local_tests="VERIFIED at " + head[:12]), r, noise
    st["ready_looks"] = 0
    if now - st["changed_at"] >= idle_limit and not hold and not label_due:
        return "stalled", dict(detail, unchanged_for_min=int((now - st["changed_at"]) // 60)), r, noise
    return "waiting", detail, r, noise


# ---- commands --------------------------------------------------------------------------------------------------

def cmd_start(a, unit, bots):
    pull = poll.fetch(unit)
    names, note = required_names(unit, pull["baseRefName"])
    now, delay = time.time(), max(0, a.delay)
    # The wait is for reviewers and bots to finish with the PR, so it runs from when the PR was opened.
    first_look = max(now, epoch(pull.get("createdAt"), now) + delay)
    detail = {"unit": unit["id"], "pr": pull["url"], "head": pull["headRefOid"][:12], "base": pull["baseRefName"],
              "required_checks": note, "pr_opened_at": pull.get("createdAt"), "first_look_at": iso(first_look),
              "first_look_in_s": int(first_look - now)}
    drop(a.task_dir, unit["id"])
    has_label = LABEL in {n.get("name") for n in (pull.get("labels") or {}).get("nodes") or []}
    queued = bool(pull.get("isInMergeQueue"))
    if pull["state"] != "OPEN":
        return emit("closed", **detail, state=pull["state"], merge_commit=(pull.get("mergeCommit") or {}).get("oid"))
    if queued:
        # Already in the queue: look at once, and leave a label it was queued under.
        first_look = now
        detail.update(in_queue=True, first_look_at=iso(now), first_look_in_s=0)
    elif has_label:
        # A label from an earlier watch claims a readiness nothing has checked yet.
        detail["label_removed"] = set_label(unit, remove=True)["present"] is False
    save(a.task_dir, {"unit": unit["id"], "pr": pull["url"], "required_names": names, "pending": [], "acted": [],
                      "acts": 0, "looks": 0, "not_before": first_look, "next_poll": first_look,
                      "changed_at": first_look, "fingerprint": None, "ready_looks": 0, "ready_head": None,
                      "ready_at": None, "act_at": None, "blockers": [], "started_at": iso(now),
                      "labeled": pull["headRefOid"] if queued and has_label else None, "label_doubts": 0,
                      "in_queue": False})
    return emit("started", **detail)


def cmd_wait(a, unit, bots):
    st = load(a.task_dir, unit["id"])
    if st is None:
        return emit("error", unit=unit["id"], error="no watch state; run start first")
    every = max(1, a.poll)
    deadline = time.time() + max(1, min(a.ceiling, MAX_CEILING))
    failures, last_error, looked = 0, None, False
    while True:
        now = time.time()
        due = max(st["next_poll"], st["not_before"])
        if due > now:
            if due >= deadline:
                time.sleep(max(0.0, deadline - now))
                break
            time.sleep(due - now)
            continue
        try:
            verdict, detail, r, noise = look(a.task_dir, unit, st, a.idle_limit, bots, min(every, QUEUE_RECHECK))
        except poll.Unreadable as e:
            return emit("error", unit=unit["id"], pr=unit["pr"], error=str(e))
        except (github.GhError, ValueError, KeyError, TypeError, IndexError) as e:
            failures, last_error = failures + 1, f"{type(e).__name__}: {e}"
            st["next_poll"] = time.time() + min(RETRY, every)
            save(a.task_dir, st)
            continue
        looked = True
        st["looks"] += 1
        st["next_poll"] = time.time() + every
        if verdict == "act":
            detail["events_file"] = write_events(a.task_dir, unit["id"],
                                                 [e for e in st["pending"] if e.get("kind") not in LOCAL_KINDS])
        # The act's items are on disk (events file, pending) before the cursor moves past them.
        if verdict in TERMINAL:
            drop(a.task_dir, unit["id"])
        else:
            save(a.task_dir, st)
        if verdict == "closed" or any(e.get("kind") == "proof_hold_over" for e in st["pending"]):
            end_hold(a.task_dir, unit["id"])  # after the save: the item that says it is over is on disk
        poll.commit(r)
        append_noise(a.task_dir, unit["id"], noise)
        if verdict != "waiting":
            return emit(verdict, **detail, acts=st["acts"])
    if failures and not looked:
        return emit("error", unit=unit["id"], pr=unit["pr"], error=last_error, failed_attempts=failures)
    hold = github.read_json(hold_path(a.task_dir, unit["id"]))
    held = {"proof_held_until": hold["until_pr"]} if hold else {}
    return emit("waiting", unit=unit["id"], pr=st["pr"], blockers=st["blockers"], **held, pending=len(st["pending"]),
                labeled=bool(st["labeled"]), in_queue=st["in_queue"],
                next_look_in_s=max(0, int(max(st["next_poll"], st["not_before"]) - time.time())))


def cmd_baseline(a, unit, bots):
    st = load(a.task_dir, unit["id"])
    if st is None:
        return emit("error", unit=unit["id"], error="no watch state; run start first")
    handled = len(st["pending"])
    every = max(1, a.poll)
    st.update(pending=[], act_at=None, ready_looks=0, ready_at=None, next_poll=time.time() + every, not_before=0)
    save(a.task_dir, st)
    return emit("baselined", unit=unit["id"], pr=st["pr"], handled=handled, next_look_in_s=every)


def gh_do(argv, cwd):
    code, out, err = github.gh_run(argv, cwd)
    if code != 0:
        raise github.GhError(f"gh {' '.join(argv[:2])}: exit {code}: {(err or out).strip()[-400:]}")
    return out


def pr_view(unit, repo, number):
    doc = github.gh_json(["pr", "view", str(number), "--repo", repo, "--json", "labels,headRefOid"], cwd_of(unit))
    return {l.get("name") for l in doc.get("labels") or []}, doc.get("headRefOid")


def set_label(unit, remove=False):
    """Add (creating it in the repo if missing) or remove the label; {created_in_repo, present} after a re-read."""
    owner, name, number = github.pr_ref(unit["pr"], cwd_of(unit))
    repo, cwd, created = f"{owner}/{name}", cwd_of(unit), False
    if remove:
        if LABEL in pr_view(unit, repo, number)[0]:
            gh_do(["pr", "edit", str(number), "--repo", repo, "--remove-label", LABEL], cwd)
    else:
        have = {l.get("name") for l in github.gh_json(["label", "list", "--repo", repo, "--limit", "1000", "--json",
                                                      "name"], cwd)}
        if LABEL not in have:
            try:
                gh_do(["label", "create", LABEL, "--repo", repo, "--color", LABEL_COLOR, "--description", LABEL_DESC],
                      cwd)
                created = True
            except github.GhError as e:
                if "already exists" not in str(e):
                    raise
        gh_do(["pr", "edit", str(number), "--repo", repo, "--add-label", LABEL], cwd)
    return {"created_in_repo": created, "present": LABEL in pr_view(unit, repo, number)[0]}


def cmd_label(a, unit, bots):
    detail = {"unit": unit["id"], "pr": unit["pr"], "label": LABEL}
    st = load(a.task_dir, unit["id"])
    if not a.remove:
        if not st or not st.get("ready_at"):
            return emit("error", **detail, error="wait has not reported ready: the label claims a readiness "
                                                 "nothing has checked")
        owner, name, number = github.pr_ref(unit["pr"], cwd_of(unit))
        head = pr_view(unit, f"{owner}/{name}", number)[1]
        if head != st["ready_at"]:
            return emit("error", **detail, error=f"the PR head moved to {str(head)[:12]} since ready at "
                                                 f"{st['ready_at'][:12]}: wait again")
    done = set_label(unit, remove=a.remove)
    detail.update(done)
    if done["present"] == a.remove:
        return emit("error", **detail, error="label did not " + ("come off" if a.remove else "stick"))
    if st:
        st.update(labeled=None if a.remove else st["ready_at"], label_doubts=0, ready_looks=0)
        save(a.task_dir, st)
    return emit("unlabeled" if a.remove else "labeled", **detail)


def cmd_hold(a, unit, bots):
    detail = {"unit": unit["id"], "pr": unit["pr"]}
    if a.clear:
        return emit("released", **detail, was_held=end_hold(a.task_dir, unit["id"]))
    number = github.pr_number(a.until_pr) if a.until_pr else None
    if not number or not (a.reason or "").strip():
        return emit("error", **detail, error="hold needs --until-pr <the PR that merges first> and --reason, or --clear")
    if number == github.pr_ref(unit["pr"], cwd_of(unit))[2]:
        return emit("error", **detail, error="the unit's own PR cannot be what it waits for")
    state = pr_state(unit, number)
    if state != "OPEN":
        return emit("error", **detail, error=f"PR {number} is {state}: there is nothing to wait for, so run the proof")
    os.makedirs(poll.unit_dir(a.task_dir, unit["id"]), exist_ok=True)
    github.write_json(hold_path(a.task_dir, unit["id"]), {"until_pr": number, "reason": a.reason.strip(),
                                                         "at": iso(time.time())})
    return emit("held", **detail, until_pr=number)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0].startswith("--") and argv[0] not in ("-h", "--help"):
        print("watch.py: the poll loop (`watch.py --task-dir D ...`) is replaced by start / wait / baseline / label / hold; "
              "see references/orchestrator.md section 6", file=sys.stderr)
        return EXIT_USAGE
    p = argparse.ArgumentParser(prog="watch.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    parsers = {n: sub.add_parser(n) for n in ("start", "wait", "baseline", "label", "hold")}
    for sp in parsers.values():
        sp.add_argument("--task-dir", required=True)
        sp.add_argument("--unit", required=True)
    parsers["start"].add_argument("--delay", type=int, default=FIRST_LOOK,
                                  help=f"seconds after the PR opened ({FIRST_LOOK})")
    parsers["wait"].add_argument("--ceiling", type=int, default=480, help=f"seconds; at most {MAX_CEILING}")
    parsers["wait"].add_argument("--poll", type=int, default=300, help="seconds between looks (300)")
    parsers["wait"].add_argument("--idle-limit", type=int, default=14400, help="seconds unchanged = stalled")
    parsers["baseline"].add_argument("--poll", type=int, default=300, help="seconds to the next look (300)")
    parsers["label"].add_argument("--remove", action="store_true")
    parsers["hold"].add_argument("--until-pr", help="the PR (number or URL) that must merge first")
    parsers["hold"].add_argument("--reason")
    parsers["hold"].add_argument("--clear", action="store_true")
    a = p.parse_args(argv)
    role = os.environ.get("DELIVERY_ROLE")
    if role:
        print(f"watch.py: the orchestrator's script; a {role} session may not run it", file=sys.stderr)
        return EXIT_USAGE
    try:
        unit = unit_of(a.task_dir, a.unit)
    except Usage as e:
        print(f"watch.py: {e}", file=sys.stderr)
        return EXIT_USAGE
    cmd = {"start": cmd_start, "wait": cmd_wait, "baseline": cmd_baseline, "label": cmd_label,
           "hold": cmd_hold}[a.cmd]
    try:
        return cmd(a, unit, release.bot_authors())
    except (github.GhError, ValueError, KeyError, TypeError) as e:
        return emit("error", unit=a.unit, error=f"{type(e).__name__}: {e}")


if __name__ == "__main__":
    sys.exit(main())
