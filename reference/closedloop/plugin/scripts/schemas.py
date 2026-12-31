"""Schemas and closed vocabularies for delivery state, briefs and verdicts.

A spec is one of:
  "str" "int" "bool" "sha" "path" "glob" "time"   scalar types
  "enum:a|b|c"                                    one of the listed values
  [spec]                                         a list of spec
  {"key": spec, ...}                             an object; every key required
  {"key?": spec, ...}                            a key ending in "?" may be absent (added after files existed)
  {"*": spec}                                    a map of any keys to spec
A trailing "?" on a scalar or enum spec ("sha?") also allows null.
  Nullable(spec)                                 an object (or any spec) that may also be null
"""
import re


class Nullable:
    """A spec that also allows null: Nullable({"holder": "str"}) is an object or null."""

    def __init__(self, spec):
        self.spec = spec

TRACKS = ("fix", "change", "capability", "operate")
TASK_STAGES = ("intake", "requirements", "plan", "units", "close", "closed", "investigate")
TASK_STATUSES = ("active", "parked", "abandoned")
UNIT_STATUSES = ("planned", "build", "hygiene", "review", "triage", "rework", "polish", "merge",
                 "merged", "reconciled", "parked", "abandoned", "superseded")
# Unit status groups: merged (its change is on the default branch), terminal (nothing more happens to it), and
# closed (either: its branch is no one's base).
UNIT_MERGED = ("merged", "reconciled")
UNIT_TERMINAL = ("reconciled", "abandoned", "superseded")
UNIT_CLOSED = ("merged", "reconciled", "abandoned", "superseded")
GATE_RESULTS = ("pass", "fail", "uncomputable", "waived", "skipped")  # skipped: a conditional gate's trigger was absent
VERDICT_STATUSES = ("done", "partial", "blocked", "needs_decision")
ROLES = ("orchestrator", "architect", "architecture-critic", "requirements-analyst", "requirements-critic", "planner",
         "plan-critic", "test-engineer",
         "implementer", "reviewer", "security-reviewer", "triage", "pr-shepherd",
         "release-engineer", "ops-investigator", "explorer")


def enum(values, nullable=False):
    return "enum:" + "|".join(values) + ("?" if nullable else "")


GATE = {"result": enum(GATE_RESULTS), "commit": "sha?", "at": "time", "detail": "str"}

UNIT = {
    "id": "str", "title": "str", "status": enum(UNIT_STATUSES), "depends_on": ["str"],
    "parked_from": enum(UNIT_STATUSES, nullable=True),
    "branch": "str?", "worktree": "str?", "pr": "str?",
    "base": "sha?", "head": "sha?", "reviewed_patch": "str?", "merge_commit": "sha?",
    "churn": "int", "rework_rounds": "int", "gates": {"*": GATE},
    # Set by `transition.py plan-revised` on planned units and on one a gate returned to the planner;
    # cleared when the unit next moves on a brief written from the current plan version.
    "rebrief_needed?": "bool",
    # Set with `set-unit --field stacked_on` when the operator approves stacking: the unit may start once
    # this dependency's PR is open (status merge), and its PR stacks on that unit's branch.
    "stacked_on?": "str",
    # Set by `add-unit --split-from U`: this unit was cut out of U, whose built work stands at `commit` over `base`.
    "split_from?": {"unit": "str", "commit": "sha", "base": "sha"},
}

# Concurrency fields of the task and workstream records (spec: State model). `lease` and `in_flight` are null at
# rest. Records written before them carry none of the three until `transition.py migrate` backfills them; a
# mutating command refuses such a record and names that command.
LEASE = {"holder": "str", "taken_at": "time", "expires_at": "time"}
IN_FLIGHT = {"event": "str", "transition": "str", "started_at": "time", "detail?": {"*": "str?"}}
CONCURRENCY = {"version": "int", "lease": Nullable(LEASE), "in_flight": Nullable(IN_FLIGHT)}

TASK = {
    "schema_version": "int",
    "version?": "int", "lease?": Nullable(LEASE), "in_flight?": Nullable(IN_FLIGHT),
    # Event ids already processed (newest last, bounded): a repeated event is answered, not applied twice.
    "events?": ["str"], "task_id": "str", "repo_root": "str", "source": ["str"],
    "track": enum(TRACKS), "track_floor": enum(TRACKS),
    "stage": enum(TASK_STAGES), "status": enum(TASK_STATUSES),
    "records_relied_on": ["str"], "units": [UNIT],
    "plan": {"path": "str?", "slug": "str?", "version": "int?", "sha256": "str?"},
    "stage_gates": {"*": GATE},
    "scope_widenings": [{"unit": "str", "path": "path", "reason": "str"}],
    "open_questions": "int",
    "approvals": [{"what": "str", "by": "str", "at": "time"}],
    "waivers": [{"gate": "str", "unit": "str?", "by": "str", "reason": "str", "at": "time", "commit?": "sha?",
                 "review_commit?": "sha?",
                 "paths?": ["path"],  # a granted scope-check contest: the widened files triage ruled on
                 # critic-clear: the critic's findings it answers (sha256 of findings.json), or every later plan
                 "critic_findings?": "str", "standing?": "bool"}],
    "turns_used": "int",
    "history": [{"at": "time", "unit": "str?", "from": "str", "to": "str", "gates": {"*": "str"},
                 # transition.py human-merged: the human merged the PR before the loop's merge route reached it
                 "human_merge?": {"by": "str", "merge_commit": "sha", "unreviewed": ["str"], "reason": "str"}}],
}

BRIEF = {
    "task_id": "str", "unit_id": "str", "role": enum(ROLES), "track": enum(TRACKS),
    "goal": "str", "base_commit": "sha", "acceptance_criteria": ["str"],
    "read_first": ["path"], "files_in_scope": ["glob"], "out_of_scope": ["str"],
    "constraints": ["str"], "output_skeleton": "str",
    # The plan version the brief was written from; once state.json records a plan version, a unit leaves
    # planned only on a brief whose plan_version equals it.
    "plan_version?": "int?",
    # Revision 5.1: what the test engineer writes before the implementer builds (`unit-run.py role --role
    # test-engineer --mode first`): a bug reproduction, contract tests at an integration point, authorization rules,
    # business logic the planner marks complex. From the plan unit's **Tests first** field; a Fix brief's bug.
    "tests_first?": ["str"],
}

VERDICT = {
    "task_id": "str", "unit_id": "str", "status": enum(VERDICT_STATUSES), "commit": "sha",
    "summary": "str",
    # The PR's Summary, for a human reviewer (release.py body): the problem, the highlights, where to look.
    "pr_summary?": {"why": "str", "highlights": ["str"], "review_focus?": ["str"], "breaking_changes?": "str?"},
    # A not_applicable row records why the criterion does not apply in `reason` (rows written before Revision
    # 5.1 carry it in `evidence`).
    "criteria": [{"id": "str", "claim": "enum:met|not_met|not_applicable", "evidence": "str", "reason?": "str"}],
    "deviations": [{"id": "str", "from": "str", "what": "str", "why": "str"}],
    "scope_widenings": [{"path": "path", "reason": "str", "source?": "str?"}],
    "test_edits": [{"file": "path", "reason": "str", "criterion": "str", "retire?": "bool?"}],
    "assumptions": [{"id": "str", "text": "str", "impact": "enum:low|material"}],
    "questions": [{"id": "str", "trigger": "str", "text": "str", "options": ["str"],
                   "recommendation": "str"}],
    "disputes": [{"finding": "str", "reason": "str", "evidence": "str"}],
    "followups": ["str"],
}

FINDING_KINDS = ("remaining_caller", "unit_order", "size", "criteria_coverage", "missing_veto",
                 "hidden_tradeoff", "record_conflict", "second_mechanism", "missed_prior_art",
                 "ungrounded_claim", "false_assumption", "scope", "other")

FINDINGS = {
    "task_id": "str", "plan": "str", "plan_sha256": "str", "summary": "str",
    "findings": [{"id": "str", "grade": "enum:blocking|should_fix|note", "kind": enum(FINDING_KINDS),
                  "where": "str", "text": "str", "evidence": ["str"]}],
    "assumptions?": [{"id": "str", "claim": "enum:holds|false|unproven", "evidence": "str"}],
}

# The escalation policy (Revision 5.1, Human touchpoints): one table governs when work stops for the human, and every
# role defers to it. A question in a verdict names the row it falls under (`trigger`); only `blocking` rows may be
# asked. The rest are decided by the role and logged as assumptions. references/escalation.md holds the table.
ESCALATION_POLICY = (
    ("harm", "blocking", "Possible data loss, a privacy or security impact, or scale beyond the production profile"),
    ("money", "blocking", "Money: what a customer is charged, refunded or entitled to"),
    ("business_semantics", "blocking", "Business semantics the requirement leaves open, where the options differ in "
                                       "what users can do and the choice is costly to reverse"),
    ("contract", "blocking", "A change to a public contract, conflicting sources of truth, or contradiction of the "
                             "approved architecture or a decision record"),
    ("cheap_detail", "assumption", "A user-visible detail that is cheap to change later, such as wording, a default "
                                   "or an ordering: listed for veto in the scope summary or the pull request"),
    ("other", "assumption", "Anything else: decided by the role and written to the assumptions log"),
)
# Revision 4's trigger names, each still a blocking question under the row it became.
LEGACY_TRIGGERS = {"data_loss": "harm", "privacy": "harm", "security": "harm", "requirement_gap": "business_semantics",
                   "public_contract": "contract", "conflict": "contract", "approved_record": "contract",
                   "copy": "cheap_detail"}
# What a question's `trigger` may hold: a policy row, or a Revision 4 name read as its row. question_problems says
# which of these may be asked.
TRIGGER_NAMES = tuple(r for r, _, _ in ESCALATION_POLICY) + tuple(LEGACY_TRIGGERS)


def escalation_row(trigger):
    """(row id, handling) of the escalation policy row a question's trigger names, or (None, None)."""
    t = (trigger or "").strip()
    t = LEGACY_TRIGGERS.get(t, t)
    for rid, handling, _ in ESCALATION_POLICY:
        if t == rid:
            return rid, handling
    return None, None


def question_problems(doc):
    """Why a verdict's questions do not each name a blocking row of the escalation policy ([] when they do)."""
    out = []
    for q in (doc or {}).get("questions") or []:
        rid, handling = escalation_row(q.get("trigger"))
        if rid is None:
            out.append(f"question {q.get('id')}: trigger {q.get('trigger')!r} names no row of the escalation policy "
                       f"({', '.join(r for r, _, _ in ESCALATION_POLICY)})")
        elif handling != "blocking":
            out.append(f"question {q.get('id')}: row {rid!r} is decided by the role, not asked: record it as an "
                       "assumption")
    return out


CHECKLIST_KEYS = ("outcome", "actors", "flows", "states", "data", "tenancy", "platforms", "limits",
                  "errors", "copy", "accessibility", "rollout", "compatibility", "code", "dependencies",
                  "scope")

READINESS = {
    "task_id": "str", "mode": "enum:author|review", "base_commit": "sha",
    "sources": [{"slug": "str", "version": "int", "file": "str"}],
    "summary": "str",
    "issues": [{"key": "str", "title": "str", "file": "path", "action": "enum:create|update|unchanged",
                "ready": "bool", "blocked_by": ["str"],
                "checklist": {k: "enum:ok|filled|na|gap" for k in CHECKLIST_KEYS}}],
    "coverage": [{"source": "str", "issues": ["str"]}],
    "gaps": [{"id": "str", "issue": "str", "dimension": "str", "text": "str", "evidence": ["str"],
              "resolution": "enum:fill|assumption|question", "ref": "str"}],
    "assumptions": [{"issue": "str", "id": "str", "user_impact": "str", "basis": "str",
                     "impact": "enum:high|low"}],
    "questions": [{"id": "str", "issue": "str", "trigger": enum(TRIGGER_NAMES), "text": "str",
                   "why": "str", "options": ["str"], "recommendation": "str", "default": "str",
                   "blocks": ["str"], "answer": "str?"}],
}

PROOFS = {
    "task_id": "str", "unit_id": "str", "commit": "sha",
    "proofs": [{"test_file": "path", "test_name": "str", "command": "str",
                "mutation": {"file": "path", "original": "str", "replacement": "str"},
                "observed_pass": "str", "observed_fail": "str",
                # An end-to-end spec the local lane cannot run (it cannot sign in, say): the name of a vitest
                # proof in this file with the same mutation, and why the spec cannot run here.
                "covered_by?": "str?", "not_run_because?": "str?"}],
}

REVIEW_SEVERITIES = ("blocking", "high", "medium", "low")

REVIEW = {
    "task_id": "str", "unit_id": "str", "round": "int", "commit": "sha", "base": "sha",
    # The verbatim hash of the reviewed patch (scripts/patches.py hash). A review written before Revision 5.1
    # carries a `patch_id` instead; it is never compared with a hash (review-coverage binds it by commit and base).
    "patch_hash?": "str", "patch_id?": "str",
    "cr_dir": "str", "verdict": "enum:approve|changes_requested",
    "mode": "enum:full|delta|acceptance", "prior_commit": "sha?",
    # A review carried over a rebase that left the change identical: the commit and base it was written for.
    "carried_from?": "sha?", "carried_base?": "sha?",
    # A delta over a review from before a rebase: the base prior_commit was reviewed on.
    "prior_base?": "sha?",
    # Read by nothing since base-drift was removed (config/trials.json); reviews written before then carry it.
    "depends_on?": ["path"],
    # A not_applicable row the reviewer confirms but that removes behavior an approved criterion promised: a
    # dropped requirement, which needs the human's recorded approval (acceptance-reconcile).
    "criteria": [{"id": "str", "claim": "enum:met|not_met|not_applicable", "evidence": "str",
                  "drops_requirement?": "bool"}],
    "assumptions?": [{"id": "str", "claim": "enum:holds|false|unproven", "evidence": "str"}],
    "findings": [{"id": "str", "severity": enum(REVIEW_SEVERITIES), "file": "str", "line": "int?",
                  "text": "str", "source": "str"}],
    # After a rework: the reviewer's confirmation of each blocking finding of the previous round that was routed
    # to fix (accepted by the implementer or ruled fix by triage), by its id in that round ("r1:F-2").
    "resolutions?": [{"finding": "str", "resolved": "bool", "evidence": "str"}],
}

# Triage rules on findings: fix, push back (the finding is factually wrong), decline (real, not worth the cost) or
# duplicate. Under the accept/contest contract (units/<U>/responses.json) it rules only on contested findings; a
# triage.json written before Revision 5.1 has one item per finding and never `push_back`.
TRIAGE = {
    "task_id": "str", "unit_id": "str", "round": "int", "review_commit": "sha",
    "items": [{"finding": "str", "disposition": "enum:fix|push_back|decline|duplicate", "reason": "str",
               "evidence": "str", "late?": "bool"}],
}

# The implementer's answer to each finding of a review: accept it (it goes to the rework or polish brief) or contest
# it with a reason and evidence (triage rules on it). Written by the implementer in mode `respond`.
RESPONSES = {
    "task_id": "str", "unit_id": "str", "round": "int", "review_commit": "sha",
    "items": [{"finding": "str", "response": "enum:accept|contest", "reason": "str", "evidence": "str"}],
}

# The reviewer's answer to triage's push-back on a blocking finding (mode `rebuttal`): it withdraws the finding, or
# upholds it, which takes it to the human.
REBUTTALS = {
    "task_id": "str", "unit_id": "str", "round": "int", "review_commit": "sha",
    "items": [{"finding": "str", "ruling": "enum:withdrawn|upheld", "reason": "str"}],
}

# A role's contest of a judgment gate that failed on its output (gates.json `contestable`): its claim that the gate
# misjudges this change, with evidence. Written by the implementer or the test engineer; triage rules on it.
GATE_CONTESTS = {
    "task_id": "str", "unit_id": "str",
    "items": [{"gate": "str", "commit": "sha", "claim": "str", "evidence": "str"}],
}

# Triage's ruling on each gate contest at a commit (unit-run.py role --role triage --mode contest). A grant becomes a
# waiver bound to that commit (transition.py grant-contest; scope-check's also names the widened files it covers later);
# an upheld gate stands.
GATE_RULINGS = {
    "task_id": "str", "unit_id": "str",
    "items": [{"gate": "str", "commit": "sha", "ruling": "enum:grant|uphold", "reason": "str"}],
}

DIGEST_KINDS = ("escalation", "action", "requirement", "scope", "record", "outline", "pr_event", "sampling")

# One item awaiting the operator, in the question digest (scripts/question-digest.py). Facts are conclusions in
# plain words, never file paths or code; the recommended option is listed first. title and blocks are its line in the
# session's list (scripts/needs_you.py). An `action` is something only the operator can do: no options.
DIGEST = {
    "id": "str", "task_id": "str", "kind": enum(DIGEST_KINDS), "subject": "str", "question": "str",
    "facts": ["str"], "options": [{"label": "str", "cost": "str"}], "recommendation": "str",
    "default": "str", "title?": "str", "blocks?": "str",
}

# What poll.py reports. units/<unit>/pr-threads.json: GitHub's threads and reviews (refreshed by poll.py and
# unit-run.py) and the PR shepherd's findings (kept across refreshes), one item each for triage.
POLL_KINDS = ("thread", "review", "comment", "ci_failure", "ci_recovered", "conflict", "queue_ejected", "merged")
PR_FINDING = {"id": "str", "kind": "enum:thread|review|comment|ci_failure", "source": "enum:pr|ci",
              "severity": enum(REVIEW_SEVERITIES), "file": "str?", "line": "int?", "text": "str",
              "thread": "str?", "comment": "int?", "event": "str", "at": "sha"}
PR_THREADS = {
    "pr": "str", "head": "sha", "fetched_at": "time",
    "threads": [{"id": "str", "path": "str", "line": "int?", "isResolved": "bool",
                 "comments": [{"author": "str?", "body": "str", "databaseId": "int"}]}],
    "reviews": [{"author": "str?", "state": "str", "body": "str", "databaseId": "int"}],
    "findings": [PR_FINDING],
}
CI_VERDICTS = ("regression", "flake", "pre_existing", "infra")
SHEPHERD = {
    "task_id": "str", "unit_id": "str", "pr": "str", "mode": "enum:route|close", "events_file": "str?",
    "events": [{"kind": enum(POLL_KINDS), "id": "str", "route": "enum:finding|ci|metadata|orchestrator|noise",
                "ref": "str?", "note": "str"}],
    "ci": [{"event": "str", "check": "str", "run_id": "str?", "head": "sha", "file": "str", "command": "str",
            "verdict": enum(CI_VERDICTS), "evidence": "str", "finding": "str?"}],
    "escalations": [{"event": "str", "kind": "enum:conflict|queue_ejected|merged|ci_infra|other", "text": "str"}],
    "replies": [{"finding": "str", "thread": "str?", "in_reply_to": "int", "reply_id": "int?",
                 "verified_in_reply_to": "int?", "disposition": "enum:fix|decline|duplicate", "cites": "str",
                 "body": "str", "resolved": "bool"}],
}

# The PRD-level architecture step (scripts/arch-run.py, references/architecture.md).
ARCH_FINDING_KINDS = ("wrong_classification", "false_mechanism_claim", "missed_mechanism", "ungrounded_claim",
                      "strawman_option", "missing_option", "unsupported_recommendation", "requirement_gap",
                      "missing_spike", "false_assumption", "product_relitigated", "other")
ARCH_VERDICT = {
    "prd": "str", "classification": "enum:fit|investigation", "status": "enum:done|needs_decision",
    "base_commit": "sha", "summary": "str", "assumptions": ["str"],
    "questions": [{"id": "str", "question": "str", "options": [{"label": "str", "cost": "str"}],
                   "recommendation": "str", "default": "str"}],
    "disputes?": [{"finding": "str", "evidence": "str"}],
}
ARCH_FINDINGS = {
    "prd": "str", "architecture": "str", "architecture_sha256": "str", "summary": "str",
    "classification_agrees": "bool",
    "findings": [{"id": "str", "grade": "enum:blocking|should_fix|note", "kind": enum(ARCH_FINDING_KINDS),
                  "where": "str", "text": "str", "evidence": ["str"]}],
    "mechanisms": [{"id": "str", "claim": "enum:holds|false|unproven", "evidence": "str"}],
    "assumptions": [{"id": "str", "claim": "enum:holds|false|unproven", "evidence": "str"}],
}

# Revision 5.1 chunk 4, the requirements critic (agents/requirements-critic.md, references/requirements-critique.md).
# expected.json is written blind, from the source documents alone; findings.json compares it with the analyst's
# issues; reconcile.json closes the task, one row per numbered requirement.
SCENARIO_DIMENSIONS = ("scale", "concurrency", "change_during_operation", "permission_change", "data_sensitivity",
                       "partial_failure", "expiry_cleanup")
REQ_EXPECTED = {
    "task_id": "str", "sources": [{"slug": "str", "version": "int", "file": "str", "sha256": "str"}],
    "requirements": [{"id": "str", "source": "str", "quote": "str"}],
    "scenarios": [{"id": "str", "dimension": enum(SCENARIO_DIMENSIONS), "requirements": ["str"], "text": "str"}],
    "not_applicable": {"*": "str"},
}
REQ_FINDING_KINDS = ("missing_scenario", "missing_requirement", "contradiction", "untestable", "unmapped",
                     "scope", "other")
REQ_FINDINGS = {
    "task_id": "str", "readiness_sha256": "str", "summary": "str",
    "trace": [{"requirement": "str", "issues": ["str"], "criteria": ["str"], "out_of_scope?": "str"}],
    "findings": [{"id": "str", "grade": "enum:blocking|should_fix|note", "kind": enum(REQ_FINDING_KINDS),
                  "dimension": "str", "requirement": "str?", "scenario": "str?", "issue": "str", "text": "str",
                  "evidence": ["str"]}],
}
# At a PRD's close each evidence entry also names its issue (the unit is then one of that issue's, or the PR that
# delivered it), and a dropped row recommends dropping it or building it.
REQ_RECONCILE = {
    "task_id": "str", "summary": "str",
    "rows": [{"requirement": "str", "status": "enum:met|dropped|out_of_scope",
              "evidence": [{"issue?": "str", "unit": "str", "criterion": "str", "proof": "str"}], "reason?": "str",
              "recommend?": "enum:drop|build"}],
}

KINDS = {"state": TASK, "concurrency": CONCURRENCY, "brief": BRIEF, "verdict": VERDICT, "findings": FINDINGS, "readiness": READINESS,
         "proofs": PROOFS, "review": REVIEW, "triage": TRIAGE, "responses": RESPONSES, "rebuttals": REBUTTALS,
         "pr_threads": PR_THREADS, "shepherd": SHEPHERD, "gate_contests": GATE_CONTESTS, "gate_rulings": GATE_RULINGS,
         "digest": DIGEST, "arch_verdict": ARCH_VERDICT, "arch_findings": ARCH_FINDINGS,
         "req_expected": REQ_EXPECTED, "req_findings": REQ_FINDINGS, "req_reconcile": REQ_RECONCILE}

SHA = re.compile(r"^[0-9a-f]{7,40}$")
TIME = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)$")


def bad_path(p, glob=False):
    """Return why p is not a normalised repo-relative POSIX path, or None."""
    if not p or p.startswith(("/", "./", "~")) or "\\" in p or re.match(r"^[A-Za-z]:", p):
        return "not repo-relative"
    parts = p.split("/")
    # `[` is not a wildcard: globs read it literally (Next.js route segments such as [orgSlug] are paths).
    if not glob and any(c in p for c in "*?"):
        return "contains a wildcard"
    if any(x in ("", ".", "..") for x in parts[:-1] if not (glob and x == "**")) or parts[-1] in (".", ".."):
        return "not normalised"
    return None


def check(value, spec, where, errors, drift):
    """Append type errors to errors and undeclared keys to drift."""
    if isinstance(spec, Nullable):
        if value is None:
            return
        spec = spec.spec
    if isinstance(spec, list):
        if not isinstance(value, list):
            errors.append(f"{where}: expected list, got {type(value).__name__}")
            return
        for i, v in enumerate(value):
            check(v, spec[0], f"{where}[{i}]", errors, drift)
        return
    if isinstance(spec, dict):
        if not isinstance(value, dict):
            errors.append(f"{where}: expected object, got {type(value).__name__}")
            return
        if "*" in spec:
            for k, v in value.items():
                check(v, spec["*"], f"{where}.{k}", errors, drift)
            return
        names = set()
        for k, sub in spec.items():
            optional = k.endswith("?")
            k = k.rstrip("?")
            names.add(k)
            if k in value:
                check(value[k], sub, f"{where}.{k}", errors, drift)
            elif not optional:
                errors.append(f"{where}.{k}: missing")
        drift.extend(f"{where}.{k}" for k in value if k not in names)
        return
    nullable = spec.endswith("?")
    spec = spec.rstrip("?")
    if value is None:
        if not nullable:
            errors.append(f"{where}: null not allowed")
        return
    if spec.startswith("enum:"):
        allowed = spec[5:].split("|")
        if value not in allowed:
            errors.append(f"{where}: {value!r} not in {allowed}")
        return
    if spec == "int":
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif spec == "bool":
        ok = isinstance(value, bool)
    else:
        ok = isinstance(value, str)
    if not ok:
        errors.append(f"{where}: expected {spec}, got {type(value).__name__}")
        return
    if spec == "sha" and not SHA.match(value):
        errors.append(f"{where}: {value!r} is not a commit sha")
    elif spec == "time" and not TIME.match(value):
        errors.append(f"{where}: {value!r} is not an ISO-8601 time with zone")
    elif spec in ("path", "glob"):
        why = bad_path(value, glob=spec == "glob")
        if why:
            errors.append(f"{where}: {value!r} {why}")


def validate(kind, doc):
    """Return (errors, drift) for doc against the named kind."""
    errors, drift = [], []
    check(doc, KINDS[kind], kind, errors, drift)
    return errors, drift
