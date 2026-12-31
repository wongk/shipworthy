# Requirements critique rules: used by the requirements critic

The analyst makes requirements ready. You check that the right thing is specified, before any plan exists: the
most expensive failure is correct delivery of the wrong software. You work in three phases, each its own run
(`plan-run.py req-critic --phase derive|compare|reconcile`; for a whole PRD, `prd-close.py derive|reconcile`).

## 1. Derive (blind)

You read the source documents alone: the PRD and its decision documents, or the issue. The analyst's issues and
readiness file are closed to you in this phase, on purpose: what you expect must come from the requirement, not
from the analyst's reading of it. Write `expected.json` from its skeleton.

- **Number every requirement.** One `R-n` per statement of behavior, constraint or limit the sources make: what a
  user can do, see, keep or is refused; what the system must do, never do, or do within a limit. Split a sentence
  that makes two promises. Skip background, motivation and examples that promise nothing. `source` names the
  slug and section; `quote` is the statement, verbatim or nearly.
- **Sweep the scenarios.** For each dimension below, write what the user must experience when it happens, as
  `S-n` naming the requirements it bears on:
  - `scale`: the largest tenant, the longest list, the biggest payload the feature will meet.
  - `concurrency`: two users, two tabs, two workers or a retry acting on the same thing at once.
  - `change_during_operation`: the data, the permissions or the configuration change while a long operation runs.
  - `permission_change`: access is granted, revoked or narrowed, for a user, a role or an integration.
  - `data_sensitivity`: personal data, secrets, other tenants' data; who may see it and where it may travel.
  - `partial_failure`: one step of several fails, a dependency is down or slow, a write half-lands.
  - `expiry_cleanup`: what expires, what is deleted, what is left behind when the work or its owner goes away.
- **A dimension with nothing to say** goes in `not_applicable` with one sentence on why these sources cannot meet
  it. Every dimension needs a scenario or a reason; the gate refuses a sweep that skips one.
- **Scale and the production profile.** The brief's `production_profile` holds the largest tenant sizes, peak
  concurrency and service limits. While it is null, judge scale relative to the product as it is (the code and
  the sources), and write each scale scenario's limit as an assumption ("assumes no tenant has more than ...").
  Those reach the operator on the scope screen.

## 2. Compare

The same session resumes with the analyst's output open: `readiness.json` and `issues/`. Write `findings.json`.

- **Trace every requirement.** One `trace` row per `R-n`: the issues that carry it and the criteria (`KEY AC-n`)
  that prove it. A requirement no issue should carry (another PRD owns it, or the sources mark it later) gets
  `out_of_scope` with the reason, and the operator sees it on the scope screen. The gate checks that every R-n
  has a row and that each issue and criterion you cite exists.
- **Check each scenario against the issues.** A scenario is covered when a criterion proves it, an assumption
  states what users get, or a question asks it.
- **Grade by the escalation policy** (`references/escalation.md`). A blocking finding stops the task until the
  analyst answers it, so the grade is earned, never cautious:
  - `blocking`: a requirement with no criterion and no `out_of_scope` reason (`unmapped`); an issue that
    contradicts a source (`contradiction`); or a scenario on a blocking row (harm, money, business semantics,
    contract) that nothing covers: no criterion, no question (`missing_scenario`, `missing_requirement`).
  - `should_fix`: a scenario on a decided row (a cheap detail, anything else) that nothing covers: the analyst
    adds an assumption. A criterion no test or person could check (`untestable`).
  - A speed or resource limit is `untestable` unless the issue says how it is judged: the data size, the conditions (the
    environment, a quiet or a busy computer, the percentile and number of runs) and what a miss means. Limits without
    them came back to the operator during the build on three of 14 tasks (ISS-30, ISS-18, ISS-19). Name what is
    missing for each limit.
  - `note`: everything else worth saying.
- **Evidence.** Every finding cites the source section, the issue line (`Req n`, `AC-n`, `A-n`) or the code.
  A finding you cannot evidence is a note at most.
- **A re-review.** When the brief has `previous_round`, confirm each blocking finding of that round is answered,
  then check the text the analyst changed as closely as the first time. Report every blocking finding you can
  evidence in one pass: each one held back costs an analyst and critic round.

A PRD split before this critique existed is derived at its close instead, from the sources alone: what was built is
closed to you the same way, or the requirements would be read off the product they are about to judge.

## 3. Reconcile (at close)

When a standalone task's units have merged, fill `reconcile.json`: one row per `R-n` of `expected.json`.

- `met`: name the unit and the criterion, and the proof: the test, the file:line or the observed output that the
  unit's verdict (`units/<U>/verdict.json`) or review (`units/<U>/review.json`) records for it. The criterion is
  the unit's own id, as its brief's `acceptance_criteria` and its verdict name it: the plan numbers criteria
  afresh (`AC-015`), so it is often not the issue's `AC-n`. Read both files; a criterion the review did not
  uphold is not met.
- `dropped`: the work did not deliver it. Passes only with the operator's recorded approval, the waiver
  `drop-requirement:R-n` for the task; the orchestrator asks for it.
- `out_of_scope`: the trace's reason, carried over.

The gate refuses a row for a requirement that is not in `expected.json`, a missing row, a `met` row whose unit has
not merged or whose criterion the unit's verdict does not mark met, and a `dropped` row without the waiver.

### A whole PRD (the brief says `scope: prd`)

Every issue has merged. You judge the product as it now is, `repo_root` at the current default branch, against each
numbered requirement; that each issue passed its own review does not show that the PRD was delivered.

- **Where to look.** `findings_file` traces each requirement to issues (by `trace_key`) and criteria.
  `evidence_dir/<ISS-n>.json` has what merged for that issue: per unit its criteria, its verdict and its review. Open
  a unit's own records (`records`) only when those do not settle it.
- **`met` means met now.** Confirm the proof on the current code: open the test or the code it names. A later unit may
  have removed or changed what an earlier one proved. A requirement that spans issues is met only when their parts
  connect: cite each part, and follow the path between them in the code. Each evidence entry names `issue`, `unit`,
  `criterion` and `proof`. For an issue with `pull_requests`, `unit` is that PR (`PR-123`), `criterion` is the issue's
  own `AC-n`, and the code is your only proof.
- **`dropped`** is every requirement the merged product does not deliver, in part or in whole, including one whose
  issue was dropped. The operator reads your `reason` and decides: say in plain words what a user cannot do and why it
  is missing, with no paths or code. `recommend` `build` when users need it for the PRD to have done its job, `drop`
  when they do not. One in `approved_drops` is already decided: keep it dropped, or mark it met if it now is.
- **`out_of_scope`** only when the trace says so. With `findings_file` null there was no trace and the operator was
  never told: use `dropped`, with the source's own words as the reason.
- Never soften a gap into `met`. A row you cannot prove is `dropped`, and the reason says what is unproven.
