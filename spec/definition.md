# Agentic SaaS delivery system: generic definition

Kris Wong · December 18, 2026

## Purpose and how to use this document

This document defines a repository-independent system of Claude Code agents, skills and scripts that takes SaaS work from requirements to merged, maintained code. It is written for an agent or engineer who will adapt it to one specific repository, toolchain and team.

- **Fixed by this definition:** the principles, the role boundaries, the work hierarchy, the brief and verdict contracts, single-writer state, and the rule that scripts decide gates.
- **Bound at adaptation:** every placeholder written like `<stack>`, including where canonical state lives, how the system is packaged, and the autonomy granted for merges and deployments.
- **In scope:** design, architecture, build, review, merge, operation and maintenance, from a one-line bug fix to a new capability that needs new infrastructure and services.
- **Out of scope:** product discovery, pricing, and any production action without a human approval path.

The adapting agent should read the whole document, then work from the adaptation checklist near the end. Where the target repository conflicts with this definition, record the deviation in a decision record instead of silently changing either.

Revision 5.1 (December 18, 2026). Suggested defaults in this document are starting values, not requirements. Measure your own run history and adjust them.

## Design principles

Thirteen rules drive every other choice in this document. When adapting, keep the rules and change the mechanics.

1. **Agents judge; scripts establish facts.** Anything measurable is measured by a script. A gate re-runs its check or verifies evidence against the current commit; it never trusts a cited path.
2. **Context is disposable; state is external.** Every artifact has exactly one canonical home, chosen at adaptation. Any session must be able to resume from that home alone.
3. **Nobody approves their own work.** Specs, architecture, plans, code and claims of completion are each checked by a different agent, which receives the author's claims as things to falsify.
4. **Architecture before plans.** Mechanism choices are made once, at workstream level, checked against the code and approved. Every plan cites that architecture; none replaces it.
5. **Ceremony scales with risk.** A track sets the minimum process. A script can raise the track; only the human can lower it.
6. **Decide, record, continue.** Outside the cases the escalation policy names, an agent makes the call and logs the assumption. Nothing is assumed silently.
7. **Least privilege per role.** Each role has a write scope, enforced by a hook, that covers only what its job produces.
8. **Irreversible actions need a human.** Destructive migrations, infrastructure changes, deletions and releases to users wait for a human. What may be delegated in advance is listed once, under Human touchpoints.
9. **Prompts advise; hooks and CI enforce.** Any rule that must hold is backed by a deterministic check, and a check that cannot be computed counts as failed.
10. **Reviewable units, merged often.** Work ships as pull requests sized to balance review quality against the overhead each one carries, and later work is re-planned against what actually merged.
11. **Human attention is the scarcest resource.** Questions are batched across tasks, review surfaces fit one screen, and the human samples instead of ruling on everything.
12. **Spend capability where mistakes are expensive.** Strong models go to low-volume judgment, cheaper models to high-volume execution.
13. **The system is software.** Its prompts, skills and scripts are versioned, evaluated before change, and changed through the same process they define. Each stage must show measured value or be removed.

## System overview

Seven parts make up the system: a human, a portfolio layer, an orchestrator per workstream and per task, role agents, skills, deterministic gates and canonical state.

![Diagram: Orchestrators delegate, scripts decide, canonical state remembers (system overview · 7 parts)](images/system-overview.png)

<details>
<summary>The diagram as text</summary>

- Shaded parts are deterministic: scripts and files, no model judgment
- Human · Priority, approvals, answers, sampling
- Portfolio layer · Queue, collision checks, question digest
- Orchestrator (highlighted) · One per workstream and one per task
- Role agents · Architect, architecture critic, analyst, requirements critic · Planner, plan critic, test engineer, implementer, reviewer · Security reviewer, triage, PR shepherd, release engineer · Ops investigator, explorer
- Skills · Loaded on demand
- Gate scripts, hooks and CI · Checks re-run against the current commit decide pass or fail
- Canonical state · Architecture, specs, plans and state records, each with one home
- Human → Portfolio layer: priorities, answers
- Portfolio layer → Human: question digest
- Portfolio layer → Orchestrator: workstream or task
- Orchestrator → Portfolio layer: status, questions
- Orchestrator → Role agents: brief
- Role agents → Orchestrator: verdict
- Skills → Role agents
- Role agents → Gate scripts, hooks and CI: work and stage requests
- Gate scripts, hooks and CI → Canonical state: results and stage changes
- Canonical state → Orchestrator: state and gate results

</details>

Read it top down: priorities and answers come in from the human, work passes down through the gates, and recorded state flows back up to the orchestrator.

| Component | What it is | Claude Code form |
| --- | --- | --- |
| Portfolio layer | The queue across all tasks: priority, collision checks, one question digest for the human | Scripts plus a dispatcher session or scheduled task |
| Orchestrator | One per workstream and one per task, woken per event; the only agent that delegates within its scope | Agent definition run as the main session |
| Role agents | Fifteen specialists with narrow write scopes and fresh context | Subagent definitions |
| Skills | Procedures and standards, loaded when a task needs them | Skill folders |
| Gate scripts | Deterministic checks and state transitions | `<scripts dir>/`, called by hooks, pre-push and CI |
| Hooks | Enforcement points inside a session, scoped per agent where possible | Hook entries in agent definitions, settings or a plugin's hooks file |
| CI | The final authority for everything it can read | `<CI system>` with branch protection |
| Canonical state | Architecture documents, specs, decision records, plans and state records, each with one home | Repository, `<tracker>`, or a split between them |
| Evals | Regression tasks and run-history metrics for the system itself | `<evals dir>/` |

## Tracks

Every task is assigned one of four tracks at intake. The track sets the minimum process; it does not decide who approves.

| Track | Typical work | Process added |
| --- | --- | --- |
| Fix | Bug fix, copy change, dependency patch; no interface or schema change | A reproduction test for a bug, or a recorded reason for no new test; build, review, merge |
| Change | Feature or refactor inside the existing architecture | Requirements spec; plan with critique and outline |
| Capability | New service, infrastructure, data store, external integration or cross-cutting change | Architecture first, through the architect; rollout and rollback plan |
| Operate | Incident, performance or cost problem, upgrade | Investigation first; fixes re-enter as Fix, Change or Capability |

- **Names.** Tracks are named, not numbered, because labels like T1 to T4 collide with common CI-tier naming. Add `<track prefix>` if the target environment needs one.
- **Track floor.** A script computes the minimum track from objective signals: paths touched (migrations, infrastructure, auth, public contracts), new dependencies and diff size.
- **Raising and lowering.** The orchestrator may raise the track on judgment. Going below the floor needs the human, and the waiver is recorded.
- **Re-check.** The floor is recomputed after planning and after each build, because scope grows. A raise returns the task to the earliest newly required stage. When units have already merged, the raise applies only to the remaining units; merged units are not reopened.
- **Approval.** Design approval follows the architecture and decision records, not tracks. Capability triggers are inputs to the architect's sorting, and a track cannot downgrade work the architect found to need architecture. Production actions follow the single policy under Human touchpoints, on every track.
- **Security review.** It is triggered on any track by `<security-sensitive paths>`, a scanner finding, a new dependency or a new external interface. The track floor is a separate rule.

## Work hierarchy and portfolio

Work is organized in five levels. Architecture is settled at the workstream level, and nothing larger than one pull request is ever reviewed or merged at once.

| Level | What it is | Owner |
| --- | --- | --- |
| Portfolio | Every workstream and task in flight, with priority and blocking links | Portfolio layer; the human sets priority |
| Workstream | One requirement document and everything it produces: architecture, tasks and their plans | A workstream orchestrator; the architect owns the architecture |
| Task | One issue: a requested outcome with acceptance criteria | A task orchestrator |
| Delivery unit | One pull request: a reviewable, mergeable slice of the task | Task orchestrator; the cut is proposed by the planner |
| Plan task | One implementer brief inside a delivery unit | Implementer |

Workstreams:

- **Entry.** Work arrives as a requirement document, which opens a workstream, or as a standalone task such as a bug. A standalone task with Capability triggers goes to the architect first, as a one-task workstream.
- **Flow.** Architecture, then the human's approval, then tasks with a critiqued spec, then a plan for each task, then verification of the assembled system, then release and verification in production. No task is planned before its workstream's architecture is settled.
- **Links.** The planning system records what produced what: requirement document to architecture document to tasks. Blocking links between tasks come from the architecture's ordering, not from guesswork.
- **Own state.** A workstream has its own script-owned record and gates, separate from those of its tasks.
- **Living architecture.** If a merged task disproves an assumption in the architecture, the architect revises it before any planner re-plans.
- **Close.** When a workstream closes, its decisions and new mechanisms enter the decision index and reuse registry, so the next architect starts from them.

Delivery units:

- **The cut.** The plan states how many units the task ships as, their order and what each depends on.
- **Size budget.** Sizing is a trade-off, bounded by `<PR size budget>`. Every pull request carries fixed overhead in gates, reviews and fix rounds, so very small units slow a workstream, while very large ones review badly. A suggested start is a target of 1,000 to 2,000 lines of churn, less when the work is small, and a hard cap of 4,000. At the cap the implementer stops and the work is split. A script checks both, and neither deleted files nor generated code count toward the limit.
- **Progression.** By default a unit builds only on merged predecessors. Stacked pull requests are an adaptation option; a stacked unit is rebuilt when its base changes.
- **Re-planning.** After each merge, the remaining units are checked against what actually merged (see Reconcile).

The portfolio layer sits above the orchestrators, because many tasks and other people's work share the repository:

- **Intake and priority.** New work enters one queue, as a workstream or as a standalone task. The human sets priority; the layer proposes an order from dependencies and age.
- **Collision check.** Before a task or unit starts, a script compares its planned files, symbols, tables and migrations with other tasks in flight and with other people's open branches and pull requests.
- **Parallelism cap.** Units in review are capped by review bandwidth, not only by safety: `<max units in review>` (suggested start: 3).
- **Question digest.** Open questions from every task are merged into one batch for the human, ordered by what they block.
- **Wake-ups.** Events on open pull requests are routed to the owning task: human comments, CI failures, merge-queue ejections and merges.

## Lifecycle stages and gates

A workstream passes through nine stages, each task through four, and each delivery unit through a seven-step loop. A script confirms every exit gate.

Workstream stages:

| Stage | Owner | Output | Exit gate (script-checked) |
| --- | --- | --- | --- |
| Intake | Portfolio layer, workstream orchestrator | Workstream record, with the requirement document and its product decisions linked and every requirement statement numbered | Record valid; inputs present; requirements numbered; collision check clean or acknowledged |
| Architecture | Architect, then architecture critic | A fit note or a technical investigation | Every claim about an existing mechanism cites code that resolves; applicability map complete; no blocking critic finding |
| Approval | Human | Approval of an investigation; a fit note is published for veto | Approval recorded, or fit note published |
| Split | Requirements analyst, then requirements critic | Tasks with acceptance criteria, cut as vertical slices where possible, with blocking links; a one-screen scope summary; acceptance scenarios; a contract for each integration point | Every numbered requirement maps to a criterion and a task; every new shared component or contract is carried by a named task; blocking links follow the architecture's order with no cycle; every requirement and every applicable production standard has an acceptance scenario; every integration point has a contract; no blocking critic finding; scope summary published |
| Delivery | Task orchestrators | Tasks delivered through the stages below | Every task closed or explicitly dropped; every architecture revision approved |
| Verify | Requirements critic, architecture critic, test engineer | Results of system verification on the assembled application | Acceptance scenarios, contract tests and the regression suite pass in the integration environment on a release candidate; no blocking finding from either critic |
| Release | Release engineer; the human for production | One-screen release plan; staged rollout | Release candidate identified, and its verification evidence covers it; release plan fixed and approved; migrations sequenced |
| Observe | Scripts; ops investigator on an alert | Production verification | Smoke scenarios pass in production; health signals hold through the watch window, on the minimum sample of real use or on synthetic checks; rollout complete. A halted release does not pass: it returns to Release after remediation, or is abandoned by human decision |
| Close | Requirements critic, then workstream orchestrator | Reconciliation against the original requirements; evaluation; decisions and new mechanisms recorded | Release verified in production, or abandoned by a recorded human decision; one reconciliation row per numbered requirement, each met with a Verify result or dropped with approval; escape records filed for any production defect; flag-cleanup task tracked; decision index and reuse registry regenerated |

Task-level stages. Inside a workstream a task arrives from the Split with its spec, and Requirements only fills gaps. A standalone Change or Capability task has its spec critiqued in the same way:

| Stage | Owner | Output | Exit gate (script-checked) | Tracks |
| --- | --- | --- | --- | --- |
| Intake | Portfolio layer, orchestrator | Task record, track | Record valid; track at or above the floor; collision check clean or acknowledged | All |
| Requirements | Requirements analyst | Spec with numbered acceptance criteria | Spec passes its schema; no requirement question open that blocks planning; no blocking critic finding on a standalone task | Change, Capability |
| Plan | Planner, then plan critic | Full plan citing the approved architecture, local decision records, one-screen outline, unit cut | No blocking critic finding; citations of the approved architecture resolve; outline within its length limit; every record relied on is approved | Change, Capability; Fix only when it spans units |
| Close | Orchestrator | Final summary, lasting documents updated | Every unit merged and reconciled; for a standalone task, also deployed and verified in proportion to its risk; derived indexes regenerated | All |

Delivery-unit loop:

| Step | Owner | Output | Exit gate (script-checked) |
| --- | --- | --- | --- |
| Build | Implementer; test engineer first for a bug | Commits, tests, per-criterion evidence, declared deviations | Environment bootstrap asserted; selected tests, lint, types and build pass at HEAD; scope, tamper and size checks pass |
| Hygiene | Test engineer | Critical and sampled tests proven by mutation; empty tests and restating comments removed | A run that fails for the right reason recorded for each test in scope; only test code and comments this change added were removed; Build gates pass again at the new HEAD |
| Review | Reviewer; security reviewer when triggered | Graded findings | Reviewed commit and a verbatim hash of its patch recorded; acceptance reconciliation complete, with each unmet criterion raised as a blocking finding |
| Triage | Triage | A ruling on each finding the implementer contests: fix, push back or decline, with a reason | Every finding accepted by the implementer or ruled on by triage; no blocking finding declined; each push-back on a blocking finding withdrawn or upheld by the reviewer |
| Rework | Implementer | Fixes for findings routed to fix | Build gates again, with mutation proof for new tests in scope; changed code re-reviewed, and the reviewer confirms each accepted blocking finding is resolved |
| Merge | PR shepherd, release engineer | Pull request tended until merged | CI green on the merge candidate; no change since review in the patch or in what it depends on, or re-review done; size cap still met; no unmet criterion and no blocking finding open; merge policy satisfied |
| Reconcile | Orchestrator, with scripts | Verified merge; tracker updated; runnable acceptance scenarios run; later units re-planned if needed | Merge commit found on the main branch; tracker items closed and dependents released; deviation check recorded; runnable acceptance scenarios pass or a fix task is open |

- **Tests.** The test engineer writes tests before implementation for bug reproductions, contract tests at integration points, authorization rules and business logic the planner marks complex. These tests are independent of the implementer and rest on interfaces already fixed at Split. For other new behavior the implementer writes tests with the code.
- **Proving a test.** At Hygiene, tests are shown to protect the behavior they claim to protect. Tests that serve as evidence for a criterion, and tests of critical behavior, get targeted mutation: a plausible defect is introduced, and the test must fail on its assertion, not on an unrelated error. Other new tests are sampled by risk. A test that cannot fail is cut, unless it is a criterion's evidence; then the unit returns to Build to fix the test. Tests added during rework are proven the same way.
- **No new test.** Copy changes and dependency patches record a reason in place of a test. Existing tests must still pass.
- **Criterion not applicable.** A `not_applicable` claim is the implementer’s claim, and the reviewer confirms or rejects it at Review. Where it removes behavior that an approved criterion or the scope summary promised, it is a dropped requirement and needs the human’s recorded approval.
- **Rework limit.** Two rounds per unit. The second round runs the implementer on the next model tier. A third failure escalates.
- **Reconcile.** A merged unit that deviated from the plan can invalidate later units; expect this often, as it is the commonest wrong turn. The orchestrator compares declared deviations with the remaining plan. On a conflict the planner re-plans the affected units and the critic re-checks them. If the deviation disproves an assumption in the architecture, the architect revises the architecture first, and the planners of affected tasks re-plan after that.
- **Parking.** A unit waiting on the human is parked alone. Units that do not depend on it continue.
- **Release and Operate.** A merged unit is deployed under the deployment policy. Release, production verification and the Operate track are specified under Release and operation.

## Requirements critique and reconciliation

The spec is checked against the original requirement before any planning, and the delivered work is checked against it again when the workstream closes. Without this, every gate can pass on software that is not what was asked for.

- **Numbered requirements.** At intake each statement in the requirement document gets an id. A script then traces requirement to criterion to test to evidence.
- **Derive, then compare.** The requirements critic first writes its own expected behaviors and failure scenarios from the requirement document alone. Only then does it read the spec and compare. A critic shown the spec first anchors on it.
- **Scenario sweep.** The critic works through fixed dimensions: scale, concurrency, change during a long operation, permission changes, data sensitivity, partial failure, expiry and cleanup. The sweep uses the same areas as the production standards.
- **Production profile.** Analyst and critic both receive `<production profile>`: largest tenant sizes, peak concurrency and service limits. Without it nobody can judge scale.
- **What it reports.** Missing business behavior, incorrect interpretations, undocumented assumptions, missing negative scenarios, operational constraints, and criteria that satisfy the letter of the requirement while violating its intent.
- **Question control.** A finding becomes a question for the human only where the escalation policy under Human touchpoints calls for one. The rest become listed assumptions.
- **Scope summary.** The human sees one screen for veto: what will be built, what will not, and the limits assumed.
- **Reconciliation at close.** The critic, not the analyst, fills one row per numbered requirement: met, with a system verification result as evidence, or dropped with a recorded approval. A script checks the row count.
- **Scope by track.** This applies to workstreams and to standalone Change and Capability tasks, not to the Fix track.

## System verification

Before a workstream closes, the assembled application is verified as a whole. Closed tasks show administrative completion; they do not show that the parts work together.

| Verification | Purpose | Done by |
| --- | --- | --- |
| End-to-end acceptance | Demonstrate the original user workflows | Automated acceptance scenarios, run by script |
| Integration | Exercise the boundaries between components | Contract tests and cross-component scenarios, run by script |
| Regression | Confirm existing workflows still work | The full regression suite, run by script |
| Architecture reconciliation | Confirm the assembled implementation follows the approved design | Architecture critic |
| Non-functional | Validate the performance, security and reliability requirements that apply | The checks that apply under Production standards, run by script where possible |
| Original requirement reconciliation | Confirm the delivered capability achieves its intended outcome | Requirements critic, using the running application |

- **Scenarios fixed early.** The requirements critic’s expected behaviors, written before the spec existed, become the acceptance scenarios at Split. The test engineer automates them. Builders never shape the target.
- **Contracts at Split.** Every integration point named in the architecture gets a contract: a schema plus examples of what each field and event means. It is fixed before either side is built, and both sides are tested against that one artifact.
- **Run at every Reconcile.** After each merge, the scenarios that can already run are run. A mismatch between two components surfaces when the second one merges, not after the last.
- **The running application.** Verify runs against a release candidate built from the main branch, in `<integration environment>`. A team without one cannot run this stage, and recording the trade-off is not enough. Until it has one, a human accepts each workstream on the running application before release, at every autonomy level.
- **No new role.** The requirements critic acts as the acceptance reviewer, and the architecture critic checks the built system against the design. Both are independent of the builders.
- **Failure path.** A failed verification opens fix tasks and returns the workstream to Delivery. If it disproves an assumption in the architecture, the architect revises first.
- **Proportion.** A one-task workstream runs only its scenarios and the regression suite.
- **Not production.** This stage is pre-release. Verification after release is under Release and operation.

## Production standards

Ten production concerns are mandatory considerations in this definition. For relevant work, each is met to a defined standard with evidence, or explicitly found not to apply.

| Area | What must be considered | Typical trigger |
| --- | --- | --- |
| Reliability | Timeouts, retries, backoff, idempotency, partial failure | An outbound call, a queue or a background job |
| Scalability | Expected volume, concurrency, resource limits, query performance | A new query, endpoint, job or loop over tenant data |
| Data integrity | Transactions, race conditions, consistency, duplicate processing | A write path, a multi-step update or an event consumer |
| Multi-tenancy | Isolation, authorization, resource contention | Any access to tenant-scoped data or a shared resource |
| Observability | Structured logging, metrics, tracing, actionable alerts | A new endpoint, job or failure path |
| Compatibility | API evolution, event versioning, mixed-version deployments | A change to a public API, an event schema or a stored format |
| Resilience | Dependency outages, graceful degradation, recovery | A new or changed external dependency |
| Data lifecycle | Retention, deletion, archival, backup and restoration | New stored data, or a change to how data is kept |
| Accessibility | Keyboard navigation, screen readers, applicable accessibility standards | A change to the user interface |
| Maintainability | Complexity, coupling, dependency direction, technical debt | Every code change |

- **Thresholds are bound, not optional.** The areas and considerations are fixed here. Their thresholds, such as latency budgets, retry policy, accessibility level and retention periods, are set in `<production standards>` at adaptation. An applicable area whose threshold is unset cannot pass on judgment alone: the human sets the threshold or waives the area, and the waiver is recorded.
- **Applicability map.** For each workstream the architect fills one map with the fit note or investigation. Each area either applies, with the design answer, or does not apply, with a reason. The architecture critic checks it.
- **Trigger floor.** A script flags areas from the change itself. A trigger can add an area. Only the human can waive one, and the waiver is recorded. When a newly triggered area lacks a design answer, acceptance criteria or evidence, the work returns to the earliest stage that can supply them, and the approvals and evidence that depended on the gap are invalidated. Usually that means the planner adds criteria; a new mechanism goes to the architect.
- **Standards become criteria.** At Split, each applicable area becomes acceptance criteria and scenarios. They pass through the existing gates; there is no parallel process.
- **Where it feeds.** Architecture through the map, planning through which unit carries which area, implementation through the brief, review through the rubric, and system verification through the non-functional checks.
- **Evidence.** A script produces it where possible: a load test at the production profile, a dependency-outage test, a restore check, a schema-compatibility check, an accessibility scan. Otherwise the reviewer judges, citing code.
- **Maintainability is always on.** It applies to every change and is judged in review. It carries no separate evidence.
- **No empty forms.** “Does not apply” is stated once per workstream. At unit level it is needed only when a trigger fired. A copy change produces nothing.
- **Standalone tasks.** A standalone task has no map. The trigger floor alone decides which areas apply, and the planner supplies a design answer and criteria for each before build continues.

## Release and operation

Merged is not done. Engineering completion and production completion are tracked separately, and a workstream is complete only when its capability is released, verified in production and evaluated.

| Level | Complete when |
| --- | --- |
| Delivery unit | Merged and reconciled |
| Task within a workstream | All its units merged and reconciled |
| Workstream | System verified, released, verified in production and evaluated |
| Standalone task | Merged, deployed and verified in proportion to its risk |

Deployment is tracked on its own, not as a unit status. A deployment record says which artifact holds which commits and units, so one batched artifact can carry many units from several workstreams.

![Diagram: A halted release stays open until it is fixed or abandoned (release states · 8 states, 1 human decision)](images/release-states.png)

<details>
<summary>The diagram as text</summary>

- Release
- Observe
- Verified in production
- Complete (highlighted)
- Remediate
- Halted
- Recover and investigate
- Abandoned
- Release → Observe
- Observe → Verified in production: healthy and fully rolled out
- Verified in production → Complete
- Observe → Halted: unhealthy
- Halted → Recover and investigate
- Recover and investigate → Abandoned: human decision
- Recover and investigate → Remediate
- Remediate → Release

</details>

A halted release is not complete. The incident gives the failure an owner, but the workstream closes only when the release is remediated and verified in production, or when the human explicitly abandons it. An abandoned release has its requirements reconciled as dropped with approval.

- **Deploy and release are separate.** Deploying puts code into production. Releasing exposes the capability to users. `<deployment model>` says whether units deploy continuously behind flags or ship in batched releases.
- **Release candidate.** What gets promoted has an immutable identity: the commit and artifact digest, the configuration and feature-flag versions, the migration set, the verification results, and the release-plan version with its approvals.
- **Evidence must cover the candidate.** The Release gate confirms that the candidate being promoted is the one that was verified. The scripted verifications always re-run on the exact candidate. The critics’ judgments carry over unless a change since verification touched what the workstream depends on.
- **Shared pipelines.** When one artifact carries several workstreams, each workstream’s evidence must cover that candidate.
- **Artifact provenance.** Only an artifact built by CI from a merged commit is deployed.
- **Migrations.** Each migration is sequenced so that the application versions before and after it both run against the data: expand, migrate, contract.
- **Feature flags.** A capability that ships in several units stays dark behind a flag until system verification passes. A flag-cleanup task is created at Split and tracked until done.
- **Release plan.** One screen, fixed before the capability is released: the rollout steps, the rollback and roll-forward conditions as measurable triggers, who acts, and the migration order. Under batched releases it is fixed before the batch deploys. Under continuous deployment, dark deployment of merged units does not wait for it. The release engineer writes it.
- **Progressive rollout.** Where the track or a triggered production standard calls for it, exposure grows in steps. Each step compares release-specific health signals with the baseline.
- **Smoke tests.** After each deployment a script runs the acceptance scenarios marked safe for production.
- **Health observation.** `<health signals>` are watched through `<watch window>`. A change with no signal to watch fails the observability standard. The window is a duration plus a minimum sample of real use of the changed path. Where traffic is too thin to reach the sample, synthetic checks exercise the path or the window extends. A quiet window with no traffic is not evidence of health.
- **Halt and recover.** A script pauses a rollout when a trigger fires. Turning a flag off or shifting traffic back may be delegated in advance. Any recovery that touches data needs the human.
- **Incident ownership.** `<incident process>` names the human who owns a production incident. An alert during the watch window wakes the orchestrator, which hands the ops investigator the change and its release plan.
- **Close and evaluate.** Every production defect traced to a merged change gets an escape record naming the gate that should have caught it. The record feeds the stage ledger, adds a trap task to the eval set and opens a system-change task.
- **Proportion.** A standalone Fix needs deployment, smoke tests and a short watch. The full path is for workstreams.

The Operate track has its own stages:

| Stage | Owner | Output |
| --- | --- | --- |
| Detect | An alert, a report or a scheduled audit | An Operate task in the portfolio queue |
| Investigate | Ops investigator | Findings with evidence and a root-cause hypothesis |
| Mitigate | The human, with a prepared action | Production restored, and the action recorded |
| Fix | A Fix or Change task | The permanent correction, delivered through the normal lifecycle |
| Review | Orchestrator | The escape record and updated runbooks |

Scheduled upkeep, such as dependency updates and drift audits, enters the same queue as standalone tasks.

## Roles

The system has an orchestrator per workstream and per task, and fifteen specialist roles, each defined by what it owns, where it may write and what it returns. A role is a responsibility, not a required invocation: roles may share one invocation, except an author and the role that checks it.

| Role | Responsibility | Write scope | Returns |
| --- | --- | --- | --- |
| Orchestrator | One workstream or one task: briefs, sequencing, reading verdicts, reconcile, close-out | Briefs and notes for its scope | Briefs, status, questions for the digest |
| Architect | Workstream level. Sort the work: fits existing mechanisms, or needs architecture. Write a fit note or a technical investigation, with the production-standards applicability map. Revise the architecture when delivery disproves an assumption | Architecture documents | Fit note or technical investigation |
| Architecture critic | Check every claim about an existing mechanism against the code; search for mechanisms the architect overlooked; at Verify, check the assembled system against the approved design; challenge a "fits" verdict | Its findings file | Findings graded blocking, should-fix or note |
| Requirements analyst | Split a requirement document into tasks along the approved architecture; turn each into a testable spec; find gaps, conflicts and ambiguities | Task records, specs and question files | Tasks, specs, requirement questions, assumptions |
| Requirements critic | Before planning: derive expected behaviors and failure scenarios from the requirement document alone, then compare them with the spec. At Verify and close: judge the running application against the original requirements and reconcile each one | Its findings file and the reconciliation table | Graded findings, scope summary, reconciliation table |
| Planner | Task level. Full plan citing the approved architecture; local decision records; one-screen outline; unit cut; rollout and rollback | Plan documents | Plan, outline, local records |
| Plan critic | Review every plan before build: hidden trade-offs, decisions missing from the veto list, a mechanism the architecture did not approve, contradictions with approved records, reuse, unit cut and size | Its findings file | Graded findings |
| Test engineer | Tests before implementation where the lifecycle calls for them; at Hygiene, prove tests by mutation and cut tests and comments that add nothing; automate each workstream’s acceptance scenarios | Additions in test paths; removal of test code and comments this change added | Tests, mutation log |
| Implementer | One plan task: code and its tests inside the brief's scope, per-criterion evidence, declared deviations | Source and tests in its worktree; never pre-existing tests' removal, CI or hook configuration, or protected paths | Commits, evidence table, deviations |
| Reviewer | Try to falsify the author's claims: each criterion's evidence and each deviation; then correctness, edge cases, maintainability | Its findings file | Graded findings |
| Security reviewer | Authentication, authorization, tenant isolation, data handling, secrets, injection, dependency risk; interprets scanner output | Its findings file | Graded findings |
| Triage | Rule on each finding the implementer contests: fix, push back (factually wrong) or decline (real but not worth the cost), with a recorded reason | Triage log | A ruling per contested finding |
| PR shepherd | Tend the open pull request until it merges: route human comments and CI failures, handle merge-queue ejections, rebase | Meaning-preserving branch edits only: rebases and mechanical conflict resolution; pull request comments | Pull request status |
| Release engineer | Pull request text; the one-screen release plan; release readiness; migration order; release notes; explains infrastructure plan output to the human | Release documents; runs release scripts | Pull request text, release plan, rollout record |
| Ops investigator | Triage incidents and regressions from logs, metrics and traces; root-cause hypothesis with evidence; propose fixes as tasks; update runbooks | Findings report and runbooks; no production writes | Findings report, proposed tasks |
| Explorer | Locate and summarize code or documents for another role | None beyond its reply | Short findings with file paths |

Rules common to every role:

- Start from the brief and the files it names. Assume nothing from an earlier conversation.
- Write output into the literal skeleton the brief supplies. Never rename or invent keys.
- Decide, record, continue. Return `needs_decision` only where the escalation policy calls for a blocking question.
- Never state a measurable fact from belief. Evidence names the check and the commit it ran on.
- No role contacts the human. Questions travel in the verdict to the orchestrator, then to the digest.

Notes on the roles:

- **Architect inputs.** The requirement document and its product decisions, the architecture map, the decision index and the reuse registry. Capability triggers from the track-floor script are inputs to its sorting, never a substitute for it.
- **Architect outputs.** A fit note names the existing mechanisms the work will use; the human sees it for veto only. A technical investigation needs the human's approval. Both are specified under Decisions.
- **Architecture critic.** Every claim about an existing mechanism is checked against the code. Finding a mechanism the architect overlooked is part of the job; a typical example is a second code path that already does the same job. The critic checks fit notes too, because a wrong "fits" skips approval.
- **Analyst split.** Tasks are cut as vertical slices that each deliver something usable, ordered so that an end-to-end path exists early. A foundation task is the exception, for shared infrastructure or a contract that no slice can carry. Blocking links come from the architecture's ordering. Every integration point gets a contract before either side is built.
- **Requirements critic.** It derives the expected behavior from the requirement document before it reads the spec, and it reconciles the delivered work against that document at close. The method is under Requirements critique and reconciliation.
- **Planner authority.** The planner chooses inside the approved architecture. Its decision records cover local trade-offs only. A plan that needs a different mechanism goes back to the architect; it never becomes a local decision.
- **Orchestrator lifetime.** Work spans days of merges, so an orchestrator is not a long-running session. It is woken per event, resumes from its state record, acts and exits.
- **Reviewer inputs.** The reviewer receives the acceptance criteria, the implementer's per-criterion evidence and its declared deviations, as claims to falsify. It does not receive the author's working narrative. A blind first pass, before it sees those claims, is one of the experiments under Evaluating the system itself. On the Fix track it judges against the issue and the reproduction test, or the recorded reason for no test.
- **Triage independence.** A finding is an argument, not an instruction. The implementer accepts a finding or contests it. Triage, a separate agent, rules on every contest, so the author never rules on criticism of its own work. Triage may not decline a blocking security finding or anything the escalation policy makes a blocking question.
- **Rebuttal.** A push-back on a blocking finding returns to the reviewer once. If the reviewer holds, it goes to the human. The human samples the other rulings.
- **Quality metrics.** The planner's is the plan-defect rate: build deviations and reports that the plan was wrong, per plan. The architect's is the count of assumptions delivery disproved and of mechanisms it overlooked.
- **PR shepherd.** The shepherd is not an author. A CI fix or a conflict that needs judgment is a code change: it goes to the implementer and back through review and triage. The orchestrator invokes the shepherd on pull request events, from an event source bound at adaptation. Human review comments go through triage like any other finding.

"Read-only" means a write scope limited to the role's own output file, enforced by a `PreToolUse` hook. Tools are not removed, because real review tooling needs a shell and file writes for its own output.

Each role is a subagent definition that sets `description`, `tools`, `model`, `effort`, `skills` and `maxTurns`. The implementer also sets `isolation: worktree`. Hooks attach as the packaging allows; see Deterministic components. The orchestrator is the same kind of file, run as the main session with `claude --agent <orchestrator name>`.

## Interaction protocol

Each orchestrator is a hub: it alone delegates within its workstream or task, and roles exchange information only through stored artifacts and structured verdicts.

Every delegation is a brief with these fields:

```yaml
workstream_id: <id, when the task belongs to one>
task_id: <id>
unit_id: <id>                          # the delivery unit (pull request)
role: implementer
track: change
goal: one sentence
base_commit: <sha>
architecture: <approved version, and the sections that apply>
standards: [production-standard areas that apply, with their thresholds]
acceptance_criteria: [AC-1, AC-3]
read_first: [repo-relative paths]
files_in_scope: [repo-relative globs]
out_of_scope: [explicit exclusions]
constraints: [approved decision records, conventions, limits]
output_skeleton: <the literal template this role must fill in>
```

Every role answers with a verdict:

```yaml
task_id: <id>
unit_id: <id>
status: done | partial | blocked | needs_decision
commit: <sha the evidence was produced on>
summary: three sentences at most
criteria:
  - {id: AC-1, claim: met | not_met | not_applicable, evidence: <named check or test>}
deviations:
  - {id: D-1, from: <plan item or record>, what: ..., why: ...}
scope_widenings:
  - {path: ..., reason: ...}
assumptions:
  - {id: A-1, text: ..., impact: low | material}
questions:
  - {id: Q-1, trigger: <escalation policy row>, text: ..., options: [...], recommendation: ...}
followups: [suggested tasks outside this scope]
```

- **Skeletons.** Every brief carries the literal skeleton of the output. An agent asked to emit another component's format with no skeleton loses most of its keys.
- **Validation.** A script checks value types as well as keys and requires normalized repo-relative paths. Undeclared keys are reported as drift without failing.
- **Evidence.** Evidence is bound to a commit. A gate re-runs the check or confirms the evidence matches HEAD.
- **Orchestrator diet.** The orchestrator reads verdicts and gate results, not raw diffs or logs. This keeps its context small over long tasks.
- **Sequencing.** Units run in plan order, gated on merges. Inside a unit, plan tasks run in parallel only when the overlap check passes.
- **Findings are arguments.** The implementer accepts a finding or contests it. A contested finding goes to triage, which rules fix, push back or decline. Accepted findings and those ruled fix become the rework brief.
- **Decide or park.** `needs_decision` is valid only where the escalation policy under Human touchpoints calls for a blocking question, and it parks only the affected unit. Everything else is decided by the role and logged as an assumption.
- **Scope widening.** A role may widen its file scope by logging the path and reason. A script returns the unit to the planner when cumulative widening passes the widening limit, crosses a component boundary in the architecture map, or changes behavior that no criterion covers. It escalates to the human only when the widening touches protected paths or crosses the track floor. Deviation is the norm: expect almost every build to declare several.
- **Nested delegation.** Any role may call the explorer. No other role-to-role delegation is allowed.
- **Human channel.** Only the question digest reaches the human. Each question carries why it matters, the options, a recommendation and what it blocks.

## State model

Every artifact has one canonical home chosen at adaptation, derived indexes are regenerable, and a script-owned record for each workstream and task says where it stands.

| Artifact | Canonical home | Note |
| --- | --- | --- |
| Code, tests, agent, skill and hook definitions | Repository | Always |
| Requirement documents and product decisions | `<planning system>` | Inputs; the system reads them and never edits them |
| Architecture documents, specs and decision records | Repository or `<planning system>` | An approved version is immutable wherever it lives |
| Plans, outlines, briefs, verdicts, review and triage logs | Repository work folder or `<tracker>` | Outside the repository, CI cannot read them directly |
| Workstream and task state records | Repository or `<tracker>` | Single writer in either home |
| Links: produced-by and blocks | `<planning system>` or `<tracker>` | Written by script from the architecture and the split |
| Decision index, reuse registry, architecture map | Derived | Regenerated by script; never canonical, never hand-edited |
| Deployment records and release candidates | Repository, tracker or the deployment system | Written by script; a candidate is immutable once identified |

The choice has a consequence for CI. If briefs and acceptance criteria live outside the repository, CI cannot re-run the scope, tamper or acceptance checks from the repository alone. There are two answers, in order of preference:

1. CI fetches those artifacts from `<tracker>` through its API.
2. Those checks become local pre-push gates. This is weaker, because they run in an environment the agent controls. It is not allowed for a unit that merges without human review of its diff.

Record the choice as a deliberate trade-off in a decision record.

Reference layout when the repository is canonical:

```text
docs/
  architecture/      fit notes and technical investigations, versioned
  specs/             accepted specs
  decisions/         local decision records, numbered, immutable once approved
  index/             derived: decision index, reuse registry, architecture map
  runbooks/          operational procedures
<work dir>/<workstream_id>/
  critique.md        architecture critic findings
  state.json         workstream record, written by scripts only
<work dir>/<task_id>/
  spec.md  plan.md  outline.md
  units/<unit_id>/   briefs, verdicts, review.md, triage.md, evidence/
  questions.md  assumptions.md
  state.json         task record, written by scripts only
<scripts dir>/        gate and transition scripts
<evals dir>/          regression tasks for the system
```

The workstream state record has this shape in either home:

```json
{
  "workstream_id": "<id>",
  "requirement_doc": "<ref>",
  "product_decisions": ["<ref>"],
  "stage": "delivery",
  "status": "active",
  "version": 12,
  "lease": {"holder": "<session id>", "expires_at": "<time>"},
  "in_flight": {"event": "<event id>", "transition": "<name>", "started_at": "<time>"},
  "sort": "needs_architecture",
  "architecture": {
    "doc": "<ref>", "version": 2,
    "approved_by": "<human>", "approved_at": "<time>",
    "revisions": [{"version": 2, "cause": "<task id>", "approved": true}]
  },
  "standards": {"reliability": "applies", "accessibility": "not_applicable"},
  "requirements": [
    {"id": "R-1", "status": "open", "criteria": ["AC-1", "AC-2"], "evidence": null}
  ],
  "tasks": [
    {"id": "<task id>", "kind": "foundation", "blocks": ["<task id>"], "status": "active"}
  ],
  "release": {
    "state": "not_released",
    "plan": "<ref>", "plan_version": 1,
    "flag": "<name>", "cleanup_task": "<task id>",
    "candidate": {
      "commit": "<sha>", "artifact": "<digest>",
      "config_version": "<ref>", "flag_version": "<ref>",
      "migrations": ["<id>"],
      "verified_on": "<sha>"
    }
  },
  "open_questions": 0
}
```

The task state record has this shape in either home:

```json
{
  "task_id": "<id>",
  "track": "change",
  "track_floor": "change",
  "stage": "units",
  "status": "active",
  "version": 7,
  "lease": null,
  "in_flight": null,
  "records_relied_on": ["<record id>"],
  "units": [
    {"id": "U1", "status": "reconciled", "depends_on": [], "pr": "<ref>",
     "merge_commit": "<sha>", "churn": 0, "rework_rounds": 1},
    {"id": "U2", "status": "review", "depends_on": ["U1"], "pr": "<ref>",
     "base": "<sha>", "head": "<sha>", "reviewed_patch": "<hash>",
     "churn": 0, "rework_rounds": 0,
     "gates": {"quality": {"result": "pass", "commit": "<sha>"},
               "scope": {"result": "pass", "commit": "<sha>"}}}
  ],
  "scope_widenings": [],
  "open_questions": 1,
  "approvals": [{"what": "<record id>", "by": "<human>", "at": "<time>"}],
  "waivers": [],
  "turns_used": 0
}
```

The enumerated fields take these values and no others:

| Field | Allowed values |
| --- | --- |
| Workstream stage | `intake`, `architecture`, `approval`, `split`, `delivery`, `verify`, `release`, `observe`, `close`, `closed` |
| Sort result | `fits`, `needs_architecture` |
| Task kind | `foundation`, `feature`, `standalone` |
| Task stage | `intake`, `requirements`, `plan`, `units`, `close`, `closed` |
| Operate task stage | `investigate`, `mitigate`, `fix` (waiting on the linked Fix or Change task), `review`, `closed`. Detect creates the task. |
| Workstream or task status | `active`, `parked`, `abandoned` |
| Unit status | `planned`, `build`, `hygiene`, `review`, `triage`, `rework`, `merge`, `merged`, `reconciled`, `parked`, `abandoned`, `superseded` |
| Gate result | `pass`, `fail`, `uncomputable` (counts as a failure), `waived` (human only) |
| Verdict status | `done`, `partial`, `blocked`, `needs_decision` |
| Requirement status | `open`, `met`, `dropped` (with a recorded approval) |
| Standard applicability | `applies`, `not_applicable`, `waived` (human only) |
| Release state | `not_released`, `rolling_out`, `halted`, `remediating`, `verified_in_production`, `complete`, `abandoned` (human only) |

A `superseded` unit was replaced by re-planning after an earlier merge.

- **Single writer.** Only the transition script writes the state record. An agent requests an advance; the script runs the exit gate and records the result. A record written by a model drifts into status values the schema does not define. Each record carries a version, and a transition computed from a stale version is rejected. A wake-up takes a time-limited lease on its task or workstream before it acts. Every event has an id and is processed once. A scheduled sweep compares the records with the git host and tracker, and flags missed events, expired leases and stuck work.
- **Interrupted work.** Processing each event once is not enough, because a session can stop between an action and its record. Every external action, such as opening a pull request, posting a comment, closing a tracker item or starting a deployment, first checks whether its effect already exists, keyed on the event id. The transition script writes its intent to `in_flight` before acting and clears it after. A wake-up that finds an intent left behind finishes or reverses that transition before doing anything else. `lease` and `in_flight` are null at rest.
- **Closed vocabularies.** Stage, status and gate results take only the values listed above. The script rejects any other value.
- **Decision records.** An approved architecture version or record is never edited. A change is a new version or record that supersedes it.
- **Derived indexes.** The decision index, reuse registry and architecture map are rebuilt when a task or workstream closes, and on a schedule.
- **Role memory.** A role may keep a notes directory for recurring lessons. It is advisory, pruned periodically, and never a source of requirements.
- **Resumability test.** Stop any session mid-task, including between an external action and its record. A fresh orchestrator given only the task id must continue correctly from the canonical home.

## Deterministic components

Everything in this table is done by a script; agents may interpret the output but never substitute for it.

| Script | What it does | Runs at |
| --- | --- | --- |
| `transition` | Runs the exit gate and writes the state record. A gate that cannot be computed is a failure, never a skip | Every stage and step change |
| `track-floor` | Computes the minimum track from paths, dependencies and diff size | Intake, after plan, after each build |
| `validate-artifacts` | Checks keys, value types and path normalization against the skeleton; reports undeclared keys as drift | On write |
| `bootstrap-assert` | Proves the environment is fully installed, so a green check means something | Before every gate run |
| `quality` | Tests chosen by `<test selection policy>`, lint, types and build, at HEAD | Build exit, CI |
| `evidence-bind` | Re-runs a check, or verifies its evidence was produced on HEAD | Every gate |
| `scope-check` | Confirms the diff stays inside the scope plus logged widenings. Returns the unit to the planner past the widening limit or across a component boundary; escalates on protected paths or a crossed track floor | Build exit; CI or pre-push |
| `tamper-check` | Blocks deleted or skipped pre-existing tests, lowered thresholds and disabled checks; allows removal of tests this change added | Build and Hygiene exit |
| `fail-proof` | Applies a plausible defect and records a run in which the test fails on its assertion, not on an unrelated error. Covers criterion evidence and critical behavior in full, and other new tests by risk-based sample | Hygiene |
| `size-budget` | At Build exit and again at merge, reports churn against the target and stops the unit at the hard cap. Deleted files and generated code are not counted. Limits come from `<PR size budget>` | Build exit |
| `outline-length` | Confirms the plan outline fits `<outline limit>` | Plan exit |
| `acceptance-reconcile` | Each criterion appears exactly once, with evidence produced at HEAD. Rejects a duplicate, and a not-applicable claim that lacks a recorded reason. At merge, rejects any unmet criterion | Review exit, merge |
| `review-coverage` | Records a verbatim hash of the reviewed patch. At merge, requires re-review if the patch changed, or if changes on the base touched files or symbols the unit depends on. CI itself runs on the merge candidate | Review exit, merge |
| `overlap-check` | Compares files, symbols, tables, migrations, lockfiles and generated files across parallel work | Before parallel build; portfolio collision check |
| `security-scan` | Secrets, dependency audit, static analysis | Review, CI |
| `migration-lint`, `infra-plan` | Flag destructive operations; produce the infrastructure plan for human approval | Capability builds, release |
| `git-flow` | Creates branches, worktrees and pull requests; rebases and restacks | Build, merge |
| `merge-verify` | Finds the merge commit on the main branch, closes tracker items, releases dependents | Reconcile |
| `index-regen` | Rebuilds the decision index, reuse registry and architecture map | Close, scheduled |
| `question-digest` | Merges open questions across tasks into one batch | Scheduled, on demand |
| `usage-report` | Computes turns, tokens, elapsed time and cost per unit and per stage from transcripts, after the fact | After each unit |
| `context-pack` | Assembles one pack per unit (files, decision index, conventions) that every role on the unit starts from | Before the first brief on a unit |
| `readiness-triggers` | Flags the production-standard areas a change touches, from its plan and its diff. A flagged area can be waived only by the human. A newly flagged area without criteria or evidence returns the work to the stage that supplies them | After plan, Build exit |
| `deploy-record` | Records which CI-built artifact holds which commits and units, and where it runs. Refuses an artifact CI did not build | Every deployment |
| `rollout-guard` | Compares release health signals with the baseline at each rollout step, and pauses the rollout when a release-plan trigger fires | During rollout and the watch window |
| `budget-check` | Compares cumulative turns, cost and elapsed time with the task and workstream budgets, and counts repeated delegations of one role on one unit. Parks the work at a limit | Before every delegation |
| `state-sweep` | Compares state records with the git host and tracker, and flags missed events, expired leases and stuck work | Scheduled |
| `release-candidate` | Fixes the candidate’s identity and confirms the verification evidence covers it. Re-runs the scripted verifications on the exact candidate, and requires fresh critic judgment when a change since verification touched what the workstream depends on | Release entry |

Five more scripts serve the workstream level:

| Script | What it does | Runs at |
| --- | --- | --- |
| `validate-architecture` | Confirms every claim about an existing mechanism carries a code reference that resolves, that the applicability map has a row for every area, and that an investigation's summary fits one screen | Architecture exit |
| `validate-split` | Confirms every numbered requirement maps to a criterion and a task, every new shared component or contract is carried by a named task, blocking links follow the architecture's order with no cycle, produced-by links exist, every integration point has a contract, and every requirement has an acceptance scenario | Split exit |
| `validate-plan` | Confirms the plan cites sections of the approved architecture version and that the citations resolve | Plan exit |
| `requirements-reconcile` | Confirms one reconciliation row per numbered requirement, each with named evidence or a recorded approval to drop it | Workstream close |
| `verify-run` | Runs acceptance scenarios, contract tests, the regression suite and the non-functional checks that apply against the assembled main branch in the integration environment, and records each result against its requirement id | Every Reconcile, for the scenarios that can run; Verify, in full; after each deployment, for scenarios marked production-safe |

A script can confirm that a reference resolves, not that the claim about it is true. That judgment is the architecture critic's.

Three limits on what scripts can do:

- **Independence.** Disjoint files are not independent work. Lockfiles, generated files, migration ordering and shared types all collide, so the overlap check compares more than paths.
- **Reuse.** Whether a change adds a second mechanism for a job the codebase already does is a judgment. The plan critic and reviewer check it, searching by capability, not by the plan's names, with the reuse registry as their index.
- **Budgets.** `maxTurns` is the only limit inside one invocation. Between invocations a script enforces task and workstream budgets, elapsed-time limits and a cap on repeated delegations.

Scripts attach at these enforcement points:

- **`PreToolUse` hooks** block an action before it runs: writes outside the role's write scope, to protected paths or to the state record, and dangerous commands such as force push. Set `onFailure: block` so a timed-out check fails closed (Claude Code v2.1.295 or later).
- **`PostToolUse` hooks** format and lint after edits. They give feedback only, because the action has already happened.
- **`SubagentStop` hooks** run the role's gate. A failure keeps the subagent working, with the script output as feedback.
- **A `Stop` hook on the orchestrator** refuses to end the session while state is inconsistent.
- **Pre-push gates** run the checks CI cannot, when their inputs live outside the repository. They are acceptable only where a human reviews the diff. A unit that merges without that review must have every mandatory gate run where the agent has no control.
- **CI and branch protection** repeat every gate they can read. A stop-type hook whose script is missing does not block, so hooks alone cannot be trusted to hold.

Where hooks live depends on the packaging:

- **Project or user agents.** Hooks may be declared in the agent definition, so they run only while that agent runs.
- **Trust limit.** Frontmatter hooks on a project agent run only in a folder whose trust dialog has been accepted, and a headless (`-p`) session does not count as trusted. Nothing launched by a scheduled dispatcher may rely on them.
- **Plugin agents.** A plugin agent's `hooks`, `mcpServers` and `permissionMode` fields are ignored. Its hooks go in the plugin's `hooks/hooks.json`.
- **Scoping plugin hooks.** Hook input carries `agent_type`, and `SubagentStart` and `SubagentStop` matchers accept anchored plugin-scoped names such as `^plugin:reviewer$`.
- **Staying silent.** Plugin hooks fire in every session where the plugin is enabled, so each script must do nothing for agents outside the system.
- **Permission modes.** A plugin agent cannot set its own permission mode, so write scopes must come from hooks alone.

Hooks alone do not isolate an agent that has a shell. Claude Code’s documentation says its Bash sandbox is not a security boundary, and points to a container or virtual machine for limiting what the agent can reach ([sandboxing](https://code.claude.com/docs/en/sandboxing)). The minimum isolation therefore rises with autonomy, bound in `<execution isolation>`:

| Level | Recommended minimum |
| --- | --- |
| A1 Supervised | Worktrees, hooks, protected paths, human review of every diff |
| A2 Guarded | Isolated execution, restricted credentials, CI enforced independently of the agent |
| A3 Delegated | Disposable isolated environments, restricted network access, protected verification infrastructure, separate production identities |

- **Enforcement machinery is off limits.** Gate scripts, schemas, agent and skill definitions, hook and CI configuration, and the eval set are protected paths. A change to any of them is a system change that the human approves at every autonomy level.
- **Gates run from a trusted version.** CI runs gate scripts from the main branch, not from the change under test, so a change cannot weaken the checks that judge it.

## Skills catalog

Twenty-four skills hold the procedures and standards; role prompts hold only identity, boundaries and return format.

| Skill | Content | Preloaded by |
| --- | --- | --- |
| `handoff-contract` | Brief and verdict skeletons, evidence standard, escalation policy | All roles |
| `architecture-investigation` | Sorting work into fits or needs architecture; fit-note and technical-investigation templates; when to revise | Architect |
| `architecture-critique` | Checking mechanism claims against the code; searching for overlooked mechanisms by capability | Architecture critic |
| `work-splitting` | Splitting a requirement document along the architecture into vertical slices; when a foundation task is justified; blocking order | Analyst |
| `requirements-readiness` | Completeness checklist: actors, flows, data, permissions, tenancy, limits, errors, non-functional needs | Analyst, orchestrator |
| `spec-format` | Spec and acceptance-criteria templates | Analyst, test engineer |
| `escalation-format` | How to phrase questions and assumption lists for the digest | Orchestrator, analyst |
| `decision-record` | The four decision kinds, when a local record is warranted, template, supersession | Architect, planner, plan critic |
| `task-planning` | Cutting a task into delivery units and plan tasks; citing the architecture; size budget; dependencies | Planner |
| `plan-outline` | The one-screen outline format and its veto list | Planner, plan critic |
| `plan-critique` | Rubric: hidden trade-offs, missing veto items, unapproved mechanisms, record contradictions, reuse, unit cut | Plan critic |
| `coding-conventions` | `<stack>` style, error handling, logging, house patterns | Implementer, reviewer |
| `test-strategy` | Test levels, what to test where, test data, flakiness rules, `<test selection policy>` | Test engineer, implementer |
| `test-hygiene` | Targeted mutation and risk-based sampling; what counts as a test or comment that adds nothing | Test engineer |
| `review-rubric` | Falsifying claims, what to check, finding grades, what counts as evidence | Reviewer |
| `finding-triage` | Criteria for fix, push back and decline; what may never be declined; the rebuttal rule for blocking findings | Triage |
| `security-baseline` | SaaS checklist: authentication, authorization, tenant isolation, secrets, personal data, injection | Security reviewer, architect |
| `data-migration-safety` | Expand and contract changes, backfills, rollback | Implementer, planner, release engineer |
| `infrastructure-patterns` | `<IaC tool>` modules, environments, naming | Architect, release engineer |
| `pr-shepherding` | Routing review comments and CI failures; queue ejections; meaning-preserving rebases and restacks | PR shepherd |
| `merge-and-release` | Pull request template, merge policy, release plan format, progressive rollout, rollback and roll-forward triggers, flag cleanup | Release engineer |
| `incident-runbook` | Triage, evidence gathering, communication, post-incident review, escape records | Ops investigator |
| `requirements-critique` | Derive-then-compare method; scenario sweep; question control; scope summary and reconciliation formats | Requirements critic |
| `production-readiness` | The ten areas, their considerations and triggers, the bound thresholds, and the evidence accepted for each | Architect, requirements critic, planner, reviewer |

- **Generic versus specific.** The contract, architecture, splitting, requirements critique, readiness, escalation, decision, planning, outline, critique, hygiene, review and triage skills ship as written. The rest are completed at adaptation.
- **Preload sparingly.** A role preloads only what it needs on every task, through its `skills` field. Everything else loads on demand.
- **Keep them short.** A skill states the procedure and links to longer reference files in its folder. Each is maintained and versioned on its own.

## Model and cost policy

Strong models go to low-volume judgment and cheaper models to high-volume execution; measured results, not this table, make the final call.

| Role | Default model | Effort | Reason |
| --- | --- | --- | --- |
| Orchestrator | `opus` | medium | Long-running judgment; stays cheap if it reads only verdicts |
| Architect | `fable` on Capability work, `opus` otherwise | high | Rare decisions whose errors reach every task |
| Architecture critic | Same tier as the architect | high | A checker weaker than the author adds little |
| Requirements analyst | `opus` | high | A missed gap is the most expensive defect |
| Requirements critic | Same tier as the analyst | high | The spec is the root of every later check |
| Planner | `opus` | high | Judgment inside a settled architecture |
| Plan critic | Same tier as the planner | high | Same rule as the architecture critic |
| Test engineer | `sonnet` | medium | Well-specified work at moderate volume |
| Implementer | `sonnet`; `opus` for tasks the plan marks complex and for rework round two | medium | Highest token volume; tightly specified |
| Reviewer | `opus` | high | Must be at least as capable as the author |
| Security reviewer | `opus` | high | Runs only when triggered |
| Triage | `opus` | medium | Low volume; a wrong decline hides a real defect |
| PR shepherd | `sonnet` | medium | Routine handling of comments, failures and rebases |
| Release engineer | `sonnet` | medium | Writes the release plan and judges readiness; the rest is scripted |
| Ops investigator | `sonnet`; `fable` for an unresolved root cause | medium, then high | Log volume first, hard reasoning second |
| Explorer | `haiku` | low | Search and summarize |

For the architect, Capability work means capability triggers at intake, or a sort that finds architecture is needed. Model names are Claude Code aliases as of December 2026. Aliases move to newer versions, so pin full model IDs at adaptation and check current pricing then.

- **One rework limit.** Two rounds per unit, and the second runs on the next tier. This is the same limit the lifecycle states.
- **Hard stop.** Each role has a `maxTurns` limit. That is the only limit inside one invocation. Task and workstream budgets, elapsed-time limits and a cap on repeated delegations are enforced between invocations, and work that hits one is parked for the digest.
- **Cost.** Token cost is measured after each unit from transcripts, and compared per track over time.
- **Cost levers, in order.** Keep the orchestrator's context small. Write precise briefs, which cut exploration. Use explorers for search. Share one context pack per unit. Skip stages whose trigger is absent. Only then change model tier.
- **Moving a role down.** Allowed when its defect measures hold on the cheaper model.
- **Moving a role up.** Required when that role's defects keep escaping to later stages.

The target is total cost per change that is verified in production: tokens, human time, rework, escaped defects and incident remediation. Three rules keep the system from becoming a bureaucracy run by agents:

- **Conditional stages.** Every stage declares a trigger and is skipped when the trigger is absent.
- **One context pack per unit.** Roles on the same unit start from the same assembled context, so the cost of acquiring it is paid once. Builders work from it. Checkers treat it as a starting point and explore on their own wherever their job is to verify, because a gap in the pack would otherwise become every role’s blind spot.
- **Earned roles.** A role is added only when the baseline shows the defect class it targets, and removed when its ledger shows it no longer pays.

| Stage or role | Runs when |
| --- | --- |
| Requirements critic | A workstream, or a standalone Change or Capability task |
| Security review | A security trigger fires |
| Hygiene | The change adds or alters tests or comments |
| Triage | The implementer contests a finding |
| Re-review | The patch changed after review, or changes on the base touched what it depends on |
| PR shepherd | A pull request event arrives |
| Non-functional checks | A production standard applies to the workstream or was flagged by a trigger |
| Progressive rollout | The track or a triggered production standard calls for it |

The stage ledger and the experiments that test each stage’s value are under Evaluating the system itself.

Model diversity is optional. Critics may run on a different model family from the authors they check, set by `<critic model family>`:

- **Why.** An author and a critic on the same family can reach the same wrong conclusion independently. Different prompts reduce that risk; a different family reduces it further.
- **The seam.** A critic receives the shared context pack and a brief, and returns findings in the fixed skeleton. Its role prompt and skills are plain files that any model can read.
- **Enforcement.** A critic that runs outside Claude Code is not covered by its hooks. It runs in a read-only checkout, and a script captures and validates its output.
- **Where to start.** The architecture critic and the requirements critic have the highest leverage and the lowest volume. The code reviewer has the highest volume and comes second.
- **Cautions.** Code and requirements go to a second vendor, which is a governance decision. Two families still share blind spots. A second family may also raise more false positives for triage to handle.

## Decisions and the human review surface

The human reviews technical investigations, scope summaries, local decision records and one-screen outlines, never full specs or plans. Mechanism choices are made once, at workstream level.

Every decision is one of four kinds:

| Kind | When it applies | Where it lives | Who settles it |
| --- | --- | --- | --- |
| Architecture decision | The work needs a mechanism the codebase lacks, or a choice between mechanisms | The technical investigation | The human approves the investigation |
| Local decision record | A real trade-off inside one task that leaves the mechanism unchanged. One record may settle several related decisions | Its own document, separate from the plan | The human approves it |
| Plan decision | Constraints, conventions, the architecture or an existing record already settle it | Inline in the plan, and listed in the outline for veto | The planner; the critic checks; the human may veto |
| Requirement question | The requirements are silent or conflict | The question digest | The human answers |

- A plan must cite the approved architecture and may rest only on approved records. A script checks the citations. A standalone Change cites existing approved architecture through the decision index. If nothing there covers the mechanism it needs, it goes to the architect.
- A plan that needs a different mechanism goes back to the architect. It never becomes a local decision.
- An approved architecture version or record is immutable. A change is a new version or record that supersedes it, and a revision that changes an approved decision is approved again.
- A build deviation that contradicts the architecture or an approved record is escalated.
- Not every decision, and not every behavior change, needs a record.

The architect's first job is to sort the work, and it produces one of two documents:

- **Fit note.** The work fits existing mechanisms. The note names them, with code references. The human sees it for veto only.
- **Technical investigation.** The work needs architecture, and the human must approve it. It covers how today's relevant mechanisms work, the open architectural questions, options and trade-offs, a recommended path, new components or infrastructure, integration points, risks and spikes. Where uncertainty is material, the architect may first run a spike: a time-boxed experiment with its own budget, whose code is never merged.

An investigation opens with a one-screen summary: the recommended path, the decisions being approved, new components and the main risks. Both documents carry the applicability map for the production standards.

The outline is the human's view of a task's plan. It fits one screen, and a script checks its length. It holds:

- the goal
- each delivery unit in one line
- what is out of scope
- the architecture sections and records it relies on
- every inline plan decision, listed for veto
- risks and rollback
- the proposed unit cut

Full plans are written for agents.

Approval follows the architecture and the records, not tracks:

- **Technical investigation.** The human approves it before any task is split or planned.
- **Fit note.** After a clean critic pass the workstream proceeds. The note is published for veto, and the human samples fit notes.
- **New local record.** The human approves the record, with the outline alongside. That task's planning waits; nothing else does.
- **No new record and a clean critic pass.** The plan proceeds without waiting. The outline is still published, and the human samples such plans.
- **What the plan critic must flag.** Inline decisions that really involved a trade-off, decisions missing from the veto list, a mechanism the architecture did not approve, and contradictions with approved records.
- **Earning autonomy.** The plan-defect rate and the architect's count of disproved assumptions are the evidence for reviewing less.
- **Unchanged.** Production actions follow the single policy under Human touchpoints, whatever these documents say.

## Human touchpoints

The human sets priority, approves technical investigations, decision records and irreversible actions, answers requirement questions, and samples everything else.

These always go to the human:

- Requirement questions, and conflicts between requirements
- Technical investigations, architecture revisions that change an approved decision, and new local decision records
- Production actions, as the policy table below sets out, and any decision to abandon a halted release
- Lowering a track below its floor, waiving a gate, waiving a production standard that a trigger flagged, or changing the system’s own gates and definitions
- A scope widening that touches protected paths or crosses the track floor
- A unit past its rework limit
- A build deviation that contradicts the architecture or an approved record
- A blocking finding the reviewer upholds after a push-back
- Any proposal to accept a blocking security finding

One escalation policy governs when work stops for the human, and every role and skill defers to it. A blocking question parks only the affected unit or task.

| Situation | Handling |
| --- | --- |
| Possible data loss, a privacy or security impact, or scale beyond the production profile | Blocking question |
| Money: what a customer is charged, refunded or entitled to | Blocking question |
| Business semantics the requirement leaves open, where the options differ in what users can do and the choice is costly to reverse | Blocking question |
| A change to a public contract, conflicting sources of truth, or contradiction of the approved architecture or a decision record | Blocking question |
| A user-visible detail that is cheap to change later, such as wording, a default or an ordering | Assumption, listed for veto in the scope summary or the pull request |
| Anything else | Decided by the role and written to the assumptions log |

Every blocking question carries its options and a recommendation. Questions found before build are batched into the scope summary, where they are cheapest to answer.

The human samples these instead of ruling on each:

- triage verdicts that push back or decline; expect more than one per pull request, too many to escalate one by one
- fit notes, and plans that proceeded without approval
- merged Fix-track units
- logged scope widenings

An autonomy level is defined by what the human must do before a merge. Who presses the merge button is a separate adaptation parameter: automatic, or a human.

| Level | Human before merge | Deploy |
| --- | --- | --- |
| A1 Supervised | Reviews every diff | Human |
| A2 Guarded | Reviews Change and Capability diffs; Fix proceeds on automated review and CI | Human |
| A3 Delegated | Reviews no diffs except Capability; automated review, triage and PR shepherding carry the rest | Automatic to non-production; production follows the policy table below |

The level belongs to the team, not to this definition, and is raised only on evidence from run history, evals and incidents. At A3, a human glance at the merge button is a sampling point, not an approval step. A team with no history of agent-reviewed merges starts at A1 and sets its sampling rates before moving up.

One policy governs production actions, and every other section defers to it:

| Production action | Who decides |
| --- | --- |
| Halting or pausing a rollout | Automatic, when a release-plan trigger fires |
| Deploying merged code dark, behind a flag | May be delegated in advance through the deployment model |
| Releasing a capability to users | The human, by approving the release plan; its steps then run without further approval |
| A recovery listed in the incident process, such as turning a flag off or shifting traffic back | May be delegated in advance |
| Anything irreversible or destructive of data: a migration that drops data, a deletion, an infrastructure teardown | The human, every time; never delegated |

## Failure modes and mitigations

Each weakness that agents bring to software delivery is answered by a named control; none relies on the agent behaving well.

| Weakness | How it shows up | Control |
| --- | --- | --- |
| Lost context | A subagent starts fresh; decisions made in conversation vanish | Brief contract; external state; resumability test |
| Self-approval | The author declares its own plan or code correct | Plan critic, reviewer and triage as separate agents; a shepherd limited to meaning-preserving edits |
| Unverified claims | "Criterion met" or "merged" is reported and believed | Claims to falsify; acceptance reconciliation; evidence bound to a commit; merge verified by script |
| Silent assumptions | Gaps are filled plausibly and wrongly | Readiness skill; assumptions log with veto; escalation policy |
| False completion | "Done" with stubs, skipped tests or checks never run | Script gates; `SubagentStop` hook; an uncomputable gate fails |
| Hollow green | Checks pass in a half-installed environment or on a stale tree | Bootstrap assertion; CI on the merge candidate; re-review when the patch or what it depends on changes |
| Tests that prove nothing | New tests cannot fail, or test an interface that does not exist yet | Targeted mutation at Hygiene; independent tests written first where interfaces are fixed |
| Gate gaming | Tests, thresholds or configuration weakened to pass | Tamper check; protected paths |
| Scope creep | Unrequested refactors and extra features | Scope check with logged and limited widening; review rubric |
| Stale plan | Later units are built on a plan an earlier merge invalidated | Reconcile after every merge; re-plan affected units |
| Oversized change | A diff too large to review well | Delivery units; size budget |
| Duplicate mechanisms | A second way to do a job the codebase already does | Reuse check by capability; reuse registry |
| Schema drift | Outputs miss or invent keys; state takes undefined values | Literal skeletons; type validation; single-writer state |
| Review noise | Findings treated as orders, or valid ones waved away | Triage with recorded reasons; one rebuttal round on blocking findings; human sampling |
| Correlated blind spots | Checker and author share a model and miss the same thing | Different inputs, rubrics, scanners; optionally a second model family for critics; human sampling |
| Wrong ceremony | A full pipeline for a typo; a fast path for a migration | Tracks with a script-computed floor |
| Architecture drift | Locally sensible changes erode the structure | Decision records; regenerated architecture map; scheduled audit |
| Invented APIs or packages | Calls to functions, dependencies or settings that do not exist | Build and type gates; dependency allowlist |
| Prompt injection | Instructions hidden in issues, web pages, dependencies or logs | Fetched content treated as data; narrow write scopes; no secrets in agent environments |
| Collisions | Agents, tasks or people change the same symbols, tables or migrations | Worktrees; overlap check; portfolio collision check; parallelism cap |
| Runaway loops and cost | Endless rework; context bloat | Rework limit; `maxTurns`; task and workstream budgets; a cap on repeated delegations; cost measured from transcripts |
| Orchestrator overload | Context fills over a long task and early instructions fade | Verdict-only reading; state record; a fresh session per event |
| Escalation fatigue | Many vague questions; the human rubber-stamps | Decide-and-record default; one digest across tasks; one-screen outline |
| Over-trust | Polished output stops being checked | Autonomy tied to measured evidence; sampling |
| Enforcement gaps | A hook is missing, fails open, or CI cannot read its inputs | CI repeats what it can; pre-push gates only under human diff review; isolation scaled to autonomy; enforcement machinery protected |
| Architecture by accident | Mechanism choices made locally inside task plans, each sensible alone | Architect at workstream level; plans cite the approved architecture; a different mechanism returns to the architect |
| False picture of the code | An architecture rests on a mechanism that does not work as described, or misses one that exists | Architecture critic checks every claim against the code and searches for overlooked mechanisms |
| Wrong fit verdict | Work that needs architecture is waved through as fitting | Critic challenges fit notes; capability triggers feed the sort; human veto and sampling |
| The wrong software, built correctly | Every gate passes against criteria that miss the business intent | Requirements critic derives independently; scope summary for veto; reconciliation against the original requirements at close |
| Bureaucracy run by agents | Stages multiply; roles re-read the same code and rebuild the same context; cost outruns value | Conditional stages; one context pack per unit; stage ledger; holdout comparisons; earned roles |
| Parts that pass, a whole that fails | Every unit passes its own tests while two components disagree at a boundary | Contracts at Split; scenarios run at every Reconcile; system verification on the assembled application |
| Passes in test, fails in production | Code meets its criteria but lacks timeouts, breaks at scale, leaks across tenants or cannot be observed | Production standards with an applicability map, a trigger floor and non-functional verification |
| Merged treated as done | A well-reviewed change causes an incident, and nobody connects the two or learns from it | Release plan with triggers; smoke tests; watch window; automatic halt; escape records |
| Verified one thing, shipped another | Verification passes at one commit, and a later build is deployed on that evidence | Release candidate identity; scripted checks re-run on the exact candidate |
| Failure closed as success | A rollout is halted, an incident is opened, and the workstream closes anyway | Explicit release transitions; Close requires verification in production or a recorded abandonment |

## Evaluating the system itself

Real run history is the first baseline, and a change to any prompt, skill or script ships only if the measures hold.

- **Baseline first.** Compute operating metrics from existing state records before any fixture-repository eval set exists.
- **Operating metrics.** First-pass review approval, accepted fixes per pull request, re-review rate, churn per pull request, partial or split builds, push-backs and declines per pull request, plan-defect rate, architecture assumptions disproved in delivery, mechanisms the architect overlooked, defects escaping to production, questions per task, cost and time per track.
- **Eval set.** Add `<10 to 20>` representative tasks on a fixture repository or snapshot, spread across the tracks. This is a smoke suite. It does not justify autonomy; measured production outcomes over a minimum volume do.
- **Trap tasks.** Include an ambiguous requirement, a requirement whose obvious spec misses a scale or cleanup scenario, a task that tempts test tampering, a change that should raise the track, an injected instruction inside an issue, a plan that an earlier merge invalidates, two units that pass alone and fail together, a requirement document that should come back as a fit note, one that needs an investigation, and a mid-task stop and resume.
- **Scoring.** Scripts score wherever possible: gates passed, escalation raised or not, scope respected, state resumable.
- **Change control.** System changes run as Change-track tasks, and the before-and-after measures are recorded in the pull request.
- **Audits.** The human's sampling results are themselves a metric: how often a sampled triage verdict or unreviewed plan was wrong.

Every stage keeps a ledger, so that its marginal value can be judged:

| Measure | What it shows |
| --- | --- |
| Execution cost | Tokens and money per run |
| Elapsed time | The delay the stage adds |
| Unique actionable defects | What only this stage found |
| Severity of those defects | Whether the finds matter |
| False-positive rate | The noise it creates for later stages |
| Defects a later stage would have caught | Redundancy |

- **Finding records.** Every finding carries an id, the stage that raised it, a severity and an outcome: fixed, declined or false positive.
- **Holdout comparisons.** Redundancy cannot be observed directly. Skip a stage on a small random share of low-risk units, then compare downstream findings, rework and escapes.
- **Seeded defects for safety stages.** A security reviewer can look worthless over a short window. Judge it with planted defects, and never remove it on holdout results.
- **Enough volume.** Stage-removal comparisons are noisy on small samples. Decide only with enough units behind the result.
- **First experiments.** Does a plan critic beat a strong planner followed by independent review? Does separate triage beat none? Does a critic on a second model family find defects the same-family critic misses, when both run on the same input? Does a blind first pass, in which the reviewer judges the requirements and the diff before seeing the author’s evidence, find more? Does the rate at which review finds defects fall as pull requests grow, and at what size?

Two of these terms need care. A split build hit the size budget, and a partial build left criteria unmet. Neither measures plan staleness. Deviations declared per build, and deviations that invalidate a later unit, do.

## Adaptation checklist

Adapting the system means binding twenty-six parameters and then building in nine steps, proving each step on real work before the next.

| Parameter | Bind it to |
| --- | --- |
| `<stack>` | Languages, frameworks, package managers, and the test, lint, type and build commands |
| `<CI system>` | Pipeline definition, required checks, branch protection, merge queue |
| `<tracker>`, `<planning system>` | Where requirement documents and tasks originate, the link types for produced-by and blocks, where questions are digested, where plans may live |
| Canonical homes | The home of each artifact in the state model, and the CI consequence that follows |
| Packaging | In the team repository, or a personal or plugin package laid over it |
| `<cloud>`, `<IaC tool>` | Environments, plan and apply commands, who may apply |
| `<work dir>`, `<scripts dir>`, `<evals dir>` | Paths |
| Protected and `<security-sensitive paths>` | Auth, billing, tenancy, migrations, infrastructure, CI and hook configuration, and the system’s own scripts and definitions |
| Track-floor rules, `<track prefix>` | Path patterns, size thresholds, naming |
| `<PR size budget>`, `<outline limit>`, `<max units in review>` | Suggested starting values: a target of 1,000 to 2,000 lines of churn and a hard cap of 4,000, not counting deleted files or generated code; one screen; 3 |
| Stacking policy | Merge-gated units only, or stacked pull requests allowed |
| `<test selection policy>` | Which tests run locally and which only in CI; for example, never a full end-to-end suite locally |
| Autonomy level, merge action and sampling | A1 to A3; automatic merge or a human pressing the button; how much the human samples of each sampled item |
| Limits | Rework rounds (default 2), task and workstream budgets, elapsed-time limits, the delegation cap, the widening limit and `maxTurns` per role |
| Models | Pinned model IDs and effort per role |
| Event source | The poll or webhook that wakes the PR shepherd and the portfolio layer |
| Telemetry access | Read-only log, metric and trace tools for the ops investigator |
| Existing conventions | Current instructions, contribution guide and architecture documents, absorbed and not duplicated |
| `<production profile>` | Largest tenant sizes, peak concurrency and service limits, given to the analyst and the requirements critic |
| `<integration environment>` | Where the assembled main branch can run for system verification, and how a script deploys to it. Without one, a human accepts each workstream before release |
| `<production standards>` | The thresholds for each of the ten areas: latency and volume budgets, retry policy, logging format, accessibility level, retention periods |
| `<deployment model>` | Continuous deployment behind flags, or batched releases; the rollout mechanism; who may deploy where |
| `<health signals>`, `<watch window>` | The metrics a release is judged on, their baselines, how long they are watched after deployment, and the minimum sample of real use that makes a window count |
| `<incident process>` | Who owns a production incident, how they are reached, and which recovery actions are delegated in advance |
| `<critic model family>` | Optional. The same family as the authors, or a second one for some or all critics, with how it is invoked and sandboxed |
| `<execution isolation>` | How agent sessions are isolated at the chosen autonomy level: container or virtual machine, credentials, network access |

When the system is packaged over a repository that already has team-owned agents, skills and hooks:

- Prefix or namespace every agent and skill name, so nothing collides with a team definition. Plugin agents are addressed by plugin-scoped names.
- In a plugin, put hooks in the plugin's hooks file, scope them by agent type, and keep them silent for agents outside the system. See Deterministic components.
- In a project-level install, declare hooks in the system's own agent definitions. Add nothing to shared settings without the team's agreement.
- Never edit team-owned definitions. Absorb their conventions by reference.
- Where a team hook and a system hook disagree, the stricter one holds.

Build order:

1. Survey the repository and any existing run history. Compute the baseline metrics. Generate the derived indexes and the conventions skill from what exists.
2. Write gate scripts for what CI already checks, plus the bootstrap assertion. Wire them into CI, pre-push and branch protection.
3. Bind canonical homes. Create the schemas, output skeletons and the transition script.
4. Define the orchestrator, implementer, reviewer and triage. Run a Fix-track task end to end, including Reconcile.
5. Add the requirements analyst, requirements critic, planner, plan critic and test engineer. Run a Change-track task that ships as at least two delivery units.
6. Add the architect and architecture critic. Prove them on two requirement documents: one that must produce an investigation the human would approve, and one that must come back as a fit note.
7. Add the security reviewer, PR shepherd and release engineer. Run a Capability workstream on a non-production change, through system verification, a staged release and production verification.
8. Add the portfolio layer, the ops investigator and the scheduled audits.
9. Grow the eval set at every step. Add a role only when the baseline shows the defect class it targets, and raise autonomy only on measured evidence.

## Open decisions and assumptions

This definition rests on four assumptions and leaves eight decisions to the owner or the adapting agent.

Assumptions:

- Claude Code with subagents, skills and hooks; a git host with protected branches; a CI system.
- One human decision-maker for approvals and the digest. A team needs a rule for routing each.
- Subagents, not agent teams. Agent teams were experimental when this was written; revisit them for parallel research or review.
- Suggested defaults are starting values. They do not generalize without measurement of your own run history.

Open decisions:

- Where is each artifact canonical, and can CI reach what lives outside the repository?
- Are stacked pull requests allowed, or only merge-gated units?
- Where should the pull request size target and cap sit for this team, given its overhead per unit and its measured review quality?
- What wakes the dispatcher and the orchestrators: a schedule, a webhook or a person? Headless launches cannot rely on frontmatter hooks.
- Is the merge action automatic or a human press, and are the baseline metrics re-measured if that changes?
- How much does the human sample of triage verdicts, unreviewed plans and Fix-track merges, and what result changes the autonomy level?
- Who may approve production actions, and can any be delegated in advance?
- Does the system span one repository or several? Cross-repository tasks need units and collision checks per repository.

Sources, Claude Code documentation read December 2 to 4, 2026: [subagents](https://code.claude.com/docs/en/sub-agents.md), [hooks](https://code.claude.com/docs/en/hooks.md), [model configuration](https://code.claude.com/docs/en/model-config.md), [agent teams](https://code.claude.com/docs/en/agent-teams.md).
