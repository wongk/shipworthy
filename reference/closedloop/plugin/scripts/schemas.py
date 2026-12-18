"""Schemas and closed vocabularies for delivery state, briefs and verdicts.

A spec is one of:
  "str" "int" "bool" "sha" "path" "glob" "time"   scalar types
  "enum:a|b|c"                                    one of the listed values
  [spec]                                         a list of spec
  {"key": spec, ...}                             an object; every key required
  {"key?": spec, ...}                            a key ending in "?" may be absent (added after files existed)
  {"*": spec}                                    a map of any keys to spec
A trailing "?" on a scalar or enum spec ("sha?") also allows null.
"""
import re

TRACKS = ("fix", "change", "capability", "operate")
TASK_STAGES = ("intake", "requirements", "plan", "units", "close", "closed", "investigate")
TASK_STATUSES = ("active", "parked", "abandoned")
UNIT_STATUSES = ("planned", "build", "hygiene", "review", "triage", "rework", "polish", "merge",
                 "merged", "reconciled", "parked", "abandoned", "superseded")
GATE_RESULTS = ("pass", "fail", "uncomputable", "waived")
VERDICT_STATUSES = ("done", "partial", "blocked", "needs_decision")
ROLES = ("orchestrator", "architect", "architecture-critic", "requirements-analyst", "planner", "plan-critic", "test-engineer",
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
    # Set by `transition.py plan-revised` on planned units; cleared when the unit leaves planned on a
    # brief written from the current plan version.
    "rebrief_needed?": "bool",
    # Set with `set-unit --field stacked_on` when the operator approves stacking: the unit may start once
    # this dependency's PR is open (status merge), and its PR stacks on that unit's branch.
    "stacked_on?": "str",
}

TASK = {
    "schema_version": "int", "task_id": "str", "repo_root": "str", "source": ["str"],
    "track": enum(TRACKS), "track_floor": enum(TRACKS),
    "stage": enum(TASK_STAGES), "status": enum(TASK_STATUSES),
    "records_relied_on": ["str"], "units": [UNIT],
    "plan": {"path": "str?", "slug": "str?", "version": "int?", "sha256": "str?"},
    "stage_gates": {"*": GATE},
    "scope_widenings": [{"unit": "str", "path": "path", "reason": "str"}],
    "open_questions": "int",
    "approvals": [{"what": "str", "by": "str", "at": "time"}],
    "waivers": [{"gate": "str", "unit": "str?", "by": "str", "reason": "str", "at": "time"}],
    "turns_used": "int",
    "history": [{"at": "time", "unit": "str?", "from": "str", "to": "str", "gates": {"*": "str"}}],
}

BRIEF = {
    "task_id": "str", "unit_id": "str", "role": enum(ROLES), "track": enum(TRACKS),
    "goal": "str", "base_commit": "sha", "acceptance_criteria": ["str"],
    "read_first": ["path"], "files_in_scope": ["glob"], "out_of_scope": ["str"],
    "constraints": ["str"], "output_skeleton": "str",
    # The plan version the brief was written from; once state.json records a plan version, a unit leaves
    # planned only on a brief whose plan_version equals it.
    "plan_version?": "int?",
}

VERDICT = {
    "task_id": "str", "unit_id": "str", "status": enum(VERDICT_STATUSES), "commit": "sha",
    "summary": "str",
    # The PR's Summary, for a human reviewer (release.py body): the problem, the highlights, where to look.
    "pr_summary?": {"why": "str", "highlights": ["str"], "review_focus?": ["str"]},
    "criteria": [{"id": "str", "claim": "enum:met|not_met|not_applicable", "evidence": "str"}],
    "deviations": [{"id": "str", "from": "str", "what": "str", "why": "str"}],
    "scope_widenings": [{"path": "path", "reason": "str"}],
    "test_edits": [{"file": "path", "reason": "str", "criterion": "str"}],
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

CHECKLIST_KEYS = ("outcome", "actors", "flows", "states", "data", "tenancy", "platforms", "limits",
                  "errors", "copy", "accessibility", "rollout", "compatibility", "code", "dependencies",
                  "scope")
QUESTION_TRIGGERS = ("requirement_gap", "conflict", "copy", "data_loss", "privacy", "public_contract",
                     "approved_record")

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
    "questions": [{"id": "str", "issue": "str", "trigger": enum(QUESTION_TRIGGERS), "text": "str",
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
    "patch_id": "str", "cr_dir": "str", "verdict": "enum:approve|changes_requested",
    "mode": "enum:full|delta|acceptance", "prior_commit": "sha?",
    # A review carried over a rebase that left the change identical: the commit and base it was written for.
    "carried_from?": "sha?", "carried_base?": "sha?",
    "criteria": [{"id": "str", "claim": "enum:met|not_met|not_applicable", "evidence": "str"}],
    "assumptions?": [{"id": "str", "claim": "enum:holds|false|unproven", "evidence": "str"}],
    "findings": [{"id": "str", "severity": enum(REVIEW_SEVERITIES), "file": "str", "line": "int?",
                  "text": "str", "source": "str"}],
}

TRIAGE = {
    "task_id": "str", "unit_id": "str", "round": "int", "review_commit": "sha",
    "items": [{"finding": "str", "disposition": "enum:fix|decline|duplicate", "reason": "str",
               "evidence": "str", "late?": "bool"}],
}

DIGEST_KINDS = ("escalation", "requirement", "record", "outline", "pr_event", "sampling")

# One item awaiting the operator, in the question digest (scripts/question-digest.py). Facts are conclusions in
# plain words, never file paths or code; the recommended option is listed first.
DIGEST = {
    "id": "str", "task_id": "str", "kind": enum(DIGEST_KINDS), "subject": "str", "question": "str",
    "facts": ["str"], "options": [{"label": "str", "cost": "str"}], "recommendation": "str",
    "default": "str",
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

KINDS = {"state": TASK, "brief": BRIEF, "verdict": VERDICT, "findings": FINDINGS, "readiness": READINESS,
         "proofs": PROOFS, "review": REVIEW, "triage": TRIAGE, "pr_threads": PR_THREADS, "shepherd": SHEPHERD,
         "digest": DIGEST, "arch_verdict": ARCH_VERDICT, "arch_findings": ARCH_FINDINGS}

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
