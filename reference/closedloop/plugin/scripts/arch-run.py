#!/usr/bin/env python3
"""Drive a workstream's architecture step: the architect and the architecture critic, on a whole PRD, before it is
split into issues (references/architecture.md).

Usage:
  arch-run.py init      --prd PRD-n [--source SLUG ...] [--extra FILE ...] [--dir DIR]
      Makes the workstream dir (default <repo>/.closedloop-ai/delivery/<prd>), and snapshots the PRD, every DOC-n it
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

The roles read a detached checkout of origin/<default> at ~/.cache/delivery/worktrees/<prd>-plan, indexed by
codebase-memory-mcp, with the same isolation as the planning roles (scripts/plan-run.py). Each run leaves
runs/<nnn>-<role>-<mode>[-r<n>].{meta.json,brief.json,json,err} in the workstream dir.
"""
import argparse
import glob
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from schemas import validate  # noqa: E402


def _plan_run():
    loader = importlib.machinery.SourceFileLoader("plan_run", os.path.join(HERE, "plan-run.py"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("plan_run", loader))
    loader.exec_module(mod)
    return mod


pr = _plan_run()
pr.ROLE_TIER.update({"architect": "opus", "architecture-critic": "opus"})
pr.MUST_CALL_CBM = tuple(pr.MUST_CALL_CBM) + ("architect", "architecture-critic")
need, read_json, write_json, sha256, now = pr.need, pr.read_json, pr.write_json, pr.sha256, pr.now
RULES = os.path.join(pr.REFERENCES, "architecture.md")
SKELETONS = {"investigation": os.path.join(pr.SKELETONS, "architecture.md"),
             "evidence": os.path.join(pr.SKELETONS, "evidence.md"),
             "fit_note": os.path.join(pr.SKELETONS, "fit-note.md"),
             "verdict": os.path.join(pr.SKELETONS, "arch-verdict.json"),
             "findings": os.path.join(pr.SKELETONS, "arch-findings.json")}
DOC_REF = re.compile(r"\bDOC-\d+\b")
# After this many critic rounds, should_fix findings no longer send the document back: they go to the human with it,
# as notes for planning (PRD-3: each round found new inventory gaps that changed no recommendation, $20 a revision).
CRITIC_ROUNDS = 3


def ws_path(d):
    return os.path.join(d, "workstream.json")


def workstream(d):
    ws = read_json(ws_path(d))
    need(ws is not None, f"{d} has no workstream.json: run arch-run.py init first")
    return ws


def as_state(ws):
    """The fields of a task state plan-run's worktree, index and launch read."""
    return {"task_id": ws["prd"], "source": [s["slug"] for s in ws["sources"] if s.get("slug")]}


def log(d, ws, event, **kw):
    ws.setdefault("history", []).append(dict({"at": now(), "event": event}, **kw))
    write_json(ws_path(d), ws)


def arch_file(d):
    return os.path.join(d, "architecture.md")


def evidence_file(d):
    return os.path.join(d, "evidence.md")


def gate(d):
    """(passed, output) of validate-architecture on the workstream dir."""
    import subprocess
    p = subprocess.run([os.path.join(pr.GATES, "validate-architecture"), "--task-dir", os.path.abspath(d)],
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
    if left and rounds(d) < CRITIC_ROUNDS:
        return False, f"should_fix finding(s) {', '.join(left)} neither fixed nor disputed: revise"
    if left:
        return True, f"cleared after {rounds(d)} revision rounds; should_fix {', '.join(left)} go to planning as notes (critic/findings.json)"
    return True, "cleared"


def rounds(d):
    """Revision rounds so far: the critic findings archived by revise."""
    return len(glob.glob(os.path.join(d, "critic", "findings.r*.json")))


# Commands

def cmd_init(a):
    prd = a.prd.upper()
    d = a.dir or os.path.join(os.path.expanduser(pr.params()["repo"]["root"]), ".closedloop-ai", "delivery",
                              prd.lower())
    need(not os.path.exists(ws_path(d)), f"{ws_path(d)} exists: this workstream is already set up")
    src = os.path.join(d, "sources")
    os.makedirs(src, exist_ok=True)
    snap, todo, seen = [], [prd] + [s.upper() for s in a.source or []], set()
    while todo:
        slug = todo.pop(0)
        if slug in seen:
            continue
        seen.add(slug)
        try:
            text, version, sha = pr.fetch(slug)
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
          "architecture": {}, "history": []}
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
    n = len(glob.glob(os.path.join(c, "findings.r*.json")))
    if n and read_json(os.path.join(c, f"findings.r{n}.json")) == doc:
        return n
    n += 1
    shutil.copy(os.path.join(c, "findings.json"), os.path.join(c, f"findings.r{n}.json"))
    shutil.copy(arch_file(d), os.path.join(c, f"architecture.r{n}.md"))
    return n


def cmd_architect(a):
    d = os.path.abspath(a.dir)
    ws = workstream(d)
    need(not ws["architecture"].get("approved_at"), "the architecture is approved: a change is a new workstream step")
    st = as_state(ws)
    check = pr.check_script(d, f"architect-{a.mode}", [pr.gate_cmd("validate-architecture", d)])
    writes = [(arch_file(d), False), (evidence_file(d), False), (os.path.join(d, "verdict.json"), False)]
    resume, rnd = None, None
    if a.mode == "revise":
        sid = pr.last_session(d, "architect")
        need(sid, "no architect session to resume: run architect --mode write first")
        rnd = critic_round(d)
        resume = (sid, f"The architecture critic reviewed your document. Its findings are in "
                       f"{os.path.join(d, 'critic', f'findings.r{rnd}.json')}. Fix every blocking and should_fix "
                       "finding, or dispute it by id in the verdict's disputes with evidence. Run the gates again "
                       f"({check}) and rewrite the verdict.")
    elif a.answers:
        sid = pr.last_session(d, "architect")
        need(sid, "no architect session to resume with answers")
        answers = pr.keep_answers(d, "architect", a.answers)
        resume = (sid, f"The human answered your questions in {answers}. Treat the answers as requirements, finish "
                       f"the document, run the gates again ({check}), and write the verdict again.")
    with pr.cbm_lock():
        rec = pr.prepare(d, st)
        if resume:
            pr.launch(d, st, rec, "architect", a.mode if a.mode == "revise" else "answers", writes=writes,
                      check=check, model=a.model, resume=resume, rnd=rnd)
        else:
            brief = {"prd": ws["prd"], "role": "architect", "requirements": [s["file"] for s in ws["sources"]],
                     "repo_root": rec["worktree"], "base_commit": rec["base"], "cbm_project": rec["cbm_project"],
                     "rules": RULES, "skeletons": {k: SKELETONS[k] for k in ("investigation", "evidence", "fit_note", "verdict")},
                     "out_dir": d, "gates": check}
            pr.launch(d, st, rec, "architect", a.mode, writes=writes, check=check, model=a.model, brief=brief)
    pr.outputs(d, "architecture.md", "verdict.json")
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
    ws = workstream(d)
    ok, out = gate(d)
    need(ok, f"validate-architecture fails; the architect fixes that before any review:\n{out}")
    os.makedirs(os.path.join(d, "critic"), exist_ok=True)
    out_file = os.path.join(d, "critic", "findings.json")
    st = as_state(ws)
    with pr.cbm_lock():
        rec = pr.prepare(d, st)
        n = rounds(d)
        brief = {"prd": ws["prd"], "role": "architecture-critic", "round": n + 1,
                 "prior_findings": [os.path.join(d, "critic", f"findings.r{i}.json") for i in range(1, n + 1)],
                 "architecture": arch_file(d), "evidence": evidence_file(d),
                 "verdict": os.path.join(d, "verdict.json"), "requirements": [s["file"] for s in ws["sources"]],
                 "repo_root": rec["worktree"], "base_commit": rec["base"], "cbm_project": rec["cbm_project"],
                 "rules": RULES, "skeletons": {"findings": SKELETONS["findings"]}, "out_file": out_file}
        pr.launch(d, st, rec, "architecture-critic", "review", writes=[(out_file, False)], check=None,
                  model=a.model, brief=brief)
    pr.outputs(d, "critic/findings.json")
    doc = findings(d)
    need(doc is not None, "critic/findings.json carries an architecture_sha256 that is not architecture.md's: rerun")
    grades = {g: sum(f["grade"] == g for f in doc["findings"]) for g in ("blocking", "should_fix", "note")}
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


def cmd_publish(a):
    d = os.path.abspath(a.dir)
    ws = workstream(d)
    arch = ws["architecture"]
    ok, why = cleared(d)
    need(ok, why)
    need(arch.get("classification") == "investigation", "a fit note is shown to the human for veto, not published")
    need(not arch.get("approved_at"), "already approved")
    import closedloop
    cl = closedloop.Client(write=True)
    text = body(d, ws)
    if arch.get("doc"):
        need(arch.get("published_sha256") != sha256(arch_file(d)), f"{arch['doc']} already holds this text")
        cl.call("create-document-version", documentId=arch["doc"], content=text)
        doc = arch["doc"]
    else:
        r = cl.call("create-document", type="DOC", title=f"Architecture: {ws['title']}", content=text,
                    status="IN_REVIEW")
        doc = r.get("slug") or (r.get("document") or {}).get("slug")
        need(doc, f"create-document returned no slug: {str(r)[:300]}")
        cl.call("create-artifact-link", sourceId=ws["prd"], targetId=doc, linkType="PRODUCES")
        arch["doc"] = doc
        arch["web_url"] = r.get("webUrl")
    arch["published_sha256"] = sha256(arch_file(d))
    log(d, ws, "publish", doc=doc)
    print(f"published {doc} {arch.get('web_url') or ''}")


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
    ws = workstream(d)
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
    sid = pr.last_session(d, "architect")
    need(sid, "no architect session to resume")
    check = pr.check_script(d, "architect-discuss", [pr.gate_cmd("validate-architecture", d)])
    rules = (f" Read the rules again first ({RULES}): they may have changed since you wrote the document, and the "
             f"document must meet them now (evidence.md's template is {SKELETONS['evidence']}).")
    st = as_state(ws)
    with pr.cbm_lock():
        rec = pr.prepare(d, st)
        pr.launch(d, st, rec, "architect", "discuss", writes=[(arch_file(d), False),
                  (evidence_file(d), False), (os.path.join(d, "verdict.json"), False), (answers, False)], check=check, model=a.model or "opus",
                  resume=(sid, f"The human has read the published document and commented. Follow '## Discussion' in "
                               f"your instructions: the threads are in {threads}; write your answers to {answers}, "
                               f"make the changes in architecture.md, and run the gates again ({check})." + rules), rnd=n)
    pr.outputs(d, os.path.relpath(answers, d))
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
    ws = workstream(d)
    arch, disc = ws["architecture"], ws.get("discussion") or {}
    n = disc.get("rounds")
    need(n, "no discussion round to reply for")
    need(arch.get("published_sha256") == sha256(arch_file(d)),
         "architecture.md changed since it was published: run the critic and publish first")
    rd = os.path.join(d, "discussion", f"r{n}")
    need(not os.path.exists(os.path.join(rd, "replied.json")), f"round {n} is already replied to")
    threads = {t["id"]: t for t in read_json(os.path.join(rd, "threads.json"))["threads"]}
    import closedloop
    cl = closedloop.Client(write=True)
    posted = []
    for ans in read_json(os.path.join(rd, "answers.json")) or []:
        t = threads.get(str(ans["thread"]))
        if t is None or t["id"].startswith("chat-"):
            continue
        quote = t["comments"][-1]["body"].strip().replace("\n", " ")
        quote = quote if len(quote) <= 90 else quote[:87] + "..."
        changed = f"\n\nChanged: {', '.join(ans['changed'])}." if ans.get("changed") else ""
        body = f"Re: “{quote}”\n\n{ans['reply']}{changed}\n\n{MARK}, round {n}"
        try:
            cl.call("create-document-thread", documentId=arch["doc"], body=body,
                    **({"anchorText": t["anchor"]} if t.get("anchor") else {}))
            posted.append({"thread": t["id"], "anchored": bool(t.get("anchor"))})
        except closedloop.ClosedLoopError:  # the anchor text changed with the revision: post it unanchored
            cl.call("create-document-thread", documentId=arch["doc"], body=body)
            posted.append({"thread": t["id"], "anchored": False})
    write_json(os.path.join(rd, "replied.json"), {"at": now(), "posted": posted})
    log(d, ws, "reply", round=n, posted=len(posted))
    print(f"posted {len(posted)} repl(ies) on {arch['doc']}")


def cmd_approve(a):
    need(not os.environ.get("DELIVERY_ROLE"), "a role may not run approve: only the human approves an architecture")
    d = os.path.abspath(a.dir)
    ws = workstream(d)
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
    ws = workstream(d)
    st = as_state(ws)
    rec = read_json(pr.planning_path(d)) or {}
    wt = os.path.join(pr.WORKTREES, f"{pr.task_key(st)}-plan")
    if os.path.isdir(wt):
        pr.sh("git", "-C", os.path.expanduser(pr.params()["repo"]["root"]), "worktree", "remove", "--force", wt)
        print(f"removed {wt}")
    if rec.get("cbm_project"):
        pr.cbm(st, "delete_project", {"project": rec["cbm_project"]})
        print(f"removed the index {rec['cbm_project']}")
    mcp = os.path.join(pr.MCP_DIR, f"{pr.task_key(st)}-plan.json")
    if os.path.exists(mcp):
        os.remove(mcp)
    if rec:
        rec["torn_down_at"] = now()
        write_json(pr.planning_path(d), rec)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("init", "architect", "critic", "status", "publish", "discuss", "reply", "approve",
                                    "teardown"))
    ap.add_argument("--notes", help="discuss: a file of what the human said in chat, discussed as one more thread")
    ap.add_argument("--dir")
    ap.add_argument("--prd")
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
            ap.error("init needs --prd")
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
     "teardown": cmd_teardown}[a.cmd](a)


if __name__ == "__main__":
    main()
