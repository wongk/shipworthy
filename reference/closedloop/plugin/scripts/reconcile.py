"""Requirement rows against merged work: the checks a standalone task's close (gate requirements-reconcile) and a PRD's
close (prd-close.py) share, and what a PRD's close reads from the records under the delivery root.

A PRD's work is spread over records: its workstream dir (workstream.json), its requirements task (the task dir whose
sources name the PRD: the numbered requirements, the critic's trace and published.json), and one task dir per issue.
What only the close knows is kept in workstream.json `close`: `waivers` (requirements and issues the operator dropped),
`added` (issues opened later to deliver a requirement), `delivered` (issues merged by a PR outside the delivery
system), `reconciled` (the merged work the last reconcile read) and `closed`.
"""
import glob
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.join(HERE, "gates"))
from _common import bare_path  # noqa: E402
from schemas import UNIT_MERGED, validate  # noqa: E402
from support import read_json_or_none as read_json  # noqa: E402

DROP_REQUIREMENT, DROP_ISSUE = "drop-requirement:", "drop-issue:"


# Rows

def unit_citation(task_dir, st):
    """cited(evidence): why a row may not cite that unit's criterion, or None."""
    units, verdicts = {u["id"]: u for u in st["units"]}, {}

    def cited(e):
        u = units.get(e["unit"])
        if u is None or u["status"] not in UNIT_MERGED:
            return f"cites {e['unit']}, which has not merged"
        if e["unit"] not in verdicts:
            doc = read_json(os.path.join(task_dir, "units", e["unit"], "verdict.json")) or {}
            verdicts[e["unit"]] = {x.get("id"): x.get("claim") for x in doc.get("criteria") or []}
        if verdicts[e["unit"]].get(e["criterion"]) != "met":
            return f"cites {e['unit']} {e['criterion']}, which its verdict does not mark met"
        return None
    return cited


def row_problems(ids, rows, trace, waived, how_to_drop, cited):
    """Problems with a reconcile document's rows: exactly one per requirement; met with evidence `cited` accepts, out of
    scope as `trace` ({R-n: row}, or None when the requirements were never traced) said, or dropped under a waiver.
    `how_to_drop(R-n)`: the command that records the operator's yes."""
    by_id = {}
    for r in rows:
        by_id.setdefault(r["requirement"], []).append(r)
    problems = [f"reconcile.json names {r}, which expected.json does not number" for r in by_id if r not in ids]
    for rid in ids:
        got = by_id.get(rid, [])
        if len(got) != 1:
            problems.append(f"{rid} has {len(got)} rows; it needs exactly one")
            continue
        row = got[0]
        if row["status"] == "out_of_scope":
            if trace is None:
                problems.append(f"{rid} is out of scope here, and no scope screen ever showed that to the operator: it is "
                                "met or dropped")
            elif (trace.get(rid) or {}).get("out_of_scope") is None:
                problems.append(f"{rid} is out of scope here, and the trace carried it: it is met or dropped")
        elif row["status"] == "dropped":
            if DROP_REQUIREMENT + rid not in waived:
                problems.append(f"{rid} is dropped without the operator's approval: ask in the digest; on their yes, "
                                f"record `{how_to_drop(rid)}`")
        else:
            if not row["evidence"]:
                problems.append(f"{rid} is met with no evidence")
            for e in row["evidence"]:
                bad = cited(e)
                if bad:
                    problems.append(f"{rid} {bad}")
                elif not e["proof"].strip() or bare_path(e["proof"]):
                    problems.append(f"{rid}'s proof from {e['unit']} {e['criterion']} is empty or a bare path")
    return problems


def counts(rows):
    n = {s: sum(1 for r in rows if r["status"] == s) for s in ("met", "dropped", "out_of_scope")}
    return f"{n['met']} met, {n['out_of_scope']} out of scope, {n['dropped']} dropped with approval"


# A PRD's records

def is_prd(slug):
    return str(slug).upper().startswith("PRD-")


def close_record(ws):
    return ws.get("close") or {}


def waived(ws):
    return {w["gate"] for w in close_record(ws).get("waivers") or []}


def closed(ws):
    return bool(close_record(ws).get("closed"))


def workstreams(root):
    """[(dir, record)] of every workstream under the delivery root."""
    found = ((os.path.dirname(p), read_json(p)) for p in sorted(glob.glob(os.path.join(root, "*", "workstream.json"))))
    return [(d, ws) for d, ws in found if ws and ws.get("prd")]


class Prd:
    """A PRD's records at one moment, read once."""

    def __init__(self, d, ws):
        self.dir, self.ws, self.prd = os.path.abspath(d), ws, ws["prd"].upper()
        self.close_dir = os.path.join(self.dir, "close")
        self.reconcile_file = os.path.join(self.close_dir, "reconcile.json")
        self.tasks, self.requirements = {}, None
        for path in sorted(glob.glob(os.path.join(os.path.dirname(self.dir), "*", "state.json"))):
            st, td = read_json(path), os.path.dirname(path)
            sources = [str(s).upper() for s in (st or {}).get("source") or []]
            if self.prd in sources:
                self.requirements = td
            elif not any(is_prd(s) for s in sources):
                for slug in sources:
                    if slug not in self.tasks or self._rank(st) > self._rank(self.tasks[slug][1]):
                        self.tasks[slug] = (td, st)

    @staticmethod
    def _rank(st):
        """Two records of one issue (a replay, an abandoned start): the closed one speaks for it, then the active one."""
        return 0 if st.get("status") == "abandoned" else 2 if st.get("stage") == "closed" else 1

    def requirement_file(self, *rel):
        path = os.path.join(self.requirements or "", "requirements", *rel)
        return path if self.requirements and os.path.exists(path) else None

    @property
    def published(self):
        return read_json(self.requirement_file("published.json") or "") or {}

    @property
    def expected_file(self):
        """The numbered requirements: the critic's from the split, or the ones numbered at close when it never ran."""
        return self.requirement_file("critic", "expected.json") or os.path.join(self.close_dir, "expected.json")

    @property
    def trace_file(self):
        return self.requirement_file("critic", "findings.json")

    def expected(self):
        return read_json(self.expected_file)

    def trace(self):
        doc = read_json(self.trace_file or "")
        return None if doc is None else {r["requirement"]: r for r in doc.get("trace") or []}

    def issues(self):
        """{ISS-n: the key the trace names it by}: published with the split, or opened since for a requirement."""
        out = {v["slug"].upper(): k for k, v in (self.published.get("issues") or {}).items()}
        for a in close_record(self.ws).get("added") or []:
            out.setdefault(a["issue"], a["issue"])
        return out

    def building(self):
        """The requirements the operator chose to build with an issue opened since, not finished yet."""
        return {r for a in close_record(self.ws).get("added") or [] if not self.finished(a["issue"])
                for r in a["requirements"]}

    def delivered(self, slug):
        """The PRs that delivered an issue outside the delivery system."""
        return [x for x in close_record(self.ws).get("delivered") or [] if x["issue"] == slug]

    def issue_status(self, slug):
        """dropped | delivered | closed | abandoned | not started | the open task's stage."""
        if DROP_ISSUE + slug in waived(self.ws):
            return "dropped"
        if self.delivered(slug):
            return "delivered"
        if slug not in self.tasks:
            return "not started"
        st = self.tasks[slug][1]
        return "abandoned" if st["status"] == "abandoned" else st["stage"]

    def finished(self, slug):
        return self.issue_status(slug) in ("dropped", "delivered", "closed")

    def merged_work(self):
        """{ISS-n: [what merged for it]}: a reconcile that read anything else is stale."""
        out = {}
        for slug in sorted(self.issues()):
            status = self.issue_status(slug)
            if status == "delivered":
                out[slug] = [f"{x['pr']}@{x['merge_commit']}" for x in self.delivered(slug)]
            elif slug in self.tasks and status in ("closed", "dropped"):
                out[slug] = [f"{u['id']}@{u.get('merge_commit')}" for u in self.tasks[slug][1]["units"]
                             if u["status"] in UNIT_MERGED]
        return out

    # what stands between the PRD and its close

    def issue_problems(self):
        if not self.published.get("complete") and not self.issues():
            return [f"{self.prd}'s issues are not published yet"]
        problems = [] if self.published.get("complete", True) else [f"{self.prd}'s issues are not all published"]
        return problems + [f"{s} is {self.issue_status(s)}" for s in sorted(self.issues()) if not self.finished(s)]

    def expected_problems(self):
        exp = self.expected()
        if exp is None:
            return ["its requirements were never numbered: run prd-close.py derive"]
        errors, _ = validate("req_expected", exp)
        ids = [r["id"] for r in exp.get("requirements") or []] if not errors else []
        if not errors and (not ids or len(set(ids)) != len(ids)):
            errors = ["it numbers no requirement, or one twice"]
        return [f"{os.path.basename(self.expected_file)}: {e}" for e in errors[:5]]

    def cited(self):
        """cited(evidence) over every issue's record: the row names the issue, then the unit (or the PR) and criterion."""
        issues, units = self.issues(), {}

        def check(e):
            slug = str(e.get("issue") or "").upper()
            if slug not in issues:
                return f"cites issue {e.get('issue')!r}, which is not one of {self.prd}'s"
            prs = [str(x["pr"]) for x in self.delivered(slug)]
            if prs:
                return None if e["unit"] in prs else f"cites {slug} {e['unit']}, and {', '.join(prs)} delivered it"
            if slug not in self.tasks:
                return f"cites {slug}, which has no record of merged work"
            if slug not in units:
                units[slug] = unit_citation(*self.tasks[slug])
            bad = units[slug](e)
            return bad and bad.replace("cites ", f"cites {slug} ", 1)
        return check

    def row_problems(self):
        doc = read_json(self.reconcile_file)
        if doc is None:
            return ["its requirements are not reconciled: run prd-close.py reconcile"]
        errors, _ = validate("req_reconcile", doc)
        if errors:
            return [f"reconcile.json: {e}" for e in errors[:5]]
        if close_record(self.ws).get("reconciled") != self.merged_work():
            return ["work merged since its requirements were reconciled: run prd-close.py reconcile again"]
        return row_problems([r["id"] for r in self.expected()["requirements"]], doc["rows"], self.trace(),
                            waived(self.ws), lambda r: f"prd-close.py drop --dir {self.dir} --requirement {r} --by <who> "
                            "--reason R", self.cited())

    def architecture_problems(self):
        arch = self.ws.get("architecture") or {}
        if not arch.get("approved_at"):
            return ["its architecture is not approved"]
        path = os.path.join(self.dir, "architecture.md")
        if arch.get("approved_sha256") and os.path.exists(path):
            import hashlib
            with open(path, encoding="utf-8") as fh:
                if hashlib.sha256(fh.read().encode()).hexdigest() != arch["approved_sha256"]:
                    return ["its architecture was revised after it was approved: the operator approves the revision"]
        return []

    def problems(self):
        return (self.issue_problems() + self.architecture_problems()
                + (self.expected_problems() or self.row_problems()))

    def undecided(self):
        """[(requirement, row)] the critic found undelivered that the operator has neither dropped nor sent to be
        built."""
        rows = (read_json(self.reconcile_file) or {}).get("rows") or []
        if self.expected_problems() or closed(self.ws) or close_record(self.ws).get("reconciled") != self.merged_work():
            return []
        reqs, settled = {r["id"]: r for r in self.expected()["requirements"]}, waived(self.ws)
        building = self.building()
        return [(reqs[r["requirement"]], r) for r in rows if r.get("status") == "dropped" and r["requirement"] in reqs
                and DROP_REQUIREMENT + r["requirement"] not in settled and r["requirement"] not in building]


def progress(task_dir, st):
    """One line on each PRD a just-closed issue task belongs to: how much is left, or that its close can start."""
    out = []
    slugs = {str(s).upper() for s in st.get("source") or []}
    for d, ws in workstreams(os.path.dirname(os.path.abspath(task_dir))):
        prd = Prd(d, ws)
        issues = prd.issues()
        if closed(ws) or not slugs & set(issues):
            continue
        left = [s for s in sorted(issues) if not prd.finished(s)]
        out.append(f"{prd.prd}: {len(issues) - len(left)} of {len(issues)} issues finished" + (
            "" if left else f"; close it: prd-close.py status --dir {d}"))
    return out
