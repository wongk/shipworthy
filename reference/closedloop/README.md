# ClosedLoop reference implementation

How ClosedLoop bound the specification to its product monorepo, and the code it built and ran. One engineer runs it as the operator. It is published to be read; it is not meant to be installed elsewhere.

- **Specification revision:** built against revision 4, a private precursor of 5.1, and being moved to 5.1 since December 18, 2026. [Revision 5.1](#revision-51) says what is in place. The map below uses 5.1's section names.
- **Packaging:** a personal Claude Code plugin named `delivery`, laid over the team repository without changing anything the team owns ([ADR-0003](decisions/0003-personal-plugin.md)).
- **Autonomy:** A3, with a human pressing merge on every pull request.
- **Exported:** December 31, 2026, plugin version 0.1.0.

## Layout

| Folder | What it holds |
| --- | --- |
| [`plugin/`](plugin/) | The plugin as it ran: agents, the `/deliver` command, references, scripts, gates, hooks, skeletons, configuration, tests and eval harnesses |
| [`decisions/`](decisions/) | The six decision records behind the deviations that came from a real trade-off |
| [`CHANGELOG.md`](CHANGELOG.md) | What changed in the implementation and why, newest first |

## Status

Each step was proven on real work against a pass bar written before it ran. The [changelog](CHANGELOG.md) records what each result changed, misses included.

| Build step | State |
| --- | --- |
| 1. Foundation | Passed |
| 2. Planning | Coverage bar missed twice, then dropped as unmeasurable by replaying merged work; scope accuracy moved to step 4. The other bars passed |
| 3. Requirements | Four attempts with changing rules; open items remain in the log |
| 4. Delivery loop | Passed on a Fix-track task |
| 5. Multi-unit work | Three attempts missed bars and drove changes to planning, review and job handling. The fourth, a five-unit task, merged all five pull requests but missed five of its ten bars, mostly on review: no unit merged without rework, and 11.2 fixes were accepted per pull request against a bar of 3.7. It is the baseline Revision 5.1 is judged against |
| 5b. Architect | Missed five of its six bars: it overlooked mechanisms that already existed, and its first documents were too long and too detailed. It is in use; the rerun is pending |
| 6. Ceremony (tracks, track floor, security reviewer) | The track floor is enforced since December 30, 2026; the security reviewer is not built |
| 7. Portfolio and operations | Not built |
| 8. Switchover | Done December 18, 2026: the previous code-intelligence tool was removed from daily sessions |

## Revision 5.1

| Part | State |
| --- | --- |
| Review, triage and merge rules; state versions, leases and recovery; protected machinery | In force |
| Requirements critique and reconciliation, per task and per requirements document | In force; closing a whole requirements document has been tested but not yet used on real work |
| Track floor; cost and turn limits per unit and per task | In force since December 30, 2026. Time limits, and a workstream's limits, only warn |
| Base drift | Removed after its trial: it would have stopped 24 of 37 units and caught none of the four breakages of main |
| Context packs | Built, switched off; a trial starts once the running ones are judged |
| Conditional stages, holdout comparisons | Built, switched off |
| System verification | Designed, not built |
| Production standards, release tracking, security reviewer, incident investigator, portfolio queue | Not built |

Changes whose effect is still to be judged are listed in [`plugin/config/trials.json`](plugin/config/trials.json), each with its question, its sample and how it will be decided. [`plugin/scripts/measure.py`](plugin/scripts/measure.py) refuses to compare before a sample is full. Six are judged so far, one of them without a verdict; each keeps its result there.

## Bindings

| Parameter | Bound to |
| --- | --- |
| `<stack>` | TypeScript monorepo: a pnpm workspace with Turbo, vitest and node:test lanes, Playwright for end-to-end, Biome, Prisma with PostgreSQL. Commands are in [`plugin/config/params.json`](plugin/config/params.json) |
| `<CI system>` | GitHub Actions: pull request, merge-queue and post-merge checks. A repository ruleset governs `main`, and CODEOWNERS requests owner review |
| `<tracker>`, `<planning system>` | ClosedLoop. A requirements document produces issues and an issue produces a plan, through `PRODUCES` links; `BLOCKS` links order issues |
| Canonical homes | See [Canonical homes](#canonical-homes) |
| Packaging | A personal plugin, versioned in a private repository and installed from a local marketplace. It is enabled only by its own launcher, [`plugin/profile/delivery-claude`](plugin/profile/delivery-claude) |
| `<cloud>`, `<IaC tool>` | AWS with OpenTofu, in a separate repository. The system plans infrastructure changes but never applies them |
| `<work dir>`, `<scripts dir>`, `<evals dir>` | `.closedloop-ai/delivery/<task>/` in the main checkout, gitignored; the plugin's `scripts/` and `evals/` |
| Protected and security-sensitive paths | `protected_paths`, `generated_paths` and `security_sensitive_paths` in [`params.json`](plugin/config/params.json): CI and agent configuration, lint configuration, migrations, auth, org scoping, webhooks and the database package |
| Track-floor rules | Capability for a new package, app or external integration; Change for a migration, a new dependency, infrastructure configuration, an exported interface or more than 300 lines; Fix otherwise. Enforced |
| `<PR size budget>`, `<outline limit>`, `<max units in review>` | A target of 1,000 to 2,000 lines and a hard stop at 4,000; 40 lines; 3 |
| Stacking policy | Allowed, only as stacks registered with `gh-stack` |
| `<test selection policy>` | The repository's own picks. The build gate runs those closest to the change: the changed tests, the guard tests and direct importers. The rest run once per pull request, in its test proof, after everything else is done. Never a full end-to-end suite locally, only the specs a change adds, edits or reaches through a helper |
| Autonomy, merge action, sampling | A3 with a human pressing merge. Sampling: 1 in 5 triage push-backs and declines, every plan that skipped approval for the first 10 and then 1 in 4, and 1 in 10 Fix merges |
| Limits | Two rework rounds per unit, three plan-critic rounds per plan, 75 minutes per role session, cost and turns per unit and per task (`limits` in [`params.json`](plugin/config/params.json)), and `maxTurns` per role set from the transcripts of the skills the plugin replaced |
| Models | Opus for judgment roles and the implementer, Sonnet for the test engineer, the PR shepherd and short follow-up runs, Haiku for the release engineer. Each agent's frontmatter sets its model and effort |
| Event source | Polling: a detached watch per open pull request ([`watch.py`](plugin/scripts/watch.py), [`watch-loop.sh`](plugin/scripts/watch-loop.sh)) |
| Telemetry access | Not bound: the ops investigator was not built |
| Existing conventions | The repository's `AGENTS.md`, `CLAUDE.md` and `docs/`, read by reference. The team's own agents and hooks are left alone |

## Canonical homes

ClosedLoop holds everything a person reads or approves. The main checkout holds machine state. The repository holds only code. See [ADR-0001](decisions/0001-canonical-homes.md).

| Artifact | Canonical home |
| --- | --- |
| Requirements and acceptance criteria | ClosedLoop requirements documents and issues |
| Plan and its outline | ClosedLoop implementation plan; the outline is its first section |
| Decision records | ClosedLoop documents tagged `adr`, linked to the issues and plans that rely on them |
| Briefs, verdicts, review and triage logs, evidence, task state | The gitignored work folder, written by scripts; `state.json` only by [`transition.py`](plugin/scripts/transition.py) |
| Code and tests | The repository |

Because briefs and criteria never reach the repository, CI cannot re-run the scope, tamper and acceptance checks. They run before every push instead, as a session hook ([ADR-0002](decisions/0002-pre-push-checks.md)).

## Roles

The orchestrator is the main session, run through [`/deliver`](plugin/commands/deliver.md) and [`references/orchestrator.md`](plugin/references/orchestrator.md). Every other role is an agent in [`plugin/agents/`](plugin/agents/), launched headless by a driver script so each starts with fresh context.

| Role | Agent | Driven by |
| --- | --- | --- |
| Architect, architecture critic | `architect`, `architecture-critic` | [`arch-run.py`](plugin/scripts/arch-run.py) |
| Requirements analyst, requirements critic | `requirements-analyst`, `requirements-critic` | [`plan-run.py`](plugin/scripts/plan-run.py); [`prd-close.py`](plugin/scripts/prd-close.py) when a whole requirements document closes |
| Planner, plan critic | `planner`, `plan-critic` | [`plan-run.py`](plugin/scripts/plan-run.py) |
| Implementer, test engineer, reviewer, triage | `implementer`, `test-engineer`, `reviewer`, `triage` | [`unit-run.py`](plugin/scripts/unit-run.py) |
| Release engineer, PR shepherd | `release-engineer`, `pr-shepherd` | [`unit-run.py`](plugin/scripts/unit-run.py) |

Not built: the security reviewer, the ops investigator, the explorer and the portfolio layer. The reviewer wraps an existing multi-agent code review instead of reviewing itself ([ADR-0004](decisions/0004-reviewer-wraps-code-review.md)).

## Deviations

| # | The specification | This implementation | Record |
| --- | --- | --- | --- |
| 1 | Repository or tracker, chosen per artifact | ClosedLoop for specs, plans and records; machine state in a gitignored folder | [ADR-0001](decisions/0001-canonical-homes.md) |
| 2 | CI repeats every gate it can read | Scope, tamper and acceptance checks run as a pre-push session hook | [ADR-0002](decisions/0002-pre-push-checks.md) |
| 3 | A3 lists automatic merge | A3 with a human pressing merge | Team policy |
| 4 | Project-level agents with frontmatter hooks | A personal plugin, with hooks in `hooks.json` filtered by agent type | [ADR-0003](decisions/0003-personal-plugin.md) |
| 5 | The reviewer is one agent under the model policy | The reviewer wraps a code-review plugin whose models it does not control | [ADR-0004](decisions/0004-reviewer-wraps-code-review.md) |
| 6 | `<test selection policy>` is open | The repository's test picks, run locally, are the pre-merge test gate | CI runs only part of the suite before merge |
| 7 | Code intelligence is unspecified | codebase-memory-mcp for code structure; ClosedLoop's ticket graph for ticket-to-code joins | [ADR-0005](decisions/0005-code-intelligence.md) |
| 8 | The human channel is the question digest | The digest also carries records awaiting approval, outlines for veto and sampling queues | Revision 4 left these unnamed |
| 9 | The Fix track has no plan | The orchestrator derives a Fix brief's file scope from the issue | Revision 4 left this unnamed |
| 10 | Planning roles are built after the delivery loop | Planning roles first, after the foundation | [ADR-0006](decisions/0006-planning-roles-first.md) |

## Map from specification to files

Sections of revision 5.1, with where this implementation handles them. Paths are under `plugin/`.

| Section | Files |
| --- | --- |
| System overview | `.claude-plugin/plugin.json`, `commands/deliver.md`, `references/orchestrator.md` |
| Tracks | `track_floor` in `config/params.json`, gate `track-floor` |
| Work hierarchy and portfolio | `references/orchestrator.md`, `references/units.md`; drivers `scripts/arch-run.py`, `scripts/plan-run.py`, `scripts/unit-run.py`; no portfolio layer |
| Lifecycle stages and gates | `scripts/transition.py`, `config/gates.json`, `scripts/gates/` |
| Requirements critique and reconciliation | `agents/requirements-analyst.md`, `agents/requirements-critic.md`, `references/requirements.md`, `references/requirements-critique.md`, `scripts/reconcile.py`, `scripts/prd-close.py`, `scripts/issue.py`, `scripts/readiness-outline.py`, `scripts/publish-issues.py`; gates `spec-valid`, `questions-clear`, `issues-published`, `requirements-critique`, `requirements-reconcile` |
| System verification | Not built; every close says it was not checked |
| Production standards | Not built |
| Release and operation | `agents/release-engineer.md`, `agents/pr-shepherd.md`, `scripts/release.py`, `scripts/watch.py`, `scripts/watch-loop.sh`, `scripts/poll.py`, `scripts/shepherd.py`, `scripts/pr_proof.py`; gates `ci-green`, `git-flow`, `removed-callers`, `merge-verify` |
| Roles | `agents/` |
| Interaction protocol | `skeletons/` (briefs, verdicts, findings, plans, records), `scripts/schemas.py`, `scripts/validate-artifacts.py` |
| State model | `scripts/transition.py` (the only writer of a task's state), `scripts/records.py` (versions, leases, intents), `scripts/state-sweep.py`, `scripts/hooks/guard-state.py`, `scripts/schemas.py` |
| Deterministic components | `scripts/gates/`, `hooks/hooks.json`, `scripts/hooks/`, `scripts/jobs.py`, `scripts/patches.py`, `scripts/tests_since.mjs` |
| Skills catalog | `references/`: this implementation loads reference documents instead of skills |
| Model and cost policy | Agent frontmatter; `models` in `config/params.json`; `scripts/role-turns.py`, `scripts/usage-report.py`, `scripts/stage-ledger.py`, `scripts/budget-check.py` |
| Decisions and the human review surface | `agents/planner.md`, `agents/architect.md`, `skeletons/record.md`, `scripts/question-digest.py`; gates `validate-plan`, `outline-length`, `record-immutable`, `critic-clear` |
| Human touchpoints | `scripts/question-digest.py`, `scripts/needs_you.py` with `scripts/hooks/needs-you-stop.py`, `scripts/hooks/pre-push-guard.py`, `scripts/hooks/pr-guard.py` |
| Failure modes and mitigations | `scripts/jobs.py` with `scripts/hooks/jobs-stop.py` (no work runs unwatched), `scripts/running.py`, the budgets in `config/params.json` |
| Evaluating the system itself | `evals/`, `config/trials.json`, `scripts/measure.py`, `scripts/gate-stats.py`, `scripts/baseline-metrics.py`, and the [changelog](CHANGELOG.md) |
| Adaptation checklist | `config/params.json` and this README |

## Baseline

The skills the plugin replaced set the bar it had to meet. The figures come from 92 earlier multi-PR deliveries (367 pull requests' worth of work), with a human pressing merge on every pull request.

| Measure | Baseline |
| --- | --- |
| Reviews approved on the first pass | 70% (229 of 328) |
| Reviewed pull requests re-reviewed | 61% (199 of 328) |
| Accepted review fixes per pull request | about 3.7 |
| Push-backs or declines per pull request | about 1.5 |
| Builds ending partial or split | 12% |
| Builds declaring a deviation that invalidates a later unit | 46% (150 of 323) |
| Median churn per pull request | 1,583 lines |

## Export

This folder is exported from a private working copy and is not edited here. The export:

- copies the plugin and its eval harnesses, but not the raw eval transcripts or the step-by-step working notes;
- replaces ClosedLoop ticket, document and pull request numbers with stable stand-ins numbered from 1, the product repository's name with `product-repo`, and local paths with neutral ones;
- drops the notes that describe the security posture of the product and of the operator's machine;
- refuses to publish if anything on its deny list remains, then runs the plugin's tests on the result.

The code keeps the spelling and style it was written in.
