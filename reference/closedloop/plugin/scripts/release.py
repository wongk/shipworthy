#!/usr/bin/env python3
"""Opening a unit's pull request: the checks before the push, and the PR body.

Usage:
  release.py preflight --task-dir DIR --unit U       before the push. Refuses (exit 1, one line per problem)
                                                     unless the unit is at merge with its worktree clean;
                                                     every enabled build, hygiene and review gate last passed
                                                     (or was waived) at HEAD; `related-tests.py check` says
                                                     VERIFIED; the branch has commits over its base; churn is
                                                     within budgets.pr_hard_lines. Records the churn through
                                                     `transition.py set-unit --field churn`.
  release.py body --task-dir DIR --unit U [--out F]  the PR body, from brief.json, verdict.json (the acceptance
                                                     ledger and deviations), review.json, the triage (fixed,
                                                     declined, pushed back), the unit's gate results and what
                                                     later units still owe, and the HEAD it describes
                                                     (`Describes head <sha>`). A stacked unit's first line names
                                                     its base. The pr guard refuses `gh pr create` with a body
                                                     missing any REQUIRED section (the repo's template headings,
                                                     params repo.pr.template_sections, come first).
  release.py title --task-dir DIR --unit U           the PR title, `<task> <unit>: <unit title>`; refuses when it
                                                     is over params repo.pr.title_max.

The metadata path (a failed PR metadata check, params repo.pr.metadata_checks, routed by the PR shepherd) applies
`title` and `body` to the open PR with `gh pr edit <n> --title <title> --body-file <pr-body.md>`; the pr guard
checks that edit as it checks `gh pr create`. A push to an already-open PR (the default mode with `pr` set) applies
them the same way in the same session, and unit-run.py refuses to finish a release engineer run while the open PR's
body describes a head other than the PR's.
"""
import argparse
import glob
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
MERGED = ("merged", "reconciled")
GATE_STEPS = ("build", "hygiene", "review")
PASSING = ("pass", "waived")


def repo_pr():
    with open(os.path.join(PLUGIN, "config", "params.json")) as fh:
        return json.load(fh)["repo"].get("pr") or {}


def is_metadata_check(name):
    """Is a check (poll.py's name, `<workflow> / <job>`) one of the repo's PR metadata checks? Those judge the
    PR's title and body, not its code: their failures go to the release engineer, never to triage."""
    return bool(name) and name in (repo_pr().get("metadata_checks") or [])


def bot_authors():
    """Logins (lowercase, no `[bot]` suffix) whose PR comments carry nothing for the orchestrator."""
    return {login_key(a) for a in repo_pr().get("bot_authors") or []}


def login_key(login):
    """GraphQL gives an app's login bare (`vercel`), REST with a suffix (`vercel[bot]`): compare them as one."""
    login = (login or "").strip().lower()
    return login[:-len("[bot]")] if login.endswith("[bot]") else login


# The repo's template headings first (its PR Metadata Gates fail a body without them), then the loop's own.
# The gate table lives under "## Test plan".
OWN = ("## Acceptance ledger", "## Deviations", "## Assumptions", "## Review", "## Triage", "## Still owed by later units")
REQUIRED = tuple(dict.fromkeys([*repo_pr().get("template_sections", []), "## Test plan", *OWN]))


class Refused(Exception):
    pass


def load(path, what):
    try:
        with open(path) as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise Refused(f"no {what}: {path}")
    except ValueError as e:
        raise Refused(f"{what} is not JSON ({path}): {e}")


def git(wt, *argv):
    p = subprocess.run(["git", "-C", wt, *argv], capture_output=True, text=True)
    if p.returncode != 0:
        raise Refused(f"git {' '.join(argv)}: {p.stderr.strip()[:300]}")
    return p.stdout.strip()


def context(task_dir, uid):
    st = load(os.path.join(task_dir, "state.json"), "state.json")
    unit = next((u for u in st["units"] if u["id"] == uid), None)
    if unit is None:
        raise Refused(f"no unit {uid}")
    return st, unit


def parent_of(st, unit):
    """The unmerged depends_on unit this one is stacked on, or None."""
    by_id = {u["id"]: u for u in st["units"]}
    unmerged = [by_id[d] for d in unit.get("depends_on") or [] if d in by_id and by_id[d]["status"] not in MERGED]
    return unmerged[0] if unmerged else None


def enabled_step_gates():
    with open(os.environ.get("DELIVERY_GATES_CONFIG", os.path.join(PLUGIN, "config", "gates.json"))) as fh:
        cfg = json.load(fh)
    names = []
    for step in GATE_STEPS:
        names += [g for g in cfg["steps"].get(step, []) if g in cfg["enabled"] and g not in names]
    return names


def churn(wt, base):
    stat = git(wt, "diff", "--shortstat", "--diff-filter=d", f"{base}...HEAD")
    return sum(int(n) for n in re.findall(r"(\d+) (?:insertion|deletion)", stat))


def cmd_preflight(a):
    st, unit = context(a.task_dir, a.unit)
    wt, base = unit.get("worktree"), unit.get("base")
    if not wt or not os.path.isdir(wt) or not base:
        raise Refused(f"unit {a.unit} has no worktree on disk or no base")
    problems = []
    # Ignored build outputs the repo's pre-push lint scans anyway; a Desktop build during the unit regenerates
    # them after the worktree's bootstrap removed them (ISS-19 U2), so clear them right before the push.
    with open(os.path.join(PLUGIN, "config", "params.json")) as fh:
        for rel in json.load(fh)["repo"].get("bootstrap_remove", []):
            if os.path.isfile(os.path.join(wt, rel)):
                os.remove(os.path.join(wt, rel))
                print(f"removed {rel} (params repo.bootstrap_remove): the pre-push lint scans it")
    if unit["status"] != "merge":
        problems.append(f"unit {a.unit} is at {unit['status']}: a PR opens only at merge")
    head = git(wt, "rev-parse", "HEAD")
    if git(wt, "status", "--porcelain"):
        problems.append("the worktree has uncommitted changes: evidence binds to commits")
    for g in enabled_step_gates():
        rec = (unit.get("gates") or {}).get(g)
        if not rec:
            problems.append(f"gate {g} has no recorded result")
        elif rec.get("result") not in PASSING:
            problems.append(f"gate {g} last recorded {rec.get('result')}")
        elif rec.get("commit") != head:
            problems.append(f"gate {g} passed at {str(rec.get('commit'))[:12]}, not at HEAD {head[:12]}")
    p = subprocess.run([sys.executable, os.path.join(HERE, "related-tests.py"), "check"], cwd=wt,
                       capture_output=True, text=True)
    if p.returncode != 0:
        said = (p.stdout or p.stderr).strip()
        problems.append(f"related-tests.py check: {said.splitlines()[0] if said else f'exit {p.returncode}'}")
    commits = git(wt, "log", "--oneline", f"{base}..HEAD").splitlines()
    if not commits:
        problems.append(f"branch has no commits over its base {base[:12]}: nothing to open a PR for")
    lines = churn(wt, base)
    with open(os.path.join(PLUGIN, "config", "params.json")) as fh:
        hard = json.load(fh)["budgets"]["pr_hard_lines"]
    if lines > hard:
        problems.append(f"churn {lines} lines is over the hard budget of {hard}: split the unit, no PR")
    rec = subprocess.run([sys.executable, os.path.join(HERE, "transition.py"), "set-unit", a.task_dir, "--unit",
                          a.unit, "--field", "churn", "--value", str(lines)], capture_output=True, text=True)
    if rec.returncode != 0:
        problems.append(f"recording churn: {(rec.stdout or rec.stderr).strip()[:300]}")
    for prob in problems:
        print(prob)
    if problems:
        print(f"REFUSED {len(problems)} problem(s): do not push or open the PR")
        return 1
    print(f"OK {a.unit} at {head[:12]}: {len(commits)} commit(s), churn {lines} of {hard} lines (recorded), "
          "gates passed at HEAD, related tests VERIFIED")
    return 0


def cell(text):
    return re.sub(r"\s+", " ", str(text or "")).replace("|", "\\|").strip()


def triage_items(d):
    """{finding id: triage item}, the newest triage first: triage.json, then triage-r<n>.json by round."""
    files = [os.path.join(d, "triage.json")] + sorted(
        glob.glob(os.path.join(d, "triage-r*.json")),
        key=lambda p: -int(re.search(r"-r(\d+)\.json$", p).group(1)) if re.search(r"-r(\d+)\.json$", p) else 0)
    items = {}
    for path in files:
        if os.path.exists(path):
            for it in load(path, os.path.basename(path)).get("items") or []:
                items.setdefault(it["finding"], it)
    return items


def review_findings(d):
    """{finding id: finding} over review.json and every archived round (the newest wins)."""
    out = {}
    for path in [os.path.join(d, "review.json")] + sorted(glob.glob(os.path.join(d, "review-r*.json")), reverse=True):
        if os.path.exists(path):
            for f in load(path, os.path.basename(path)).get("findings") or []:
                out.setdefault(f["id"], f)
    return out


def body(task_dir, uid):
    st, unit = context(task_dir, uid)
    wt = unit.get("worktree")
    head = git(wt, "rev-parse", "HEAD") if wt and os.path.isdir(wt) else unit.get("head")
    if not head:
        raise Refused(f"unit {uid} has no worktree HEAD for the body to describe")
    d = os.path.join(task_dir, "units", uid)
    brief = load(os.path.join(d, "brief.json"), "brief.json")
    verdict = load(os.path.join(d, "verdict.json"), "verdict.json")
    review = load(os.path.join(d, "review.json"), "review.json")
    items = triage_items(d)
    findings = review_findings(d)
    out = []
    parent = parent_of(st, unit)
    if parent:
        out.append(f"Stacked on {parent.get('pr') or parent['id']} (`{parent.get('branch')}`, unit {parent['id']}): "
                   f"this PR's base is `{parent.get('branch')}`; review only its own diff.")
        out.append("")
    n = len(st["units"])
    summary = verdict.get("pr_summary") or {}
    if not (summary.get("why") or "").strip() or not [h for h in summary.get("highlights") or [] if h.strip()]:
        # The plan's one-line unit goal read as noise to reviewers (ISS-1 U4): the implementer writes this.
        raise Refused(f"unit {uid}'s verdict.json has no pr_summary (why, highlights): the implementer writes it "
                      "(agents/implementer.md step 5)")
    out += ["## Summary", "", summary["why"].strip(), ""]
    out += [f"- {h.strip()}" for h in summary["highlights"] if h.strip()]
    focus = [f.strip() for f in summary.get("review_focus") or [] if f.strip()]
    if focus:
        out += ["", "**Review focus:**"] + [f"- {f}" for f in focus]
    out += ["", f"<sub>{st['task_id']} · unit {uid} of {n} · the sections below are the delivery loop's "
                f"record.</sub>", ""]
    impacts = plan_section(st, "API & Data Impacts")
    out += ["## Breaking changes", "",
            "None." if impacts.strip().lower().rstrip(".") in ("", "none") else impacts.strip(), ""]
    flag = plan_section(st, "Feature Flag") or plan_section(st, "UI Feature Flag")
    # The repo's metadata gate counts flag references on any added line, moved code included, and then
    # wants an answer line: `[ui-flag:N/A]` with a justification is the template's own (ISS-14 U2).
    out += ["## UI Feature Flag", "", flag.strip() or ("[ui-flag:N/A] The plan adds no feature flag; any flag "
                                                         "reference in this diff is existing code it moves or edits."), ""]

    crit = verdict.get("criteria") or []
    count = {k: sum(1 for c in crit if c["claim"] == k) for k in ("met", "not_applicable", "not_met")}
    texts = {s.split(":", 1)[0].strip(): s.split(":", 1)[1].strip() if ":" in s else s
             for s in brief.get("acceptance_criteria") or []}
    out += ["## Acceptance ledger", "",
            f"{count['met']} of {len(crit)} met, {count['not_applicable']} not applicable, {count['not_met']} not met.",
            "", "| Criterion | Claim | Evidence |", "|---|---|---|"]
    out += [f"| {c['id']}: {cell(texts.get(c['id'], ''))} | {c['claim']} | {cell(c['evidence'])} |" for c in crit]
    out.append("")

    out += ["## Deviations", ""]
    devs = verdict.get("deviations") or []
    out += [f"- {x['id']} (from {cell(x['from'])}): {cell(x['what'])}. Why: {cell(x['why'])}" for x in devs] or ["None."]
    widen = verdict.get("scope_widenings") or []
    if widen:
        out += ["", "Scope widenings:"] + [f"- `{w['path']}`: {cell(w['reason'])}" for w in widen]
    out.append("")

    ruled = {r["id"]: r for r in review.get("assumptions") or []}
    out += ["## Assumptions", ""]
    out += [f"- {x['id']}: {cell(x['text'])} Review: " +
            (f"**{ruled[x['id']]['claim']}**, {cell(ruled[x['id']]['evidence'])}" if x["id"] in ruled else "not checked")
            for x in verdict.get("assumptions") or []] or ["None."]
    out.append("")

    sev = {s: sum(1 for f in review.get("findings") or [] if f["severity"] == s)
           for s in ("blocking", "high", "medium", "low")}
    kind = {"delta": f"delta review of {str(review.get('commit'))[:12]} over the full review of "
                     f"{str(review.get('prior_commit'))[:12]}",
            "acceptance": f"acceptance re-check of {str(review.get('commit'))[:12]}, unchanged since its full review",
            }.get(review.get("mode"), f"full review of {str(review.get('commit'))[:12]}")
    out += ["## Review", "", f"Verdict: **{review.get('verdict')}** ({kind}, round {review.get('round')}).",
            "Findings at HEAD: " + ", ".join(f"{n} {s}" for s, n in sev.items()) + ".", ""]

    out += ["## Triage", ""]
    groups = {"fix": "Fixed", "decline": "Declined", "duplicate": "Duplicate"}
    for disp, label in groups.items():
        rows = [(fid, it) for fid, it in sorted(items.items()) if it["disposition"] == disp]
        out.append(f"{label}: " + ("none." if not rows else ""))
        for fid, it in rows:
            f = findings.get(fid) or {}
            where = f"{f.get('severity', '?')}, {f.get('file', '?')}" if f else "PR feedback"
            out.append(f"- {fid} ({where}): {cell(f.get('text') or '')} {'Reason: ' + cell(it['reason']) if disp != 'fix' else ''}".rstrip())
    disputes = verdict.get("disputes") or []
    out.append("Pushed back: " + ("none." if not disputes else ""))
    out += [f"- {x['finding']}: {cell(x['reason'])} ({cell(x['evidence'])})" for x in disputes]
    out.append("")

    out += ["## Test plan", "", "The loop's gates at HEAD (related tests, typecheck and lint run inside `quality`); the",
            "acceptance ledger above records each criterion's evidence.", "", "| Gate | Result | Commit |", "|---|---|---|"]
    out += [f"| {g} | {r.get('result')} | {str(r.get('commit'))[:12]} |" for g, r in sorted((unit.get("gates") or {}).items())]
    out.append("")

    later = [u for u in st["units"] if uid in (u.get("depends_on") or []) and u["status"] not in MERGED]
    out += ["## Still owed by later units", ""]
    out += [f"- {u['id']} ({u['status']}): {cell(u['title'])}" for u in later]
    out += [f"- follow-up: {cell(x)}" for x in verdict.get("followups") or []]
    if not later and not verdict.get("followups"):
        out.append("Nothing: no later unit depends on this one.")
    out += ["", f"Describes head `{head}`."]
    return "\n".join(out).rstrip() + "\n"


def body_head(text):
    """The commit a generated PR body says it describes (its `Describes head` line), or None."""
    m = re.search(r"^Describes head `([0-9a-f]{7,40})`\.?$", text or "", re.M)
    return m.group(1) if m else None


def plan_section(st, title):
    """The text under the plan's `## <title>` heading, or "" (no plan file, or no such section)."""
    path = (st.get("plan") or {}).get("path")
    try:
        with open(path) as fh:
            text = fh.read()
    except (OSError, TypeError):
        return ""
    m = re.search(rf"^## {re.escape(title)}\s*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return m.group(1) if m else ""


def title_prefix(st, uid):
    return f"{st['task_id']} {uid}: "


def title_problems(title, st, uid):
    """What a PR title breaks: it starts with `<task> <unit>: ` and fits repo.pr.title_max."""
    limit = repo_pr().get("title_max")
    out = []
    if not (title or "").startswith(title_prefix(st, uid)):
        out.append(f"the PR title must start with {title_prefix(st, uid)!r}")
    if limit and len(title or "") > limit:
        out.append(f"the PR title is {len(title)} characters, over the repo's {limit}: shorten the description, "
                   "keep the prefix")
    return out


def cmd_title(a):
    st, unit = context(a.task_dir, a.unit)
    title = title_prefix(st, a.unit) + unit["title"]
    problems = title_problems(title, st, a.unit)
    if problems:
        raise Refused("; ".join(problems) + f" (unit title: {unit['title']!r})")
    print(title)
    return 0


def body_problems(text, parent_branch=None):
    """What a PR body lacks: a REQUIRED section, or, stacked, a first line naming its base."""
    lines = [line for line in (text or "").splitlines() if line.strip()]
    problems = [f"the PR body has no {s!r} section" for s in REQUIRED if not any(line.strip() == s for line in lines)]
    if parent_branch and not (lines and lines[0].startswith("Stacked on") and parent_branch in lines[0]):
        problems.append(f"a stacked PR's first line must name its base ({parent_branch}): \"Stacked on ...\"")
    return problems


def cmd_body(a):
    text = body(a.task_dir, a.unit)
    if a.out:
        with open(a.out, "w") as fh:
            fh.write(text)
        print(f"wrote {a.out}")
    else:
        sys.stdout.write(text)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("preflight", "body", "title"))
    ap.add_argument("--task-dir", required=True)
    ap.add_argument("--unit", required=True)
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    try:
        return {"preflight": cmd_preflight, "body": cmd_body, "title": cmd_title}[a.cmd](a)
    except Refused as e:
        print(f"REFUSED {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
