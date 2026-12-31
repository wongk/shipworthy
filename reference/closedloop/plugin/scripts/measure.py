#!/usr/bin/env python3
"""What each merged unit took and what its reviews and PR caught, kept so that a change to this plugin can be judged.

Usage:
  measure.py collect [--root DIR] [--refresh]    measure every merged unit not yet in the ledger
  measure.py killed  [--root DIR] [--apply]      runs killed at their time limit before kills were recorded: what each used,
                                                 by its transcript; --apply keeps it in the ledger and corrects its costs
  measure.py status  [--root DIR] [--json]       each trial in config/trials.json: its sample so far, and whether to judge it
  measure.py compare TRIAL [--root DIR] [--json] the trial's metrics before and after; --early to see them before the sample is full

--root is the delivery root (default: the bound repo's). The ledger is <root>/measurements.json, one row per merged unit.
transition.py runs `collect` when a unit is reconciled, so a row is taken while the worktree's commits and the run records
still exist, and is not recomputed afterwards (--refresh does that, keeping the old row of a unit it can no longer
read). A unit whose PR GitHub cannot give is left out and tried again at the next collect.

A trial's sample counts units by the time and the model of the runs that made them, so a unit a change caught halfway is
not counted as made under it. `before` is every unit whose run came before the change.

Per row: hours and lines from git, GitHub and the record's history; costs from the run results. `acted` counts findings of
medium or higher from reviews after the first that were accepted or ruled fix, and `unruled` such findings with no outcome
on record. `pr_fixes` counts PR threads triage ruled fix: what every review missed. `fleet_findings` leaves out findings
the reviewer added itself or from the acceptance criteria, which gen-1's reviews did not have. `gate_test_minutes`
is what the quality gate's test runs took, `gate_test_failures` the runs with a failing test; `pr_proof_failures` counts
proof runs on the open PR with one: what the gate missed.
"""
import argparse
import datetime
import glob
import json
import os
import random
import re
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import github  # noqa: E402
import runlog  # noqa: E402
import sessions  # noqa: E402
import support  # noqa: E402
import unit_records  # noqa: E402
from branch_facts import git  # noqa: E402
from support import read_json_or_none as read_json, same_sha, write_json  # noqa: E402

LEDGER = "measurements.json"
TRIALS = os.path.join(support.PLUGIN, "config", "trials.json")
MERGED = ("merged", "reconciled")
WORTH = ("blocking", "high", "medium")


def reviewer_runs(unit_dir):
    """The unit's finished review sessions, oldest first: (record, result)."""
    out = []
    for path in glob.glob(os.path.join(unit_dir, "runs", "*.meta.json")):
        meta, result = read_json(path), read_json(path[:-len(".meta.json")] + ".json")
        if isinstance(meta, dict) and isinstance(result, dict) and meta.get("role") == "reviewer" \
                and meta.get("mode") != "rebuttal":
            out.append((meta, result))
    return sorted(out, key=lambda r: r[0].get("started_at") or "")


def review_row(unit_dir):
    """What the unit's reviews cost and led to; None when no review of it ran."""
    runs = reviewer_runs(unit_dir)
    if not runs:
        return None
    row = {"started": runs[0][0].get("started_at") or "", "first_cost": runs[0][1].get("total_cost_usd") or 0,
           "full": [0, 0.0, 0.0], "delta": [0, 0.0, 0.0],
           "acted": {"full": 0, "delta": 0}, "unruled": 0, "decisions": []}
    for meta, result in runs[1:]:
        kind = "full" if (meta.get("mode") or "full") == "full" else "delta"  # acceptance re-checks count as delta
        cell = row[kind]
        cell[0] += 1
        cell[1] += result.get("total_cost_usd") or 0
        cell[2] += (result.get("duration_ms") or 0) / 60000
    row["decisions"] = [m["rereview"] for m, _ in runs if m.get("rereview")]
    triage, accepted = unit_records.triage_by_review(unit_dir), unit_records.accepted_by_review(unit_dir)
    reviews = {}
    for doc in unit_records.distinct_rounds(unit_dir, "review"):
        if isinstance(doc, dict) and doc.get("commit") and not doc.get("carried_from"):
            reviews.setdefault((doc.get("round") or 0, doc["commit"], doc.get("mode") or "full"), doc)
    order = sorted(reviews, key=lambda k: k[0])
    row["first_findings"] = len(reviews[order[0]].get("findings") or []) if order else 0
    for key in order[1:]:
        for f in reviews[key].get("findings") or []:
            if f["severity"] not in WORTH:
                continue
            item = triage.get((key[1], f["id"]))
            if (key[1], f["id"]) in accepted or (item or {}).get("disposition") == "fix":
                row["acted"]["full" if key[2] == "full" else "delta"] += 1
            elif not item:
                row["unruled"] += 1
    ours = {(c, f["id"]) for (_, c, _), doc in reviews.items() for f in doc.get("findings") or []}
    row["pr_fixes"] = len({fid for (commit, fid), it in triage.items() if it.get("disposition") == "fix"
                           and not any(fid == i and same_sha(c, commit or "-") for c, i in ours)})
    return row



def review_scope(unit_dir, wt):
    """(lines the first review read, its findings the code-review fleet made); None for what cannot be read."""
    docs = [d for d in unit_records.distinct_rounds(unit_dir, "review")
            if isinstance(d, dict) and d.get("commit") and not d.get("carried_from")
            and (d.get("mode") or "full") == "full"]
    if not docs:
        return None, None
    first = min(docs, key=lambda d: d.get("round") or 0)
    fleet = sum(f.get("source") not in ("acceptance", "reviewer") for f in first.get("findings") or [])
    code, out = git(wt, "diff", "--numstat", f"{first.get('base')}...{first['commit']}")
    if code:
        return None, fleet
    return sum(int(n) for line in out.splitlines() for n in line.split("\t")[:2] if n.isdigit()), fleet


PR_QUERY = """query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) { pullRequest(number: $number) {
    state createdAt mergedAt additions deletions
    reviewThreads { totalCount }
    commits(last: 100) { nodes { commit { committedDate } } } } } }"""


def pr_facts(pr, cwd):
    """The merged PR's times, size and thread count; GhError when GitHub cannot give them, None when unmerged."""
    owner, repo, number = github.pr_ref(pr, cwd)
    p = github.graphql(PR_QUERY, cwd, owner=owner, repo=repo, number=number)["repository"]["pullRequest"]
    if not p or p["state"] != "MERGED":
        return None
    return {"opened": p["createdAt"], "merged": p["mergedAt"], "pr_lines": p["additions"] + p["deletions"],
            "pr_threads": p["reviewThreads"]["totalCount"],
            "last_commit": max(n["commit"]["committedDate"] for n in p["commits"]["nodes"])}


def hours(a, b):
    """Hours from a to b, both UTC as the records and GitHub write them; None when either is missing."""
    if not a or not b:
        return None
    t = [datetime.datetime.fromisoformat(s.replace("Z", "+00:00")) for s in (a, b)]
    return round((t[1] - t[0]).total_seconds() / 3600, 2)


def role_runs(unit_dir):
    """The unit's role sessions, oldest first: (record, result or {})."""
    out, task_dir = [], os.path.dirname(os.path.dirname(unit_dir))
    past = runlog.past_kills(task_dir)
    for path in glob.glob(os.path.join(unit_dir, "runs", "*.meta.json")):
        meta = read_json(path)
        if isinstance(meta, dict) and meta.get("role"):
            if past and "killed" not in meta:
                meta["killed"] = past.get(runlog.run_name(task_dir, path))
            result = read_json(path[:-len(".meta.json")] + ".json")
            out.append((meta, result if isinstance(result, dict) else {}))
    return sorted(out, key=lambda r: r[0].get("started_at") or "")


def costs(runs):
    """{role: dollars} of a unit's runs, the killed ones included."""
    out = {}
    for meta, result in runs:
        out[meta["role"]] = round(out.get(meta["role"], 0) + runlog.spent(meta, result)["cost"], 2)
    return out


def killed_runs(root):
    """{run: its `killed` record} of the unit runs killed at their time limit before kills were recorded: no result, and
    a stderr file written as the limit passed."""
    out = {}
    for task_dir, state in states(root).items():
        trees = {u["id"]: u.get("worktree") for u in state["units"]}
        for path in glob.glob(os.path.join(task_dir, "units", "*", "runs", "*.meta.json")):
            stem, meta = path[:-len(".meta.json")], read_json(path) or {}
            start, wt = runlog.parse_time(meta.get("started_at")), trees.get(path.split(os.sep)[-3])
            if meta.get("killed") or os.path.exists(stem + ".json") or not (start and wt and os.path.exists(stem + ".err")):
                continue
            begun, end = start.timestamp(), os.path.getmtime(stem + ".err")
            if end - begun >= sessions.ROLE_TIMEOUT - 5:
                out[runlog.run_name(task_dir, path)] = runlog.killed_record(sessions.TRANSCRIPTS, wt, meta.get("role"), begun, end)
    return dict(sorted(out.items()))


def record_kills(root, apply):
    """Print what each past killed run used; with `apply`, keep it in the ledger and correct the costs of their units.
    The runs' own records belong to their tasks and are not touched."""
    found = killed_runs(root)
    for name, used in found.items():
        print(f"{name}: " + (f"${used['cost']:.2f}, {used['turns']} turns" if used["turns"] else "no transcript"))
    if not (apply and found):
        return
    path = os.path.join(root, LEDGER)
    with support.FileLock(path + ".lock"):
        doc = support.read_json(path) or {}
        # A transcript is deleted in time: a run it no longer covers keeps what was read before.
        kept = {k: v for k, v in (doc.get("killed") or {}).items() if v["turns"]}
        write_json(path, dict(doc, killed={**found, **kept}))
        rows = ledger(root)
        for row in rows.values():
            task, unit = row["unit"].split("/")
            runs = role_runs(os.path.join(root, task, "units", unit))
            if any(m.get("killed") for m, _ in runs):
                row["cost"] = costs(runs)
        write_ledger(root, rows)


def write_ledger(root, rows):
    """Replace the ledger's rows, keeping what else it holds. The caller has its lock."""
    path = os.path.join(root, LEDGER)
    write_json(path, dict(support.read_json(path) or {}, units=[rows[k] for k in sorted(rows)]))


def test_runs(unit_dir, kind):
    """(runs that reported, their minutes, those with a failing test) of the unit's `<kind>-<ts>.log` test runs."""
    minutes, failed, n = 0, 0, 0
    for path in glob.glob(os.path.join(unit_dir, "runs", f"{kind}-*.log")):
        with open(path, errors="replace") as fh:
            text = fh.read()
        result = re.search(r"^(?:\*\*Targeted test proof\*\*|Tests since) .* (\d+) failed,", text, re.M)
        if result:
            took = re.search(r"^Total test proof time: (\d+)s", text, re.M)
            n, minutes, failed = n + 1, minutes + (int(took.group(1)) / 60 if took else 0), failed + (result.group(1) != "0")
    return n, round(minutes, 1), failed


def measure(task_dir, state, unit):
    """The ledger row of a merged unit; None when its PR is not merged. GhError when GitHub cannot be read."""
    unit_dir = os.path.join(task_dir, "units", unit["id"])
    repo = state["repo_root"]
    pr = pr_facts(unit["pr"], repo)
    if not pr:
        return None
    runs = role_runs(unit_dir)
    builds = [m for m, _ in runs if m["role"] == "implementer" and m.get("mode") in (None, "build")]
    started = next((h["at"] for h in state.get("history") or []
                    if h.get("unit") == unit["id"] and h.get("to") == "build"), None)
    lines, fleet = review_scope(unit_dir, repo)
    built = builds[0] if builds else {}
    row = {"unit": f"{os.path.basename(task_dir)}/{unit['id']}", "track": state.get("track"), "pr": unit["pr"],
           "built": built.get("started_at") or started, "build_model": built.get("model"),
           "build_effort": built.get("effort"), "plugin": built.get("plugin"),
           "review_lines": lines, "fleet_findings": fleet, "cost": costs(runs),
           "rework_rounds": unit.get("rework_rounds") or 0,
           "first_pass_merged": not any(m["role"] == "implementer" and m.get("mode") in ("rework", "polish")
                                        for m, _ in runs),
           "build_to_pr_hours": hours(started, pr["opened"]), "pr_to_merge_hours": hours(pr["opened"], pr["merged"]),
           "last_commit_to_merge_hours": hours(pr["last_commit"], pr["merged"]),
           "proof_runs": len(glob.glob(os.path.join(unit_dir, "runs", "test-proof-*.log"))),
           "merged": pr["merged"], "pr_lines": pr["pr_lines"], "pr_threads": pr["pr_threads"]}
    gate, proofs = test_runs(unit_dir, "gate-tests"), test_runs(unit_dir, "test-proof")
    if gate[0]:
        row.update(gate_test_minutes=gate[1], gate_test_failures=gate[2])
    if gate[0] or proofs[0]:
        row["pr_proof_failures"] = proofs[2]
    review = review_row(unit_dir)
    if review:
        row.update(reviewed=review["started"], first_findings=review["first_findings"], pr_fixes=review["pr_fixes"],
                   first_review_cost=round(review["first_cost"], 2), unruled=review["unruled"],
                   decisions=review["decisions"])
        for kind in ("full", "delta"):
            n, usd, minutes = review[kind]
            row.update({f"repeat_{kind}_runs": n, f"repeat_{kind}_cost": round(usd, 2),
                        f"repeat_{kind}_minutes": round(minutes, 1), f"repeat_{kind}_acted": review["acted"][kind]})
    return row


def states(root):
    """{task dir: its record} for every task in the delivery root."""
    out = {}
    for path in sorted(glob.glob(os.path.join(root, "*", "state.json"))):
        doc = read_json(path)
        if isinstance(doc, dict) and doc.get("units") is not None:
            out[os.path.dirname(path)] = doc
    return out


def ledger(root):
    """{unit: row}. A ledger that is not JSON raises: overwriting it would lose rows that cannot be taken again."""
    return {r["unit"]: r for r in (support.read_json(os.path.join(root, LEDGER)) or {}).get("units") or []}


def collect(root, refresh=False):
    """Add the merged units the ledger lacks. Returns (rows by unit, units added, [unit: why it was left out])."""
    have, new, left = ledger(root), {}, []
    for task_dir, state in states(root).items():
        for unit in state["units"]:
            name = f"{os.path.basename(task_dir)}/{unit['id']}"
            if unit.get("status") not in MERGED or not unit.get("pr") or (name in have and not refresh):
                continue
            try:
                row = measure(task_dir, state, unit)
            except (github.GhError, unit_records.Refused, SystemExit, OSError, KeyError, TypeError, ValueError) as e:
                left.append(f"{name}: {type(e).__name__} {e}")
                continue
            if row:
                new[name] = row
    if new:
        path = os.path.join(root, LEDGER)
        with support.FileLock(path + ".lock"):  # another session may have added its own unit meanwhile
            have = {**ledger(root), **new}
            write_ledger(root, have)
    return have, sorted(new), left


# Trials

def of_model(row, trial):
    want, effort = trial["sample"].get("build_model"), trial["sample"].get("build_effort")
    return (not want or str(row.get("build_model") or "").startswith(want)) \
        and (not effort or row.get("build_effort") == effort)


def waited_on_day_off(row, waited):
    """Whether any of the `waited` hours before the row's merge fell on a day the operator did not work (trials.json
    `days_off`, local dates): the operator merges, so such a wait says nothing about the plugin."""
    merged = datetime.datetime.fromisoformat(row["merged"].replace("Z", "+00:00")).astimezone()
    day, last = (merged - datetime.timedelta(hours=waited)).date(), merged.date()
    off = set(support.load(TRIALS).get("days_off") or [])
    return any((day + datetime.timedelta(days=n)).isoformat() in off for n in range((last - day).days + 1))


def groups(rows, trial):
    """(before, after) rows of a merged_units or tasks trial. A unit made after the change on another model or effort
    than the trial's is in neither, nor is one older than `before_since`."""
    key = "reviewed" if trial["sample"].get("by") == "reviewed" else "built"
    before = [r for r in rows if r.get(key) and trial["sample"].get("before_since", "") <= r[key] < trial["since"]]
    after = [r for r in rows if r.get(key) and r[key] >= trial["since"] and of_model(r, trial)]
    return before, after


def shadow_sample(root, trial, task_states):
    """(distinct tasks or units the gate checked since the change, how many of them it refused)."""
    s, seen, refused = trial["sample"], set(), set()
    for task_dir, state in task_states.items():
        if s.get("track") and state.get("track") != s["track"]:
            continue
        try:
            with open(os.path.join(task_dir, "shadow-gates.jsonl")) as fh:
                lines = fh.read().splitlines()
        except FileNotFoundError:
            continue
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("gate") != s["gate"] or e.get("at", "") < trial["since"]:
                continue
            key = (task_dir, e.get("unit") if s["per"] == "unit" else None)
            seen.add(key)
            if e.get("result") == "fail":
                refused.add(key)
    return len(seen), len(refused)


def tasks_sample(rows, trial, task_states):
    """Closed tasks started since the change with enough merged units."""
    s, out = trial["sample"], []
    for task_dir, state in task_states.items():
        history = state.get("history") or []
        if state.get("stage") != "closed" or not history or history[0]["at"] < trial["since"] \
                or (s.get("tracks") and state.get("track") not in s["tracks"]):
            continue
        name = os.path.basename(task_dir)
        if sum(r["unit"].startswith(name + "/") for r in rows) >= s["min_units"]:
            out.append(name)
    return out


def sample(root, trial, rows, task_states):
    """{have, need, ready, note} of a trial."""
    s = trial["sample"]
    if s["kind"] == "manual":
        return {"have": None, "need": None, "ready": False, "note": "waits until " + s["when"]}
    note = ""
    if s["kind"] == "merged_units":
        have = len(groups(rows, trial)[1])
    elif s["kind"] == "shadow":
        have, refused = shadow_sample(root, trial, task_states)
        note = f"{refused} refused"
    else:
        have = len(tasks_sample(rows, trial, task_states))
    return {"have": have, "need": s["need"], "ready": trial["status"] == "running" and have >= s["need"], "note": note}


def samples(root, rows):
    task_states = states(root)
    return {t["id"]: sample(root, t, rows, task_states) for t in support.load(TRIALS)["trials"]}


# Metrics: a ratio is pooled over the group (sum over sum), hours are medians, everything else is a mean per unit.
RATIOS = {"fleet_findings_per_kloc": ("fleet_findings", "review_lines", 1000),
          "pr_threads_per_kloc": ("pr_threads", "pr_lines", 1000),
          "pr_fixes_per_kloc": ("pr_fixes", "pr_lines", 1000),
          "reviewer_share": ("reviewer_cost", "unit_cost", 1)}


def value(row, name):
    if name == "unit_cost":
        return sum(row["cost"].values())
    if name.endswith("_cost") and name[:-5] in ("implementer", "reviewer"):
        return row["cost"].get(name[:-5], 0)
    if name.endswith("_to_merge_hours") and row.get(name) is not None and row.get("merged") \
            and waited_on_day_off(row, row[name]):
        return None
    return row.get(name)


def metric(rows, name):
    """The metric over the rows that have what it needs; None when none does."""
    if name in RATIOS:
        top, bottom, scale = RATIOS[name]
        pairs = [(value(r, top), value(r, bottom)) for r in rows]
        pairs = [p for p in pairs if None not in p]
        total = sum(b for _, b in pairs)
        return scale * sum(a for a, _ in pairs) / total if total else None
    values = [v for v in (value(r, name) for r in rows) if v is not None]
    if not values:
        return None
    return statistics.median(values) if name.endswith("_hours") else statistics.fmean(values)


FEWEST = 5  # units a side; redrawing fewer gives a range far narrower than the truth


def change_range(before, after, name, draws=2000):
    """The middle 90% of after minus before over units redrawn at random (fixed seed): a range that spans zero means
    these units cannot tell the change from chance. None when either side has fewer than FEWEST units."""
    if min(len(before), len(after)) < FEWEST:
        return None
    rng, diffs = random.Random(0), []
    for _ in range(draws):
        a, b = (metric(rng.choices(g, k=len(g)), name) for g in (after, before))
        if a is not None and b is not None:
            diffs.append(a - b)
    if not diffs:
        return None
    diffs.sort()
    return diffs[int(0.05 * len(diffs))], diffs[int(0.95 * (len(diffs) - 1))]


def compare(rows, trial, task_states):
    if trial["sample"]["kind"] == "tasks":
        names = tuple(n + "/" for n in tasks_sample(rows, trial, task_states))
        before = groups(rows, trial)[0]
        after = [r for r in rows if r["unit"].startswith(names)] if names else []
    else:
        before, after = groups(rows, trial)
    out = {"before_units": len(before), "after_units": len(after), "metrics": {}}
    for name in trial["metrics"]:
        span = change_range(before, after, name)
        out["metrics"][name] = {"before": metric(before, name), "after": metric(after, name), "range": span,
                                "clear": bool(span) and (span[0] > 0 or span[1] < 0)}
    return out


def newly_ready(before, after):
    """Trials whose sample filled up between two samples() readings, one line each."""
    return [f"TRIAL READY {t}: {s['have']} of {s['need']}; judge it with measure.py compare {t}"
            for t, s in after.items() if s["ready"] and not before[t]["ready"]]


def collect_reporting(root, refresh=False):
    """collect, and print what it added, what it left out and which trials that filled."""
    before = samples(root, list(ledger(root).values()))
    rows, added, left = collect(root, refresh)
    print(f"MEASURED {len(added)} unit(s)" + (f": {', '.join(added)}" if added else ""))
    for why in left:
        print(f"NOT MEASURED {why}")
    for line in newly_ready(before, samples(root, list(rows.values()))):
        print(line)


def show_status(root, rows, as_json):
    found = samples(root, rows)
    if as_json:
        print(json.dumps(found, indent=2))
        return
    print(f"{len(rows)} merged unit(s) measured")
    for t in support.load(TRIALS)["trials"]:
        s = found[t["id"]]
        count = f"{s['have']}/{s['need']}" if s["need"] else "-"
        state = "READY" if s["ready"] else t["status"]
        print(f"{t['id']:<24}{state:<10}{count:>6}  {t.get('result') or s['note']}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("collect", "killed", "status", "compare"):
        s = sub.add_parser(name)
        s.add_argument("--root", default=support.tasks_root())
        if name == "collect":
            s.add_argument("--refresh", action="store_true")
        elif name == "killed":
            s.add_argument("--apply", action="store_true")
        else:
            s.add_argument("--json", action="store_true")
        if name == "compare":
            s.add_argument("trial")
            s.add_argument("--early", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "collect":
        collect_reporting(a.root, a.refresh)
        return 0
    if a.cmd == "killed":
        record_kills(a.root, a.apply)
        return 0
    rows = list(ledger(a.root).values())
    if a.cmd == "status":
        show_status(a.root, rows, a.json)
        return 0
    trial = next((t for t in support.load(TRIALS)["trials"] if t["id"] == a.trial), None)
    if not trial or not trial.get("metrics"):
        print(f"REFUSED no trial {a.trial} with metrics in config/trials.json")
        return 1
    task_states = states(a.root)
    s = sample(a.root, trial, rows, task_states)
    if not s["ready"] and trial["status"] != "judged" and not a.early:
        print(f"REFUSED {a.trial} has {s['have']} of {s['need']}: too few to judge (--early shows them anyway)")
        return 1
    result = compare(rows, trial, task_states)
    if a.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"{trial['question']}\nbefore: {result['before_units']} unit(s); after: {result['after_units']}")
    fmt = lambda v: "-" if v is None else f"{v:.2f}"
    for name, m in result["metrics"].items():
        span = f"change {m['range'][0]:+.2f} to {m['range'][1]:+.2f}, " if m["range"] else ""
        print(f"  {name:<28}{fmt(m['before']):>8} -> {fmt(m['after']):>8}  {span}"
              f"{'clear' if m['clear'] else 'could be chance' if m['range'] else 'too few units to tell'}")
    print(trial["decide"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
