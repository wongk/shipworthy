#!/usr/bin/env python3
"""Collect everything awaiting the operator into one digest per wake: the only channel to the operator.

Usage:
  question-digest.py --root DIR --wake-id ID (--task-dir DIR ... | --all-tasks)
  question-digest.py add    --task-dir DIR --subject S --question Q --fact F ... --option "LABEL -- COST" ...
                            --recommend R --default D [--kind escalation|pr_event]
  question-digest.py answer --task-dir DIR --subject S --answer A

`add` puts an orchestrator question into the task's inbox, in any stage: a refused transition, a gate failure the
loop cannot settle, a needed waiver. The next digest carries it, and `answer` closes it.

Writes <root>/digest/<timestamp>.md (what the orchestrator asks, in one batched round) and .json (the items,
schema kind `digest`, and the wake id), and prints the .md path.
Exit 0 written; 10 nothing awaits the operator (nothing written); 1 refused, nothing written: a digest was
already written in this wake, or a source item lacks options, a recommendation or a default, or a question
was raised outside the digest's sources (each named).

--task-dir names each task this orchestrator owns (repeat it); --all-tasks takes every task under root. One of
the two is required: a session started for one PRD must not ask about another task's work (PRD-3's first
session was asked to sample ISS-1's triage declines).

Sources, per task dir under root (a directory holding state.json; abandoned and closed tasks skipped):
  escalation   inbox/*.json items of kind escalation, written by the orchestrator: a unit at its rework
               limit, a gate uncomputable on the live run, a waiver needed, a refused transition it could not
               resolve. The first two are also detected from state.json, and each detected one must have an
               inbox item, open or answered, whose subject names it (`U1:rework-limit`, `U1:gate:quality`,
               `task:gate:overlap-check`)
  requirement  requirements/readiness.json questions with no answer
  record       decision records (records/*.md beside the plan, or in the task dir) at **Status:** IN_REVIEW
  outline      the plan's ## Outline while the task is in stage plan, for veto; asked once per plan text
  pr_event     inbox/*.json items of kind pr_event. The PR shepherd marks events for the operator in
               units/<U>/shepherd.json `escalations[]` (all but `merged`, which the orchestrator reconciles,
               and a conflict or queue ejection a finished rebase has since answered); each must have an inbox item, open or answered, with subject `<U>:pr:<event>`
  sampling     triage declines, sampled at params.json sampling.triage_pushbacks_and_declines; asked once
A question a role raised in a verdict (`questions[]` in units/<U>/verdict.json, or the planner's verdict
beside the plan) reaches the operator only as an inbox item whose subject is `<U>:question:<id>` (or
`plan:question:<id>`); an uncovered one refuses the digest. The orchestrator moves an answered inbox item to
inbox/answered/ with its answer; it stays there as cover.

Every item carries the question, concrete options each with its cost, the deciding facts in plain words (no
file paths or code), a recommendation and the default if unanswered.
"""
import argparse
import glob
import hashlib
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import plan as P  # noqa: E402
import transition  # noqa: E402
from schemas import DIGEST_KINDS, validate  # noqa: E402

PLUGIN = os.path.dirname(HERE)
TERMINAL = transition.TERMINAL
REWORK_LIMIT = transition.REWORK_LIMIT


class Rejected(Exception):
    pass


def read_json(path, what):
    try:
        with open(path) as fh:
            return json.load(fh)
    except ValueError as e:
        raise Rejected(f"{what}: {path} is not JSON ({e})")


def split_option(text):
    """An option written as '<label> — <cost>' becomes {label, cost}; one without a cost keeps cost ''."""
    m = re.match(r"^(.*?)\s+(?:—|--|-)\s+(.*)$", text, re.S)
    return {"label": m.group(1).strip(), "cost": m.group(2).strip()} if m else {"label": text.strip(), "cost": ""}


def item(task, kind, subject, question, facts, options, recommendation, default, key=None):
    return {"id": f"{kind}:{task}:{key or subject}", "task_id": task, "kind": kind, "subject": subject,
            "question": question, "facts": [f for f in facts if f], "options": options,
            "recommendation": recommendation, "default": default}


def missing(it):
    """What a digest item lacks of options, a recommendation and a default (and a question)."""
    errors, _ = validate("digest", it)
    if errors:
        return errors[:2]
    out = []
    if not it["question"].strip():
        out.append("question")
    if not it["options"] or any(not o["label"].strip() for o in it["options"]):
        out.append("options")
    if not it["recommendation"].strip():
        out.append("recommendation")
    if not it["default"].strip():
        out.append("default")
    return out


# sources

def requirement_items(task, task_dir):
    path = os.path.join(task_dir, "requirements", "readiness.json")
    if not os.path.isfile(path):
        return []
    doc = read_json(path, f"{task} requirements")
    out = []
    for q in doc.get("questions", []):
        if q.get("answer") is not None:
            continue
        out.append(item(task, "requirement", f"requirements:{q.get('id')}",
                        f"{q.get('issue', '')}: {q.get('text', '')}".strip(": "), [q.get("why", "")],
                        [split_option(o) for o in q.get("options") or []], q.get("recommendation") or "",
                        q.get("default") or ""))
    return out


def record_dirs(task_dir, st):
    dirs = [os.path.join(task_dir, "records")]
    if st["plan"].get("path"):
        p = st["plan"]["path"]
        dirs.append(os.path.join(os.path.dirname(p if os.path.isabs(p) else os.path.join(task_dir, p)), "records"))
    seen, out = set(), []
    for d in dirs:
        if os.path.realpath(d) not in seen and os.path.isdir(d):
            seen.add(os.path.realpath(d))
            out.append(d)
    return out


def parse_record(text):
    status = re.search(r"\*\*Status:\*\*\s*([A-Z_]+)", text)
    title = re.search(r"^# (?:ADR:\s*)?(.+)$", text, re.M)
    facts = [line.strip()[2:] for line in P.section(text, "Facts that decide it") or [] if line.strip().startswith("- ")]
    options, cur = [], None
    for line in P.section(text, "Options") or []:
        m = re.match(r"^### \d+\.\s*(.+?)\s*$", line)
        if m:
            cur = {"label": m.group(1), "cost": ""}
            options.append(cur)
            continue
        c = re.match(r"^- \*\*Costs:\*\*\s*(.*)$", line.strip())
        if c and cur:
            cur["cost"] = c.group(1)
    rec = " ".join(line.strip() for line in P.section(text, "Recommendation") or [] if line.strip())
    return (status.group(1) if status else None), (title.group(1).strip() if title else ""), facts, options, rec


def record_items(task, task_dir, st):
    out = []
    for d in record_dirs(task_dir, st):
        for path in sorted(glob.glob(os.path.join(d, "*.md"))):
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            status, title, facts, options, rec = parse_record(text)
            if status != "IN_REVIEW":
                continue
            name = os.path.splitext(os.path.basename(path))[0]
            sha = hashlib.sha256(text.encode()).hexdigest()[:12]
            out.append(item(task, "record", f"record:{name}", f"Approve decision record {name}: {title}?", facts,
                            options, rec, "The plan waits: a plan rests only on approved records, so no unit starts "
                            "until this one is approved or replaced.", key=f"{name}:{sha}"))
    return out


def plan_text(task_dir, st):
    plan = st["plan"]
    if plan.get("slug"):
        import closedloop
        return closedloop.Client().content(plan["slug"])[0]
    if plan.get("path"):
        p = plan["path"] if os.path.isabs(plan["path"]) else os.path.join(task_dir, plan["path"])
        with open(p, encoding="utf-8") as fh:
            return fh.read()
    return None


def outline_items(task, task_dir, st):
    if st["stage"] != "plan":
        return []
    try:
        text = plan_text(task_dir, st)
    except Exception as e:  # noqa: BLE001 - an unreadable plan is a source the digest cannot carry
        raise Rejected(f"{task} outline: the plan cannot be read ({type(e).__name__}: {e})")
    lines = [line.strip() for line in P.section(text or "", "Outline") or [] if line.strip()]
    if not lines:
        return []
    # Keyed on the plan's bookkeeping form: renaming a record (ADR-n -> DOC-n) is not a new outline to veto.
    sha = hashlib.sha256(P.bookkeeping_form(text).encode()).hexdigest()[:12]
    return [item(task, "outline", "plan:outline", f"Veto anything in the plan outline for {task}?", lines,
                 [{"label": "Accept the plan as written", "cost": "none; units start once the plan gates pass"},
                  {"label": "Veto decisions by D-n", "cost": "the planner revises the plan; it returns in the next "
                                                              "digest, a wake later"},
                  {"label": "Re-plan with a stated change", "cost": "a new planner and critic round before any "
                                                                    "unit starts"}],
                 "Accept the plan as written: every decision in it is listed for veto, and the critic has checked it.",
                 "The plan proceeds as written.", key=sha)]


def outline_asked(task_dir, st):
    """(asked, item id) for the current plan text's outline: asked when a digest already written under the task's
    root (<root>/digest/, the task dir's parent) carries its outline item. (True, None) when the plan has no
    outline to ask (outline-length judges that). Raises Rejected when the plan or a digest cannot be read."""
    found = outline_items(st["task_id"], task_dir, dict(st, stage="plan"))
    if not found:
        return True, None
    _, ids = earlier(os.path.join(os.path.dirname(os.path.abspath(task_dir)), "digest"))
    return found[0]["id"] in ids, found[0]["id"]


def inbox(task_dir):
    """(open items, subjects of every item open or answered, rejections)."""
    open_items, subjects, rejected = [], set(), []
    for path in sorted(glob.glob(os.path.join(task_dir, "inbox", "*.json")) +
                       glob.glob(os.path.join(task_dir, "inbox", "answered", "*.json"))):
        try:
            it = read_json(path, "inbox")
        except Rejected as e:
            rejected.append(str(e))
            continue
        if isinstance(it, dict) and it.get("subject"):
            subjects.add(it["subject"])
        if os.path.basename(os.path.dirname(path)) == "answered":
            continue
        lacks = missing(it) if isinstance(it, dict) else ["an object"]
        if lacks:
            rejected.append(f"inbox item {os.path.relpath(path, task_dir)} lacks: {', '.join(lacks)}")
        else:
            open_items.append(it)
    return open_items, subjects, rejected


def triage_routes(task_dir, uid):
    try:
        return transition.triage_routes(task_dir, uid)[0]
    except transition.Refused:
        return None


def rebased_since(udir, spath):
    """Did unit-run.py rebase finish after the shepherd wrote `spath`?"""
    path = os.path.join(udir, "rebase.json")
    return (os.path.isfile(path) and os.path.getmtime(path) >= os.path.getmtime(spath)
            and read_json(path, "rebase").get("finished") is True)


def detected(task_dir, st):
    """[(subject, what)] the digest finds itself and an inbox item must carry."""
    out = []
    for u in st["units"]:
        if u["status"] in TERMINAL:
            continue
        limit = transition.rework_limit(st, u["id"])
        if u["status"] == "triage" and u["rework_rounds"] >= limit and triage_routes(task_dir, u["id"]) == ["rework"]:
            out.append((f"{u['id']}:rework-limit", f"unit {u['id']} needs rework and has used its {limit} rounds"))
        for name, g in sorted(u["gates"].items()):
            if g["result"] == "uncomputable":
                out.append((f"{u['id']}:gate:{name}", f"gate {name} is uncomputable for unit {u['id']}: {g['detail']}"))
    for name, g in sorted(st["stage_gates"].items()):
        if g["result"] == "uncomputable":
            out.append((f"task:gate:{name}", f"gate {name} is uncomputable for the task: {g['detail']}"))
    for spath in sorted(glob.glob(os.path.join(task_dir, "units", "*", "shepherd.json"))):
        uid = os.path.basename(os.path.dirname(spath))
        doc = read_json(spath, f"{uid} shepherd")
        for e in (doc.get("escalations") or []) if isinstance(doc, dict) else []:
            if e.get("kind") == "merged":  # the orchestrator's own reconcile path, not an operator question
                continue
            if e.get("kind") in ("conflict", "queue_ejected") and rebased_since(os.path.dirname(spath), spath):
                continue
            out.append((f"{uid}:pr:{e.get('event')}", f"the PR shepherd marked {e.get('kind')} event {e.get('event')} "
                        f"on {uid} for the operator ({e.get('text', '')[:80]})"))
    for vpath, scope in verdict_paths(task_dir, st):
        doc = read_json(vpath, f"{scope} verdict")
        for q in (doc.get("questions") or []) if isinstance(doc, dict) else []:
            out.append((f"{scope}:question:{q.get('id')}", f"{scope} verdict question {q.get('id')} "
                        f"({q.get('text', '')[:80]}) was raised outside the digest"))
    return out


def verdict_paths(task_dir, st):
    out = [(p, os.path.basename(os.path.dirname(p)))
           for p in sorted(glob.glob(os.path.join(task_dir, "units", "*", "verdict.json")))]
    if st["plan"].get("path"):
        p = st["plan"]["path"]
        v = os.path.join(os.path.dirname(p if os.path.isabs(p) else os.path.join(task_dir, p)), "verdict.json")
        if os.path.isfile(v) and all(os.path.realpath(v) != os.path.realpath(x) for x, _ in out):
            out.append((v, "plan"))
    return out


def sample_rate(params):
    m = re.match(r"^\s*1\s*/\s*(\d+)\s*$", str(params.get("sampling", {}).get("triage_pushbacks_and_declines", "")))
    if not m:
        raise Rejected("params.json sampling.triage_pushbacks_and_declines is not 1/N")
    return int(m.group(1))


def sampled(key, n):
    return int(hashlib.sha256(key.encode()).hexdigest()[:8], 16) % n == 0


def sampling_items(task, task_dir, st, n):
    """A sample of triage declines on units still open: once a unit merged, overruling a decline can no longer
    change it, so asking is noise. Each decline once, however many triage archives repeat it."""
    out, seen = [], set()
    done = {u["id"] for u in st.get("units", []) if u.get("status") in ("merged", "reconciled", "abandoned")}
    for udir in sorted(glob.glob(os.path.join(task_dir, "units", "*"))):
        uid = os.path.basename(udir)
        if uid in done:
            continue
        reviews = {}
        for rp in glob.glob(os.path.join(udir, "review*.json")):
            r = read_json(rp, f"{task} {uid} review")
            if isinstance(r, dict):
                reviews[r.get("commit")] = {f["id"]: f for f in r.get("findings", [])}
        for tp in sorted(glob.glob(os.path.join(udir, "triage*.json"))):
            t = read_json(tp, f"{task} {uid} triage")
            if not isinstance(t, dict):
                continue
            for i in t.get("items", []):
                if i.get("disposition") != "decline":
                    continue
                key = f"{uid}:r{t.get('round')}:{i.get('finding')}"
                if key in seen or not sampled(f"{task}:{key}", n):
                    continue
                f = reviews.get(t.get("review_commit"), {}).get(i.get("finding"), {})
                sev = f.get("severity", "")
                out.append(item(task, "sampling", f"{uid}:decline:{i.get('finding')}",
                                f"Triage declined a {sev + ' ' if sev else ''}finding on {uid} (round "
                                f"{t.get('round')}). Was declining it right?",
                                [f"The finding: {f['text']}" if f.get("text") else "", f"Triage's reason: {i.get('reason')}"],
                                [{"label": "Agree, keep it declined", "cost": "none"},
                                 {"label": "Overrule: fix it", "cost": "a fix round on the unit: polish for a low "
                                                                    "finding, rework otherwise"}],
                                "Agree: triage gave a reason and evidence; this is a calibration sample, not a "
                                "flagged problem.", "The decline stands.", key=key))
                seen.add(key)
    return out


# the orchestrator's own items

def inbox_path(task_dir, subject, answered=False):
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", subject).strip("-") + ".json"
    return os.path.join(task_dir, "inbox", *(["answered"] if answered else []), name)


def cmd_add(argv):
    p = argparse.ArgumentParser(prog="question-digest.py add")
    for flag in ("--task-dir", "--subject", "--question", "--recommend", "--default"):
        p.add_argument(flag, required=True)
    p.add_argument("--fact", action="append", required=True)
    p.add_argument("--option", action="append", required=True, help="'LABEL -- COST'; at least two")
    p.add_argument("--kind", choices=("escalation", "pr_event"), default="escalation")
    a = p.parse_args(argv)
    st = read_json(os.path.join(a.task_dir, "state.json"), "task state")
    options = [split_option(o) for o in a.option]
    path = inbox_path(a.task_dir, a.subject)
    it = item(st["task_id"], a.kind, a.subject, a.question, a.fact, options, a.recommend, a.default,
              key=f"{a.subject}:{int(time.time())}")
    lacks = missing(it)
    if len(options) < 2:
        lacks.append("a second option")
    lacks += [f"the cost of option {o['label']!r}" for o in options if not o["cost"]]
    if lacks:
        raise Rejected(f"{a.subject} lacks: {', '.join(lacks)}")
    if os.path.exists(path):
        raise Rejected(f"{a.subject} is already open in the inbox")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump(it, fh, indent=2)
        fh.write("\n")
    print(path)
    return 0


def cmd_answer(argv):
    p = argparse.ArgumentParser(prog="question-digest.py answer")
    for flag in ("--task-dir", "--subject", "--answer"):
        p.add_argument(flag, required=True)
    a = p.parse_args(argv)
    found = [f for f in glob.glob(os.path.join(a.task_dir, "inbox", "*.json"))
             if (read_json(f, "inbox") or {}).get("subject") == a.subject]
    if len(found) != 1:
        raise Rejected(f"{len(found)} open inbox items with subject {a.subject}")
    doc = dict(read_json(found[0], "inbox"), answer=a.answer)
    dest, k = inbox_path(a.task_dir, a.subject, answered=True), 1
    stem = dest[:-len(".json")]
    while os.path.exists(dest):  # the same subject asked and answered before
        k += 1
        dest = f"{stem}-{k}.json"
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "w") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
    os.remove(found[0])
    print(dest)
    return 0


# the digest

def tasks(root, task_dirs):
    dirs = list(task_dirs) if task_dirs else sorted(d for d in glob.glob(os.path.join(root, "*"))
                                              if os.path.isfile(os.path.join(d, "state.json")))
    out = []
    for d in dirs:
        st = read_json(os.path.join(d, "state.json"), "task state")
        errors, _ = validate("state", st)
        if errors:
            raise Rejected(f"{d}/state.json is invalid: {errors[0]}")
        if st["status"] != "abandoned" and st["stage"] != "closed":
            out.append((d, st))
    return out


def earlier(digest_dir):
    """(wake ids, item ids) of every digest already written."""
    wakes, ids = {}, set()
    for path in glob.glob(os.path.join(digest_dir, "*.json")):
        doc = read_json(path, "earlier digest")
        wakes[doc.get("wake_id")] = path
        ids.update(i.get("id") for i in doc.get("items", []))
    return wakes, ids


def collect(root, task_dirs, asked):
    with open(os.path.join(PLUGIN, "config", "params.json")) as fh:
        rate = sample_rate(json.load(fh))
    items, rejected = [], []
    for d, st in tasks(root, task_dirs):
        task = st["task_id"]
        try:
            open_items, covered, bad = inbox(d)
            rejected += [f"{task}: {b}" for b in bad]
            for subject, what in detected(d, st):
                if subject not in covered:
                    rejected.append(f"{task}: {what}; no inbox item with subject {subject} carries it with options, "
                                    "a recommendation and a default")
            found = requirement_items(task, d) + record_items(task, d, st)
            found += [i for i in outline_items(task, d, st) + sampling_items(task, d, st, rate) if i["id"] not in asked]
        except Rejected as e:
            rejected.append(str(e))
            continue
        for it in found:
            lacks = missing(it)
            if lacks:
                rejected.append(f"{task}: {it['kind']} {it['subject']} lacks: {', '.join(lacks)}")
        items += [i for i in found if not missing(i)]
        items += [dict(i, task_id=i.get("task_id") or task) for i in open_items]
    order = {k: rank for rank, k in enumerate(DIGEST_KINDS)}
    items.sort(key=lambda i: (order[i["kind"]], i["task_id"], i["subject"]))
    return items, rejected


def render(items, wake_id, at):
    counts = {}
    for i in items:
        counts[i["kind"]] = counts.get(i["kind"], 0) + 1
    out = [f"# Operator digest, {at} (wake {wake_id})", "",
           f"{len(items)} item(s): " + ", ".join(f"{v} {k}" for k, v in counts.items()) + ".", ""]
    for n, i in enumerate(items, 1):
        out += [f"## {n}. {i['question']}", "", f"_{i['task_id']} · {i['kind']} · {i['subject']}_", ""]
        out += [f"- {f}" for f in i["facts"]]
        out += ["", "Options:"] + [f"{k}. **{o['label']}**" + (f" — {o['cost']}" if o["cost"] else "")
                                   for k, o in enumerate(i["options"], 1)]
        out += ["", f"Recommended: {i['recommendation']}", f"If unanswered: {i['default']}", ""]
    return "\n".join(out).rstrip() + "\n"


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] in (["add"], ["answer"]):
        try:
            return (cmd_add if argv[0] == "add" else cmd_answer)(argv[1:])
        except Rejected as e:
            print(f"REFUSED {e}")
            return 1
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--root", required=True)
    p.add_argument("--wake-id", required=True)
    p.add_argument("--task-dir", action="append", default=[], help="a task this orchestrator owns; repeat it")
    p.add_argument("--all-tasks", action="store_true", help="every task under --root")
    a = p.parse_args(argv)
    if bool(a.task_dir) == a.all_tasks:
        print("REFUSED name the tasks this session owns with --task-dir (repeat it), or pass --all-tasks")
        return 1
    digest_dir = os.path.join(a.root, "digest")
    try:
        wakes, asked = earlier(digest_dir)
    except Rejected as e:
        print(f"REFUSED {e}")
        return 1
    if a.wake_id in wakes:
        print(f"REFUSED a digest was already written in wake {a.wake_id} ({wakes[a.wake_id]}): one digest per wake; "
              "what arose since waits for the next wake")
        return 1
    try:
        items, rejected = collect(a.root, a.task_dir, asked)
    except Rejected as e:
        items, rejected = [], [str(e)]
    if rejected:
        for r in rejected:
            print(f"REJECTED {r}")
        print(f"REFUSED {len(rejected)} source item(s) cannot reach the operator as they are; nothing written")
        return 1
    if not items:
        print("nothing awaits the operator")
        return 10
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    os.makedirs(digest_dir, exist_ok=True)
    base = os.path.join(digest_dir, time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
    stem, k = base, 1
    while os.path.exists(stem + ".json") or os.path.exists(stem + ".md"):
        k += 1
        stem = f"{base}-{k}"
    with open(stem + ".md", "w") as fh:
        fh.write(render(items, a.wake_id, at))
    with open(stem + ".json", "w") as fh:
        json.dump({"wake_id": a.wake_id, "at": at, "items": items}, fh, indent=2)
        fh.write("\n")
    print(stem + ".md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
