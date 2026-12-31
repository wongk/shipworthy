#!/usr/bin/env python3
"""The PR shepherd's two checkable acts: the evidence behind a CI verdict, and its output.

Usage:
  shepherd.py evidence --task-dir DIR --unit U --event ID --file F --at head|base [--base-dir D] -- CMD
      Run CMD (a test command naming the failing file F) once, and append what it showed to
      units/<U>/ci-evidence.json: `head` in the unit's worktree at its HEAD; `base` in a checkout of the
      PR's base (--base-dir, default the unit's base checkout from `unit-run.py base`), which must be clean and at
      origin/<base branch> (the default branch, or a stacked unit's parent branch). Exit 0 when it ran
      (whatever the test said), 1 when it could not run where it must.
  shepherd.py check --task-dir DIR --unit U
      Exit 0 when units/<U>/shepherd.json matches its schema and: every event of its events_file is routed;
      a failed PR metadata check (params repo.pr.metadata_checks) is routed `metadata`, to the release
      engineer, and nothing else is; every finding it routes is in pr-threads.json with its thread, comment and the commit it was raised
      at; every CI verdict rests on recorded runs of that file, at the failing commit and on base, that
      agree with it (regression: fails on HEAD, passes on base; flake: passes on rerun; pre-existing: fails
      on base; infra: both runs, and the evidence names the cause); every reply answers its finding's first
      comment (in_reply_to verified from the API's answer) with a disposition triage gave it, citing the
      fix commit or quoting that ruling's reason (the newest ruling when it is a fix not yet answered as one). A reply to a review or PR comment (no thread to answer in) is a
      PR comment: in_reply_to is that review's or comment's id, named in the body, and verified_in_reply_to is
      null, since GitHub records nothing to verify. Every reply has its reply_id (the posted comment's id):
      poll.py and watch.py know the loop's own comments by it, so one without it wakes the watch as someone
      else's (ISS-12 attempt 3). Exit 1 with one line per problem otherwise.
"""
import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import github  # noqa: E402
import release  # noqa: E402
import stacking  # noqa: E402
import unit_records  # noqa: E402
from schemas import validate  # noqa: E402

RUN_TIMEOUT = 1800
SHA = re.compile(r"\b[0-9a-f]{7,40}\b")


def git(cwd, *argv):
    p = subprocess.run(["git", "-C", cwd, *argv], capture_output=True, text=True)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def unit_dir(task_dir, uid):
    return os.path.join(task_dir, "units", uid)


def cmd_evidence(a):
    st, unit = release.context(a.task_dir, a.unit)
    # The command runs through a shell: argv tokens are quoted so each one reaches it as one word.
    command = (a.command[0] if len(a.command) == 1 else shlex.join(a.command)).strip()
    if not command:
        print("no command after --")
        return 1
    if a.file not in command:
        print(f"the command does not name the failing file {a.file}: run that file alone")
        return 1
    if a.at == "head":
        cwd = unit.get("worktree")
        ref = "HEAD"
    else:
        repo = release.load(os.path.join(release.PLUGIN, "config", "params.json"), "params.json")["repo"]
        rec = github.read_json(os.path.join(unit_dir(a.task_dir, a.unit), "base.json"))
        cwd = os.path.expanduser(a.base_dir) if a.base_dir else (rec or {}).get("worktree")
        if not cwd:
            print(f"unit {a.unit} has no base checkout: the orchestrator runs `unit-run.py base --task-dir "
                  f"{a.task_dir} --unit {a.unit}` (escalate if you cannot get it)")
            return 1
        ref = "origin/" + stacking.pr_base(st, unit, repo["default_branch"])
    if not cwd or not os.path.isdir(cwd):
        print(f"no checkout to run in: {cwd}")
        return 1
    code, commit, err = git(cwd, "rev-parse", "HEAD")
    if code != 0:
        print(f"git rev-parse HEAD in {cwd}: {err}")
        return 1
    code, dirty, _ = git(cwd, "status", "--porcelain", "--untracked-files=no")
    if dirty:
        print(f"{cwd} has uncommitted changes: a run there is not evidence about any commit")
        return 1
    if a.at == "base":
        git(cwd, "fetch", "-q", "origin")
        code, tip, err = git(cwd, "rev-parse", ref)
        if code != 0 or tip != commit:
            print(f"{cwd} is at {commit[:12]}, not {ref} ({tip[:12] if code == 0 else err}): the orchestrator moves "
                  f"it with `unit-run.py base --task-dir {a.task_dir} --unit {a.unit}`")
            return 1
    started = time.time()
    try:
        p = subprocess.run(command, shell=True, cwd=cwd, capture_output=True, text=True, timeout=RUN_TIMEOUT)
        rc, out = p.returncode, (p.stdout + p.stderr)
    except subprocess.TimeoutExpired as e:
        rc, out = 124, f"timed out after {RUN_TIMEOUT}s: {e}"
    rec = {"event": a.event, "file": a.file, "command": command, "at": a.at, "ref": ref, "cwd": cwd,
           "commit": commit, "exit": rc, "result": "pass" if rc == 0 else "fail",
           "seconds": round(time.time() - started, 1), "output_tail": out[-2000:],
           "ran_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    path = os.path.join(unit_dir(a.task_dir, a.unit), "ci-evidence.json")
    runs = github.read_json(path) or []
    runs.append(rec)
    github.write_json(path, runs)
    print(f"{a.at} run of {a.file} at {commit[:12]}: {rec['result']} (exit {rc}); recorded in units/{a.unit}/ci-evidence.json")
    return 0


def read_events(task_dir, rel):
    path = rel if os.path.isabs(rel) else os.path.join(task_dir, rel)
    with open(path) as fh:
        return [json.loads(line) for line in fh if line.strip()]


def ci_problems(entry, runs, wt):
    """Why a CI verdict does not stand on its recorded runs."""
    mine = [r for r in runs if r.get("event") == entry["event"] and r.get("file") == entry["file"]]
    head = [r for r in mine if r["at"] == "head" and r["commit"] == entry["head"]]
    base = [r for r in mine if r["at"] == "base"]
    name = f"CI {entry['event']} ({entry['check']}) called {entry['verdict']}"
    out = []
    if not head:
        out.append(f"{name}: no recorded rerun of {entry['file']} alone at the failing commit {entry['head'][:12]} "
                   "(shepherd.py evidence --at head)")
    if not base:
        out.append(f"{name}: no recorded run of {entry['file']} on base (shepherd.py evidence --at base)")
    if out:
        return out
    h, b = head[-1]["result"], base[-1]["result"]
    if wt and git(wt, "merge-base", "--is-ancestor", entry["head"], base[-1]["commit"])[0] == 0:
        out.append(f"{name}: the base run's commit {base[-1]['commit'][:12]} contains the failing commit: not base")
    v = entry["verdict"]
    if v == "regression" and not (h == "fail" and b == "pass"):
        out.append(f"{name}: a regression fails on HEAD and passes on base; the runs show HEAD {h}, base {b}")
    if v == "flake" and h != "pass":
        out.append(f"{name}: a flake passes when rerun; the rerun at HEAD {h}ed")
    if v == "pre_existing" and b != "fail":
        out.append(f"{name}: pre-existing means it fails on base; the base run {b}ed")
    if v == "infra" and not entry["evidence"].strip():
        out.append(f"{name}: infra needs the cause in `evidence` (the log line, the runner error)")
    if v == "regression" and not entry.get("finding"):
        out.append(f"{name}: a regression is a finding for triage; name it in `finding`")
    return out


def cmd_check(a):
    d = unit_dir(a.task_dir, a.unit)
    problems = []
    doc = github.read_json(os.path.join(d, "shepherd.json"))
    if doc is None:
        print(f"no units/{a.unit}/shepherd.json")
        return 1
    errors, drift = validate("shepherd", doc)
    problems += errors + [f"{x}: not in the shepherd schema" for x in drift]
    threads = github.read_json(os.path.join(d, "pr-threads.json"))
    if threads is None:
        problems.append(f"no units/{a.unit}/pr-threads.json: the findings have nowhere to live")
        threads = {"findings": [], "threads": []}
    else:
        t_err, t_drift = validate("pr_threads", threads)
        problems += t_err + [f"{x}: not in the pr_threads schema" for x in t_drift]
    if errors:
        return report(problems)
    findings = {f["id"]: f for f in threads.get("findings") or [] if isinstance(f, dict) and "id" in f}
    thread_ids = {t.get("id"): t for t in threads.get("threads") or []}

    routed = {(e["kind"], e["id"]): e for e in doc["events"]}
    given = {}
    if doc["events_file"]:
        try:
            for e in read_events(a.task_dir, doc["events_file"]):
                given[(e.get("kind"), e.get("id"))] = e
                if (e.get("kind"), e.get("id")) not in routed:
                    problems.append(f"event {e.get('kind')} {e.get('id')} is not routed")
        except (OSError, ValueError) as e:
            problems.append(f"events_file {doc['events_file']}: {e}")
    escalated = {x["event"] for x in doc["escalations"]}
    classified = {x["event"] for x in doc["ci"]}
    for e in doc["events"]:
        where = f"event {e['kind']} {e['id']}"
        if e["route"] == "finding" and e["ref"] not in findings:
            problems.append(f"{where} is routed to finding {e['ref']}, which pr-threads.json does not hold")
        if e["route"] == "ci" and e["id"] not in classified:
            problems.append(f"{where} is routed to CI, with no classification in `ci`")
        if e["route"] == "orchestrator" and e["id"] not in escalated:
            problems.append(f"{where} is routed to the orchestrator, with no escalation")
        if e["route"] == "noise" and not e["note"].strip():
            problems.append(f"{where} is called noise without saying why")
        if e["kind"] in ("conflict", "queue_ejected", "merged") and e["route"] != "orchestrator":
            problems.append(f"{where}: conflicts, queue ejections and merges go to the orchestrator")
        if e["kind"] == "ci_failure" and e["route"] not in ("ci", "finding", "metadata"):
            problems.append(f"{where}: a CI failure is classified, never dropped")
        if e["kind"] == "ci_failure" and (e["kind"], e["id"]) in given:
            src = given[(e["kind"], e["id"])]
            metadata = bool(src.get("metadata")) or release.is_metadata_check(src.get("name"))
            if metadata and e["route"] != "metadata":
                problems.append(f"{where}: {src.get('name')} is a PR metadata check (params repo.pr.metadata_checks): "
                                "route it to the release engineer (route: metadata), not to CI or triage")
            elif e["route"] == "metadata" and not metadata:
                problems.append(f"{where}: {src.get('name')} is not a PR metadata check: classify it (route: ci)")
        elif e["route"] == "metadata":
            problems.append(f"{where}: only a failed PR metadata check (a ci_failure of this run's events) is routed "
                            "to the release engineer")

    for fid, f in findings.items():
        if f.get("kind") in ("thread", "review", "comment") and f.get("source") != "pr":
            problems.append(f"finding {fid}: PR feedback has source pr")
        if f.get("kind") == "thread":
            if f.get("thread") not in thread_ids:
                problems.append(f"finding {fid}: thread {f.get('thread')} is not a thread of the PR")
            elif f.get("comment") != (thread_ids[f["thread"]].get("comments") or [{}])[0].get("databaseId"):
                problems.append(f"finding {fid}: `comment` must be the thread's first comment (the reply target)")
            if not f.get("file"):
                problems.append(f"finding {fid}: a thread finding names its path")

    runs = github.read_json(os.path.join(d, "ci-evidence.json")) or []
    _, unit = release.context(a.task_dir, a.unit)
    for entry in doc["ci"]:
        problems += ci_problems(entry, runs, unit.get("worktree"))

    rulings_of = unit_records.triage_rulings(d)
    for r in doc["replies"]:
        where = f"reply on {r['finding']}"
        f = findings.get(r["finding"])
        if f is None:
            problems.append(f"{where}: no such finding in pr-threads.json")
            continue
        if r["reply_id"] is None:
            problems.append(f"{where}: no reply_id: record the posted comment's id from GitHub's answer, or the "
                            "watch reads your own reply as a new comment to act on")
        if f.get("kind") in ("review", "comment"):
            problems += pr_level_reply_problems(where, f, r)
        else:
            if f.get("comment") is not None and r["in_reply_to"] != f["comment"]:
                problems.append(f"{where}: in_reply_to {r['in_reply_to']} is not the thread's first comment "
                                f"{f['comment']}")
            if r["reply_id"] is not None and r["verified_in_reply_to"] != r["in_reply_to"]:
                problems.append(f"{where}: GitHub's answer has in_reply_to_id {r['verified_in_reply_to']}, "
                                f"not {r['in_reply_to']}: the reply is not on the thread")
        rulings = rulings_of.get(r["finding"])
        if not rulings:
            problems.append(f"{where}: triage has no disposition for it; nothing is answered before triage")
            continue
        # A posted reply stands on the ruling it was written from, which a later triage may word anew or call already
        # fixed (ISS-17 U2). A finding now ruled fix still needs a reply that says so.
        fixed = any(x["finding"] == r["finding"] and x["disposition"] == "fix" for x in doc["replies"])
        fit = rulings[:1] if rulings[0]["disposition"] == "fix" and not fixed else rulings
        wrong = [ruling_problem(it, r) for it in fit]
        if all(wrong):
            problems.append(f"{where}: {wrong[0]}")
    return report(problems, f"shepherd.json: {len(doc['events'])} event(s) routed, {len(doc['ci'])} CI verdict(s), "
                            f"{len(doc['replies'])} reply(ies)")


def ruling_problem(it, r):
    """Why reply `r` does not carry out triage item `it`, or None."""
    if it["disposition"] != r["disposition"]:
        return f"says {r['disposition']}, triage said {it['disposition']}"
    if r["disposition"] != "fix":
        return None if it["reason"].strip() in r["body"] else f"a {r['disposition']} reply quotes triage's reason"
    field = release.description_field(it)
    if field and r["cites"] == f"pr_summary.{field}":
        return None  # the pr guard held the reply to the live description when it was posted
    if not SHA.fullmatch(r["cites"] or "") or r["cites"] not in r["body"]:
        return ("a fixed thread's reply cites the fix commit's SHA (in `cites` and the body)"
                + (f", or, for this description fix, `cites` is pr_summary.{field}" if field else ""))
    return None


def pr_level_reply_problems(where, f, r):
    """Why a reply to a review or PR comment finding is not recorded as one: a PR comment naming what it answers."""
    source = str(f.get("event") or "")
    out = []
    if not source.isdigit() or r["in_reply_to"] != int(source):
        out.append(f"{where}: in_reply_to {r['in_reply_to']} is not the {f['kind']} it answers ({source or '?'})")
    if r["thread"] is not None:
        out.append(f"{where}: a {f['kind']} has no thread; its reply is a PR comment (thread null)")
    if r["verified_in_reply_to"] is not None:
        out.append(f"{where}: a PR comment carries no in_reply_to_id, so verified_in_reply_to is null")
    if str(r["in_reply_to"]) not in r["body"]:
        out.append(f"{where}: a reply to a {f['kind']} names it in the body ({r['in_reply_to']}): GitHub records "
                   "no link from a PR comment to what it answers")
    return out


def report(problems, ok=""):
    for p in problems:
        print(p)
    if problems:
        print(f"{len(problems)} problem(s)")
        return 1
    print(ok)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("evidence", "check"))
    ap.add_argument("--task-dir", required=True)
    ap.add_argument("--unit", required=True)
    ap.add_argument("--event")
    ap.add_argument("--file")
    ap.add_argument("--at", choices=("head", "base"))
    ap.add_argument("--base-dir")
    argv = list(sys.argv[1:] if argv is None else argv)
    command = []
    if "--" in argv:
        i = argv.index("--")
        argv, command = argv[:i], argv[i + 1:]
    a = ap.parse_args(argv)
    a.command = command
    try:
        if a.cmd == "evidence":
            if not (a.event and a.file and a.at):
                ap.error("evidence needs --event, --file and --at")
            return cmd_evidence(a)
        return cmd_check(a)
    except release.Refused as e:
        print(f"REFUSED {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
