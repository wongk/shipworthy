#!/usr/bin/env python3
"""Drive a workstream's architecture step: the architect and the architecture critic, on a whole PRD, before it is
split into issues (references/architecture.md).

Usage:
  arch-run.py init      --prd SLUG [--source SLUG ...] [--extra FILE ...] [--dir DIR]
      Makes the workstream dir (default <repo>/.closedloop-ai/delivery/<prd>), and snapshots the PRD (any ClosedLoop document), every DOC-n it
      names and each --source slug from ClosedLoop into sources/, plus each --extra file (a page the driver cannot
      fetch, saved by the orchestrator). workstream.json records them.
  arch-run.py architect --dir DIR [--mode write|revise] [--answers FILE] [--model TIER]
      write   architecture.md (a fit note or an investigation) and verdict.json; the role runs validate-architecture
      revise  resumes the last architect session against critic/findings.json, archived first as
              critic/findings.r<n>.json with the document it reviewed as critic/architecture.r<n>.md
      --answers: the human's answers to the verdict's questions; resumes the last architect session
  arch-run.py critic    --dir DIR [--model TIER]     writes critic/findings.json
  arch-run.py status    --dir DIR                    the gate, the critic's grades, and the next step
  arch-run.py publish   --dir DIR                    an investigation the critic clears goes to ClosedLoop as a DOC the
                                                     PRD PRODUCES, for the human's approval (a new version if published)
  arch-run.py discuss   --dir DIR [--notes FILE] [--model TIER]
      The human's open comment threads on the published document (and --notes, what they said in chat) go to the
      resumed architect, which answers each, makes the changes asked for or argues against them, and writes
      discussion/r<n>/answers.json. When the text changed: critic, then publish (a new version), then reply.
  arch-run.py reply     --dir DIR                    posts the last round's answers under the passages commented on
  arch-run.py approve   --dir DIR --by NAME --reason TEXT
      Records the human's approval (or, for a fit note, that the veto window was not used). Never run by a role.
  arch-run.py teardown  --dir DIR                    removes the planning worktree and its index
  arch-run.py recover   --dir DIR                    finishes a publish or reply a stopped session left in in_flight

workstream.json carries version, lease and in_flight (scripts/records.py). Every write checks that the record on disk
is still the version this command read, and bumps it; a command refuses a record held under another holder's live
lease (--holder, or $DELIVERY_LEASE_HOLDER; `transition.py lease --dir` takes one), and one written before these
fields existed (`transition.py migrate`). Publishing and replying record their intent in in_flight before they
write to ClosedLoop; a command that finds one left behind finishes or reverses it first, looking in ClosedLoop for
what the stopped session may already have written, so nothing is created twice.

The roles read a detached checkout of origin/<default> at ~/.cache/delivery/worktrees/<prd>-plan, indexed by
codebase-memory-mcp, with the same isolation as the planning roles (scripts/sessions.py Planning). Each run leaves
runs/<nnn>-<role>-<mode>[-r<n>].{meta.json,brief.json,json,err} in the workstream dir.
"""
import argparse
import os
import re
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import records as rc  # noqa: E402
import sessions  # noqa: E402
from schemas import validate  # noqa: E402
from sessions import check_script, gate_cmd, keep_answers, last_session, need, now, outputs, sha256  # noqa: E402
from support import plugin_params as params, read_json_or_exit as read_json, write_json  # noqa: E402

ROLES = sessions.Roles({"architect": "opus", "architecture-critic": "opus"},
                       must_call_cbm=("architect", "architecture-critic"))
RULES = os.path.join(sessions.REFERENCES, "architecture.md")
SKELETONS = {"investigation": os.path.join(sessions.SKELETONS, "architecture.md"),
             "evidence": os.path.join(sessions.SKELETONS, "evidence.md"),
             "fit_note": os.path.join(sessions.SKELETONS, "fit-note.md"),
             "verdict": os.path.join(sessions.SKELETONS, "arch-verdict.json"),
             "findings": os.path.join(sessions.SKELETONS, "arch-findings.json")}
DOC_REF = re.compile(r"\bDOC-\d+\b")


def ws_path(d):
    return os.path.join(d, "workstream.json")


def workstream(d):
    ws = read_json(ws_path(d))
    need(ws is not None, f"{d} has no workstream.json: run arch-run.py init first")
    return ws


def planning():
    return sessions.Planning(ROLES, params=params)


def workspace(d, ws):
    """The planning sessions' record of the workstream: its planning worktree is <prd>-plan."""
    return sessions.Workspace(d, ws["prd"])


HOLDER = []  # the lease holder writable() read the record for: put() holds every later write of this command to it


def put(d, ws):
    """Write ws if the record on disk is still the version it was read at and not leased to another holder since;
    renew the writer's own lease; bump the version."""
    who = HOLDER[0] if HOLDER else rc.holder()
    with rc.ws_lock(d):
        if os.path.exists(ws_path(d)):
            disk = rc.ws_load(d)
            need(rc.migrated(ws) and rc.migrated(disk), f"workstream.json predates the concurrency fields: "
                 f"{rc.migrate_hint(d)}")
            need(disk["version"] == ws["version"], f"stale: workstream.json moved to version {disk['version']} "
                 f"since this command read version {ws['version']}; run it again")
            try:
                rc.check_lease(disk, who)
            except rc.Conflict as e:
                sys.exit(str(e))
        rc.renew(ws, who)
        rc.ws_save(d, ws)


def log(d, ws, event, **kw):
    ws.setdefault("history", []).append(dict({"at": now(), "event": event}, **kw))
    put(d, ws)


def writable(d, a):
    """The workstream record for a command that writes: migrated, not leased to another holder, and with any intent
    left behind finished first. The holder named here is the one every later put() of the command checks and
    renews."""
    who = rc.holder(getattr(a, "holder", None))
    HOLDER[:] = [who]
    ws = workstream(d)
    try:
        rc.require_migrated(ws, d, "workstream.json")
        rc.check_lease(ws, who)
    except rc.Conflict as e:
        sys.exit(str(e))
    if ws.get("in_flight"):
        recover_in_flight(d, ws)
        ws = workstream(d)
    need(getattr(a, "cmd", None) in ("teardown", "recover") or not (ws.get("close") or {}).get("closed"),
         f"{ws['prd']} is closed (prd-close.py)")
    return ws


def arch_file(d):
    return os.path.join(d, "architecture.md")


def evidence_file(d):
    return os.path.join(d, "evidence.md")


def gate(d):
    """(passed, output) of validate-architecture on the workstream dir."""
    import subprocess
    p = subprocess.run([os.path.join(sessions.GATES, "validate-architecture"), "--task-dir", os.path.abspath(d)],
                       capture_output=True, text=True)
    return p.returncode == 0, (p.stdout + p.stderr).strip()


def findings(d):
    """critic/findings.json when it reviewed the current architecture.md, else None."""
    doc = read_json(os.path.join(d, "critic", "findings.json"))
    if doc is None or not os.path.exists(arch_file(d)):
        return None
    errors, _ = validate("arch_findings", doc)
    need(not errors, f"critic/findings.json is invalid ({errors[0] if errors else ''})")
    return doc if doc["architecture_sha256"] == sha256(arch_file(d)) else None


def open_findings(d, doc):
    """Blocking and should_fix findings the verdict does not dispute."""
    disputed = {x["finding"] for x in (read_json(os.path.join(d, "verdict.json")) or {}).get("disputes") or []}
    return [f for f in doc["findings"] if f["grade"] in ("blocking", "should_fix") and f["id"] not in disputed]


def cleared(d):
    """(True, why) when the gate passes and the critic reviewed this text, agrees with the classification and left
    no blocking finding, nor a should_fix one the verdict does not dispute."""
    ok, out = gate(d)
    if not ok:
        return False, f"validate-architecture fails:\n{out}"
    doc = findings(d)
    if doc is None:
        return False, "the critic has not reviewed this architecture.md: run arch-run.py critic"
    blocking = [f["id"] for f in doc["findings"] if f["grade"] == "blocking"]
    if blocking:
        return False, f"blocking finding(s) {', '.join(blocking)}: run arch-run.py architect --mode revise"
    if not doc["classification_agrees"]:
        return False, "the critic disagrees with the classification: revise"
    left = [f["id"] for f in open_findings(d, doc)]
    # After budgets.critic_rounds critic rounds, should_fix findings no longer send the document back: they go to the
    # human with it, as notes for planning (PRD-3: each round found new inventory gaps that changed no
    # recommendation, $20 a revision).
    if left and rounds(d) < sessions.critic_budget(params):
        return False, f"should_fix finding(s) {', '.join(left)} neither fixed nor disputed: revise"
    if left:
        return True, f"cleared after {rounds(d)} revision rounds; should_fix {', '.join(left)} go to planning as notes (critic/findings.json)"
    return True, "cleared"


def rounds(d):
    """Revision rounds so far: the critic findings archived by revise."""
    return sessions.critic_rounds(os.path.join(d, "critic"))


# Commands

def cmd_init(a):
    prd = a.prd.upper()
    d = a.dir or os.path.join(os.path.expanduser(params()["repo"]["root"]), ".closedloop-ai", "delivery",
                              prd.lower())
    need(not os.path.exists(ws_path(d)), f"{ws_path(d)} exists: this workstream is already set up")
    src = os.path.join(d, "sources")
    os.makedirs(src, exist_ok=True)
    snap, todo, seen = [], [prd] + [s.upper() for s in a.source or []], set()
    import closedloop
    while todo:
        slug = todo.pop(0)
        if slug in seen:
            continue
        seen.add(slug)
        try:
            text, version, sha = closedloop.Client().content(slug)
        except (RuntimeError, OSError, ValueError) as e:
            sys.exit(f"fetching {slug} from ClosedLoop: {e}")
        path = os.path.join(src, f"{slug}.md")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        snap.append({"slug": slug, "version": version, "sha256": sha, "file": os.path.abspath(path)})
        if slug == prd:  # the decision documents the PRD cites; their own citations are not followed
            todo += [r for r in DOC_REF.findall(text) if r not in seen]
    for f in a.extra or []:
        need(os.path.isfile(f), f"--extra {f}: no such file")
        dest = os.path.join(src, os.path.basename(f))
        shutil.copy(f, dest)
        snap.append({"slug": None, "file": os.path.abspath(dest), "sha256": sha256(dest), "from": os.path.abspath(f)})
    first = open(snap[0]["file"], encoding="utf-8").readline()
    ws = {"prd": prd, "title": first.lstrip("# ").strip(), "created_at": now(), "sources": snap,
          "architecture": {}, "history": [], "version": 0, "lease": None, "in_flight": None}
    log(d, ws, "init")
    print(f"workstream {d}: " + ", ".join(f"{s['slug']} v{s['version']}" if s.get("slug") else
                                         os.path.basename(s["file"]) for s in snap))


def critic_round(d):
    """Archive critic/findings.json as findings.r<n>.json with the text it reviewed; return n."""
    doc = findings(d)
    need(doc is not None, "critic/findings.json did not review the current architecture.md: run the critic first")
    need(open_findings(d, doc) or not doc["classification_agrees"],
         "nothing to revise: no blocking or should_fix finding is open and the critic agrees with the classification")
    c = os.path.join(d, "critic")
    return sessions.archived_round(c, doc) or sessions.keep_critic_round(c, sessions.critic_rounds(c) + 1,
                                                                        arch_file(d), "architecture")


def cmd_architect(a):
    d = os.path.abspath(a.dir)
    ws = writable(d, a)
    need(not ws["architecture"].get("approved_at"), "the architecture is approved: a change is a new workstream step")
    run, space = planning(), workspace(d, ws)
    check = check_script(d, f"architect-{a.mode}", [gate_cmd("validate-architecture", d)])
    writes = [(arch_file(d), False), (evidence_file(d), False), (os.path.join(d, "verdict.json"), False)]
    resume, rnd = None, None
    if a.mode == "revise":
        sid = last_session(d, "architect")
        need(sid, "no architect session to resume: run architect --mode write first")
        rnd = critic_round(d)
        resume = (sid, f"The architecture critic reviewed your document. Its findings are in "
                       f"{os.path.join(d, 'critic', f'findings.r{rnd}.json')}. Fix every blocking and should_fix "
                       "finding, or dispute it by id in the verdict's disputes with evidence. Run the gates again "
                       f"({check}) and rewrite the verdict.")
    elif a.answers:
        sid = last_session(d, "architect")
        need(sid, "no architect session to resume with answers")
        answers = keep_answers(d, "architect", a.answers)
        resume = (sid, f"The human answered your questions in {answers}. Treat the answers as requirements, finish "
                       f"the document, run the gates again ({check}), and write the verdict again.")
    with run.lock(space):
        rec = run.prepare(space)
        if resume:
            run.launch(space, rec, "architect", a.mode if a.mode == "revise" else "answers", writes=writes,
                       check=check, model=a.model, resume=resume, rnd=rnd)
        else:
            brief = {"prd": ws["prd"], "role": "architect", "requirements": [s["file"] for s in ws["sources"]],
                     "repo_root": rec["worktree"], "base_commit": rec["base"], "cbm_project": rec["cbm_project"],
                     "rules": RULES, "skeletons": {k: SKELETONS[k] for k in ("investigation", "evidence", "fit_note", "verdict")},
                     "out_dir": d, "gates": check}
            run.launch(space, rec, "architect", a.mode, writes=writes, check=check, model=a.model, brief=brief)
    outputs(d, "architecture.md", "verdict.json")
    ok, out = gate(d)
    verdict = read_json(os.path.join(d, "verdict.json")) or {}
    ws = workstream(d)
    ws["architecture"].update(classification=verdict.get("classification"), sha256=sha256(arch_file(d)),
                              status=verdict.get("status"))
    log(d, ws, f"architect-{a.mode}", gate="pass" if ok else "fail", sha256=ws["architecture"]["sha256"])
    print(out)
    need(ok, "validate-architecture fails on the architect's output; resume it or rerun")
    print("next: " + ("the verdict asks the human (needs_decision): put its questions to them, then --answers"
                      if verdict.get("status") == "needs_decision" else f"arch-run.py critic --dir {d}"))


def cmd_critic(a):
    d = os.path.abspath(a.dir)
    ws = writable(d, a)
    ok, out = gate(d)
    need(ok, f"validate-architecture fails; the architect fixes that before any review:\n{out}")
    os.makedirs(os.path.join(d, "critic"), exist_ok=True)
    out_file = os.path.join(d, "critic", "findings.json")
    run, space = planning(), workspace(d, ws)
    with run.lock(space):
        rec = run.prepare(space)
        n = rounds(d)
        brief = {"prd": ws["prd"], "role": "architecture-critic", "round": n + 1,
                 "prior_findings": [os.path.join(d, "critic", f"findings.r{i}.json") for i in range(1, n + 1)],
                 "architecture": arch_file(d), "evidence": evidence_file(d),
                 "verdict": os.path.join(d, "verdict.json"), "requirements": [s["file"] for s in ws["sources"]],
                 "repo_root": rec["worktree"], "base_commit": rec["base"], "cbm_project": rec["cbm_project"],
                 "rules": RULES, "skeletons": {"findings": SKELETONS["findings"]}, "out_file": out_file}
        run.launch(space, rec, "architecture-critic", "review", writes=[(out_file, False)], check=None,
                   model=a.model, brief=brief)
    outputs(d, "critic/findings.json")
    doc = findings(d)
    need(doc is not None, "critic/findings.json carries an architecture_sha256 that is not architecture.md's: rerun")
    grades = {g: sum(f["grade"] == g for f in doc["findings"]) for g in ("blocking", "should_fix", "note")}
    ws = workstream(d)  # the session ran for minutes: write onto the record as it stands, as architect does
    log(d, ws, "critic", **grades, classification_agrees=doc["classification_agrees"])
    print(f"critic: {grades}, classification_agrees={doc['classification_agrees']}; {cleared(d)[1]}")


def cmd_status(a):
    d = os.path.abspath(a.dir)
    ws = workstream(d)
    arch = ws["architecture"]
    print(f"{ws['prd']}: {ws['title']}")
    if not os.path.exists(arch_file(d)):
        print(f"next: arch-run.py architect --dir {d}")
        return
    ok, why = cleared(d)
    print(f"classification={arch.get('classification')} doc={arch.get('doc') or '-'} "
          f"approved={arch.get('approved_at') or '-'}; {why}")


def body(d, ws):
    """The published text: the document, with where it came from."""
    with open(arch_file(d), encoding="utf-8") as fh:
        text = fh.read()
    prd = next(s for s in ws["sources"] if s.get("slug") == ws["prd"])
    return text.rstrip() + (f"\n\n---\n\nWritten by the delivery architect from {ws['prd']} v{prd['version']}, "
                            "checked by the architecture critic. Approve it, or comment, in ClosedLoop.\n")


def doc_title(ws):
    return f"Architecture: {ws['title']}"


def cmd_publish(a):
    d = os.path.abspath(a.dir)
    ws = writable(d, a)
    arch = ws["architecture"]
    ok, why = cleared(d)
    need(ok, why)
    need(arch.get("classification") == "investigation", "a fit note is shown to the human for veto, not published")
    need(not arch.get("approved_at"), "already approved")
    import closedloop
    cl = closedloop.Client(write=True)
    text, sha = body(d, ws), sha256(arch_file(d))
    if arch.get("doc"):
        need(arch.get("published_sha256") != sha, f"{arch['doc']} already holds this text")
    # The intent goes on record before ClosedLoop is written: a stopped session leaves it for recover_publish.
    rc.begin(ws, f"{ws['prd']}:publish:{sha[:12]}", "publish", doc=arch.get("doc"), sha256=sha)
    put(d, ws)
    if arch.get("doc"):
        cl.call("create-document-version", documentId=arch["doc"], content=text)
        doc = arch["doc"]
    else:
        r = cl.call("create-document", type="DOC", title=doc_title(ws), content=text, status="IN_REVIEW")
        doc = r.get("slug") or (r.get("document") or {}).get("slug")
        need(doc, f"create-document returned no slug: {str(r)[:300]}")
        arch["doc"] = doc
        arch["web_url"] = r.get("webUrl")
        put(d, ws)
        cl.call("create-artifact-link", sourceId=ws["prd"], targetId=doc, linkType="PRODUCES")
    arch["published_sha256"] = sha
    rc.clear(ws)
    log(d, ws, "publish", doc=doc)
    print(f"published {doc} {arch.get('web_url') or ''}")


def find_docs(cl, title):
    """Slugs of DOC documents titled exactly `title`, from ClosedLoop's search; exits when the answer is unreadable,
    since "none found" would create the document twice."""
    r = cl.call("search", q=title[:200])
    docs = r.get("documents") if isinstance(r, dict) else None
    need(isinstance(docs, list), f"ClosedLoop search returned no document list ({str(r)[:200]}): cannot tell whether "
         "the stopped publish created the document; look for it and record it by hand")
    return [x.get("slug") for x in docs if isinstance(x, dict) and x.get("title") == title
            and str(x.get("type", "")).upper() == "DOC" and x.get("slug")]


def recover_publish(d, ws, cl):
    """Finish or reverse a publish a stopped session left behind. The document may or may not exist, its PRODUCES
    link may be missing, and a new version may or may not have been appended: each is checked, never assumed."""
    arch = ws["architecture"]
    inf = ws["in_flight"]
    if not arch.get("doc"):
        found = find_docs(cl, doc_title(ws))
        need(len(found) <= 1, f"{len(found)} documents are titled {doc_title(ws)!r} ({', '.join(found)}): the human "
             "decides which one is this workstream's; record it in workstream.json's architecture.doc")
        if not found:
            rc.clear(ws)
            log(d, ws, "recover", transition="publish", outcome="reversed: nothing was created")
            print(f"RECOVERED {inf['event']}: nothing reached ClosedLoop; publish again")
            return
        arch["doc"] = found[0]
    links = cl.call("list-artifact-links", artifactId=ws["prd"], limit=100)
    have = {(x["linkType"], x["source"]["slug"], x["target"]["slug"]) for x in links.get("items", [])}
    if ("PRODUCES", ws["prd"], arch["doc"]) not in have:
        cl.call("create-artifact-link", sourceId=ws["prd"], targetId=arch["doc"], linkType="PRODUCES")
    text, _, _ = cl.content(arch["doc"])
    held = text.strip() == body(d, ws).strip() and sha256(arch_file(d)) == (inf.get("detail") or {}).get("sha256")
    if held:
        arch["published_sha256"] = sha256(arch_file(d))
    rc.clear(ws)
    log(d, ws, "recover", transition="publish", doc=arch["doc"],
        outcome="finished" if held else "document found; this text is not on it: publish again")
    print(f"RECOVERED {inf['event']}: {arch['doc']} " + ("holds this text" if held else "found; publish again"))


def recover_in_flight(d, ws):
    inf = ws["in_flight"]
    import closedloop
    cl = closedloop.Client(write=True)
    if inf["transition"] == "publish":
        recover_publish(d, ws, cl)
    elif inf["transition"] == "reply":
        post_replies(d, ws, cl, int(inf["detail"]["round"]))
    else:
        sys.exit(f"in_flight {inf['transition']} ({inf['event']}) was left behind and arch-run.py cannot finish it: "
                 "ask the human")


def cmd_recover(a):
    d = os.path.abspath(a.dir)
    ws = writable(d, a)  # finishes what it finds
    print(f"nothing left in flight (version {ws['version']})")


MARK = "— delivery architect"


def text_of(body):
    """A comment body as plain text (it may come as rich-text JSON)."""
    if isinstance(body, str):
        return body
    if isinstance(body, dict):
        if "text" in body and isinstance(body["text"], str):
            return body["text"]
        return " ".join(text_of(v) for v in body.values() if isinstance(v, (dict, list, str))).strip()
    if isinstance(body, list):
        return " ".join(text_of(v) for v in body).strip()
    return ""


def threads_of(raw):
    """[{id, anchor, comments: [{author, body}]}] from get-document-comments, defensively: the shape is the
    server's."""
    items = raw.get("threads") if isinstance(raw, dict) else raw
    out = []
    for t in items or []:
        comments = [{"author": text_of((c.get("author") or {}).get("name") if isinstance(c.get("author"), dict)
                                       else c.get("author") or c.get("authorName") or c.get("userId") or ""),
                     "body": text_of(c.get("plainText") or c.get("body") or c.get("text") or c.get("content"))}
                    for c in t.get("comments") or []]
        # get-document-comments (2026-12): {"anchorQuote": {"exact", "prefix", "suffix"}, "comments": [{"plainText"}]}
        anchor = t.get("anchorQuote") or t.get("anchor")
        anchor = t.get("anchorText") or (anchor.get("exact") or anchor.get("text") if isinstance(anchor, dict)
                                         else anchor) or t.get("quote")
        out.append({"id": str(t.get("id") or t.get("threadId")), "anchor": anchor, "comments": comments,
                    "status": t.get("status")})
    return out


def cmd_discuss(a):
    """Resume the architect with the human's open comment threads on the published document (and --notes, what
    they said in chat). Threads the architect itself posted, and threads with no comment since the last round,
    are left out."""
    d = os.path.abspath(a.dir)
    ws = writable(d, a)
    arch = ws["architecture"]
    need(arch.get("doc"), "nothing published to discuss: run arch-run.py publish first")
    need(not arch.get("approved_at"), "the architecture is approved")
    import closedloop
    raw = closedloop.Client().call("get-document-comments", documentId=arch["doc"], status="OPEN")
    disc = ws.setdefault("discussion", {"rounds": 0, "seen": {}})
    # A thread is new work when its last comment is the human's and it has grown since the last round. The human's
    # reply under one of the architect's own threads counts: the architect's text above it is the context.
    todo = [t for t in threads_of(raw) if t["comments"] and MARK not in t["comments"][-1]["body"]
            and len(t["comments"]) > disc["seen"].get(t["id"], 0)]
    if a.notes:
        need(os.path.isfile(a.notes), f"--notes {a.notes}: no such file")
        with open(a.notes, encoding="utf-8") as fh:
            todo.append({"id": f"chat-{disc['rounds'] + 1}", "anchor": None,
                         "comments": [{"author": "operator (chat)", "body": fh.read()}]})
    need(todo, f"no new comment on {arch['doc']} and no --notes: nothing to discuss")
    n = disc["rounds"] + 1
    rd = os.path.join(d, "discussion", f"r{n}")
    os.makedirs(rd, exist_ok=True)
    threads, answers = os.path.join(rd, "threads.json"), os.path.join(rd, "answers.json")
    write_json(threads, {"doc": arch["doc"], "round": n, "threads": todo})
    write_json(os.path.join(rd, "raw.json"), raw)
    sid = last_session(d, "architect")
    need(sid, "no architect session to resume")
    check = check_script(d, "architect-discuss", [gate_cmd("validate-architecture", d)])
    rules = (f" Read the rules again first ({RULES}): they may have changed since you wrote the document, and the "
             f"document must meet them now (evidence.md's template is {SKELETONS['evidence']}).")
    run, space = planning(), workspace(d, ws)
    with run.lock(space):
        rec = run.prepare(space)
        run.launch(space, rec, "architect", "discuss", writes=[(arch_file(d), False),
                   (evidence_file(d), False), (os.path.join(d, "verdict.json"), False), (answers, False)], check=check, model=a.model or "opus",
                   resume=(sid, f"The human has read the published document and commented. Follow '## Discussion' in "
                                f"your instructions: the threads are in {threads}; write your answers to {answers}, "
                                f"make the changes in architecture.md, and run the gates again ({check})." + rules), rnd=n)
    outputs(d, os.path.relpath(answers, d))
    ok, out = gate(d)
    print(out)
    need(ok, "validate-architecture fails after the discussion round; resume the architect")
    ws = workstream(d)
    disc = ws.setdefault("discussion", {"rounds": 0, "seen": {}})
    disc["rounds"] = n
    for t in todo:
        disc["seen"][t["id"]] = len(t["comments"])
    changed = sha256(arch_file(d)) != arch.get("published_sha256")
    log(d, ws, "discuss", round=n, threads=len(todo), changed=changed)
    kinds = [x.get("kind") for x in read_json(answers) or []]
    print(f"round {n}: {len(todo)} thread(s): " + ", ".join(f"{k} {kinds.count(k)}" for k in sorted(set(kinds))))
    print(f"next: {'arch-run.py critic, publish, then ' if changed else ''}arch-run.py reply --dir {d}")


def cmd_reply(a):
    """Post the last discussion round's answers on the published document, each under the passage its thread
    is anchored to (ClosedLoop's tools cannot reply inside a thread). Run after publish when the text changed."""
    d = os.path.abspath(a.dir)
    ws = writable(d, a)
    arch, disc = ws["architecture"], ws.get("discussion") or {}
    n = disc.get("rounds")
    need(n, "no discussion round to reply for")
    need(arch.get("published_sha256") == sha256(arch_file(d)),
         "architecture.md changed since it was published: run the critic and publish first")
    rd = os.path.join(d, "discussion", f"r{n}")
    need(not os.path.exists(os.path.join(rd, "replied.json")), f"round {n} is already replied to")
    import closedloop
    rc.begin(ws, f"{ws['prd']}:reply:r{n}", "reply", round=n)
    put(d, ws)
    post_replies(d, ws, closedloop.Client(write=True), n)


def ref_tag(n, thread_id):
    """The tag that ends each reply: it finds a reply a stopped session posted but did not record."""
    return f"(ref r{n}-{thread_id})"


def post_replies(d, ws, cl, n):
    """Post round n's replies not yet posted. replying.json records each post's intent before it and the post after
    it; a post whose intent has no record is looked for on the document by its tag before it is posted again."""
    import closedloop
    arch = ws["architecture"]
    rd = os.path.join(d, "discussion", f"r{n}")
    progress_path = os.path.join(rd, "replying.json")
    progress = read_json(progress_path) or {"posted": [], "intent": None}
    done = {p["thread"] for p in progress["posted"]}
    if progress.get("intent"):
        raw = cl.call("get-document-comments", documentId=arch["doc"])
        tag = ref_tag(n, progress["intent"])
        if any(tag in c["body"] for t in threads_of(raw) for c in t["comments"]):
            progress["posted"].append({"thread": progress["intent"], "anchored": None, "recovered": True})
            done.add(progress["intent"])
        progress["intent"] = None
        write_json(progress_path, progress)
    threads = {t["id"]: t for t in read_json(os.path.join(rd, "threads.json"))["threads"]}
    for ans in read_json(os.path.join(rd, "answers.json")) or []:
        t = threads.get(str(ans["thread"]))
        if t is None or t["id"].startswith("chat-") or t["id"] in done:
            continue
        quote = t["comments"][-1]["body"].strip().replace("\n", " ")
        quote = quote if len(quote) <= 90 else quote[:87] + "..."
        changed = f"\n\nChanged: {', '.join(ans['changed'])}." if ans.get("changed") else ""
        body = f"Re: “{quote}”\n\n{ans['reply']}{changed}\n\n{MARK}, round {n} {ref_tag(n, t['id'])}"
        progress["intent"] = t["id"]
        write_json(progress_path, progress)
        try:
            cl.call("create-document-thread", documentId=arch["doc"], body=body,
                    **({"anchorText": t["anchor"]} if t.get("anchor") else {}))
            anchored = bool(t.get("anchor"))
        except closedloop.ClosedLoopError:  # the anchor text changed with the revision: post it unanchored
            cl.call("create-document-thread", documentId=arch["doc"], body=body)
            anchored = False
        progress["posted"].append({"thread": t["id"], "anchored": anchored})
        progress["intent"] = None
        write_json(progress_path, progress)
        done.add(t["id"])
    posted = progress["posted"]
    write_json(os.path.join(rd, "replied.json"), {"at": now(), "posted": posted})
    rc.clear(ws)
    log(d, ws, "reply", round=n, posted=len(posted))
    print(f"posted {len(posted)} repl(ies) on {arch['doc']}")


def cmd_approve(a):
    need(not os.environ.get("DELIVERY_ROLE"), "a role may not run approve: only the human approves an architecture")
    d = os.path.abspath(a.dir)
    ws = writable(d, a)
    arch = ws["architecture"]
    need(not arch.get("approved_at"), "already approved")
    ok, why = cleared(d)
    need(ok, why)
    if arch.get("classification") == "investigation":
        need(arch.get("published_sha256") == sha256(arch_file(d)),
             "the human approves the published text: run arch-run.py publish first")
    arch.update(approved_by=a.by, approved_at=now(), approval_reason=a.reason, approved_sha256=sha256(arch_file(d)))
    log(d, ws, "approve", by=a.by)
    print(f"{ws['prd']}: architecture approved by {a.by}")


def cmd_teardown(a):
    d = os.path.abspath(a.dir)
    ws = writable(d, a)
    run, space = planning(), workspace(d, ws)
    run.teardown(space, "removed the index {project}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("init", "architect", "critic", "status", "publish", "discuss", "reply", "approve",
                                    "teardown", "recover"))
    ap.add_argument("--holder", help="the lease holder running this command (default $DELIVERY_LEASE_HOLDER)")
    ap.add_argument("--notes", help="discuss: a file of what the human said in chat, discussed as one more thread")
    ap.add_argument("--dir")
    ap.add_argument("--prd", "--document", dest="prd")
    ap.add_argument("--source", action="append")
    ap.add_argument("--extra", action="append")
    ap.add_argument("--mode", choices=("write", "revise"))
    ap.add_argument("--answers")
    ap.add_argument("--model", choices=("haiku", "sonnet", "opus", "fable"))
    ap.add_argument("--by")
    ap.add_argument("--reason")
    a = ap.parse_args(argv)
    if a.cmd == "init":
        if not a.prd:
            ap.error("init needs --prd (or --document)")
    elif not a.dir:
        ap.error(f"{a.cmd} needs --dir")
    if a.mode and a.cmd != "architect":
        ap.error("--mode is the architect's")
    a.mode = a.mode or "write"
    if a.answers and (a.cmd != "architect" or a.mode != "write"):
        ap.error("--answers goes with architect --mode write")
    if a.cmd == "approve" and not (a.by and a.reason):
        ap.error("approve needs --by and --reason")
    {"init": cmd_init, "architect": cmd_architect, "critic": cmd_critic, "status": cmd_status,
     "publish": cmd_publish, "discuss": cmd_discuss, "reply": cmd_reply, "approve": cmd_approve,
     "teardown": cmd_teardown, "recover": cmd_recover}[a.cmd](a)


if __name__ == "__main__":
    main()
