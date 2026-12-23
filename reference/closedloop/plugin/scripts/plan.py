"""Parse a plan written from skeletons/plan.md into the parts gates check."""
import re

H2 = re.compile(r"^## (.+?)\s*$")
H3_UNIT = re.compile(r"^### (U\d+[a-z]?):\s*(.+?)\s*$")
H3_DEC = re.compile(r"^### (D-\d+):\s*(.+?)\s*$")
FIELD = re.compile(r"^- \*\*(Scope|Criteria|Depends on|Size|Introduces|Callers checked|Tests first):\*\*\s*(.*)$")
AC_ROW = re.compile(r"^\|\s*(AC-\d+)\s*\|")
AC_ID = re.compile(r"\bAC-\d+\b")
D_ID = re.compile(r"\bD-\d+\b")
A_ID = re.compile(r"\bA-\d+\b")
A_ROW = re.compile(r"^- \*\*(A-\d+)\*\* \((material|low)\):\s*(\S.*)$")
U_ID = re.compile(r"\bU\d+[a-z]?\b")
RECORD_ID = re.compile(r"\b(?:DOC-\d+|ADR-[\w-]+)\b")
RECORD_NOTE = re.compile(r"\b(DOC-\d+|ADR-[\w-]+)[ \t]*\(([^)\n]*)\)")
STATUS_NOTE = re.compile(r"\s*(?:ADR-[\w-]+\s*,\s*)?(?:draft|approved|in review)\b", re.I)
LOCAL_ID = re.compile(r"\bADR-[\w-]+\b")


def record_aliases(text):
    """{DOC-n: ADR-x} for each published record whose note names the local id it was drafted as
    ("DOC-2 (ADR-1, approved: ...)"): the mapping the plan records when a record is published."""
    out = {}
    for m in RECORD_NOTE.finditer(text):
        local = LOCAL_ID.search(m.group(2))
        if m.group(1).startswith("DOC-") and local:
            out.setdefault(m.group(1), local.group(0))
    return out


def bookkeeping_form(text):
    """The plan text with its record bookkeeping taken out: a published DOC-n the plan aliases to its local ADR-x is
    read as ADR-x, and a status note right after a record id ("(draft: ...)", "(approved)", "(ADR-1, approved)") is
    dropped. Two texts with the same form differ only by bookkeeping: the critic's review and the outline the
    operator saw still hold (ISS-5 and ISS-8 each paid a critic round, and a re-asked outline, for an
    ADR-n -> DOC-n edit). Any other change of the record a plan cites changes the form.
    What the records say is guarded on its own: a record must be APPROVED, and record-immutable pins its text."""
    aliases = record_aliases(text)

    def note(m):
        rec, body = m.group(1), m.group(2)
        alias_only = rec in aliases and LOCAL_ID.fullmatch(body.strip())
        return rec if alias_only or STATUS_NOTE.match(body) else m.group(0)

    t = RECORD_NOTE.sub(note, text)
    return re.sub(r"\bDOC-\d+\b", lambda m: aliases.get(m.group(0), m.group(0)), t)


BACKTICK = re.compile(r"`([^`]+)`")
OUTLINE_FIELDS = ("Goal", "Units", "Out of scope", "Records relied on", "Decisions for veto",
                  "Risks and rollback", "Cut and concurrency")


class Unreadable(Exception):
    """The task's plan cannot be read: none recorded, or ClosedLoop moved past the version set-plan recorded."""


def task_plan(st, task_dir):
    """(text, sha256) of the task's plan: the ClosedLoop version set-plan recorded, or the local file (a relative path
    is the task dir's). The gates, the veto digest and the release body read the plan through this one function."""
    import hashlib
    import os
    plan = st.get("plan") or {}
    if plan.get("slug"):
        import closedloop
        text, version, sha = closedloop.Client().content(plan["slug"])
        if plan.get("version") and version != plan["version"]:
            raise Unreadable(f"{plan['slug']} is at v{version}, set-plan recorded v{plan['version']}; run set-plan "
                             "again")
        return text, sha
    if plan.get("path"):
        path = plan["path"] if os.path.isabs(plan["path"]) else os.path.join(task_dir, plan["path"])
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        return text, hashlib.sha256(text.encode()).hexdigest()
    raise Unreadable("no plan recorded; run transition.py set-plan")


def sections(text):
    """Ordered [(title, [lines])] of the level-2 sections."""
    out, cur = [], None
    for line in text.splitlines():
        m = H2.match(line)
        if m:
            cur = (m.group(1), [])
            out.append(cur)
        elif cur is not None:
            cur[1].append(line)
    return out


def section(text, title):
    for t, lines in sections(text):
        if t.lower() == title.lower():
            return lines
    return None


def outline_length(lines):
    """Lines of an outline section, trailing blank lines excluded."""
    lines = list(lines)
    while lines and not lines[-1].strip():
        lines.pop()
    while lines and not lines[0].strip():
        lines.pop(0)
    return len(lines)


def outline_fields(lines):
    """{field: text} for the bold-labelled outline fields; list items fold into their field."""
    fields, cur = {}, None
    for line in lines:
        m = re.match(r"^\*\*(.+?):\*\*\s*(.*)$", line.strip())
        if m:
            cur = m.group(1)
            fields[cur] = m.group(2)
        elif cur and line.strip():
            fields[cur] += "\n" + line.strip()
    return fields


def units(text):
    """[{id, title, scope, criteria, depends_on, size, introduces, callers, tasks}] from ## Tasks."""
    out, cur = [], None
    for line in section(text, "Tasks") or []:
        m = H3_UNIT.match(line)
        if m:
            cur = {"id": m.group(1), "title": m.group(2), "fields": {}, "tasks": []}
            out.append(cur)
            continue
        if cur is None:
            continue
        f = FIELD.match(line.strip())
        if f:
            cur["fields"][f.group(1)] = f.group(2)
        elif re.match(r"^- \[[ x]\] \*\*T-", line.strip()):
            cur["tasks"].append(line.strip())
    for u in out:
        f = u.pop("fields")
        u["scope"] = BACKTICK.findall(f.get("Scope", ""))
        u["criteria"] = AC_ID.findall(f.get("Criteria", ""))
        dep = f.get("Depends on", "")
        u["depends_on"] = [] if dep.strip().lower() in ("", "none") else U_ID.findall(dep)
        size = re.search(r"([\d,]+)", f.get("Size", ""))
        u["size"] = int(size.group(1).replace(",", "")) if size else None
        u["introduces"] = f.get("Introduces")
        u["callers"] = f.get("Callers checked")
        first = (f.get("Tests first") or "").strip()
        u["tests_first"] = [] if first.lower() in ("", "none") else [t.strip() for t in first.split(";") if t.strip()]
        u["has"] = set(f)
    return out


def criteria(text):
    return [m.group(1) for line in section(text, "Acceptance Criteria") or [] for m in [AC_ROW.match(line)] if m]


def decisions(text):
    return [m.group(1) for line in section(text, "Decisions") or [] for m in [H3_DEC.match(line)] if m]


def assumptions(text):
    """([{id, impact, text}], [malformed lines]) from ## Assumptions; no section, or `- none`, is none."""
    out, bad = [], []
    for line in section(text, "Assumptions") or []:
        s = line.strip()
        if not s.startswith("- ") or s.lower().rstrip(".") == "- none":
            continue
        m = A_ROW.match(s)
        if m:
            out.append({"id": m.group(1), "impact": m.group(2), "text": m.group(3)})
        else:
            bad.append(s)
    return out, bad


def fit_paths(text):
    """(path, is_new) for every backticked path-like token in ## Architecture Fit."""
    out = []
    for line in section(text, "Architecture Fit") or []:
        for p in BACKTICK.findall(line):
            if "/" in p and " " not in p:
                tail = line[line.index("`" + p + "`") + len(p) + 2:]
                out.append((p, tail.lstrip().startswith("(new)")))
    return out
