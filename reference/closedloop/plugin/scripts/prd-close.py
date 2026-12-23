#!/usr/bin/env python3
"""Close a PRD: every issue finished, and every numbered requirement met by merged work or dropped by the operator.

Usage (DIR is the PRD's workstream dir, <root>/prd-n):
  prd-close.py status    --dir DIR   what stands between the PRD and its close, and the next command
  prd-close.py derive    --dir DIR [--model M]
      Only for a PRD split before the requirements critic existed: the critic numbers its requirements now, from the
      sources alone. The issues and every delivery record are denied to it, and a run that touched them is invalid.
  prd-close.py reconcile --dir DIR [--model M]
      Once every issue is finished: the critic, at current origin/<default>, writes close/reconcile.json, one row per
      requirement: met (issue, unit, criterion, proof), out of scope as the scope screen said, or dropped. It reads
      close/evidence/<ISS-n>.json, which this command writes from the issues' records.
  prd-close.py drop      --dir DIR (--requirement R-n ... | --issue ISS-n) --by WHO --reason R
      The operator's yes to closing without it, recorded by the orchestrator. Never a role's.
  prd-close.py add-issue --dir DIR --issue ISS-n --requirement R-n ...
      The issue the operator chose to have built for undelivered requirements: the PRD now waits for it.
  prd-close.py delivered --dir DIR --issue ISS-n --pr PR
      An issue delivered outside the delivery system: GitHub must say the PR merged into the default branch.
  prd-close.py close     --dir DIR
  prd-close.py close     --dir DIR --abandon --by WHO --reason R   (the operator's decision to stop the PRD)

The undelivered requirements reach the operator as one item of the question digest (question-digest.py --task-dir DIR).
Every write goes to workstream.json `close` under its lock and lease rules (records.py).
"""
import argparse
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import github  # noqa: E402
import reconcile as rec_  # noqa: E402
import records as rc  # noqa: E402
import sessions  # noqa: E402
from sessions import need, now, outputs  # noqa: E402
from support import plugin_params as params, read_json_or_none as read_json, write_json  # noqa: E402

ROLES = sessions.Roles({"requirements-critic": "opus"})
# What the spec's close also asks and the plugin does not do yet: said at every close, never passed over.
NOT_CHECKED = ("the acceptance scenarios on the assembled product (system verification)",
               "that the release is live and healthy in production", "production defects traced back to this PRD")


def planning():
    return sessions.Planning(ROLES, params=params)


def load(d):
    need(os.path.exists(rc.ws_path(d)), f"{d} has no workstream.json")
    return rec_.Prd(d, rc.ws_load(d))


def update(a, event, change, **detail):
    """Apply change(close record) to workstream.json under its lock; the PRD as it then stands."""
    d = os.path.abspath(a.dir)
    who = rc.holder(a.holder)
    with rc.ws_lock(d):
        ws = rc.ws_load(d)
        try:
            rc.require_migrated(ws, d, "workstream.json")
            rc.check_lease(ws, who)
        except rc.Conflict as e:
            sys.exit(str(e))
        need(not ws.get("in_flight"), f"an intent is in flight: run arch-run.py recover --dir {d} first")
        need(not rec_.closed(ws), f"{ws['prd']} is closed")
        change(ws.setdefault("close", {}))
        ws.setdefault("history", []).append(dict({"at": now(), "event": event}, **detail))
        rc.renew(ws, who)
        rc.ws_save(d, ws)
    return load(d)


def operator_only(a):
    need(not os.environ.get("DELIVERY_ROLE"), f"a role may not run {a.cmd}: it records the operator's decision")
    need(a.by and a.reason, f"{a.cmd} needs --by and --reason: whose decision it is, in their words")


def moved_sources(prd):
    """The numbered sources ClosedLoop has a newer version of: what was numbered is not what they now say."""
    if os.environ.get("DELIVERY_CLOSEDLOOP_SYNC", "1") == "0":
        return []
    out = []
    try:
        import closedloop
        cl = closedloop.Client()
        for s in (prd.expected() or {}).get("sources") or []:
            if not s["slug"].upper().startswith("ISS-"):
                latest = cl.call("get-document", documentId=s["slug"])["latestVersion"]
                if latest != s["version"]:
                    out.append(f"{s['slug']} is at v{latest}; its requirements were numbered from v{s['version']}")
    except Exception as e:  # noqa: BLE001 - a note for the operator, never what decides the close
        out.append(f"whether the PRD changed since is unknown: {e}")
    return out


def cmd_status(a):
    prd = load(a.dir)
    print(f"{prd.prd}: {prd.ws.get('title', '')}")
    if rec_.closed(prd.ws):
        c = prd.ws["close"]["closed"]
        print(f"closed {c['at']}" + (f", abandoned by {c['by']}: {c['reason']}" if c.get("abandoned") else ""))
        return
    problems = prd.problems()
    for p in problems:
        print(f"  {p}")
    for n in moved_sources(prd):
        print(f"  NOTE {n}")
    if not prd.issue_problems():
        undecided = prd.undecided()
        step = ("derive" if prd.expected_problems() else "close" if not problems else "reconcile")
        print("next: " + (f"ask the digest about {len(undecided)} undelivered requirement(s): question-digest.py "
                          f"--task-dir {prd.dir}" if undecided else f"prd-close.py {step} --dir {prd.dir}"))


def cmd_derive(a):
    prd = load(a.dir)
    need(prd.requirement_file("critic", "expected.json") is None,
         "the requirements critic numbered this PRD's requirements at the split: reconcile against those")
    out = os.path.join(prd.close_dir, "expected.json")
    snap = read_json(prd.requirement_file("sources.json") or "") or {"sources": prd.ws.get("sources") or []}
    sources = [{k: s[k] for k in ("slug", "version", "file", "sha256")} for s in snap["sources"]
               if s.get("slug") and not s["slug"].upper().startswith("ISS-")]
    need(sources, f"{prd.prd} has no source snapshot")
    records = [td for td, _ in prd.tasks.values()]
    analyst = [os.path.join(prd.requirements, "requirements", f) for f in ("issues", "readiness.json")] \
        if prd.requirements else []
    os.makedirs(prd.close_dir, exist_ok=True)
    run, space = planning(), sessions.Workspace(prd.dir, prd.prd)
    with run.lock(space):
        rec = run.prepare(space, run.origin_tip())
        brief = brief_for(prd, "derive", rec, sources=sources, expected_file=out,
                          skeletons={"expected": os.path.join(sessions.SKELETONS, "req-expected.json")})
        deny = [sessions.rule("Read", p, tree=True) for p in records + analyst[:1]] + \
            [sessions.rule("Read", p) for p in analyst[1:]]
        r = run.launch(space, rec, "requirements-critic", "derive", writes=[(out, False)], check=None, model=a.model,
                       brief=brief, deny=deny)
    seen = sessions.touched(run.transcripts, rec["worktree"], r.get("session_id"),
                            [p + os.sep for p in records] + analyst)
    if seen:
        if os.path.exists(out):
            os.rename(out, out + ".invalid")
        sys.exit(f"derive: INVALID: the blind phase touched what was built ({', '.join(seen)}); its expected.json was set "
                 "aside as expected.json.invalid; rerun it")
    outputs(prd.dir, "close/expected.json")
    problems = load(a.dir).expected_problems()
    need(not problems, "; ".join(problems) + ": rerun derive")
    print(f"{len(prd.expected()['requirements'])} requirement(s) numbered")


def brief_for(prd, phase, rec, **kw):
    cfg = params().get("requirements_critique") or {}
    return dict({"task_id": prd.prd, "role": "requirements-critic", "phase": phase,
                 "rules": os.path.join(sessions.REFERENCES, "requirements-critique.md"),
                 "escalation": os.path.join(sessions.REFERENCES, "escalation.md"),
                 "production_profile": cfg.get("production_profile"), "repo_root": rec["worktree"],
                 "base_commit": rec["base"], "cbm_project": rec["cbm_project"]}, **kw)


def write_evidence(prd):
    """close/evidence/<ISS-n>.json per issue: what merged for it and what its records say of each criterion, so the
    critic opens the issues a requirement traces to and not every unit's files."""
    out = os.path.join(prd.close_dir, "evidence")
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    for slug, key in prd.issues().items():
        doc = {"issue": slug, "trace_key": key, "status": prd.issue_status(slug),
               "issue_file": prd.requirement_file("issues", f"{key}.md"), "pull_requests": prd.delivered(slug),
               "units": []}
        td, st = prd.tasks.get(slug, (None, {"units": []}))
        doc["reconciled_rows"] = (read_json(os.path.join(td, "requirements", "critic", "reconcile.json")) or {}).get(
            "rows", []) if td else []
        for u in st["units"]:
            if u["status"] not in rec_.UNIT_MERGED:
                continue
            ud = os.path.join(td, "units", u["id"])
            brief, verdict, review = (read_json(os.path.join(ud, f)) or {} for f in
                                      ("brief.json", "verdict.json", "review.json"))
            doc["units"].append({
                "unit": u["id"], "title": u["title"], "merge_commit": u.get("merge_commit"), "records": ud,
                "acceptance_criteria": brief.get("acceptance_criteria") or [],
                "criteria": verdict.get("criteria") or [], "review_criteria": review.get("criteria") or []})
        write_json(os.path.join(out, f"{slug}.json"), doc)
    return out


def cmd_reconcile(a):
    prd = load(a.dir)
    problems = prd.issue_problems() + prd.expected_problems()
    need(not problems, f"{prd.prd} cannot be reconciled yet:\n  " + "\n  ".join(problems))
    work, evidence = prd.merged_work(), write_evidence(prd)
    out = prd.reconcile_file
    if os.path.exists(out):
        os.replace(out, out[:-len(".json")] + ".prior.json")
    run, space = planning(), sessions.Workspace(prd.dir, prd.prd)
    with run.lock(space):
        rec = run.prepare(space, run.origin_tip())  # the product as merged, not as planned against
        brief = brief_for(prd, "reconcile", rec, scope="prd", expected_file=prd.expected_file,
                          findings_file=prd.trace_file, evidence_dir=evidence, reconcile_file=out,
                          approved_drops=sorted(w[len(rec_.DROP_REQUIREMENT):] for w in rec_.waived(prd.ws)
                                                if w.startswith(rec_.DROP_REQUIREMENT)),
                          skeletons={"reconcile": os.path.join(sessions.SKELETONS, "prd-reconcile.json")})
        run.launch(space, rec, "requirements-critic", "reconcile", writes=[(out, False)], check=None, model=a.model,
                   brief=brief)
    outputs(prd.dir, "close/reconcile.json")
    prd = update(a, "reconcile", lambda c: c.update(reconciled=work))
    for p in prd.problems():
        print(f"  {p}")
    rows = (read_json(out) or {}).get("rows") or []
    print(f"reconciled at {rec['base'][:12]}: " + ", ".join(
        f"{sum(r.get('status') == s for r in rows)} {s.replace('_', ' ')}" for s in ("met", "out_of_scope", "dropped")))


def cmd_drop(a):
    operator_only(a)
    prd = load(a.dir)
    if a.issue:
        need(a.issue in prd.issues(), f"{a.issue} is not one of {prd.prd}'s issues")
        gates = [rec_.DROP_ISSUE + a.issue]
    else:
        known = {r["id"] for r in (prd.expected() or {}).get("requirements") or []}
        bad = [r for r in a.requirement or [] if r not in known]
        need(a.requirement and not bad, "drop needs --issue, or --requirement naming numbered requirements"
             + (f" (not {', '.join(bad)})" if bad else ""))
        gates = [rec_.DROP_REQUIREMENT + r for r in a.requirement]
    fresh = [{"gate": g, "by": a.by, "reason": a.reason, "at": now()} for g in gates if g not in rec_.waived(prd.ws)]
    update(a, "drop", lambda c: c.setdefault("waivers", []).extend(fresh), what=gates, by=a.by)
    print("OK dropped " + ", ".join(g.split(":", 1)[1] for g in gates))


def cmd_add_issue(a):
    prd = load(a.dir)
    known = {r["id"] for r in (prd.expected() or {}).get("requirements") or []}
    need(a.issue and a.requirement and set(a.requirement) <= known,
         "add-issue needs --issue and the numbered --requirement(s) it will deliver")
    entry = {"issue": a.issue, "requirements": a.requirement, "at": now()}
    prd = update(a, "add-issue", lambda c: c.setdefault("added", []).append(entry), issue=a.issue)
    print(f"OK {prd.prd} waits for {a.issue} ({prd.issue_status(a.issue)}) to deliver {', '.join(a.requirement)}")


def cmd_delivered(a):
    prd = load(a.dir)
    need(a.issue in prd.issues() and a.pr, f"delivered needs --pr and one of {prd.prd}'s issues with --issue")
    need(not (a.issue in prd.tasks and prd.finished(a.issue)), f"{a.issue} is already {prd.issue_status(a.issue)}")
    repo = params()["repo"]
    pr = github.gh_json(["pr", "view", a.pr, "--json", "number,state,baseRefName,mergeCommit"],
                        os.path.expanduser(repo["root"]))
    need(pr["state"] == "MERGED" and pr["baseRefName"] == repo["default_branch"],
         f"PR {pr['number']} is {pr['state']} into {pr['baseRefName']}: it must have merged into {repo['default_branch']}")
    entry = {"issue": a.issue, "pr": f"PR-{pr['number']}", "merge_commit": pr["mergeCommit"]["oid"], "at": now()}
    if entry["pr"] not in [x["pr"] for x in prd.delivered(a.issue)]:
        update(a, "delivered", lambda c: c.setdefault("delivered", []).append(entry), issue=a.issue, pr=entry["pr"])
    print(f"OK {a.issue} was delivered by {entry['pr']}")


def cmd_close(a):
    prd = load(a.dir)
    if a.abandon:
        operator_only(a)
        update(a, "close", lambda c: c.update(closed={"at": now(), "abandoned": True, "by": a.by, "reason": a.reason}))
        print(f"{prd.prd} abandoned by {a.by}")
        return
    problems = prd.problems()
    need(not problems, f"REFUSED {prd.prd} does not close:\n  " + "\n  ".join(problems))
    notes = moved_sources(prd)
    tally = rec_.counts(read_json(prd.reconcile_file)["rows"])
    update(a, "close", lambda c: c.update(closed={"at": now(), "rows": tally, "notes": notes,
                                                  "not_checked": list(NOT_CHECKED)}))
    print(f"{prd.prd} closed: {len(prd.issues())} issue(s) finished; requirements: {tally}")
    for n in notes:
        print(f"NOTE {n}")
    for n in NOT_CHECKED:
        print(f"NOT CHECKED {n}")


COMMANDS = {"status": cmd_status, "derive": cmd_derive, "reconcile": cmd_reconcile, "drop": cmd_drop,
            "add-issue": cmd_add_issue, "delivered": cmd_delivered, "close": cmd_close}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=tuple(COMMANDS))
    ap.add_argument("--dir", required=True)
    ap.add_argument("--holder", help="the lease holder running this command (default $DELIVERY_LEASE_HOLDER)")
    ap.add_argument("--issue", type=str.upper)
    ap.add_argument("--requirement", action="append")
    ap.add_argument("--pr")
    ap.add_argument("--abandon", action="store_true")
    ap.add_argument("--by")
    ap.add_argument("--reason")
    ap.add_argument("--model", choices=("haiku", "sonnet", "opus", "fable"))
    a = ap.parse_args(argv)
    try:
        COMMANDS[a.cmd](a)
    except github.GhError as e:
        sys.exit(f"UNCOMPUTABLE {e}")


if __name__ == "__main__":
    main()
