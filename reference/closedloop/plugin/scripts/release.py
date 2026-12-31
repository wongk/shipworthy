#!/usr/bin/env python3
"""Opening a unit's pull request: the checks before the push, and the PR body.

Usage:
  release.py preflight --task-dir DIR --unit U       before the push. Refuses (exit 1, one line per problem)
                                                     unless the unit is at merge with its worktree clean;
                                                     every enabled build, hygiene and review gate last passed
                                                     (or was waived) at HEAD; the branch has commits over
                                                     its base; churn is within budgets.pr_hard_lines.
                                                     Records the churn through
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
sys.path.insert(0, HERE)
import amend  # noqa: E402
import clearance  # noqa: E402
import pr_proof  # noqa: E402
import stacking  # noqa: E402
import support  # noqa: E402
from clearance import PASSING  # noqa: E402,F401  what counts as passed is clearance's
from schemas import UNIT_MERGED  # noqa: E402
from support import same_sha  # noqa: E402
# Refused and load are the unit records' reader contract; the PR body reads the review cycle through them.
from unit_records import Refused, accepted_by_review, load, review_findings, triage_by_review  # noqa: E402

PLUGIN = os.path.dirname(HERE)
MERGED = UNIT_MERGED


def repo_pr():
    return support.plugin_params()["repo"].get("pr") or {}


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


parent_of = stacking.pr_parent


def churn(wt, base):
    """Churn as size-budget counts it (patches.churn: deleted files and generated code not counted)."""
    import patches
    generated = support.plugin_params().get("generated_paths") or []
    try:
        return patches.churn(wt, base, generated)[0]
    except RuntimeError as e:
        raise Refused(str(e))


BIOME_EXT = (".ts", ".tsx", ".js", ".jsx", ".json")  # as scripts/gates/quality
BIOME = ["npx", "biome", "check", "--no-errors-on-unmatched"]


def prepush_lint_gap(wt, base, branch):
    """A problem string when Biome fails on files the repo's pre-push hook lints that the quality gate did not.

    The hook lints every file between the branch's remote head and the local head, so a push after a rebase also
    lints what main brought in; quality lints only the unit's own change (ISS-6 U2: preflight passed, and the
    hook refused the push on two Biome errors in a file from main). None when the branch is not on the remote or
    nothing outside the unit's change is lintable."""
    if not branch:
        return None
    p = subprocess.run(["git", "-C", wt, "ls-remote", "origin", f"refs/heads/{branch}"], capture_output=True, text=True)
    remote = (p.stdout.split() or [None])[0] if p.returncode == 0 else None
    if not remote:
        return None
    if subprocess.run(["git", "-C", wt, "cat-file", "-e", f"{remote}^{{commit}}"], capture_output=True).returncode:
        subprocess.run(["git", "-C", wt, "fetch", "-q", "origin", branch], capture_output=True)
    pushed = subprocess.run(["git", "-C", wt, "diff", "--name-only", "--diff-filter=d", f"{remote}..HEAD"],
                            capture_output=True, text=True)
    if pushed.returncode != 0:
        return f"cannot list the files the pre-push hook lints ({remote[:12]}..HEAD): {pushed.stderr.strip()[:200]}"
    own = set(git(wt, "diff", "--name-only", "--diff-filter=d", f"{base}...HEAD").splitlines())
    extra = [f for f in pushed.stdout.splitlines()
             if f not in own and f.endswith(BIOME_EXT) and os.path.isfile(os.path.join(wt, f))]
    if not extra:
        return None
    lint = subprocess.run([*BIOME, *extra], cwd=wt,
                          capture_output=True, text=True)
    if lint.returncode == 0:
        return None
    failing = [f for f in extra if f in lint.stdout + lint.stderr] or extra
    return (f"the repo's pre-push hook lints {len(extra)} file(s) the unit did not change (main's, since the last "
            f"push), and Biome fails on {', '.join(failing[:5])}: the push will be refused. main is red there: an "
            "inbox item for the operator, or a fix recorded as a scope widening; never --no-verify")


def cmd_preflight(a):
    st, unit = context(a.task_dir, a.unit)
    wt, base = unit.get("worktree"), unit.get("base")
    if not wt or not os.path.isdir(wt) or not base:
        raise Refused(f"unit {a.unit} has no worktree on disk or no base")
    problems = []
    # Ignored build outputs the repo's pre-push lint scans anyway; a Desktop build during the unit regenerates
    # them after the worktree's bootstrap removed them (ISS-11 U2), so clear them right before the push.
    for rel in support.plugin_params()["repo"].get("bootstrap_remove", []):
        if os.path.isfile(os.path.join(wt, rel)):
            os.remove(os.path.join(wt, rel))
            print(f"removed {rel} (params repo.bootstrap_remove): the pre-push lint scans it")
    if unit["status"] != "merge":
        problems.append(f"unit {a.unit} is at {unit['status']}: a PR opens only at merge")
    head = git(wt, "rev-parse", "HEAD")
    if git(wt, "status", "--porcelain"):
        problems.append("the worktree has uncommitted changes: evidence binds to commits")
    gate_problems, deferred = clearance.problems(unit, head)
    for g in deferred:
        print(f"gate {g}: enabled after this unit passed its steps at HEAD; it runs on the next commit")
    problems += gate_problems
    gap = prepush_lint_gap(wt, base, unit.get("branch"))
    if gap:
        problems.append(gap)
    commits = git(wt, "log", "--oneline", f"{base}..HEAD").splitlines()
    if not commits:
        problems.append(f"branch has no commits over its base {base[:12]}: nothing to open a PR for")
    lines = churn(wt, base)
    hard = support.plugin_params()["budgets"]["pr_hard_lines"]
    allowed = clearance.waiver_for(st, "size-budget", a.unit, head)
    if lines > hard and allowed:  # ISS-19 U2: approved, and still refused here
        print(f"churn {lines} lines is over the hard cap of {hard}, which {allowed.get('by')} waived")
    elif lines > hard:
        problems.append(f"churn {lines} lines is over the hard cap of {hard}: split the unit, no PR")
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
          "gates passed at HEAD")
    return 0


def cell(text):
    return re.sub(r"\s+", " ", str(text or "")).replace("|", "\\|").strip()


DESCRIPTION_FIX = re.compile(r"\s*pr_summary\.(why|highlights|review_focus|breaking_changes)\b")


def description_field(item):
    """The pr_summary field a triage item's `fix` rewrites in the PR's description, no commit; None for any other."""
    m = DESCRIPTION_FIX.match(str(item.get("evidence") or "")) if item.get("disposition") == "fix" else None
    return m.group(1) if m else None


def description_problems(d, item, live, reply=None):
    """Why a description fix is not made, or not shown. d: the unit's record dir; live: the PR's body on GitHub;
    reply: the answer's text, None for a resolution. An implementer summary run took the ruling, the live body holds
    all the field now says, and the reply quotes an entry of it, so the reader sees what changed."""
    def flat(text):
        return " ".join(str(text or "").split())
    field, fid = description_field(item), item["finding"]
    runs = [load(p, os.path.basename(p)) for p in glob.glob(os.path.join(d, "runs", "implementer-summary-*.meta.json"))]
    # A run recorded before `description_fixes` was kept names no findings.
    if not any(fid in r.get("description_fixes", [fid]) for r in runs):
        return [f"{fid} is a fix to the PR's description, and no implementer summary run has made it"]
    value = (load(os.path.join(d, "verdict.json"), "verdict.json").get("pr_summary") or {}).get(field)
    entries = [flat(e) for e in (value if isinstance(value, list) else [value]) if flat(e)]
    if not entries:
        return [f"{fid}: verdict.json pr_summary.{field} is empty"]
    if any(e not in flat(live) for e in entries):
        return [f"{fid}: the PR's body on GitHub does not hold verdict.json's pr_summary.{field}: run the release "
                "engineer's metadata mode first"]
    if reply is not None and not any(e in flat(reply) for e in entries):
        return [f"the reply on {fid} quotes nothing the description now says: quote the new pr_summary.{field} entry "
                "verbatim"]
    return []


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
    items = triage_by_review(d)
    for key, it in accepted_by_review(d).items():
        items.setdefault(key, {"finding": key[1], "disposition": "fix", "reason": "", "evidence": "",
                               "round": it.get("round")})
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
        # The plan's one-line unit goal read as noise to reviewers (ISS-5 U4): the implementer writes this.
        raise Refused(f"unit {uid}'s verdict.json has no pr_summary (why, highlights): the implementer writes it "
                      "(agents/implementer.md step 5)")
    out += ["## Summary", "", summary["why"].strip(), ""]
    out += [f"- {h.strip()}" for h in summary["highlights"] if h.strip()]
    focus = [f.strip() for f in summary.get("review_focus") or [] if f.strip()]
    if focus:
        out += ["", "**Review focus:**"] + [f"- {f}" for f in focus]
    out += ["", f"<sub>{st['task_id']} · unit {uid} of {n} · the sections below are the delivery loop's "
                f"record.</sub>", ""]
    # The unit's own contract changes: the plan's section is the whole task's, and a unit's PR listed other units'
    # changes (ISS-6 U1, a reviewer's thread). The plan's section stands in only for a one-unit task.
    own = summary.get("breaking_changes")
    if own is not None:
        impacts = own
    elif n == 1:
        impacts = plan_section(st, task_dir, "API & Data Impacts")
    else:
        impacts = ("Not recorded for this unit (its verdict has no pr_summary.breaking_changes); the plan's API & Data "
                   "Impacts section covers the whole task, not this PR.")
    out += ["## Breaking changes", "",
            "None." if impacts.strip().lower().rstrip(".") in ("", "none") else impacts.strip(), ""]
    flag = plan_section(st, task_dir, "Feature Flag") or plan_section(st, task_dir, "UI Feature Flag")
    # The repo's metadata gate counts flag references on any added line, moved code included, and then
    # wants an answer line: `[ui-flag:N/A]` with a justification is the template's own (ISS-13 U2).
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
    amended = amend.rulings(task_dir)
    if amended:
        out += ["Requirements the operator changed after planning (the criteria above may quote the older text):", ""]
        out += [f"- {r['issue']}: \"{cell(e['old'])}\" is now \"{cell(e['new'])}\"" for r in amended for e in r["edits"]]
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
            "acceptance": f"acceptance re-check of {str(review.get('commit'))[:12]}, unchanged since the review it returns from",
            }.get(review.get("mode"), f"full review of {str(review.get('commit'))[:12]}")
    out += ["## Review", "", f"Verdict: **{review.get('verdict')}** ({kind}, round {review.get('round')}).",
            "Findings at HEAD: " + ", ".join(f"{n} {s}" for s, n in sev.items()) + ".", ""]

    out += ["## Triage", ""]
    # Fixed: triage's fix rulings and the implementer's accepts. Pushed back: triage's push_back rulings (it upheld
    # the implementer's contest) and the verdict's disputes.
    groups = {"fix": "Fixed", "decline": "Declined", "duplicate": "Duplicate", "push_back": "Pushed back"}
    rounds = len({key[0] for key in items})
    disputes = verdict.get("disputes") or []
    for disp, label in groups.items():
        rows = sorted(((it.get("round") or 0, fid, key, it) for key, it in items.items()
                       for fid in [key[1]] if it["disposition"] == disp), key=lambda r: (r[0], r[1]))
        extra = disputes if disp == "push_back" else []
        out.append(f"{label}: " + ("none." if not rows and not extra else ""))
        for rnd, fid, key, it in rows:
            f = findings.get(key) or (findings.get((review.get("commit"), fid)) if key[0] is None else None) or {}
            where = f"{f.get('severity', '?')}, {f.get('file', '?')}" if f else "PR feedback"
            name = f"{fid} (round {rnd})" if rounds > 1 else fid
            out.append(f"- {name} ({where}): {cell(f.get('text') or '')} {'Reason: ' + cell(it['reason']) if disp != 'fix' else ''}".rstrip())
        out += [f"- {x['finding']}: {cell(x['reason'])} ({cell(x['evidence'])})" for x in extra]
    out.append("")

    e2e = e2e_evidence(task_dir, uid)
    # The repo's test proof ends the section; its lines do not count toward the cap test_plan fits.
    proof = pr_proof.carried(task_dir, uid, unit["worktree"], head)
    out += ["## Test plan", ""] + test_plan(unit.get("gates") or {}, e2e, head) + ([""] + [proof] if proof else []) + [""]

    later = [u for u in st["units"] if uid in (u.get("depends_on") or []) and u["status"] not in MERGED]
    out += ["## Still owed by later units", ""]
    out += [f"- {u['id']} ({u['status']}): {cell(u['title'])}" for u in later]
    out += [f"- follow-up: {cell(x)}{since_run(x, e2e)}" for x in verdict.get("followups") or []]
    if not later and not verdict.get("followups"):
        out.append("Nothing: no later unit depends on this one.")
    out += ["", f"Describes head `{head}`."]
    return "\n".join(out).rstrip() + "\n"


# The repo's PR Metadata Gates cap "## Test plan" at 20 lines, blank edges trimmed (ISS-6 #17: 26).
TEST_PLAN_MAX_LINES = 20


def test_plan(gates, e2e, head):
    """The Test plan's lines: the gates on one line when all pass, then one line per e2e spec, folded to fit."""
    passing = sorted(g for g, r in gates.items() if r.get("result") == "pass")
    other = sorted((g, r) for g, r in gates.items() if r.get("result") != "pass")
    commits = sorted({str(r.get("commit"))[:12] for r in gates.values() if r.get("commit")})
    at = f" at `{commits[0]}`" if len(commits) == 1 else ""
    lines = ["The loop's gates (tests, typecheck and lint run inside `quality`); the acceptance ledger above "
             "records each criterion's evidence.", ""]
    if passing:
        lines.append(f"Gates{at}: {'all ' if not other else ''}{len(passing)} pass ({', '.join(passing)}).")
    lines += [f"- {g}: **{r.get('result')}** at {str(r.get('commit'))[:12]}"
              + (f" ({str(r.get('detail'))[:160]})" if r.get("result") == "waived" and r.get("detail") else "")
              for g, r in other]

    def row(r):
        return (f"- `{r['spec']}`{' `' + r['test'] + '`' if r.get('test') else ''}: {cell(r['line'])} at "
                f"{r['commit'][:12]}{'' if same_sha(r['commit'], head) else ' (before later commits)'}"
                + (f" ({r['kind']})" if r.get("kind") else ""))
    if not e2e:
        return lines
    lines += ["", "End-to-end specs run locally (`scripts/e2e-proof.py`):"]
    rows = [row(r) for r in e2e]
    room = TEST_PLAN_MAX_LINES - len(lines)
    if len(rows) <= room:
        return lines + rows
    # Fold the clean passes at HEAD into one line; failures, specs not run and older runs keep their own lines.
    clean = [r for r in e2e if not r.get("failed") and r.get("passed") and not r.get("not_run") and not r.get("kind")
             and same_sha(r["commit"], head)]
    rest = [row(r) for r in e2e if r not in clean]
    folded = ([f"- passed at {head[:12]}: " + ", ".join(f"`{r['spec']}`" for r in clean)] if clean else []) + rest
    if len(folded) <= room:
        return lines + folded
    return lines + folded[:room - 1] + [f"- and {len(folded) - room + 1} more in units/<unit>/e2e-runs.json"]


def e2e_evidence(task_dir, uid):
    """The unit's recorded end-to-end runs: `e2e-proof.py --record-run` (e2e-runs.json) and its fail-proofs
    (e2e-proofs/*.json, the unmutated run), oldest first; the latest per spec and test."""
    udir = os.path.join(task_dir, "units", uid)
    rows = []
    try:
        with open(os.path.join(udir, "e2e-runs.json")) as fh:
            rows += [dict(r) for r in json.load(fh).get("runs") or []]
    except (OSError, ValueError):
        pass
    for path in sorted(glob.glob(os.path.join(udir, "e2e-proofs", "*.json"))):
        try:
            with open(path) as fh:
                p = json.load(fh)
        except (OSError, ValueError):
            continue
        b = p.get("before") or [0, 0, ""]
        rows.append({"spec": p.get("test_file"), "test": p.get("test_name"), "commit": p.get("commit") or "",
                     "line": b[2] if len(b) > 2 else f"{b[0]} passed", "at": p.get("at") or "",
                     "kind": "fail-proof: fails when its code is broken"})
    latest = {}
    for r in sorted((r for r in rows if r.get("spec")), key=lambda r: r.get("at") or ""):
        latest[(r["spec"], r.get("test"))] = r
    return list(latest.values())


def since_run(followup, e2e):
    """A note on a follow-up that names a spec the unit has since run (ISS-6: a stale 'was not run' line)."""
    hits = [r for r in e2e if r["spec"] and r["spec"] in followup]
    return "".join(f" (since run: {cell(r['line'])} at {r['commit'][:12]})" for r in hits)


def body_head(text):
    """The commit a generated PR body says it describes (its `Describes head` line), or None."""
    m = re.search(r"^Describes head `([0-9a-f]{7,40})`\.?$", text or "", re.M)
    return m.group(1) if m else None


def plan_section(st, task_dir, title):
    """The text under the plan's `## <title>` heading, or "" (no plan to read, or no such section)."""
    import plan
    try:
        text = plan.task_plan(st, task_dir)[0]
    except (OSError, RuntimeError, ValueError, plan.Unreadable):
        return ""
    return "\n".join(plan.section(text, title) or [])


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
