"""Parse an issue written from skeletons/issue.md, and check a requirements output directory."""
import json
import os
import re

from plan import section, sections
from schemas import CHECKLIST_KEYS, question_problems, validate

SECTIONS = ("Context", "Requirements", "Acceptance criteria", "Dependencies", "Out of scope",
            "Assumptions", "Open questions")
TITLE = re.compile(r"^# (.+?)\s*$")
REQ = re.compile(r"^(\d+)\.\s+\S")
AC = re.compile(r"^- \*\*(AC-\d+)\*\*\s*\(([^)]*)\)\s*:\s*\S")
REQ_REF = re.compile(r"\d+")
A_ID = re.compile(r"^- \*\*(A-\d+):\*\*")
Q_ID = re.compile(r"^- \*\*(Q-\d+(?:-\d+)?):\*\*")
KEY = re.compile(r"\b(?:ISS|FEA|PRD)-\d+\b|\bNEW-\d+\b")
MARKER = re.compile(r"\bTBD\b|\bTODO\b|decide later", re.I)
REF = re.compile(r"^(?:(?P<key>\S+) (?:(?P<req>Req \d+)|(?P<ac>AC-\d+)|(?P<a>A-\d+))|(?P<q>Q-\d+(?:-\d+)?)|(?P<new>NEW-\d+))$")


def field(lines, label):
    for line in lines:
        m = re.match(r"^- \*\*" + re.escape(label) + r":\*\*\s*(.*)$", line.strip())
        if m:
            return m.group(1)
    return None


def parse(text):
    """{title, sections, reqs, acs: {id: [req]}, assumptions, questions, parent, blocked_by}."""
    first = next((l for l in text.splitlines() if l.strip()), "")
    t = TITLE.match(first)
    deps = section(text, "Dependencies") or []
    blocked = field(deps, "Blocked by")
    acs = {}
    for line in section(text, "Acceptance criteria") or []:
        m = AC.match(line.strip())
        if m:
            acs[m.group(1)] = [int(x) for x in REQ_REF.findall(m.group(2))]
    return {
        "title": t.group(1) if t else None,
        "sections": [s for s, _ in sections(text)],
        "reqs": [int(m.group(1)) for l in section(text, "Requirements") or [] for m in [REQ.match(l)] if m],
        "acs": acs,
        "assumptions": [m.group(1) for l in section(text, "Assumptions") or [] for m in [A_ID.match(l.strip())] if m],
        "questions": [m.group(1) for l in section(text, "Open questions") or [] for m in [Q_ID.match(l.strip())] if m],
        "parent": field(deps, "Parent"),
        "blocked_by": None if blocked is None else KEY.findall(blocked),
        "blocked_text": blocked or "",
    }


def check_issue(key, text, entry):
    """Problems with one issue file, given its readiness entry."""
    p = parse(text)
    out = []
    if not p["title"]:
        out.append(f"{key}: first line is not '# <title>'")
    if p["sections"] != list(SECTIONS):
        out.append(f"{key}: sections are {p['sections']}, expected {list(SECTIONS)}")
    if not p["reqs"]:
        out.append(f"{key}: no numbered requirements")
    elif p["reqs"] != list(range(1, len(p["reqs"]) + 1)):
        out.append(f"{key}: requirements are numbered {p['reqs']}, not 1..{len(p['reqs'])}")
    if not p["acs"]:
        out.append(f"{key}: no acceptance criteria in the form '- **AC-n** (Req n): ...'")
    cited = set()
    for ac, reqs in p["acs"].items():
        if not reqs:
            out.append(f"{key}: {ac} names no requirement")
        for r in reqs:
            if r not in p["reqs"]:
                out.append(f"{key}: {ac} cites Req {r}, which does not exist")
        cited.update(reqs)
    for r in p["reqs"]:
        if r not in cited:
            out.append(f"{key}: Req {r} has no acceptance criterion")
    if p["parent"] is None:
        out.append(f"{key}: Dependencies has no **Parent:**")
    if p["blocked_by"] is None:
        out.append(f"{key}: Dependencies has no **Blocked by:**")
    # A document other than a PRD (DOC-n) counts when readiness.json lists it: the text also cites documents as reasons.
    elif sorted({*p["blocked_by"], *(b for b in entry["blocked_by"] if re.search(rf"\b{re.escape(b)}\b", p["blocked_text"]))}) \
            != sorted(set(entry["blocked_by"])):
        out.append(f"{key}: Blocked by {p['blocked_by']} differs from readiness.json {entry['blocked_by']}")
    body = "\n".join(l for s, lines in sections(text) if s != "Open questions" for l in lines)
    for m in MARKER.finditer(body):
        out.append(f"{key}: open marker {m.group(0)!r} outside Open questions")
        break
    return p, out


def cycle(edges):
    """A cycle in {node: [blocker]} as a list, or None."""
    state = {}

    def visit(n, path):
        if state.get(n) == 1:
            return path[path.index(n):] + [n]
        if state.get(n) == 2:
            return None
        state[n] = 1
        for b in edges.get(n, []):
            c = visit(b, path + [n])
            if c:
                return c
        state[n] = 2
        return None

    for n in list(edges):
        c = visit(n, [])
        if c:
            return c
    return None


def load(out_dir):
    path = os.path.join(out_dir, "readiness.json")
    if not os.path.exists(path):
        return None, [f"{path} does not exist"]
    with open(path, encoding="utf-8") as fh:
        return json.load(fh), []


def check_output(out_dir):
    """(problems, readiness, parsed {key: issue}) for a requirements output directory."""
    r, problems = load(out_dir)
    if r is None:
        return problems, None, {}
    errors, _ = validate("readiness", r)
    if errors:
        return [f"readiness.json: {e}" for e in errors], r, {}
    keys = [i["key"] for i in r["issues"]]
    if not keys:
        problems.append("readiness.json lists no issues")
    if len(set(keys)) != len(keys):
        problems.append("duplicate issue keys")
    for k in keys:
        if not KEY.fullmatch(k):
            problems.append(f"issue key {k!r} is neither ISS-n nor NEW-n")
    if r["mode"] == "author" and any(i["action"] != "create" for i in r["issues"]):
        problems.append("author mode creates every issue")
    qids = {q["id"]: q for q in r["questions"]}
    if len(qids) != len(r["questions"]):
        problems.append("duplicate question ids")
    parsed = {}
    for i in r["issues"]:
        path = os.path.join(out_dir, i["file"])
        if not os.path.exists(path):
            problems.append(f"{i['key']}: {i['file']} does not exist")
            continue
        with open(path, encoding="utf-8") as fh:
            p, issue_problems = check_issue(i["key"], fh.read(), i)
        parsed[i["key"]] = p
        problems += issue_problems
        missing = [k for k in CHECKLIST_KEYS if k not in i["checklist"]]
        if missing:
            problems.append(f"{i['key']}: checklist misses {missing}")
        for b in i["blocked_by"]:
            if b.startswith("NEW-") and b not in keys and b not in {s["slug"] for s in r["sources"]}:
                problems.append(f"{i['key']}: blocked by {b}, which is not in the set")
        listed = sorted(a["id"] for a in r["assumptions"] if a["issue"] == i["key"])
        if listed != sorted(p["assumptions"]):
            problems.append(f"{i['key']}: Assumptions {sorted(p['assumptions'])} differ from readiness.json {listed}")
        open_q = [q["id"] for q in r["questions"] if q["issue"] == i["key"] and q["answer"] is None]
        if sorted(p["questions"]) != sorted(open_q):
            problems.append(f"{i['key']}: Open questions {p['questions']} differ from unanswered questions {open_q}")
        is_ready = not open_q and "gap" not in i["checklist"].values()
        if i["ready"] != is_ready:
            problems.append(f"{i['key']}: ready is {i['ready']}, but open questions {open_q} and "
                            f"gap items {[k for k, v in i['checklist'].items() if v == 'gap']} say {is_ready}")
    c = cycle({i["key"]: [b for b in i["blocked_by"] if b in keys] for i in r["issues"]})
    if c:
        problems.append(f"Blocked by cycle: {' -> '.join(c)}")
    if not r["coverage"]:
        problems.append("coverage is empty")
    for row in r["coverage"]:
        if not row["issues"]:
            problems.append(f"coverage: {row['source'][:60]!r} is owned by no issue")
        for k in row["issues"]:
            if k not in keys:
                problems.append(f"coverage: {row['source'][:60]!r} names {k}, which is not in the set")
    for a in r["assumptions"]:
        if not a["user_impact"].strip():
            problems.append(f"{a['issue']} {a['id']}: no user impact")
    # An answered question was already put to the human; the policy decides only what is still to be asked.
    problems += question_problems({"questions": [q for q in r["questions"] if q["answer"] is None]})
    for q in r["questions"]:
        if len(q["options"]) < 2:
            problems.append(f"{q['id']}: fewer than two options")
        if q["issue"] != "set" and q["issue"] not in keys:
            problems.append(f"{q['id']}: issue {q['issue']} is not in the set")
        if not q["blocks"]:
            problems.append(f"{q['id']}: blocks nothing")
    for g in r["gaps"]:
        m = REF.match(g["ref"].strip())
        if not m:
            problems.append(f"{g['id']}: ref {g['ref']!r} is not '<key> Req n', '<key> AC-n', '<key> A-n', Q-n or NEW-n")
            continue
        if m.group("q"):
            if m.group("q") not in qids:
                problems.append(f"{g['id']}: {m.group('q')} is not a question")
            if g["resolution"] != "question":
                problems.append(f"{g['id']}: settled by {m.group('q')} but resolution is {g['resolution']}")
            continue
        if m.group("new"):
            if m.group("new") not in keys:
                problems.append(f"{g['id']}: {m.group('new')} is not in the set")
            continue
        p = parsed.get(m.group("key"))
        if p is None:
            problems.append(f"{g['id']}: {m.group('key')} is not in the set")
        elif m.group("req") and int(m.group("req").split()[1]) not in p["reqs"]:
            problems.append(f"{g['id']}: {g['ref']} does not exist")
        elif m.group("ac") and m.group("ac") not in p["acs"]:
            problems.append(f"{g['id']}: {g['ref']} does not exist")
        elif m.group("a") and m.group("a") not in p["assumptions"]:
            problems.append(f"{g['id']}: {g['ref']} is not in the issue's Assumptions")
        if g["resolution"] == "question":
            problems.append(f"{g['id']}: resolution is question but ref is not a Q-n")
    return problems, r, parsed
