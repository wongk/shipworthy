"""The veto screens the operator is shown once per text: a plan's outline (stage plan) and a PRD set's scope (stage
requirements), and whether a digest already written under the task's root carried the current one. question-digest.py
builds its digest items from them; transition.py refuses plan -> units, and publish-issues.py --apply refuses to
publish, until the screen has been asked."""
import glob
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import plan as P  # noqa: E402
import support  # noqa: E402


class Rejected(Exception):
    pass


def read_json(path, what):
    try:
        with open(path) as fh:
            return json.load(fh)
    except ValueError as e:
        raise Rejected(f"{what}: {path} is not JSON ({e})")


def item(task, kind, subject, question, facts, options, recommendation, default, key=None):
    return {"id": f"{kind}:{task}:{key or subject}", "task_id": task, "kind": kind, "subject": subject,
            "question": question, "facts": [f for f in facts if f], "options": options,
            "recommendation": recommendation, "default": default}


def outline_items(task, task_dir, st):
    if st["stage"] != "plan":
        return []
    try:
        text = P.task_plan(st, task_dir)[0]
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


def scope_items(task, task_dir, st):
    """The scope screen of a PRD set in stage requirements, once the critic has compared (references/
    requirements-critique.md): one veto item keyed on the readiness and findings text it summarizes."""
    if st["stage"] != "requirements" or not any(str(s).upper().startswith("PRD-") for s in st.get("source") or []):
        return []
    req = os.path.join(task_dir, "requirements")
    paths = [os.path.join(req, "readiness.json"), os.path.join(req, "critic", "findings.json"),
             os.path.join(req, "critic", "expected.json")]
    if not all(os.path.isfile(p) for p in paths):
        return []
    readiness, findings, expected = (read_json(p, f"{task} scope") for p in paths)
    quotes = {r["id"]: r["quote"] for r in expected.get("requirements") or []}
    carried = {}
    for row in findings.get("trace") or []:
        for key in row.get("issues") or []:
            carried.setdefault(key, []).append(row["requirement"])
    build = [f"Will build: {i['title']} ({', '.join(carried.get(i['key'], [])) or 'no numbered requirement'})"
             for i in readiness.get("issues") or []]
    wont = [f"Will not build: {quotes.get(r['requirement'], r['requirement'])} ({r['out_of_scope']})"
            for r in findings.get("trace") or [] if r.get("out_of_scope") is not None]
    limits = [f"Assumed: {a['user_impact']}" for a in readiness.get("assumptions") or [] if a.get("impact") == "high"]
    cfg = support.plugin_params().get("requirements_critique") or {}
    if cfg.get("production_profile") is None:
        limits += [f"Scale assumed, not checked against a production profile: {s['text']}"
                   for s in expected.get("scenarios") or [] if s.get("dimension") == "scale"]
    key = hashlib.sha256(b"".join(open(p, "rb").read() for p in paths[:2])).hexdigest()[:12]
    return [item(task, "scope", "requirements:scope", f"Veto anything in the scope of {task} before its issues are "
                 "published?", build + wont + limits,
                 [{"label": "Accept the scope as written", "cost": "none; the issues are published and their tasks "
                                                                   "start in the order the architecture sets"},
                  {"label": "Veto items by name", "cost": "the analyst revises the set and the critic checks it "
                                                          "again; it returns in the next digest"},
                  {"label": "Re-split with a stated change", "cost": "a new analyst and critic round before any "
                                                                     "issue is published"}],
                 "Accept the scope as written: the critic traced every numbered requirement to an issue or out of "
                 "scope, and nothing blocking is open.",
                 "The issues are published as written.", key=key)]


def scope_asked(task_dir, st):
    """(asked, item id) for the current scope screen of a PRD set: asked when a digest under the task's root
    carries it. (True, None) when there is no screen to ask (not a PRD set, or the critic has not compared)."""
    found = scope_items(st["task_id"], task_dir, dict(st, stage="requirements"))
    if not found:
        return True, None
    _, ids = earlier(os.path.join(os.path.dirname(os.path.abspath(task_dir)), "digest"))
    return found[0]["id"] in ids, found[0]["id"]


def outline_asked(task_dir, st):
    """(asked, item id) for the current plan text's outline: asked when a digest already written under the task's
    root (<root>/digest/, the task dir's parent) carries its outline item. (True, None) when the plan has no
    outline to ask (outline-length judges that). Raises Rejected when the plan or a digest cannot be read."""
    found = outline_items(st["task_id"], task_dir, dict(st, stage="plan"))
    if not found:
        return True, None
    _, ids = earlier(os.path.join(os.path.dirname(os.path.abspath(task_dir)), "digest"))
    return found[0]["id"] in ids, found[0]["id"]


def earlier(digest_dir):
    """(wake ids, item ids) of every digest already written."""
    wakes, ids = {}, set()
    for path in glob.glob(os.path.join(digest_dir, "*.json")):
        doc = read_json(path, "earlier digest")
        wakes[doc.get("wake_id")] = path
        ids.update(i.get("id") for i in doc.get("items", []))
    return wakes, ids
